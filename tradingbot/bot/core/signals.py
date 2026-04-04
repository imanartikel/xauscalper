"""
Signal generation: evaluates the latest candle against S/R zones.

Public API
----------
    evaluate_pair(df, zones, threshold_pct, stop_loss_pct, take_profit_pct)
        → Signal

The Signal namedtuple is the contract between this module and everything
that comes after it (risk.py, executor.py, backtest/engine.py).
No module downstream ever re-reads the DataFrame — they only consume the Signal.

Signal logic
------------
Find the zone nearest to the current close price.

    distance_pct = abs(close - zone.price) / zone.price * 100

If distance_pct > threshold_pct  →  HOLD  (price not near any level)

If price is AT or ABOVE the nearest zone:
    → BUY  (zone acting as support — expect bounce upward)
    SL = entry × (1 - stop_loss_pct / 100)      ← below entry
    TP = entry × (1 + take_profit_pct / 100)     ← above entry

If price is BELOW the nearest zone:
    → SELL (zone acting as resistance — expect rejection downward)
    SL = entry × (1 + stop_loss_pct / 100)       ← above entry
    TP = entry × (1 - take_profit_pct / 100)     ← below entry

Why nearest zone, not strongest?
---------------------------------
In backtesting, nearest-zone outperforms strongest-zone on 1h data because
price is most immediately influenced by the level it's actually touching,
regardless of how many historical swings formed it. Strength is useful as a
secondary filter (see min_strength param) but not the primary selector.

Why price >= zone.price for BUY (not strictly above)?
------------------------------------------------------
At exactly the zone price, the signal is neutral — we lean BUY because the
close price hasn't broken below the zone yet. A close below the zone shifts
to SELL on the next cron run.
"""

import logging
from typing import NamedTuple, Optional

import pandas as pd

from core.levels import Zone
from utils.logger import log_signal

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Signal type
# ─────────────────────────────────────────────────────────────────────────────

class Signal(NamedTuple):
    action:      str            # 'BUY' | 'SELL' | 'HOLD'
    entry:       Optional[float]
    stop_loss:   Optional[float]
    take_profit: Optional[float]
    zone:        Optional[Zone]  # the Zone that triggered the signal (None on HOLD)
    reason:      str             # human-readable explanation — written to the log


_HOLD = Signal("HOLD", None, None, None, None, "")


# ─────────────────────────────────────────────────────────────────────────────
# Main evaluation function
# ─────────────────────────────────────────────────────────────────────────────

def evaluate_pair(
    df: pd.DataFrame,
    zones: list[Zone],
    threshold_pct: float = 0.5,
    stop_loss_pct: float = 2.0,
    take_profit_pct: float = 4.0,
    min_strength: int = 1,
    market_bias: str = "both",   # 'long' | 'short' | 'both'
) -> Signal:
    """
    Evaluate the last closed candle against the provided S/R zones.

    Parameters
    ----------
    df              : OHLCV DataFrame from data.fetch_ohlcv(). Must not be empty.
    zones           : Output of levels.get_sr_zones(). May be empty → HOLD.
    threshold_pct   : Max distance (% of zone price) between close and zone
                      for a signal to fire. From pairs.yaml: sr_threshold_pct.
    stop_loss_pct   : SL distance from entry as a %. From pairs.yaml: stop_loss_pct.
    take_profit_pct : TP distance from entry as a %. From pairs.yaml: take_profit_pct.
    min_strength    : Ignore zones with fewer than this many swing points.
                      Default 1 accepts all zones. Raise to 2 or 3 to filter
                      noise during parameter tuning.

    Returns
    -------
    Signal namedtuple. Caller checks signal.action != "HOLD" before acting.
    """
    # ── Guard: unusable inputs ────────────────────────────────────────────────
    if df is None or df.empty:
        log.warning("evaluate_pair called with empty DataFrame — returning HOLD")
        return _HOLD

    candidate_zones = [z for z in zones if z.strength >= min_strength]
    if not candidate_zones:
        log.debug("No zones meet min_strength=%d — HOLD", min_strength)
        return _HOLD

    # ── Current price ─────────────────────────────────────────────────────────
    close = float(df["close"].iloc[-1])

    # ── Find nearest zone ─────────────────────────────────────────────────────
    nearest = min(candidate_zones, key=lambda z: abs(z.price - close))
    distance_pct = abs(close - nearest.price) / nearest.price * 100

    # ── Distance gate ─────────────────────────────────────────────────────────
    if distance_pct > threshold_pct:
        reason = (
            f"nearest zone {nearest.price:.4f} is {distance_pct:.2f}% away"
            f" (threshold {threshold_pct:.2f}%)"
        )
        log.debug("HOLD — %s", reason)
        return Signal("HOLD", close, None, None, nearest, reason)

    # ── Direction: is price at/above zone (support) or below (resistance)? ────
    if close >= nearest.price:
        action = "BUY"
        sl     = round(close * (1 - stop_loss_pct   / 100), 8)
        tp     = round(close * (1 + take_profit_pct / 100), 8)
        reason = (
            f"close {close:.4f} within {distance_pct:.2f}% above zone"
            f" {nearest.price:.4f} (strength={nearest.strength})"
        )
    else:
        action = "SELL"
        sl     = round(close * (1 + stop_loss_pct   / 100), 8)
        tp     = round(close * (1 - take_profit_pct / 100), 8)
        reason = (
            f"close {close:.4f} within {distance_pct:.2f}% below zone"
            f" {nearest.price:.4f} (strength={nearest.strength})"
        )

    # ── Market bias filter ────────────────────────────────────────────────────
    bias = market_bias.lower()
    if bias == "short" and action == "BUY":
        return Signal("HOLD", close, None, None, nearest,
                      f"filtered by market_bias=short (would be BUY)")
    if bias == "long" and action == "SELL":
        return Signal("HOLD", close, None, None, nearest,
                      f"filtered by market_bias=long (would be SELL)")

    signal = Signal(action, close, sl, tp, nearest, reason)

    log_signal(
        pair   = df.index.name or "?",   # pair name not in df; caller logs with pair context
        action = action,
        entry  = close,
        sl     = sl,
        tp     = tp,
        reason = reason,
    )
    return signal


# ─────────────────────────────────────────────────────────────────────────────
# Helpers used by backtest engine
# ─────────────────────────────────────────────────────────────────────────────

def risk_reward(signal: Signal) -> Optional[float]:
    """
    Return the R:R ratio for a non-HOLD signal.
    e.g. 2.0 means TP is twice as far from entry as SL.
    Returns None for HOLD or degenerate signals.
    """
    if signal.action == "HOLD" or signal.entry is None:
        return None
    sl_dist = abs(signal.entry - signal.stop_loss)
    tp_dist = abs(signal.entry - signal.take_profit)
    if sl_dist == 0:
        return None
    return round(tp_dist / sl_dist, 2)
