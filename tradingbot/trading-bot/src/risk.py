"""
Position sizing and trade-gate checks.
"""

import json
import logging
import os
from datetime import date, datetime, timezone
from typing import Any, Optional

log = logging.getLogger(__name__)

# ── Lightweight in-process state (persisted to state.json) ────────────────────

_STATE_FILE = "state.json"
_state: dict[str, Any] = {}


def _default_state() -> dict[str, Any]:
    return {
        "positions": {},           # {pair: {side, amount, entry, sl, tp, opened_at}}
        "daily_pnl": 0.0,
        "daily_pnl_date": str(date.today()),
    }


def load_state(path: str = _STATE_FILE) -> None:
    global _state, _STATE_FILE
    _STATE_FILE = path
    if os.path.exists(path):
        try:
            with open(path) as fh:
                _state = json.load(fh)
        except (json.JSONDecodeError, OSError) as exc:
            log.error("State load failed (%s) — starting fresh: %s", path, exc)
            _state = _default_state()
    else:
        _state = _default_state()

    today = str(date.today())
    if _state.get("daily_pnl_date") != today:
        _state["daily_pnl"] = 0.0
        _state["daily_pnl_date"] = today


def save_state() -> None:
    try:
        with open(_STATE_FILE, "w") as fh:
            json.dump(_state, fh, indent=2)
    except OSError as exc:
        log.error("State save failed: %s", exc)


# ── Position helpers ──────────────────────────────────────────────────────────

def add_position(pair: str, side: str, amount: float,
                 entry: float, sl: float, tp: float) -> None:
    _state["positions"][pair] = {
        "side": side, "amount": amount,
        "entry": entry, "sl": sl, "tp": tp,
        "opened_at": datetime.now(timezone.utc).isoformat(),
    }
    save_state()


def remove_position(pair: str, realized_pnl: float = 0.0) -> None:
    _state["positions"].pop(pair, None)
    _state["daily_pnl"] = round(_state["daily_pnl"] + realized_pnl, 8)
    save_state()


def get_position(pair: str) -> Optional[dict]:
    return _state["positions"].get(pair)


def all_positions() -> dict[str, dict]:
    return dict(_state["positions"])


def open_count() -> int:
    return len(_state["positions"])


def daily_pnl() -> float:
    return _state["daily_pnl"]


# ── Sizing + gate logic ───────────────────────────────────────────────────────

def position_size(balance: float, risk_pct: float, entry: float, sl: float) -> float:
    """
    Fixed-fractional sizing.
    Risks `risk_pct`% of balance over the entry→SL distance.
    Returns quantity in base-asset units.
    """
    if entry == sl:
        raise ValueError("entry and stop_loss must differ")
    risk_amount = balance * (risk_pct / 100)
    qty = risk_amount / abs(entry - sl)
    log.debug("Size: balance=%.2f risk=%.2f%% entry=%.4f sl=%.4f → qty=%.6f",
              balance, risk_pct, entry, sl, qty)
    return qty


def can_open(max_open: int) -> bool:
    """True if we are below the max simultaneous open trades."""
    ok = open_count() < max_open
    if not ok:
        log.info("Max open trades reached (%d) — skipping", max_open)
    return ok
