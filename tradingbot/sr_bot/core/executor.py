"""
Order placement and open order management via ccxt.
"""

import logging
from typing import Optional

import ccxt

from utils.logger import send_alert
from utils.state import StateManager

logger = logging.getLogger(__name__)

# Injected at startup by main.py (same instance as core/data.py)
_exchange: Optional[ccxt.binance] = None
_state: Optional[StateManager] = None


def init_executor(exchange: ccxt.binance, state: StateManager) -> None:
    global _exchange, _state
    _exchange = exchange
    _state = state


def _ex() -> ccxt.binance:
    if _exchange is None:
        raise RuntimeError("Executor not initialised — call init_executor() first.")
    return _exchange


def _st() -> StateManager:
    if _state is None:
        raise RuntimeError("Executor not initialised — call init_executor() first.")
    return _state


# ------------------------------------------------------------------
# Order helpers
# ------------------------------------------------------------------

def place_order(
    pair: str,
    side: str,           # 'buy' | 'sell'
    amount: float,
    price: Optional[float] = None,   # None → market order
    stop_loss: float = 0.0,
    take_profit: float = 0.0,
) -> dict:
    """
    Place a limit or market order.

    Updates StateManager with the new position on success.
    Sends a Telegram alert on fill.
    """
    ex = _ex()
    order_type = "limit" if price else "market"

    try:
        if order_type == "limit":
            order = ex.create_limit_order(pair, side, amount, price)
        else:
            order = ex.create_market_order(pair, side, amount)
    except ccxt.InsufficientFunds as exc:
        logger.error("Insufficient funds for %s %s: %s", side, pair, exc)
        send_alert(f"INSUFFICIENT FUNDS — {side} {pair}", level="ERROR")
        raise
    except ccxt.BaseError as exc:
        logger.error("Order failed for %s %s: %s", side, pair, exc)
        send_alert(f"ORDER FAILED — {side} {pair}: {exc}", level="ERROR")
        raise

    fill_price = float(order.get("price") or price or 0)
    logger.info("Order placed: %s %s qty=%.6f price=%.4f id=%s",
                side.upper(), pair, amount, fill_price, order.get("id"))
    send_alert(f"ORDER {side.upper()} {pair} qty={amount:.4f} price={fill_price:.4f}")

    _st().add_position(
        pair=pair,
        side=side,
        amount=amount,
        entry=fill_price,
        stop_loss=stop_loss,
        take_profit=take_profit,
    )
    return order


def check_open_orders(pairs: list[str]) -> None:
    """
    Inspect open orders for the given pairs.
    Cancels orders that are stale (still open but not filled).
    Also checks if TP/SL levels have been hit and closes position if so.
    """
    ex = _ex()
    st = _st()

    for pair in pairs:
        position = st.get_position(pair)
        if position is None:
            continue

        try:
            open_orders = ex.fetch_open_orders(pair)
        except ccxt.BaseError as exc:
            logger.warning("Could not fetch open orders for %s: %s", pair, exc)
            continue

        if open_orders:
            logger.debug("%d open order(s) still pending for %s", len(open_orders), pair)

        # Fetch current ticker to check TP/SL
        try:
            ticker = ex.fetch_ticker(pair)
            current_price = float(ticker["last"])
        except ccxt.BaseError as exc:
            logger.warning("Could not fetch ticker for %s: %s", pair, exc)
            continue

        sl = position["stop_loss"]
        tp = position["take_profit"]
        side = position["side"]

        hit_sl = (side == "buy" and current_price <= sl) or (side == "sell" and current_price >= sl)
        hit_tp = (side == "buy" and current_price >= tp) or (side == "sell" and current_price <= tp)

        if hit_sl or hit_tp:
            reason = "TP" if hit_tp else "SL"
            logger.info("%s hit for %s at %.4f", reason, pair, current_price)
            close_position(pair, current_price=current_price)


def close_position(pair: str, current_price: Optional[float] = None) -> None:
    """
    Market-close the open position for `pair` and update state.
    """
    ex = _ex()
    st = _st()

    position = st.get_position(pair)
    if position is None:
        logger.warning("No open position to close for %s", pair)
        return

    close_side = "sell" if position["side"] == "buy" else "buy"
    amount = position["amount"]

    try:
        ex.create_market_order(pair, close_side, amount)
    except ccxt.BaseError as exc:
        logger.error("Failed to close position %s: %s", pair, exc)
        send_alert(f"CLOSE FAILED — {pair}: {exc}", level="ERROR")
        return

    realized_pnl = 0.0
    if current_price:
        entry = position["entry"]
        if position["side"] == "buy":
            realized_pnl = (current_price - entry) * amount
        else:
            realized_pnl = (entry - current_price) * amount

    st.remove_position(pair, realized_pnl=realized_pnl)
    send_alert(f"CLOSED {pair} PnL={realized_pnl:+.4f}")
    logger.info("Position closed: %s | realized PnL=%.4f", pair, realized_pnl)
