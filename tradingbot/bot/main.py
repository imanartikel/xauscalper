"""
Entry point — designed to be called by cron once per candle interval.

Execution model
---------------
Sequential, single-process, no daemon. Each invocation:
  1. Loads config + secrets
  2. Initialises exchange + logger
  3. Checks open positions for SL/TP hits
  4. Iterates enabled pairs, runs the signal pipeline on each
  5. Places orders where all risk rules pass
  6. Updates state and exits

Total runtime on 5 pairs over 1h candles: < 30 seconds.
The process exits cleanly and cron re-launches it next hour.

Cron setup (VPS)
----------------
Run every hour at :05 past (gives Binance time to close the candle):

    5 * * * * cd /path/to/bot && /path/to/venv/bin/python main.py >> /var/log/bot_cron.log 2>&1

Healthcheck: if bot.log hasn't been updated in 2 hours, something is wrong.
Monitor with a simple cron that checks mtime:

    0 * * * * [ $(find /path/to/bot/bot.log -mmin -120 | wc -l) -eq 0 ] && echo "bot stale" | mail -s "BOT ALERT" you@example.com

sys.path setup
--------------
Inserting the bot/ directory at the front of sys.path allows all internal
imports (from core.x, from utils.x) to resolve regardless of the working
directory cron uses to launch the script.
"""

import logging
import os
import sys
import traceback
from pathlib import Path

# ── Path setup — must happen before any internal imports ─────────────────────
_BOT_DIR = Path(__file__).parent
sys.path.insert(0, str(_BOT_DIR))

# ── Internal imports ──────────────────────────────────────────────────────────
import utils.logger as logger
from utils.config import load_config, load_pair_config, enabled_pairs, get_secret
from utils.state import StateManager

import core.data as data
import core.executor as executor
from core.levels import get_sr_zones
from core.signals import evaluate_pair
from core.risk import check_all, calculate_position_size, clamp_to_balance

log = logging.getLogger("main")


# ─────────────────────────────────────────────────────────────────────────────
# Startup
# ─────────────────────────────────────────────────────────────────────────────

def _startup() -> tuple[dict, StateManager]:
    """
    Load config, initialise logger, exchange, executor, and state.

    Returns (config dict, StateManager). Raises on any hard failure
    (missing env vars, bad config file) so cron gets a non-zero exit code
    and the operator is alerted immediately.
    """
    cfg = load_config()   # loads .env into os.environ as side effect

    logger.setup(
        log_file        = str(_BOT_DIR / "bot.log"),
        telegram_token  = os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        telegram_chat_id= os.environ.get("TELEGRAM_CHAT_ID", ""),
    )

    paper_mode = cfg["global"].get("paper_mode", True)
    log.info("paper_mode=%s", paper_mode)

    # Exchange — credentials only needed for live mode
    if paper_mode:
        exchange = data.init_exchange()   # public endpoints only
    else:
        exchange = data.init_exchange(
            api_key = get_secret("BINANCE_API_KEY"),
            secret  = get_secret("BINANCE_SECRET"),
            sandbox = os.environ.get("BINANCE_SANDBOX", "false").lower() == "true",
        )

    executor.init(exchange)

    state = StateManager(path=_BOT_DIR / "state.json")
    return cfg, state


# ─────────────────────────────────────────────────────────────────────────────
# Per-pair pipeline
# ─────────────────────────────────────────────────────────────────────────────

