"""
OHLCV data fetching via ccxt (Binance).

Public API
----------
    init_exchange(api_key, secret, sandbox)  — call once at startup
    fetch_ohlcv(pair, timeframe, limit)      — returns DataFrame
    fetch_all_pairs(pairs, timeframe, limit) — returns {pair: DataFrame}

Design notes
------------
- One exchange instance shared across the whole process (module-level singleton).
  ccxt handles its own connection pool; creating multiple instances wastes sockets.
- enableRateLimit=True delegates throttling to ccxt's built-in token bucket.
  On Binance spot, the limit is 1200 weight/min; a single fetch_ohlcv call costs 1-2.
- Retry logic uses exponential back-off (2s, 4s, 8s) for transient network errors.
  Hard failures (bad symbol, auth error) are re-raised immediately — no point retrying.
- All returned DataFrames are UTC-indexed with float64 columns. Downstream code
  can assume this contract; no dtype checks needed in levels.py or signals.py.
"""

import logging
import time
from typing import Optional

import ccxt
import pandas as pd

from utils.logger import log_fetch, log_fetch_error

log = logging.getLogger(__name__)

# Standard column order returned by ccxt.fetch_ohlcv
_OHLCV_COLS = ["timestamp", "open", "high", "low", "close", "volume"]

# Module-level singleton — set by init_exchange(), read by everything else
_exchange: Optional[ccxt.binance] = None


# ─────────────────────────────────────────────────────────────────────────────
# Initialisation
# ─────────────────────────────────────────────────────────────────────────────

def init_exchange(
    api_key: str = "",
    secret: str = "",
    sandbox: bool = False,
) -> ccxt.binance:
    """
    Create the module-level Binance exchange instance.

    Must be called once before any fetch. Calling again replaces the instance
    (useful for tests that need a fresh connection).

    Parameters
    ----------
    api_key, secret : Binance credentials from config/.env.
                      Empty strings are fine for public endpoints (market data only).
    sandbox         : Route to Binance testnet when True.
    """
    global _exchange
    _exchange = ccxt.binance({
        "apiKey": api_key,
        "secret": secret,
        "enableRateLimit": True,          # ccxt built-in throttle
        "options": {
            "defaultType": "spot",
            "adjustForTimeDifference": True,  # auto-sync local clock vs Binance
        },
    })

    if sandbox:
        _exchange.set_sandbox_mode(True)

    log.info("Exchange initialised  sandbox=%s  has_key=%s", sandbox, bool(api_key))
    return _exchange


def get_exchange() -> ccxt.binance:
    """Return the active exchange instance. Raises if init_exchange() was never called."""
    if _exchange is None:
        raise RuntimeError(
            "Exchange not initialised — call data.init_exchange() at startup."
        )
    return _exchange


# ─────────────────────────────────────────────────────────────────────────────
# Single-pair fetch
# ─────────────────────────────────────────────────────────────────────────────

def fetch_ohlcv(
    pair: str,
    timeframe: str = "1h",
    limit: int = 200,
    retries: int = 3,
) -> pd.DataFrame:
    """
    Fetch OHLCV candles for one trading pair.

    Parameters
    ----------
    pair      : ccxt symbol, e.g. "BTC/USDT"
    timeframe : Any timeframe Binance supports: "1m", "5m", "1h", "4h", "1d", …
    limit     : Number of candles to fetch (max 1000 on Binance spot).
    retries   : Attempts on transient network errors before giving up.

    Returns
    -------
    DataFrame indexed by UTC datetime with columns:
        open, high, low, close, volume  — all float64.
    The index name is "timestamp".

    Raises
    ------
    ccxt.BadSymbol        : Unknown pair — re-raised immediately.
    ccxt.AuthenticationError : Bad credentials — re-raised immediately.
    ccxt.NetworkError     : Re-raised after all retries are exhausted.
    """
    ex = get_exchange()

    for attempt in range(1, retries + 1):
        try:
            raw = ex.fetch_ohlcv(pair, timeframe=timeframe, limit=limit)
            break                                    # success — exit retry loop

        except (ccxt.NetworkError, ccxt.RequestTimeout) as exc:
            if attempt == retries:
                log_fetch_error(pair, exc)
                raise
            wait = 2 ** attempt                      # 2s, 4s, 8s
            log.warning(
                "%s  fetch attempt %d/%d failed (%s) — retrying in %ds",
                pair, attempt, retries, exc, wait,
            )
            time.sleep(wait)

        except (ccxt.BadSymbol, ccxt.AuthenticationError):
            # No point retrying hard failures
            raise

    if not raw:
        # Exchange returned an empty list (can happen near market open for new pairs)
        log.warning("%s  exchange returned 0 candles", pair)
        return _empty_df()

    df = _to_dataframe(raw)

    log_fetch(
        pair         = pair,
        candle_count = len(df),
        latest_close = float(df["close"].iloc[-1]),
        timeframe    = timeframe,
    )
    return df


# ─────────────────────────────────────────────────────────────────────────────
# Multi-pair fetch
# ─────────────────────────────────────────────────────────────────────────────

def fetch_all_pairs(
    pairs: list[str],
    timeframe: str = "1h",
    limit: int = 200,
) -> dict[str, pd.DataFrame]:
    """
    Fetch OHLCV for every pair in the list sequentially.

    Failed pairs are logged and excluded from the result — one bad pair
    does not abort the whole run.

    Returns
    -------
    {pair: DataFrame} for every pair that succeeded.
    """
    results: dict[str, pd.DataFrame] = {}

    for pair in pairs:
        try:
            results[pair] = fetch_ohlcv(pair, timeframe=timeframe, limit=limit)
        except ccxt.BadSymbol as exc:
            log.error("%s  unknown symbol — remove from pairs.yaml: %s", pair, exc)
        except ccxt.AuthenticationError as exc:
            # Auth failures affect all pairs — re-raise to stop the whole run
            log.critical("Authentication failed: %s", exc)
            raise
        except Exception as exc:
            log_fetch_error(pair, exc)

    log.info(
        "fetch_all_pairs complete  requested=%d  succeeded=%d",
        len(pairs), len(results),
    )
    return results


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _to_dataframe(raw: list) -> pd.DataFrame:
    """Convert ccxt's raw list-of-lists into a clean DataFrame."""
    df = pd.DataFrame(raw, columns=_OHLCV_COLS)
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    df.set_index("timestamp", inplace=True)
    df = df.astype(float)
    df.index.name = "timestamp"
    return df


def _empty_df() -> pd.DataFrame:
    """Return a correctly shaped but empty DataFrame for consistent typing."""
    df = pd.DataFrame(columns=_OHLCV_COLS[1:])   # drop timestamp (it's the index)
    df.index = pd.DatetimeIndex([], name="timestamp", tz="UTC")
    return df
