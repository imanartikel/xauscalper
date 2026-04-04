"""
Persistent state manager — survives cron restarts via state.json.

What is tracked
---------------
  open_positions : {pair → position dict}  — every live trade
  daily_pnl      : float                   — realised PnL since UTC midnight
  daily_pnl_date : "YYYY-MM-DD"            — the date daily_pnl belongs to
  starting_balance : float                 — balance at start of current day
                                             (used to compute daily_loss_limit %)
  last_run       : ISO-8601 string         — timestamp of last completed cron run

Why a flat JSON file (not SQLite, not Redis)?
---------------------------------------------
On a 1 vCPU VPS running 5-10 pairs hourly, a JSON file is:
  - Zero dependencies beyond stdlib
  - Human-readable — you can inspect/edit it via SSH in an emergency
  - Safe for sequential access (no concurrent writers — see concurrency note
    in the architecture doc)
  - Small: even 100 closed-trade history fits in < 50 KB

The only failure mode is a crash mid-write leaving a partial file.
_atomic_write() prevents this by writing to a temp file then os.replace(),
which is atomic on POSIX (Linux VPS) and near-atomic on Windows.

Usage
-----
    from utils.state import StateManager

    state = StateManager()          # loads or creates state.json
    state.add_position("BTC/USDT", side="BUY", amount=0.001,
                        entry=65000.0, sl=63700.0, tp=67600.0)
    pos = state.get_position("BTC/USDT")
    state.remove_position("BTC/USDT", realised_pnl=+26.0)
    state.update_last_run()
"""

import json
import logging
import os
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Optional

log = logging.getLogger(__name__)

_DEFAULT_PATH = Path(__file__).parent.parent / "state.json"


# ─────────────────────────────────────────────────────────────────────────────
# Schema
# ─────────────────────────────────────────────────────────────────────────────

def _blank_state() -> dict[str, Any]:
    return {
        "open_positions":    {},
        "daily_pnl":         0.0,
        "daily_pnl_date":    str(date.today()),
        "starting_balance":  0.0,
        "last_run":          None,
    }


# ─────────────────────────────────────────────────────────────────────────────
# StateManager
# ─────────────────────────────────────────────────────────────────────────────

