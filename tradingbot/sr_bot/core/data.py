"""
OHLCV data fetching via ccxt (Binance).
Handles rate limiting and retries transparently.
"""

import time
import logging
import ccxt
import pandas as pd
from typing import Optional

logger = logging.getLogger(__name__)

# Column names returned by ccxt.fetch_ohlcv
OHLCV_COLS = ["timestamp", "open", "high", "low", "close", "volume"]


def _build_exchange(api_key: str = "", api_secret: str = "", sandbox: bool = False) -> ccxt.binance:
    params = {
        "apiKey": api_key,
        "secret": api_secret,
        "enableRateLimit": True,
        "options": {"defaultType": "spot"},
    }
    exchange = ccxt.binance(params)
    if sandbox:
        exchange.set_sandbox_mode(True)
    return exchange


# Module-level exchange singleton (initialised by init_exchange)
_exchange: Optional[ccxt.binance] = None


def init_exchange(api_key: str = "", api_secret: str = "", sandbox: bool = False) -> None:
    """Call once at startup to configure the exchange connection."""
    global _exchange
    _exchange = _build_exchange(api_key, api_secret, sandbox)
    logger.info("Exchange initialised (sandbox=%s)", sandbox)


def _get_exchange() -> ccxt.binance:
    if _exchange is None:
        raise RuntimeError("Exchange not initialised — call init_exchange() first.")
    return _exchange


def fetch_ohlcv(
    pair: str,
    timeframe: str = "1h",
    limit: int = 500,
    retries: int = 3,
    retry_delay: float = 2.0,
) -> pd.DataFrame:
    """
    Fetch OHLCV candles for a single pair.

    Returns a DataFrame indexed by UTC datetime with columns:
        open, high, low, close, volume
    """
    exchange = _get_exchange()

    for attempt in range(1, retries + 1):
        try:
            raw = exchange.fetch_ohlcv(pair, timeframe=timeframe, limit=limit)
            break
        except (ccxt.NetworkError, ccxt.RequestTimeout) as exc:
            logger.warning("fetch_ohlcv attempt %d/%d failed for %s: %s", attempt, retries, pair, exc)
            if attempt == retries:
                raise
            time.sleep(retry_delay * attempt)
        except ccxt.BadSymbol:
            logger.error("Unknown pair: %s", pair)
            raise

    df = pd.DataFrame(raw, columns=OHLCV_COLS)
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    df.set_index("timestamp", inplace=True)
    df = df.astype(float)
    logger.debug("Fetched %d candles for %s [%s]", len(df), pair, timeframe)
    return df


def fetch_all_pairs(
    pairs_list: list[str],
    timeframe: str = "1h",
    limit: int = 500,
) -> dict[str, pd.DataFrame]:
    """
    Fetch OHLCV for every pair in pairs_list.

    Returns {pair: DataFrame}. Pairs that fail are logged and excluded.
    """
    results: dict[str, pd.DataFrame] = {}
    for pair in pairs_list:
        try:
            results[pair] = fetch_ohlcv(pair, timeframe=timeframe, limit=limit)
        except Exception as exc:
            logger.error("Skipping %s — data fetch error: %s", pair, exc)
    return results
