"""
Logging + Telegram alerting.

Usage
-----
    from utils.logger import setup, alert, log_run_start, log_run_end, ...

Call `setup()` once at the top of main.py before importing anything else.
All other modules obtain a standard logger via logging.getLogger(__name__).
"""

import logging
import time
import traceback
from logging.handlers import TimedRotatingFileHandler
from typing import Optional

import requests

# ── Module-level Telegram config (populated by setup()) ──────────────────────
_tg_token:   Optional[str] = None
_tg_chat_id: Optional[str] = None

# ── Format ────────────────────────────────────────────────────────────────────
_FMT      = "%(asctime)s [%(levelname)-8s] %(name)-20s %(message)s"
_DATE_FMT = "%Y-%m-%d %H:%M:%S"


# ─────────────────────────────────────────────────────────────────────────────
# Public setup
# ─────────────────────────────────────────────────────────────────────────────

def setup(
    log_file: str = "bot.log",
    level: int = logging.DEBUG,
    telegram_token: str = "",
    telegram_chat_id: str = "",
) -> None:
    """
    Configure the root logger.

    - TimedRotatingFileHandler: rolls at UTC midnight, retains 7 days.
    - StreamHandler: INFO+ to stdout (keeps cron emails/systemd output clean).
    - Telegram credentials stored module-level for alert().
    """
    global _tg_token, _tg_chat_id
    _tg_token   = telegram_token   or None
    _tg_chat_id = telegram_chat_id or None

    root = logging.getLogger()
    root.setLevel(level)

    formatter = logging.Formatter(_FMT, datefmt=_DATE_FMT)

    # Rotating file — midnight UTC rollover, 7 backups = 7 days
    fh = TimedRotatingFileHandler(
        log_file,
        when="midnight",
        interval=1,
        backupCount=7,
        encoding="utf-8",
        utc=True,
    )
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(formatter)
    root.addHandler(fh)

    # Stdout — INFO and above only
    sh = logging.StreamHandler()
    sh.setLevel(logging.INFO)
    sh.setFormatter(formatter)
    root.addHandler(sh)

    # Silence noisy third-party libraries
    for lib in ("ccxt", "urllib3", "requests", "sklearn"):
        logging.getLogger(lib).setLevel(logging.WARNING)


# ─────────────────────────────────────────────────────────────────────────────
# Telegram  (plain requests.post — no library)
# ─────────────────────────────────────────────────────────────────────────────

def alert(message: str, level: str = "INFO") -> None:
    """
    POST a message to the configured Telegram chat.
    No-ops silently if credentials are absent.
    Never raises — a failed alert must never kill the trading loop.
    """
    if not _tg_token or not _tg_chat_id:
        return
    url = f"https://api.telegram.org/bot{_tg_token}/sendMessage"
    try:
        r = requests.post(
            url,
            json={"chat_id": _tg_chat_id, "text": f"[{level}] {message}"},
            timeout=5,
        )
        r.raise_for_status()
    except requests.RequestException as exc:
        logging.getLogger(__name__).warning("Telegram alert failed: %s", exc)


def alert_error(message: str, exc: Optional[Exception] = None) -> None:
    """ERROR-level alert, appending exception type + message when provided."""
    suffix = f"  ({type(exc).__name__}: {exc})" if exc else ""
    alert(f"{message}{suffix}", level="ERROR")


# ─────────────────────────────────────────────────────────────────────────────
# Structured event loggers
# One function per loggable event — keeps format consistent across 7 days of logs
# ─────────────────────────────────────────────────────────────────────────────

_run_log   = logging.getLogger("run")
_fetch_log = logging.getLogger("data")
_zone_log  = logging.getLogger("levels")
_sig_log   = logging.getLogger("signals")
_order_log = logging.getLogger("executor")
_risk_log  = logging.getLogger("risk")
_err_log   = logging.getLogger("error")


# ── Cron run lifecycle ────────────────────────────────────────────────────────

def log_run_start() -> float:
    """Log run start. Returns monotonic timestamp for duration tracking."""
    _run_log.info("━━━ run started ━━━")
    return time.monotonic()


def log_run_end(t_start: float, daily_pnl: float = 0.0) -> None:
    """Log run end with elapsed time and current daily P&L."""
    elapsed = time.monotonic() - t_start
    _run_log.info(
        "━━━ run complete  duration=%.1fs  daily_pnl=%+.4f ━━━",
        elapsed, daily_pnl,
    )


