"""
Structured logging: rotating file + stdout.
Telegram alerts for critical events.
"""

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from typing import Optional

import requests

_token: Optional[str] = None
_chat_id: Optional[str] = None

FMT = "%(asctime)s [%(levelname)-8s] %(name)s: %(message)s"
DATE_FMT = "%Y-%m-%d %H:%M:%S"


def setup(
    log_file: str = "bot.log",
    level: int = logging.INFO,
    telegram_token: str = "",
    telegram_chat_id: str = "",
) -> None:
    global _token, _chat_id
    _token = telegram_token or None
    _chat_id = telegram_chat_id or None

    root = logging.getLogger()
    root.setLevel(level)
    fmt = logging.Formatter(FMT, datefmt=DATE_FMT)

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)

    fh = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)

    # Silence noisy third-party loggers
    for lib in ("ccxt", "urllib3", "requests"):
        logging.getLogger(lib).setLevel(logging.WARNING)


def alert(message: str, level: str = "INFO") -> None:
    """Fire-and-forget Telegram message. No-ops if credentials are absent."""
    if not _token or not _chat_id:
        return
    url = f"https://api.telegram.org/bot{_token}/sendMessage"
    try:
        requests.post(
            url,
            json={"chat_id": _chat_id, "text": f"[bot/{level}] {message}"},
            timeout=5,
        ).raise_for_status()
    except requests.RequestException as exc:
        logging.getLogger(__name__).warning("Telegram alert failed: %s", exc)
