"""
Order placement and open-position monitoring.

Paper mode vs live mode
-----------------------
The `paper_mode` flag (from pairs.yaml global.paper_mode) controls whether
orders are submitted to Binance or only logged. This is the single switch
that separates simulation from live trading. Every code path is identical
except the final ccxt call — so paper results are as close to live as possible.

paper_mode = true  → log the order, update state.json, NO exchange call
paper_mode = false → submit to Binance, then update state.json on confirmation

Open position monitoring (check_open_positions)
------------------------------------------------
Called at the START of each cron run, before scanning for new signals.
For every position tracked in state.json, fetches the current ticker and
checks whether SL or TP has been breached. If so, closes immediately.

This is the bot's only SL enforcement mechanism — there are no exchange-side
stop orders. That's a deliberate simplicity trade-off: exchange stop orders
add complexity (OCO logic, order management), while hourly checks on 1h candles
mean the worst realistic slippage on a missed SL is one candle's worth of move.

Upgrade path: if you move to 5m or 1m candles, add exchange-side stop-loss
orders as a safety net and keep this check as a reconciliation layer.

Initialisation
--------------
Call init() once at startup with the exchange instance from data.py:

    import core.data as data
    import core.executor as executor

    exchange = data.init_exchange(api_key, secret, sandbox)
    executor.init(exchange)
"""

import logging
from typing import Optional

import ccxt

from core.signals import Signal
from utils.state import StateManager
from utils.logger import (
    log_order_placed,
    log_order_closed,
    log_sl_hit,
    alert_error,
    log_fatal,
)

log = logging.getLogger(__name__)

_exchange: Optional[ccxt.binance] = None


# ─────────────────────────────────────────────────────────────────────────────
# Initialisation
# ─────────────────────────────────────────────────────────────────────────────

def init(exchange: ccxt.binance) -> None:
    """Inject the shared exchange instance. Must be called before place_order."""
    global _exchange
    _exchange = exchange
    log.debug("Executor initialised with exchange %s", type(exchange).__name__)


def _ex() -> ccxt.binance:
    if _exchange is None:
        raise RuntimeError("executor.init(exchange) was never called.")
    return _exchange


# ─────────────────────────────────────────────────────────────────────────────
# Place order
# ─────────────────────────────────────────────────────────────────────────────

def place_order(
    pair:       str,
    signal:     Signal,
    amount:     float,
    state:      StateManager,
    paper_mode: bool = True,
    leverage:   int = 1,
    margin_type: str = "CROSS",
) -> bool:
    """
    Open a new position — limit order at signal.entry.

    Parameters
    ----------
    pair       : e.g. "BTC/USDT"
    signal     : Output of signals.evaluate_pair(). action must be BUY or SELL.
    amount     : Base-asset quantity from risk.calculate_position_size().
    state      : Live StateManager — updated on successful placement.
    paper_mode : If True, simulate the order without hitting the exchange.

    Returns
    -------
    True  — order placed (or simulated) and state updated.
    False — order failed; state unchanged; error already logged.
    """
    side = signal.action.lower()   # ccxt expects 'buy' | 'sell'

    if paper_mode:
        return _paper_order(pair, side, amount, signal, state)
    else:
        return _live_order(pair, side, amount, signal, state, leverage, margin_type)


def _paper_order(
    pair:   str,
    side:   str,
    amount: float,
    signal: Signal,
    state:  StateManager,
) -> bool:
    """Simulate an order — log it, update state, don't touch the exchange."""
    log.info(
        "[PAPER] %s %s  qty=%.6f  entry=%.4f  sl=%.4f  tp=%.4f",
        side.upper(), pair, amount, signal.entry, signal.stop_loss, signal.take_profit,
    )
    log_order_placed(
        pair        = pair,
        side        = side,
        amount      = amount,
        price       = signal.entry,
        order_id    = "PAPER",
        fill_status = "simulated",
        balance     = state.total_balance,
    )
    state.add_position(
        pair   = pair,
        side   = side.upper(),
        amount = amount,
        entry  = signal.entry,
        sl     = signal.stop_loss,
        tp     = signal.take_profit,
    )
    return True