def _run_pair(pair: str, cfg: dict, state: StateManager) -> None:
    """
    Full pipeline for one pair:
        fetch → zones → signal → risk gate → size → place order

    Any exception inside is caught and logged so one bad pair never
    aborts the rest of the run.
    """
    paper_mode = cfg.get("paper_mode", True)

    # ── 1. Fetch OHLCV ────────────────────────────────────────────────────────
    try:
        df = data.fetch_ohlcv(
            pair      = pair,
            timeframe = cfg["timeframe"],
            limit     = cfg["candle_limit"],
        )
    except Exception as exc:
        log.error("%s  fetch failed — skipping: %s", pair, exc)
        return

    if df.empty:
        log.warning("%s  empty DataFrame — skipping", pair)
        return

    # ── 2. Detect S/R zones ───────────────────────────────────────────────────
    zones = get_sr_zones(
        df,
        window     = cfg["swing_window"],
        n_clusters = cfg["n_clusters"],
    )
    logger.log_zones(pair, zones)

    # ── 3. Evaluate signal ────────────────────────────────────────────────────
    signal = evaluate_pair(
        df,
        zones,
        threshold_pct   = cfg["sr_threshold_pct"],
        stop_loss_pct   = cfg["stop_loss_pct"],
        take_profit_pct = cfg["take_profit_pct"],
    )
    logger.log_signal(
        pair   = pair,
        action = signal.action,
        entry  = signal.entry,
        sl     = signal.stop_loss,
        tp     = signal.take_profit,
        reason = signal.reason,
    )

    if signal.action == "HOLD":
        return

    # ── 4. Risk gate ──────────────────────────────────────────────────────────
    allowed, reason = check_all(pair, signal, state, cfg)
    if not allowed:
        return   # check_all already called log_skipped

    # ── 5. Fetch balance + size position ─────────────────────────────────────
    balance = _get_balance(paper_mode)
    if balance is None:
        log.error("%s  could not fetch balance — skipping", pair)
        return

    state.set_starting_balance(balance)   # anchors daily loss limit % for today

    amount = calculate_position_size(
        balance   = balance,
        risk_pct  = cfg["risk_per_trade_pct"],
        entry     = signal.entry,
        stop_loss = signal.stop_loss,
    )
    amount = clamp_to_balance(amount, signal.entry, balance)

    if amount <= 0:
        log.error("%s  position size is zero — skipping", pair)
        return

    # ── 6. Place order ────────────────────────────────────────────────────────
    executor.place_order(
        pair       = pair,
        signal     = signal,
        amount     = amount,
        state      = state,
        paper_mode = paper_mode,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Balance helper
# ─────────────────────────────────────────────────────────────────────────────

def _get_balance(paper_mode: bool) -> float | None:
    """
    Return free USDT balance.

    In paper mode, reads from state.json starting_balance if set, otherwise
    returns a sensible default so paper trading works without credentials.
    In live mode, fetches from the exchange.
    """
    if paper_mode:
        # Paper mode: return a fixed simulated balance.
        # Once set_starting_balance() is called the first time, state tracks
        # daily PnL against this. Override by setting PAPER_BALANCE in .env.
        paper_bal = float(os.environ.get("PAPER_BALANCE", "10000.0"))
        return paper_bal

    try:
        balance_info = data.get_exchange().fetch_balance()
        return float(balance_info["USDT"]["free"])
    except Exception as exc:
        log.error("fetch_balance failed: %s", exc)
        return None


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    # ── Startup ───────────────────────────────────────────────────────────────
    try:
        cfg, state = _startup()
    except Exception as exc:
        # Logger may not be configured yet — print to stderr so cron captures it
        print(f"[FATAL] Startup failed: {exc}", file=sys.stderr)
        traceback.print_exc()
        sys.exit(1)

    t_start = logger.log_run_start()
    paper_mode = cfg["global"].get("paper_mode", True)

    try:
        # ── Check open positions (SL/TP monitoring) ───────────────────────────
        executor.check_open_positions(state, paper_mode=paper_mode)

        # ── Iterate enabled pairs ─────────────────────────────────────────────
        pairs = enabled_pairs(cfg)
        log.info("Scanning %d enabled pair(s): %s", len(pairs), pairs)

        for pair in pairs:
            pair_cfg = load_pair_config(pair, cfg)
            log.info("── %s ──", pair)
            try:
                _run_pair(pair, pair_cfg, state)
            except Exception as exc:
                # Isolate per-pair failures — log full traceback but continue
                log.error("%s  unhandled error: %s", pair, exc)
                log.debug(traceback.format_exc())

        # ── End-of-run housekeeping ───────────────────────────────────────────
        state.update_last_run()
        logger.log_run_end(t_start, daily_pnl=state.daily_pnl)
        logger.log_daily_pnl(
            pnl       = state.daily_pnl,
            limit_pct = cfg["global"].get("daily_loss_limit_pct", 5.0),
            balance   = _get_balance(paper_mode) or 0.0,
        )

    except KeyboardInterrupt:
        log.info("Interrupted by user")
        sys.exit(0)

    except Exception as exc:
        logger.log_fatal(f"Unhandled exception in main loop: {exc}", exc)
        sys.exit(1)


if __name__ == "__main__":
    main()
