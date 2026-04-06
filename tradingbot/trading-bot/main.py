"""
Cron entry point.
Loads config → initialises exchange → iterates pairs → exits.
"""

import logging
import os
import sys

import yaml
from dotenv import load_dotenv

# Allow `from src.x import …` regardless of working directory
sys.path.insert(0, os.path.dirname(__file__))

import src.logger as logger_mod
import src.fetcher as fetcher
import src.executor as executor
from src.detector import get_zones
from src.signal import evaluate
from src import risk

log = logging.getLogger("main")


# ── Config helpers ────────────────────────────────────────────────────────────

def _load_config() -> dict:
    load_dotenv()                             # reads .env in cwd or parent
    cfg_path = os.path.join(os.path.dirname(__file__), "config", "pairs.yaml")
    with open(cfg_path) as fh:
        return yaml.safe_load(fh)


def _pair_cfg(defaults: dict, overrides: dict | None) -> dict:
    merged = dict(defaults)
    merged.update(overrides or {})
    return merged


# ── Per-pair pipeline ─────────────────────────────────────────────────────────

def _run_pair(pair: str, cfg: dict) -> None:
    # 1. Fetch candles
    try:
        df = fetcher.fetch(pair, timeframe=cfg["timeframe"], limit=cfg["limit"])
    except Exception as exc:
        log.error("%s — data fetch failed: %s", pair, exc)
        return

    # 2. Detect S/R zones
    zones = get_zones(df, window=cfg["swing_window"], n_clusters=cfg["n_clusters"])
    if not zones:
        log.info("%s — no zones detected, skipping", pair)
        return

    # 3. Evaluate signal
    sig = evaluate(
        df, zones,
        threshold_pct=cfg["threshold_pct"],
        stop_loss_pct=cfg["stop_loss_pct"],
        take_profit_pct=cfg["take_profit_pct"],
    )
    if sig.action == "HOLD":
        log.info("%s — HOLD", pair)
        return

    # 4. Skip if already in this pair
    if risk.get_position(pair):
        log.info("%s — position already open", pair)
        return

    # 5. Trade-count gate
    if not risk.can_open(cfg["max_open_trades"]):
        return

    # 6. Fetch free balance
    try:
        bal = float(fetcher.get_exchange().fetch_balance()["USDT"]["free"])
    except Exception as exc:
        log.error("Balance fetch failed: %s", exc)
        return

    # 7. Size the position
    try:
        qty = risk.position_size(bal, cfg["position_size_pct"], sig.entry, sig.stop_loss)
    except ValueError as exc:
        log.error("%s — sizing error: %s", pair, exc)
        return

    # 8. Place order
    try:
        executor.open_position(
            pair=pair,
            side=sig.action.lower(),
            amount=qty,
            price=sig.entry,
            sl=sig.stop_loss,
            tp=sig.take_profit,
        )
    except Exception as exc:
        log.error("%s — order failed: %s", pair, exc)


# ── Entry point ───────────────────────────────────────────────────────────────

def main() -> None:
    cfg = _load_config()
    defaults = cfg.get("defaults", {})

    logger_mod.setup(
        log_file="bot.log",
        telegram_token=os.getenv("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", ""),
    )
    log.info("=== run started ===")

    # Initialise exchange (shared by fetcher + executor)
    exchange = fetcher.init(
        api_key=os.getenv("BINANCE_API_KEY", ""),
        api_secret=os.getenv("BINANCE_API_SECRET", ""),
        sandbox=os.getenv("BINANCE_SANDBOX", "false").lower() == "true",
    )
    executor.init(exchange)

    # Load persisted state
    risk.load_state()

    # Check open positions for TP/SL hits before scanning for new entries
    if risk.all_positions():
        log.info("Checking %d open position(s)…", risk.open_count())
        executor.check_positions()

    # Iterate pairs
    for pair, overrides in cfg.get("pairs", {}).items():
        pcfg = _pair_cfg(defaults, overrides)
        if not pcfg.get("enabled", True):
            continue
        log.info("→ %s", pair)
        _run_pair(pair, pcfg)

    log.info("=== run complete  daily_pnl=%+.4f ===", risk.daily_pnl())
    logger_mod.alert(f"Run complete. Daily PnL={risk.daily_pnl():+.4f}")


if __name__ == "__main__":
    main()
