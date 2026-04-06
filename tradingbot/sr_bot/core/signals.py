"""
Entry/exit signal logic.
Compares current price against S/R zones and returns a Signal.
"""

import logging
from collections import namedtuple
from typing import Optional
import pandas as pd

from core.levels import SRZone, get_sr_zones

logger = logging.getLogger(__name__)

Signal = namedtuple("Signal", ["action", "entry", "stop_loss", "take_profit", "zone_price"])
# action: 'BUY' | 'SELL' | 'HOLD'


def _nearest_zone(price: float, zones: list[SRZone]) -> Optional[SRZone]:
    if not zones:
        return None
    return min(zones, key=lambda z: abs(z.price - price))


def evaluate_pair(
    df: pd.DataFrame,
    sr_zones: list[SRZone],
    threshold_pct: float = 0.3,
    stop_loss_pct: float = 1.5,
    take_profit_pct: float = 3.0,
) -> Signal:
    """
    Evaluate the latest candle against S/R zones.

    Logic:
    - If price is within `threshold_pct`% ABOVE a zone → BUY (bounce off support)
    - If price is within `threshold_pct`% BELOW a zone → SELL (rejection at resistance)
    - Otherwise → HOLD

    Returns a Signal namedtuple.
    """
    if df.empty or not sr_zones:
        return Signal("HOLD", None, None, None, None)

    latest = df.iloc[-1]
    close = float(latest["close"])

    nearest = _nearest_zone(close, sr_zones)
    if nearest is None:
        return Signal("HOLD", close, None, None, None)

    distance_pct = abs(close - nearest.price) / nearest.price * 100

    if distance_pct > threshold_pct:
        logger.debug("Price %.4f too far from zone %.4f (%.2f%% > %.2f%%)",
                     close, nearest.price, distance_pct, threshold_pct)
        return Signal("HOLD", close, None, None, nearest.price)

    # Price is near a zone — determine direction
    if close >= nearest.price:
        # Price above or at zone → treat zone as support → BUY
        action = "BUY"
        entry = close
        stop_loss = entry * (1 - stop_loss_pct / 100)
        take_profit = entry * (1 + take_profit_pct / 100)
    else:
        # Price below zone → treat zone as resistance → SELL
        action = "SELL"
        entry = close
        stop_loss = entry * (1 + stop_loss_pct / 100)
        take_profit = entry * (1 - take_profit_pct / 100)

    logger.info(
        "Signal: %s | entry=%.4f SL=%.4f TP=%.4f zone=%.4f strength=%d",
        action, entry, stop_loss, take_profit, nearest.price, nearest.strength,
    )
    return Signal(action, entry, stop_loss, take_profit, nearest.price)
