"""
Config loader.

Reads config/pairs.yaml and config/.env.
Provides load_pair_config() to merge global defaults with per-pair overrides.
"""

import os
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

# Resolve paths relative to this file so the bot can be run from any cwd
_ROOT      = Path(__file__).parent.parent          # bot/
_ENV_PATH  = _ROOT / "config" / ".env"
_YAML_PATH = _ROOT / "config" / "pairs.yaml"


def load_config() -> dict[str, Any]:
    """
    Load pairs.yaml.  Also loads .env into os.environ as a side effect.
    Returns the raw parsed dict with 'global' and 'pairs' keys.
    """
    load_dotenv(_ENV_PATH)

    with open(_YAML_PATH) as fh:
        cfg = yaml.safe_load(fh)

    _validate(cfg)
    return cfg


def load_pair_config(pair_name: str, config: dict[str, Any]) -> dict[str, Any]:
    """
    Merge global defaults with per-pair overrides.
    Per-pair keys win; anything absent in the pair block falls back to global.

    Returns a flat dict ready for direct use by any module:
        cfg["stop_loss_pct"], cfg["n_clusters"], cfg["paper_mode"], ...
    """
    base: dict[str, Any] = config["global"].copy()
    overrides: dict[str, Any] = config["pairs"].get(pair_name) or {}
    # merge everything except the meta 'enabled' flag
    base.update({k: v for k, v in overrides.items() if k != "enabled"})
    base["enabled"] = overrides.get("enabled", True)
    base["pair"]    = pair_name
    return base


def enabled_pairs(config: dict[str, Any]) -> list[str]:
    """Return pairs where enabled=true (absent key defaults to true)."""
    return [
        pair
        for pair, overrides in config["pairs"].items()
        if (overrides or {}).get("enabled", True)
    ]


def get_secret(key: str) -> str:
    """
    Read a secret from os.environ (populated by load_config via load_dotenv).
    Raises clearly at startup if missing — better than a KeyError mid-run.
    """
    val = os.environ.get(key, "")
    if not val:
        raise EnvironmentError(
            f"Missing required env var: {key}  —  check config/.env"
        )
    return val


# ── Validation ────────────────────────────────────────────────────────────────

_REQUIRED_GLOBAL = {
    "timeframe", "candle_limit", "swing_window", "n_clusters",
    "sr_threshold_pct", "risk_per_trade_pct", "max_open_trades",
    "daily_loss_limit_pct", "paper_mode",
}


def _validate(cfg: dict) -> None:
    """Fail fast on a malformed config rather than getting a KeyError mid-run."""
    missing = _REQUIRED_GLOBAL - set(cfg.get("global", {}).keys())
    if missing:
        raise ValueError(f"pairs.yaml missing required global keys: {missing}")
    if not cfg.get("pairs"):
        raise ValueError("pairs.yaml must define at least one pair under 'pairs:'")