class StateManager:
    """
    Thin wrapper around state.json.

    All mutating methods call save() immediately — the file is always
    consistent with the in-memory state after each operation.
    """

    def __init__(self, path: Path | str = _DEFAULT_PATH) -> None:
        self.path = Path(path)
        self._data: dict[str, Any] = {}
        self.load()

    # ── Persistence ───────────────────────────────────────────────────────────

    def load(self) -> None:
        """
        Load state from disk.

        - If the file doesn't exist, initialise with blank state.
        - If the file is corrupted (bad JSON), log a warning and start fresh
          rather than crashing the bot. The operator will see the warning in
          the log and can investigate.
        - Resets daily_pnl automatically if the date has rolled over since the
          last run (handles midnight cron boundary cleanly).
        """
        if self.path.exists():
            try:
                with open(self.path, "r", encoding="utf-8") as fh:
                    self._data = json.load(fh)
                log.debug("State loaded from %s", self.path)
            except (json.JSONDecodeError, OSError) as exc:
                log.warning(
                    "state.json unreadable (%s) — starting with blank state. "
                    "Previous positions may be lost.", exc,
                )
                self._data = _blank_state()
        else:
            log.info("No state.json found — creating fresh state at %s", self.path)
            self._data = _blank_state()

        self._migrate()
        self._maybe_reset_daily()

    def save(self) -> None:
        """
        Persist current state to disk atomically.

        Writes to a temp file in the same directory, then os.replace() to the
        target path. On POSIX this is a single syscall and cannot leave a
        partial file on crash.
        """
        try:
            dir_ = self.path.parent
            dir_.mkdir(parents=True, exist_ok=True)

            fd, tmp_path = tempfile.mkstemp(dir=dir_, suffix=".tmp")
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(self._data, fh, indent=2)
                os.replace(tmp_path, self.path)
            except Exception:
                # Clean up temp file on failure — don't leave .tmp files behind
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise

            log.debug("State saved to %s", self.path)
        except OSError as exc:
            log.error("Failed to save state: %s", exc)

    # ── Position management ───────────────────────────────────────────────────

    def add_position(
        self,
        pair:   str,
        side:   str,       # 'BUY' | 'SELL'
        amount: float,
        entry:  float,
        sl:     float,
        tp:     float,
    ) -> None:
        """
        Record a newly opened position.
        Overwrites silently if the pair already exists (re-entry after manual close).
        """
        self._data["open_positions"][pair] = {
            "side":      side,
            "amount":    amount,
            "entry":     entry,
            "sl":        sl,
            "tp":        tp,
            "opened_at": _now_iso(),
        }
        self.save()
        log.info(
            "Position opened  %-12s  %s  qty=%.6f  entry=%.4f  sl=%.4f  tp=%.4f",
            pair, side, amount, entry, sl, tp,
        )

    def remove_position(self, pair: str, realised_pnl: float = 0.0) -> None:
        """
        Remove a position and accumulate its PnL into daily_pnl.
        No-ops if the pair isn't tracked (e.g. manually closed on exchange).
        """
        if pair not in self._data["open_positions"]:
            log.warning("remove_position: %s not in open_positions — skipping", pair)
            return

        del self._data["open_positions"][pair]
        self._data["daily_pnl"] = round(
            self._data["daily_pnl"] + realised_pnl, 8
        )
        self.save()
        log.info(
            "Position closed  %-12s  realised_pnl=%+.4f  daily_pnl=%+.4f",
            pair, realised_pnl, self._data["daily_pnl"],
        )

    def get_position(self, pair: str) -> Optional[dict]:
        """Return the position dict for `pair`, or None if not open."""
        return self._data["open_positions"].get(pair)

    def all_positions(self) -> dict[str, dict]:
        """Return a shallow copy of all open positions."""
        return dict(self._data["open_positions"])

    def open_count(self) -> int:
        return len(self._data["open_positions"])

    def has_position(self, pair: str) -> bool:
        return pair in self._data["open_positions"]

    # ── Daily P&L / loss limit ────────────────────────────────────────────────

    @property
    def daily_pnl(self) -> float:
        return float(self._data["daily_pnl"])

    def set_starting_balance(self, balance: float) -> None:
        """
        Record the balance at the start of the trading day.
        Called once per day by main.py to anchor the daily loss limit %.
        Only updates when the date has changed (i.e. after midnight reset).
        """
        if self._data["starting_balance"] == 0.0:
            self._data["starting_balance"] = balance
            self.save()
            log.info("Starting balance set to %.2f for %s",
                     balance, self._data["daily_pnl_date"])

    def daily_loss_pct(self) -> float:
        """
        Current daily loss as a % of starting balance.
        Returns 0.0 if starting_balance was never set.
        Positive value = loss, negative = gain (matches "loss limit" semantics).
        """
        start = self._data["starting_balance"]
        if start == 0.0:
            return 0.0
        return round(-self._data["daily_pnl"] / start * 100, 4)

    def is_daily_loss_limit_hit(self, limit_pct: float) -> bool:
        """
        Returns True if today's losses exceed `limit_pct`% of starting balance.
        Used by risk.py to gate new entries after a bad run.
        """
        hit = self.daily_loss_pct() >= limit_pct
        if hit:
            log.warning(
                "Daily loss limit hit  loss=%.2f%%  limit=%.2f%%",
                self.daily_loss_pct(), limit_pct,
            )
        return hit

    # ── Run metadata ──────────────────────────────────────────────────────────

    def update_last_run(self) -> None:
        self._data["last_run"] = _now_iso()
        self.save()

    @property
    def last_run(self) -> Optional[str]:
        return self._data.get("last_run")

    # ── Private helpers ───────────────────────────────────────────────────────

    def _maybe_reset_daily(self) -> None:
        """Reset daily_pnl and starting_balance when the UTC date rolls over."""
        today = str(date.today())
        if self._data.get("daily_pnl_date") != today:
            prev_pnl = self._data.get("daily_pnl", 0.0)
            self._data["daily_pnl"]         = 0.0
            self._data["daily_pnl_date"]    = today
            self._data["starting_balance"]  = 0.0   # re-set by main.py on first run
            self.save()
            log.info(
                "UTC date rolled over → daily_pnl reset  (previous day pnl=%+.4f)",
                prev_pnl,
            )

    def _migrate(self) -> None:
        """
        Forward-compatibility: add any keys introduced in newer versions
        that may be absent in an older state.json on disk.
        Keeps the bot from crashing after an upgrade.
        """
        changed = False
        for key, default in _blank_state().items():
            if key not in self._data:
                self._data[key] = default
                log.debug("State migration: added missing key '%s'", key)
                changed = True
        if changed:
            self.save()


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
