"""
OHLCV data fetching via ccxt (Binance).
Provides a module-level exchange singleton initialised once at startup.
"""

import logging
import time
from typing import Optional

import ccxt
import pandas as pd

log = logging.getLogger(__name__)

COLS = ["timestamp", "open", "high", "low", "close", "volume"]
_exchange: Optional[ccxt.binance] = None


def init(api_key: str = "", api_secret: str = "", sandbox: bool = False) -> ccxt.binance:
    """
    Initialise (or re-initialise) the module-level exchange instance.
    Call once at startup before any fetch.
    """
    global _exchange
    _exchange = ccxt.binance(
        {
            "apiKey": api_key,
            "secret": api_secret,
            "enableRateLimit": True,
            "options": {"defaultType": "spot"},
        }
    )
    if sandbox:
        _exchange.set_sandbox_mode(True)
    log.info("Exchange ready (sandbox=%s)", sandbox)
    return _exchange


def get_exchange() -> ccxt.binance:
    if _exchange is None:
        raise RuntimeError("Call fetcher.init() before fetching data.")
    return _exchange


def fetch(
    pair: str,
    timeframe: str = "1h",
    limit: int = 500,
    retries: int = 3,
) -> pd.DataFrame:
    """
    Fetch OHLCV candles for one pair.
    Returns a DataFrame indexed by UTC datetime with float columns:
        open, high, low, close, volume
    """
    ex = get_exchange()

    for attempt in range(1, retries + 1):
        try:
            raw = ex.fetch_ohlcv(pair, timeframe=timeframe, limit=limit)
            break
        except (ccxt.NetworkError, ccxt.RequestTimeout) as exc:
            log.warning("Attempt %d/%d for %s failed: %s", attempt, retries, pair, exc)
            if attempt == retries:
                raise
            time.sleep(2 ** attempt)           # 2s, 4s back-off
        except ccxt.BadSymbol:
            log.error("Unknown symbol: %s", pair)
            raise

    df = pd.DataFrame(raw, columns=COLS)
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    df.set_index("timestamp", inplace=True)
    df = df.astype(float)
    log.debug("Fetched %d candles  %s [%s]", len(df), pair, timeframe)
    return df


def fetch_many(pairs: list[str], timeframe: str = "1h", limit: int = 500) -> dict[str, pd.DataFrame]:
    """
    Fetch OHLCV for every pair. Failing pairs are logged and skipped.
    Returns {pair: DataFrame}.
    """
    out: dict[str, pd.DataFrame] = {}
    for pair in pairs:
        try:
            out[pair] = fetch(pair, timeframe=timeframe, limit=limit)
        except Exception as exc:
            log.error("Skipping %s — %s", pair, exc)
    return out