def _live_order(
    pair:        str,
    side:        str,
    amount:      float,
    signal:      Signal,
    state:       StateManager,
    leverage:    int = 1,
    margin_type: str = "CROSS",
) -> bool:
    """Submit a limit order to Binance and record it in state on confirmation."""
    ex = _ex()

    # ── Futures Setup ────────────────────────────────────────────────────────
    try:
        # Pre-set leverage and margin mode (mandatory for every pair in Futures)
        ex.set_leverage(leverage, pair)
        try:
            ex.set_margin_mode(margin_type.upper(), pair)
        except ccxt.MarginModeAlreadySet:
            pass  # already set to the desired mode, safe to ignore
        except (ccxt.NotSupported, ccxt.BaseError) as exc:
            log.warning("%s margin mode setup failed (non-fatal): %s", pair, exc)
            
    except Exception as exc:
        log.error("%s leverage setup failed: %s", pair, exc)
        alert_error(f"LEVERAGE SETUP FAILED {pair}", exc)
        return False

    try:
        order = ex.create_limit_order(pair, side, amount, signal.entry)
    except ccxt.InsufficientFunds as exc:
        log.error("Insufficient funds — %s %s qty=%.6f: %s", side, pair, amount, exc)
        alert_error(f"INSUFFICIENT FUNDS {side.upper()} {pair}", exc)
        return False
    except ccxt.InvalidOrder as exc:
        log.error("Invalid order — %s %s qty=%.6f @ %.4f: %s",
                  side, pair, amount, signal.entry, exc)
        alert_error(f"INVALID ORDER {side.upper()} {pair}", exc)
        return False
    except ccxt.AuthenticationError as exc:
        log_fatal("Authentication error — check API keys", exc)
        raise   # re-raise: auth failure stops the whole run
    except ccxt.BaseError as exc:
        log.error("Order failed — %s %s: %s", side, pair, exc)
        alert_error(f"ORDER FAILED {side.upper()} {pair}", exc)
        return False

    order_id    = str(order.get("id", "unknown"))
    fill_status = str(order.get("status", "open"))
    fill_price  = float(order.get("price") or signal.entry)

    log_order_placed(
        pair        = pair,
        side        = side,
        amount      = amount,
        price       = fill_price,
        order_id    = order_id,
        fill_status = fill_status,
    )
    state.add_position(
        pair   = pair,
        side   = side.upper(),
        amount = amount,
        entry  = fill_price,
        sl     = signal.stop_loss,
        tp     = signal.take_profit,
    )
    return True


# ─────────────────────────────────────────────────────────────────────────────
# Close position
# ─────────────────────────────────────────────────────────────────────────────

def close_position(
    pair:        str,
    state:       StateManager,
    current_price: float,
    reason:      str = "",
    paper_mode:  bool = True,
) -> bool:
    """
    Market-close an open position and remove it from state.

    Parameters
    ----------
    pair          : Pair to close.
    state         : Live StateManager — updated on success.
    current_price : Price used to calculate realised PnL. In paper mode this
                    is the last known close. In live mode it's the ticker price
                    fetched just before this call.
    reason        : 'SL' | 'TP' | 'manual' — written to logs/alerts.
    paper_mode    : If True, simulate close without exchange call.

    Returns
    -------
    True  — position closed and state updated.
    False — close failed; position left open; error already logged.
    """
    pos = state.get_position(pair)
    if pos is None:
        log.warning("close_position: no tracked position for %s", pair)
        return False

    realised_pnl = _calc_pnl(pos, current_price)
    close_side   = "sell" if pos["side"] == "BUY" else "buy"

    if paper_mode:
        log.info(
            "[PAPER] CLOSE %s %s  price=%.4f  pnl=%+.4f  reason=%s",
            close_side.upper(), pair, current_price, realised_pnl, reason,
        )
        state.remove_position(pair, realised_pnl=realised_pnl)
        new_balance = state.total_balance
        if reason == "SL":
            log_sl_hit(pair, current_price, realised_pnl, balance=new_balance)
        else:
            log_order_closed(
                pair    = pair,
                side    = close_side,
                amount  = pos["amount"],
                price   = current_price,
                pnl     = realised_pnl,
                reason  = reason,
                balance = new_balance,
            )
        return True

    # Live: market order to close
    ex = _ex()
    try:
        ex.create_market_order(pair, close_side, pos["amount"])
    except ccxt.AuthenticationError as exc:
        log_fatal("Authentication error while closing position", exc)
        raise
    except ccxt.BaseError as exc:
        log.error("Close order failed for %s: %s", pair, exc)
        alert_error(f"CLOSE FAILED {pair}", exc)
        return False

    state.remove_position(pair, realised_pnl=realised_pnl)
    if reason == "SL":
        log_sl_hit(pair, current_price, realised_pnl)
    else:
        log_order_closed(
            pair   = pair,
            side   = close_side,
            amount = pos["amount"],
            price  = current_price,
            pnl    = realised_pnl,
            reason = reason,
        )
    return True


