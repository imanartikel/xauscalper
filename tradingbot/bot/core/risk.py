"""
Risk management — four hard rules checked before every order.

Rules (in evaluation order)
----------------------------
1. Daily loss limit   — if today's realised losses exceed X% of starting
                        balance, block ALL new entries until UTC midnight.
                        Prevents a bad morning from wiping the account.

2. Max open trades    — hard cap on simultaneous positions (default 3).
                        If the cap is reached, new signals are logged and
                        skipped regardless of quality.

3. Duplicate position — never open a second position in a pair that already
                        has one tracked in state.json.

4. Position sizing    — fixed-fractional: risk exactly `risk_pct`% of current
                        balance on the SL distance. Sizes down automatically
                        when stops are wider (volatile pairs) and up when stops
                        are tighter (range-bound pairs).

All four functions return (allowed: bool, reason: str) so callers can log
a consistent "skipped — <reason>" message without conditional logic.

Usage (in main.py)
------------------
    allowed, reason = risk.check_all(pair, signal, state, cfg, balance)
    if not allowed:
        logger.log_skipped(pair, reason)
        continue

    amount = risk.calculate_position_size(balance, cfg["risk_per_trade_pct"],
                                          signal.entry, signal.stop_loss)
"""

import logging
from typing import Optional

from core.signals import Signal
from utils.state import StateManager
from utils.logger import log_skipped

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Individual rule checkers
# Each returns (allowed: bool, reason: str)
# ─────────────────────────────────────────────────────────────────────────────

def check_daily_loss_limit(
    state: StateManager,
    limit_pct: float,
) -> tuple[bool, str]:
    """
    Rule 1 — block new entries if daily loss exceeds limit_pct%.

    limit_pct comes from pairs.yaml global.daily_loss_limit_pct.
    The check delegates to StateManager which owns the calculation so
    the percentage is always computed from the same starting_balance anchor.
    """
    if state.is_daily_loss_limit_hit(limit_pct):
        reason = (
            f"daily loss limit reached  "
            f"loss={state.daily_loss_pct():.2f}%  limit={limit_pct:.2f}%"
        )
        return False, reason
    return True, ""


def check_max_open_trades(
    state: StateManager,
    max_open: int,
) -> tuple[bool, str]:
    """
    Rule 2 — hard cap on simultaneous open positions.

    max_open comes from pairs.yaml global.max_open_trades.
    """
    count = state.open_count()
    if count >= max_open:
        reason = f"max open trades reached  open={count}  limit={max_open}"
        return False, reason
    return True, ""


def check_no_duplicate(
    pair: str,
    state: StateManager,
) -> tuple[bool, str]:
    """
    Rule 3 — skip if a position in this pair is already tracked.

    Prevents doubling into a trade on a re-run before the first one fills
    or is acknowledged by the exchange.
    """
    if state.has_position(pair):
        pos = state.get_position(pair)
        reason = (
            f"position already open  "
            f"side={pos['side']}  entry={pos['entry']:.4f}  "
            f"opened_at={pos['opened_at']}"
        )
        return False, reason
    return True, ""


def check_signal_viable(signal: Signal) -> tuple[bool, str]:
    """
    Rule 4a — basic sanity on the signal before sizing.

    Catches degenerate cases that should never reach executor but could
    arise from thin data or a misconfigured threshold.
    """
    if signal.action == "HOLD":
        return False, "signal is HOLD"

    if signal.entry is None or signal.stop_loss is None or signal.take_profit is None:
        return False, "signal has None entry/SL/TP"

    if signal.entry == signal.stop_loss:
        return False, f"entry equals stop_loss ({signal.entry:.4f}) — zero SL distance"

    # Confirm SL is on the correct side of entry
    if signal.action == "BUY" and signal.stop_loss >= signal.entry:
        return False, (
            f"BUY signal has SL {signal.stop_loss:.4f} >= entry {signal.entry:.4f}"
        )
    if signal.action == "SELL" and signal.stop_loss <= signal.entry:
        return False, (
            f"SELL signal has SL {signal.stop_loss:.4f} <= entry {signal.entry:.4f}"
        )

    return True, ""


# ─────────────────────────────────────────────────────────────────────────────
# Position sizing  (Rule 4b)
# ─────────────────────────────────────────────────────────────────────────────

