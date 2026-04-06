"""
Structured logging to file + stdout.
Critical events are forwarded to Telegram.
"""

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from typing import Optional

import requests


_telegram_token: Optional[str] = None
_telegram_chat_id: Optional[str] = None

LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def setup_logger(
    log_file: str = "sr_bot.log",
    level: int = logging.INFO,
    telegram_token: str = "",
    telegram_chat_id: str = "",
) -> logging.Logger:
    """
    Configure root logger with rotating file handler + stdout handler.
    Stores Telegram credentials for use by send_alert().
    """
    global _telegram_token, _telegram_chat_id
    _telegram_token = telegram_token or None
    _telegram_chat_id = telegram_chat_id or None

    root = logging.getLogger()
    root.setLevel(level)

    formatter = logging.Formatter(LOG_FORMAT, datefmt=DATE_FORMAT)

    # Stdout
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(formatter)
    root.addHandler(sh)

    # Rotating file (5 MB × 3 backups)
    fh = RotatingFileHandler(log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    fh.setFormatter(formatter)
    root.addHandler(fh)

    logging.getLogger("ccxt").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    return root


def send_alert(message: str, level: str = "INFO") -> None:
    """
    Send a message to the configured Telegram chat.
    Silently skips if credentials are not configured.
    """
    if not _telegram_token or not _telegram_chat_id:
        return

    text = f"[sr_bot/{level}] {message}"
    url = f"https://api.telegram.org/bot{_telegram_token}/sendMessage"
    try:
        resp = requests.post(url, json={"chat_id": _telegram_chat_id, "text": text}, timeout=5)
        resp.raise_for_status()
    except requests.RequestException as exc:
        logging.getLogger(__name__).warning("Telegram alert failed: %s", exc)