# ─────────────────────────────────────────────────────────────────────────────
# Open position monitoring
# ─────────────────────────────────────────────────────────────────────────────

def check_open_positions(
    state:      StateManager,
    paper_mode: bool = True,
) -> int:
    """
    Scan all tracked positions and close any that have breached SL or TP.

    Called at the top of each cron run in main.py before scanning for new
    signals. Fetches one ticker per open position — on 3 open positions that's
    3 lightweight API calls.

    In paper mode, compares against the last ticker price without submitting
    any close orders.
    """
    positions = state.all_positions()
    if not positions:
        return 0

    log.info("Checking %d open position(s)…", len(positions))
    closed_count = 0

    for pair, pos in positions.items():
        try:
            price = _get_price(pair, paper_mode)
        except Exception as exc:
            log.warning("Could not fetch price for %s — skipping SL/TP check: %s", pair, exc)
            continue

        side = pos["side"]   # 'BUY' | 'SELL'
        sl   = pos["sl"]
        tp   = pos["tp"]

        hit_sl = (side == "BUY"  and price <= sl) or (side == "SELL" and price >= sl)
        hit_tp = (side == "BUY"  and price >= tp) or (side == "SELL" and price <= tp)

        if hit_sl:
            log.info("%s  SL breached  price=%.4f  sl=%.4f", pair, price, sl)
            if close_position(pair, state, price, reason="SL", paper_mode=paper_mode):
                closed_count += 1

        elif hit_tp:
            log.info("%s  TP reached   price=%.4f  tp=%.4f", pair, price, tp)
            if close_position(pair, state, price, reason="TP", paper_mode=paper_mode):
                closed_count += 1

        else:
            log.debug(
                "%s  holding  price=%.4f  sl=%.4f  tp=%.4f  "
                "unrealised_pnl=%+.4f",
                pair, price, sl, tp, _calc_pnl(pos, price),
            )

    return closed_count


# ─────────────────────────────────────────────────────────────────────────────
# Private helpers
# ─────────────────────────────────────────────────────────────────────────────

def _get_price(pair: str, paper_mode: bool) -> float:
    """
    Fetch the current last-trade price for `pair`.
    In paper mode still hits the exchange — we need real prices to check SL/TP,
    even when not submitting orders.
    """
    try:
        ticker = _ex().fetch_ticker(pair)
        return float(ticker["last"])
    except ccxt.NetworkError as exc:
        raise RuntimeError(f"Network error fetching ticker for {pair}") from exc


def _calc_pnl(pos: dict, exit_price: float) -> float:
    """
    Calculate unrealised or realised PnL in quote currency (USDT).

        BUY  PnL = (exit - entry) × amount
        SELL PnL = (entry - exit) × amount
    """
    entry  = float(pos["entry"])
    amount = float(pos["amount"])
    if pos["side"] == "BUY":
        return round((exit_price - entry) * amount, 8)
    else:
        return round((entry - exit_price) * amount, 8)
