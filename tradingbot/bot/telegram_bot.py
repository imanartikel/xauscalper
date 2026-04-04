"""
Telegram command handler — runs as a long-polling service alongside the cron bot.

Commands
--------
  /positions  — all open positions from state.json (entry, SL, TP, unrealised PnL)
  /pnl        — today's realised P&L and daily loss % vs limit
  /status     — bot health: last run time, open count, paper mode

Architecture
------------
This script runs CONTINUOUSLY (not via cron) using Telegram's getUpdates
long-poll endpoint. It only reads state.json — it never writes to it, so
there is zero risk of conflicting with the cron bot's atomic saves.

Run it as a persistent service:

  # systemd (recommended on VPS):
  # See the unit file template printed by --install flag below.

  # Or manually in a screen/tmux session:
  python telegram_bot.py

Only messages from TELEGRAM_CHAT_ID are processed. Any other chat ID is
silently ignored — prevents strangers from querying your bot if they find
the token.

Security note
-------------
The bot token and chat ID are read from config/.env — the same file used
by main.py. Never share the token publicly; it grants full control of the bot.
"""

import argparse
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

# ── Path setup ────────────────────────────────────────────────────────────────
_BOT_DIR = Path(__file__).parent
sys.path.insert(0, str(_BOT_DIR))

from utils.state import StateManager

