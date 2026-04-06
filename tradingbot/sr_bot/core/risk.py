"""
Position sizing and exposure limit enforcement.
"""

import logging
from utils.state import StateManager

logger = logging.getLogger(__name__)


def calculate_position_size(
    balance: float,
    risk_pct: float,
    entry: float,
    stop_loss: float,
) -> float:
    """
    Fixed-fractional position sizing.

    Risks `risk_pct`% of `balance` on the distance between entry and stop_loss.

    Returns the quantity (base asset units) to buy/sell.
    Raises ValueError if stop_loss equals entry (division by zero).
    """
    if entry == stop_loss:
        raise ValueError("entry and stop_loss cannot be equal")

    risk_amount = balance * (risk_pct / 100)
    per_unit_risk = abs(entry - stop_loss)
    quantity = risk_amount / per_unit_risk

    logger.debug(
        "Position size: balance=%.2f risk_pct=%.2f entry=%.4f SL=%.4f → qty=%.6f",
        balance, risk_pct, entry, stop_loss, quantity,
    )
    return quantity


def can_open_trade(state: StateManager, max_open: int) -> bool:
    """
    Returns True if the number of currently open positions is below max_open.
    """
    current = state.open_position_count()
    allowed = current < max_open
    if not allowed:
        logger.info("Max open trades reached (%d/%d) — skipping new entry", current, max_open)
    return allowed


def has_open_position(state: StateManager, pair: str) -> bool:
    """Returns True if there is already an open position for this pair."""
    return state.get_position(pair) is not None