# ── OHLCV fetch ───────────────────────────────────────────────────────────────

def log_fetch(pair: str, candle_count: int, latest_close: float, timeframe: str) -> None:
    _fetch_log.info(
        "%-12s  candles=%-4d  close=%.4f  tf=%s",
        pair, candle_count, latest_close, timeframe,
    )


def log_fetch_error(pair: str, exc: Exception) -> None:
    _fetch_log.error("%-12s  FAILED: %s", pair, exc)
    _fetch_log.debug("%s", traceback.format_exc())


# ── S/R zone detection ────────────────────────────────────────────────────────

def log_zones(pair: str, zones: list) -> None:
    """Log detected zone prices + strength. zones items must have .price and .strength."""
    if not zones:
        _zone_log.info("%-12s  no zones detected", pair)
        return
    zone_str = "  ".join(f"{z.price:.4f}(n={z.strength})" for z in zones)
    _zone_log.info("%-12s  zones[%d]: %s", pair, len(zones), zone_str)


# ── Signal decisions ──────────────────────────────────────────────────────────

def log_signal(
    pair: str,
    action: str,
    entry:      Optional[float] = None,
    sl:         Optional[float] = None,
    tp:         Optional[float] = None,
    reason: str = "",
) -> None:
    if action == "HOLD":
        _sig_log.info("%-12s  HOLD  %s", pair, reason)
        return
    _sig_log.info(
        "%-12s  %-4s  entry=%.4f  SL=%.4f  TP=%.4f  %s",
        pair, action, entry, sl, tp, reason,
    )


# ── Order placement ───────────────────────────────────────────────────────────

def log_order_placed(
    pair: str, side: str, amount: float,
    price: float, order_id: str, fill_status: str,
    balance: float = 0.0,
) -> None:
    _order_log.info(
        "%-12s  OPEN %-4s  qty=%.6f  price=%.4f  id=%s  status=%s",
        pair, side.upper(), amount, price, order_id, fill_status,
    )
    bal_str = f"  balance={balance:.2f} USDT" if balance > 0 else ""
    alert(f"OPENED {side.upper()} {pair}  qty={amount:.4f}  @{price:.4f}{bal_str}")


def log_order_closed(
    pair: str, side: str, amount: float,
    price: float, pnl: float, reason: str = "",
    balance: float = 0.0,
) -> None:
    _order_log.info(
        "%-12s  CLOSE %-4s  qty=%.6f  price=%.4f  pnl=%+.4f  reason=%s",
        pair, side.upper(), amount, price, pnl, reason,
    )
    bal_str = f"  balance={balance:.2f} USDT" if balance > 0 else ""
    alert(f"CLOSED {pair}  pnl={pnl:+.4f}  reason={reason}{bal_str}")


def log_sl_hit(pair: str, price: float, pnl: float, balance: float = 0.0) -> None:
    _order_log.warning("%-12s  STOP LOSS HIT  price=%.4f  pnl=%+.4f", pair, price, pnl)
    bal_str = f"  balance={balance:.2f} USDT" if balance > 0 else ""
    alert(f"SL HIT — {pair}  price={price:.4f}  pnl={pnl:+.4f}{bal_str}", level="WARN")


# ── Risk / trade-gate events ──────────────────────────────────────────────────

def log_skipped(pair: str, reason: str) -> None:
    _risk_log.info("%-12s  skipped — %s", pair, reason)


def log_daily_pnl(pnl: float, limit_pct: float, balance: float) -> None:
    _risk_log.info(
        "daily_pnl=%+.4f  limit=%.1f%%  balance=%.2f",
        pnl, limit_pct, balance,
    )
    from datetime import date
    today = date.today().isoformat()
    alert(
        f"Daily P&L [{today}]: {pnl:+.4f}  limit={limit_pct:.1f}%  balance={balance:.2f}",
        level="INFO",
    )


# ── Fatal errors ──────────────────────────────────────────────────────────────

def log_fatal(message: str, exc: Optional[Exception] = None) -> None:
    """Critical log with full traceback + Telegram alert. Use for bot-stopping errors."""
    _err_log.critical(message, exc_info=exc is not None)
    alert_error(message, exc)