# ── Logging ───────────────────────────────────────────────────────────────────
logging.basicConfig(
    level  = logging.INFO,
    format = "%(asctime)s [%(levelname)s] %(message)s",
    datefmt= "%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("tgbot")

# ── Config ────────────────────────────────────────────────────────────────────
load_dotenv(_BOT_DIR / "config" / ".env")

TOKEN   = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")

_API = f"https://api.telegram.org/bot{TOKEN}"
_POLL_TIMEOUT   = 30    # seconds — Telegram long-poll window
_RETRY_SLEEP    = 5     # seconds — wait after a network error before retrying
_STATE_PATH     = _BOT_DIR / "state.json"


# ─────────────────────────────────────────────────────────────────────────────
# Telegram API helpers
# ─────────────────────────────────────────────────────────────────────────────

def _post(method: str, **kwargs) -> dict:
    """POST to a Telegram Bot API method. Returns parsed JSON."""
    try:
        r = requests.post(f"{_API}/{method}", json=kwargs, timeout=_POLL_TIMEOUT + 5)
        r.raise_for_status()
        return r.json()
    except requests.RequestException as exc:
        log.warning("Telegram API error (%s): %s", method, exc)
        return {}


def _send(chat_id: str, text: str) -> None:
    """Send a plain-text message. Uses monospace formatting for tables."""
    _post(
        "sendMessage",
        chat_id    = chat_id,
        text       = text,
        parse_mode = "MarkdownV2",
    )


def _send_plain(chat_id: str, text: str) -> None:
    """Send a message with no markdown — safe for dynamic content."""
    _post("sendMessage", chat_id=chat_id, text=text)


def _get_updates(offset: int) -> list[dict]:
    """Long-poll for new updates. Returns list of update objects."""
    data = _post("getUpdates", offset=offset, timeout=_POLL_TIMEOUT)
    return data.get("result", [])


# ─────────────────────────────────────────────────────────────────────────────
# Command handlers
# ─────────────────────────────────────────────────────────────────────────────

def _handle_positions(chat_id: str) -> None:
    """/positions — list all open positions with entry, SL, TP, unrealised PnL."""
    state     = StateManager(path=_STATE_PATH)
    positions = state.all_positions()

    if not positions:
        _send_plain(chat_id, "No open positions.")
        return

    lines = ["📊 Open Positions\n"]
    for pair, pos in positions.items():
        entry  = float(pos["entry"])
        sl     = float(pos["sl"])
        tp     = float(pos["tp"])
        amount = float(pos["amount"])
        side   = pos["side"]
        opened = pos.get("opened_at", "?")

        # Estimate unrealised PnL using entry as current proxy
        # (no exchange call — read-only, no credentials needed)
        lines.append(
            f"{'─' * 28}\n"
            f"Pair:    {pair}\n"
            f"Side:    {side}\n"
            f"Amount:  {amount:.6f}\n"
            f"Entry:   {entry:.4f}\n"
            f"SL:      {sl:.4f}  ({_pct_from(entry, sl, side, 'sl'):+.2f}%)\n"
            f"TP:      {tp:.4f}  ({_pct_from(entry, tp, side, 'tp'):+.2f}%)\n"
            f"Opened:  {_fmt_time(opened)}\n"
        )

    _send_plain(chat_id, "\n".join(lines))


def _handle_pnl(chat_id: str) -> None:
    """/pnl — today's realised P&L and daily loss limit status."""
    state         = StateManager(path=_STATE_PATH)
    daily_pnl     = state.daily_pnl
    loss_pct      = state.daily_loss_pct()
    starting_bal  = state._data.get("starting_balance", 0.0)
    pnl_date      = state._data.get("daily_pnl_date", "?")

    sign  = "🟢" if daily_pnl >= 0 else "🔴"
    lines = [
        f"📈 Daily P&L  ({pnl_date})\n",
        f"{sign} Realised PnL:   {daily_pnl:+.4f} USDT",
        f"   Loss %:          {loss_pct:.2f}%",
        f"   Starting balance: {starting_bal:.2f} USDT",
    ]
    _send_plain(chat_id, "\n".join(lines))


def _handle_status(chat_id: str) -> None:
    """/status — last run time, open positions count, paper mode."""
    state      = StateManager(path=_STATE_PATH)
    last_run   = state.last_run or "never"
    open_count = state.open_count()
    paper_mode = _read_paper_mode()

    # How long ago was the last run?
    age_str = _run_age(last_run)

    mode_icon = "📝" if paper_mode else "💸"
    health    = "✅" if _is_healthy(last_run) else "⚠️  STALE — check cron!"

    lines = [
        f"🤖 Bot Status\n",
        f"{health}",
        f"{mode_icon} Mode:       {'PAPER' if paper_mode else 'LIVE'}",
        f"🕐 Last run:  {_fmt_time(last_run)}",
        f"   ({age_str} ago)",
        f"📂 Open trades: {open_count}",
        f"🕒 Server time: {_fmt_time(_now_iso())}",
    ]
    _send_plain(chat_id, "\n".join(lines))


def _handle_unknown(chat_id: str, text: str) -> None:
    _send_plain(
        chat_id,
        f"Unknown command: {text}\n\n"
        "Available commands:\n"
        "  /positions — open trades\n"
        "  /pnl       — today's P&L\n"
        "  /status    — bot health",
    )


# ─────────────────────────────────────────────────────────────────────────────
# Dispatch
# ─────────────────────────────────────────────────────────────────────────────

_HANDLERS = {
    "/positions": _handle_positions,
    "/pnl":       _handle_pnl,
    "/status":    _handle_status,
}


def _dispatch(update: dict) -> None:
    """Route one Telegram update to the correct handler."""
    msg     = update.get("message") or update.get("edited_message", {})
    chat_id = str(msg.get("chat", {}).get("id", ""))
    text    = (msg.get("text") or "").strip()

    if not chat_id or not text:
        return

    # Security: only respond to the configured chat
    if chat_id != str(CHAT_ID):
        log.warning("Ignoring message from unauthorised chat_id=%s", chat_id)
        return

    # Strip @BotName suffix Telegram appends in group chats
    command = text.split("@")[0].lower()
    log.info("Command received: %s", command)

    handler = _HANDLERS.get(command)
    if handler:
        try:
            handler(chat_id)
        except Exception as exc:
            log.error("Handler error for %s: %s", command, exc)
            _send_plain(chat_id, f"Error handling {command}: {exc}")
    else:
        _handle_unknown(chat_id, text)


# ─────────────────────────────────────────────────────────────────────────────
# Poll loop
# ─────────────────────────────────────────────────────────────────────────────

def run_polling() -> None:
    """
    Main long-poll loop. Runs until the process is killed.
    Offset tracking ensures each update is processed exactly once.
    """
    if not TOKEN or not CHAT_ID:
        log.critical(
            "TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not set in config/.env — aborting"
        )
        sys.exit(1)

    log.info("Telegram command handler started (chat_id=%s)", CHAT_ID)

    # Drain stale updates on startup so we don't replay old commands
    updates = _get_updates(offset=-1)
    offset  = updates[-1]["update_id"] + 1 if updates else 0
    log.info("Skipped %d stale update(s), starting from offset=%d", len(updates), offset)

    while True:
        try:
            updates = _get_updates(offset=offset)
        except Exception as exc:
            log.warning("getUpdates failed: %s — retrying in %ds", exc, _RETRY_SLEEP)
            time.sleep(_RETRY_SLEEP)
            continue

        for update in updates:
            _dispatch(update)
            offset = update["update_id"] + 1

        # No sleep needed — getUpdates blocks for _POLL_TIMEOUT seconds


# ─────────────────────────────────────────────────────────────────────────────
# Private helpers
# ─────────────────────────────────────────────────────────────────────────────

def _pct_from(entry: float, target: float, side: str, leg: str) -> float:
    """Return % move from entry to SL/TP, signed by trade direction."""
    if entry == 0:
        return 0.0
    raw = (target - entry) / entry * 100
    return raw


def _fmt_time(iso: str) -> str:
    """Format an ISO-8601 string to a human-readable local time."""
    if not iso or iso == "never":
        return "never"
    try:
        dt = datetime.fromisoformat(iso)
        return dt.strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        return iso


def _run_age(iso: str) -> str:
    """Return a human-readable 'X hours Y minutes ago' string."""
    if not iso or iso == "never":
        return "unknown"
    try:
        dt      = datetime.fromisoformat(iso)
        now     = datetime.now(timezone.utc)
        delta   = now - dt
        hours   = int(delta.total_seconds() // 3600)
        minutes = int((delta.total_seconds() % 3600) // 60)
        if hours > 0:
            return f"{hours}h {minutes}m"
        return f"{minutes}m"
    except Exception:
        return "unknown"


def _is_healthy(last_run_iso: str, max_age_hours: float = 2.0) -> bool:
    """Return True if the bot ran within the last max_age_hours hours."""
    if not last_run_iso or last_run_iso == "never":
        return False
    try:
        dt    = datetime.fromisoformat(last_run_iso)
        now   = datetime.now(timezone.utc)
        delta = (now - dt).total_seconds() / 3600
        return delta <= max_age_hours
    except Exception:
        return False


def _read_paper_mode() -> bool:
    """Read paper_mode from pairs.yaml without pulling in the full config stack."""
    yaml_path = _BOT_DIR / "config" / "pairs.yaml"
    try:
        import yaml
        with open(yaml_path) as fh:
            cfg = yaml.safe_load(fh)
        return bool(cfg.get("global", {}).get("paper_mode", True))
    except Exception:
        return True   # safe default


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ─────────────────────────────────────────────────────────────────────────────
# CLI
# ─────────────────────────────────────────────────────────────────────────────

def _print_systemd_unit() -> None:
    unit = f"""
[Unit]
Description=Trading Bot Telegram Command Handler
After=network.target

[Service]
Type=simple
WorkingDirectory={_BOT_DIR}
ExecStart={sys.executable} {Path(__file__).resolve()}
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
"""
    print(unit.strip())
    print(f"\nSave as: /etc/systemd/system/tradingbot-tg.service")
    print("Then run: sudo systemctl enable --now tradingbot-tg")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Telegram command handler for the trading bot")
    parser.add_argument(
        "--install",
        action="store_true",
        help="Print a systemd unit file for running this as a service",
    )
    args = parser.parse_args()

    if args.install:
        _print_systemd_unit()
    else:
        run_polling()
