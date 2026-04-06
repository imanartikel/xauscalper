"""
Signal generation: compares latest price to S/R zones.
"""

import logging
from typing import NamedTuple, Optional

import pandas as pd

from src.detector import Zone

log = logging.getLogger(__name__)


class Signal(NamedTuple):
    action:      str            # 'BUY' | 'SELL' | 'HOLD'
    entry:       Optional[float]
    stop_loss:   Optional[float]
    take_profit: Optional[float]
    zone:        Optional[float]  # price of the triggering zone


def evaluate(
    df: pd.DataFrame,
    zones: list[Zone],
    threshold_pct: float = 0.3,
    stop_loss_pct: float = 1.5,
    take_profit_pct: float = 3.0,
) -> Signal:
    """
    Evaluate the last closed candle against S/R zones.

    Rules
    -----
    - Find the zone nearest to the current close price.
    - If distance > threshold_pct  →  HOLD
    - close >= zone.price          →  BUY  (zone acts as support)
    - close <  zone.price          →  SELL (zone acts as resistance)
    """
    if df.empty or not zones:
        return Signal("HOLD", None, None, None, None)

    close = float(df["close"].iloc[-1])
    nearest = min(zones, key=lambda z: abs(z.price - close))
    dist_pct = abs(close - nearest.price) / nearest.price * 100

    if dist_pct > threshold_pct:
        log.debug("HOLD — distance %.2f%% > threshold %.2f%%", dist_pct, threshold_pct)
        return Signal("HOLD", close, None, None, nearest.price)

    if close >= nearest.price:
        action = "BUY"
        sl = close * (1 - stop_loss_pct   / 100)
        tp = close * (1 + take_profit_pct / 100)
    else:
        action = "SELL"
        sl = close * (1 + stop_loss_pct   / 100)
        tp = close * (1 - take_profit_pct / 100)

    log.info("%s  entry=%.4f  SL=%.4f  TP=%.4f  zone=%.4f  strength=%d",
             action, close, sl, tp, nearest.price, nearest.strength)
    return Signal(action, close, sl, tp, nearest.price)