def calculate_position_size(
    balance:   float,
    risk_pct:  float,
    entry:     float,
    stop_loss: float,
    leverage:  float = 1.0,
) -> float:
    """
    Fixed-fractional position sizing.

    Formula
    -------
        risk_amount  = balance × (risk_pct / 100)
        sl_distance  = |entry - stop_loss|
        position_size = risk_amount / sl_distance

    This sizes in base-asset units (e.g. BTC for BTC/USDT).

    Properties
    ----------
    - Wider stop  → smaller position  (more uncertainty, less size)
    - Tighter stop → larger position  (high-conviction, but beware over-sizing)
    - Balance shrinks after a loss → position sizes down automatically

    Parameters
    ----------
    balance   : Current free USDT balance from the exchange.
    risk_pct  : % of balance to risk. From cfg["risk_per_trade_pct"].
    entry     : Expected fill price (signal.entry).
    stop_loss : Stop loss price (signal.stop_loss).

    Returns
    -------
    Quantity in base-asset units (float). Returns 0.0 on degenerate input.

    Raises
    ------
    ValueError if balance or risk_pct are non-positive (programming error,
    not a runtime condition — the caller should have validated before calling).
    """
    if balance <= 0:
        raise ValueError(f"balance must be positive, got {balance}")
    if risk_pct <= 0:
        raise ValueError(f"risk_pct must be positive, got {risk_pct}")

    sl_distance = abs(entry - stop_loss)
    if sl_distance == 0:
        log.error("calculate_position_size: entry == stop_loss (%.4f) — returning 0", entry)
        return 0.0

    risk_amount    = balance * leverage * (risk_pct / 100)
    position_size  = risk_amount / sl_distance

    # Margin check: Initial margin (Size * Entry / Leverage) cannot exceed balance
    required_margin = (position_size * entry) / leverage
    if required_margin > balance * 0.95:  # 95% cap for safety
        old_size = position_size
        position_size = (balance * 0.95) * leverage / entry
        log.warning(
            "Margin limit reached — size reduced for safety: %.6f → %.6f",
            old_size, position_size
        )

    log.debug(
        "sizing  balance=%.2f  leverage=%.1fx  risk=%.2f%%  entry=%.4f  sl=%.4f"
        "  sl_dist=%.4f  risk_amt=%.4f  qty=%.6f",
        balance, leverage, risk_pct, entry, stop_loss,
        sl_distance, risk_amount, position_size,
    )
    return position_size


def clamp_to_balance(
    amount:     float,
    entry:      float,
    balance:    float,
    leverage:   float = 1.0,
    max_pct:    float = 95.0,
) -> float:
    """
    Hard ceiling: position notional value cannot exceed max_pct% of balance × leverage.

    Prevents edge cases where a very tight SL causes an absurdly large
    position that the account can't fund.

        notional = amount × entry
        if notional > balance × leverage × max_pct/100:
            amount = (balance × leverage × max_pct/100) / entry

    Returns the (possibly reduced) amount.
    """
    max_notional = balance * leverage * (max_pct / 100)
    notional     = amount  * entry

    if notional > max_notional:
        clamped = max_notional / entry
        log.warning(
            "Position clamped  notional=%.2f > max_notional=%.2f"
            "  qty %.6f → %.6f",
            notional, max_notional, amount, clamped,
        )
        return clamped

    return amount


# ─────────────────────────────────────────────────────────────────────────────
# Combined gate — single call from main.py
# ─────────────────────────────────────────────────────────────────────────────

def check_all(
    pair:    str,
    signal:  Signal,
    state:   StateManager,
    cfg:     dict,
    balance: Optional[float] = None,
) -> tuple[bool, str]:
    """
    Run all four rules in order. Returns on the first failure.

    Parameters
    ----------
    pair    : Trading pair string e.g. "BTC/USDT".
    signal  : Output of signals.evaluate_pair().
    state   : Live StateManager instance.
    cfg     : Flat pair config from utils.config.load_pair_config().
    balance : Current free USDT balance. Only needed for the sizing sanity
              check; pass None to skip that check (e.g. in dry runs).

    Returns
    -------
    (True, "")               — all rules pass, safe to size and place order
    (False, "<reason>")      — blocked; caller should log_skipped and continue
    """
    # Rule 1 — daily loss limit
    ok, reason = check_daily_loss_limit(
        state, cfg.get("daily_loss_limit_pct", 5.0)
    )
    if not ok:
        log_skipped(pair, reason)
        return False, reason

    # Rule 2 — max open trades
    ok, reason = check_max_open_trades(
        state, cfg.get("max_open_trades", 3)
    )
    if not ok:
        log_skipped(pair, reason)
        return False, reason

    # Rule 3 — no duplicate position
    ok, reason = check_no_duplicate(pair, state)
    if not ok:
        log_skipped(pair, reason)
        return False, reason

    # Rule 4a — signal sanity
    ok, reason = check_signal_viable(signal)
    if not ok:
        log_skipped(pair, reason)
        return False, reason

    return True, ""
