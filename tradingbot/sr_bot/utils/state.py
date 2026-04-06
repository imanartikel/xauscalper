"""
Persistent state manager — survives cron restarts via state.json.
Tracks open positions and daily P&L.
"""

import json
import logging
import os
from datetime import date, datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_STATE: dict[str, Any] = {
    "open_positions": {},   # {pair: {side, amount, entry, stop_loss, take_profit, opened_at}}
    "daily_pnl": 0.0,
    "daily_pnl_date": str(date.today()),
    "last_run": None,
}


class StateManager:
    def __init__(self, path: str = "state.json"):
        self.path = path
        self._state: dict[str, Any] = {}
        self.load()

    # ------------------------------------------------------------------
    # Persistence
    # ------------------------------------------------------------------

    def load(self) -> None:
        if os.path.exists(self.path):
            try:
                with open(self.path, "r") as fh:
                    self._state = json.load(fh)
                logger.debug("State loaded from %s", self.path)
            except (json.JSONDecodeError, OSError) as exc:
                logger.error("Failed to load state (%s), starting fresh: %s", self.path, exc)
                self._state = dict(DEFAULT_STATE)
        else:
            self._state = dict(DEFAULT_STATE)

        # Reset daily P&L if it's a new calendar day
        today = str(date.today())
        if self._state.get("daily_pnl_date") != today:
            self._state["daily_pnl"] = 0.0
            self._state["daily_pnl_date"] = today
            logger.info("New day — daily P&L reset")

    def save(self) -> None:
        try:
            with open(self.path, "w") as fh:
                json.dump(self._state, fh, indent=2)
            logger.debug("State saved to %s", self.path)
        except OSError as exc:
            logger.error("Failed to save state: %s", exc)

    # ------------------------------------------------------------------
    # Position management
    # ------------------------------------------------------------------

    def add_position(
        self,
        pair: str,
        side: str,
        amount: float,
        entry: float,
        stop_loss: float,
        take_profit: float,
    ) -> None:
        self._state["open_positions"][pair] = {
            "side": side,
            "amount": amount,
            "entry": entry,
            "stop_loss": stop_loss,
            "take_profit": take_profit,
            "opened_at": datetime.now(timezone.utc).isoformat(),
        }
        self.save()
        logger.info("Position added: %s %s amount=%.4f entry=%.4f", side, pair, amount, entry)

    def remove_position(self, pair: str, realized_pnl: float = 0.0) -> None:
        if pair in self._state["open_positions"]:
            del self._state["open_positions"][pair]
            self._state["daily_pnl"] = round(self._state["daily_pnl"] + realized_pnl, 8)
            self.save()
            logger.info("Position removed: %s | realised PnL=%.4f", pair, realized_pnl)

    def get_position(self, pair: str) -> dict | None:
        return self._state["open_positions"].get(pair)

    def open_positions(self) -> dict[str, dict]:
        return dict(self._state["open_positions"])

    def open_position_count(self) -> int:
        return len(self._state["open_positions"])

    # ------------------------------------------------------------------
    # Metadata helpers
    # ------------------------------------------------------------------

    def update_last_run(self) -> None:
        self._state["last_run"] = datetime.now(timezone.utc).isoformat()
        self.save()

    @property
    def daily_pnl(self) -> float:
        return self._state["daily_pnl"]
