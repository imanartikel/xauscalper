"""
Entry point — designed to be called by cron.
Runs the full pipeline for each enabled pair then exits.
"""

import os
import sys
import logging
import yaml
from dotenv import load_dotenv

# ── Bootstrap paths ──────────────────────────────────────────────────
sys.path.insert(0, os.path.dirname(__file__))

from utils.logger import setup_logger, send_alert
from utils.state import StateManager
from core.data import init_exchange, fetch_ohlcv
from core.levels import get_sr_zones
from core.signals import evaluate_pair
from core.risk import calculate_position_size, can_open_trade, has_open_position
from core import executor
import ccxt


def load_config() -> dict:
    load_dotenv(os.path.join(os.path.dirname(__file__), "config", ".env"))
    yaml_path = os.path.join(os.path.dirname(__file__), "config", "pairs.yaml")
    with open(yaml_path) as fh:
        cfg = yaml.safe_load(fh)
    return cfg


def merge_pair_config(defaults: dict, pair_overrides: dict) -> dict:
    """Merge per-pair overrides on top of defaults."""
    merged = dict(defaults)
    merged.update(pair_overrides or {})
    return merged


def run_pipeline(pair: str, pair_cfg: dict, state: StateManager) -> None:
    log = logging.getLogger("pipeline")

    # ── Fetch data ────────────────────────────────────────────────────
    try:
        df = fetch_ohlcv(pair, timeframe=pair_cfg["timeframe"], limit=pair_cfg["limit"])
    except Exception as exc:
        log.error("Data fetch failed for %s: %s", pair, exc)
        return

    # ── S/R zones ─────────────────────────────────────────────────────
    zones = get_sr_zones(
        df,
        window=pair_cfg["swing_window"],
        n_clusters=pair_cfg["n_clusters"],
    )
    if not zones:
        log.info("%s — no S/R zones detected, skipping", pair)
        return

    # ── Signal evaluation ─────────────────────────────────────────────
    signal = evaluate_pair(
        df,
        zones,
        threshold_pct=pair_cfg["sr_threshold_pct"],
        stop_loss_pct=pair_cfg["stop_loss_pct"],
        take_profit_pct=pair_cfg["take_profit_pct"],
    )

    if signal.action == "HOLD":
        log.info("%s — HOLD", pair)
        return

    # ── Check existing position ───────────────────────────────────────
    if has_open_position(state, pair):
        log.info("%s — position already open, skipping new entry", pair)
        return

    # ── Risk checks ───────────────────────────────────────────────────
    max_open = pair_cfg.get("max_open_trades", 5)
    if not can_open_trade(state, max_open):
        return

    # ── Position sizing ───────────────────────────────────────────────
    try:
        exchange = executor._ex()
        balance_info = exchange.fetch_balance()
        balance = float(balance_info["USDT"]["free"])
    except Exception as exc:
        log.error("Could not fetch balance: %s", exc)
        return

    try:
        qty = calculate_position_size(
            balance,
            pair_cfg["position_size_pct"],
            signal.entry,
            signal.stop_loss,
        )
    except ValueError as exc:
        log.error("Position size error for %s: %s", pair, exc)
        return

    # ── Place order ───────────────────────────────────────────────────
    side = signal.action.lower()  # 'buy' | 'sell'
    try:
        executor.place_order(
            pair=pair,
            side=side,
            amount=qty,
            price=signal.entry,
            stop_loss=signal.stop_loss,
            take_profit=signal.take_profit,
        )
    except Exception as exc:
        log.error("Order placement failed for %s: %s", pair, exc)
        send_alert(f"ORDER FAILED {pair}: {exc}", level="ERROR")


def main() -> None:
    cfg = load_config()
    defaults = cfg.get("defaults", {})

    setup_logger(
        log_file="sr_bot.log",
        telegram_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
    )
    log = logging.getLogger("main")
    log.info("=== sr_bot run started ===")

    # ── Initialise exchange ───────────────────────────────────────────
    sandbox = os.getenv("BINANCE_SANDBOX", "false").lower() == "true"
    init_exchange(
        api_key=os.getenv("BINANCE_API_KEY", ""),
        api_secret=os.getenv("BINANCE_API_SECRET", ""),
        sandbox=sandbox,
    )

    # ── Share exchange instance with executor ─────────────────────────
    from core.data import _exchange as _ex_instance  # noqa: PLC0415
    state = StateManager(path=os.path.join(os.path.dirname(__file__), "state.json"))
    executor.init_executor(_ex_instance, state)

    # ── Check / close stale positions before new signals ─────────────
    open_pairs = list(state.open_positions().keys())
    if open_pairs:
        log.info("Checking %d open position(s)…", len(open_pairs))
        executor.check_open_orders(open_pairs)

    # ── Iterate enabled pairs ─────────────────────────────────────────
    pairs_cfg: dict = cfg.get("pairs", {})
    for pair, overrides in pairs_cfg.items():
        pair_cfg = merge_pair_config(defaults, overrides or {})
        if not pair_cfg.get("enabled", True):
            log.debug("Skipping disabled pair: %s", pair)
            continue
        log.info("Processing %s…", pair)
        run_pipeline(pair, pair_cfg, state)

    state.update_last_run()
    log.info("=== sr_bot run complete | daily PnL=%.4f ===", state.daily_pnl)
    send_alert(f"Run complete. Daily PnL={state.daily_pnl:+.4f}")


if __name__ == "__main__":
    main()
