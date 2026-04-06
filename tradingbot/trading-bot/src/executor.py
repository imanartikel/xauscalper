"""
Order placement and position lifecycle management.
"""

import logging
from typing import Optional

import ccxt

from src import risk
from src.logger import alert

log = logging.getLogger(__name__)

_exchange: Optional[ccxt.binance] = None


def init(exchange: ccxt.binance) -> None:
    global _exchange
    _exchange = exchange


def _ex() -> ccxt.binance:
    if _exchange is None:
        raise RuntimeError("Call executor.init(exchange) before placing orders.")
    return _exchange


# ── Order placement ───────────────────────────────────────────────────────────

def open_position(
    pair: str,
    side: str,             # 'buy' | 'sell'
    amount: float,
    price: Optional[float] = None,   # None → market order
    sl: float = 0.0,
    tp: float = 0.0,
) -> dict:
    """Place a limit or market order and record it in risk state."""
    ex = _ex()
    order_type = "limit" if price else "market"

    try:
        if order_type == "limit":
            order = ex.create_limit_order(pair, side, amount, price)
        else:
            order = ex.create_market_order(pair, side, amount)
    except ccxt.InsufficientFunds as exc:
        log.error("Insufficient funds — %s %s: %s", side, pair, exc)
        alert(f"INSUFFICIENT FUNDS {side.upper()} {pair}", "ERROR")
        raise
    except ccxt.BaseError as exc:
        log.error("Order error — %s %s: %s", side, pair, exc)
        alert(f"ORDER FAILED {side.upper()} {pair}: {exc}", "ERROR")
        raise

    fill = float(order.get("price") or price or 0)
    log.info("Opened %s %s  qty=%.6f  price=%.4f  id=%s",
             side.upper(), pair, amount, fill, order.get("id"))
    alert(f"OPEN {side.upper()} {pair}  qty={amount:.4f}  price={fill:.4f}")

    risk.add_position(pair, side, amount, fill, sl, tp)
    return order


def close_position(pair: str, current_price: Optional[float] = None) -> None:
    """Market-close an open position and update state."""
    pos = risk.get_position(pair)
    if pos is None:
        log.warning("No open position for %s", pair)
        return

    close_side = "sell" if pos["side"] == "buy" else "buy"
    try:
        _ex().create_market_order(pair, close_side, pos["amount"])
    except ccxt.BaseError as exc:
        log.error("Close failed for %s: %s", pair, exc)
        alert(f"CLOSE FAILED {pair}: {exc}", "ERROR")
        return

    pnl = 0.0
    if current_price:
        if pos["side"] == "buy":
            pnl = (current_price - pos["entry"]) * pos["amount"]
        else:
            pnl = (pos["entry"] - current_price) * pos["amount"]

    risk.remove_position(pair, realized_pnl=pnl)
    log.info("Closed %s  PnL=%+.4f", pair, pnl)
    alert(f"CLOSED {pair}  PnL={pnl:+.4f}")


# ── Position monitoring ───────────────────────────────────────────────────────

def check_positions() -> None:
    """
    For every tracked position, fetch the current price and close
    automatically if TP or SL has been hit.
    """
    ex = _ex()
    for pair, pos in list(risk.all_positions().items()):
        try:
            price = float(ex.fetch_ticker(pair)["last"])
        except ccxt.BaseError as exc:
            log.warning("Ticker fetch failed for %s: %s", pair, exc)
            continue

        hit_sl = (pos["side"] == "buy"  and price <= pos["sl"]) or \
                 (pos["side"] == "sell" and price >= pos["sl"])
        hit_tp = (pos["side"] == "buy"  and price >= pos["tp"]) or \
                 (pos["side"] == "sell" and price <= pos["tp"])

        if hit_sl or hit_tp:
            reason = "TP" if hit_tp else "SL"
            log.info("%s hit for %s at %.4f", reason, pair, price)
            close_position(pair, current_price=price)
