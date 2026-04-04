"""
Walk-forward backtesting engine.

Design principles
-----------------
1. Zero logic divergence — uses the exact same evaluate_pair() and get_sr_zones()
   called in live trading. The only difference is the data source (historical
   slice vs live fetch) and the order handler (simulated vs ccxt).

2. Walk-forward, not look-ahead — zones are computed from df[:i], never df[:].
   This is the most common backtesting mistake: computing S/R from the full
   dataset lets the zone detector "see" future swing points.

3. Warmup period — the first `warmup` bars are used only to build the initial
   zone map. Trading starts at bar `warmup`. Typical value: 2× swing_window
   so at least one full left+right window is available.

4. Bar resolution — SL/TP are checked against the bar's high/low (not just
   close). On a 1h bar, if both SL and TP are inside the bar's range, SL is
   assumed to have been hit first (conservative assumption).

5. Slippage — a configurable basis-point spread applied to every fill.
   Default 5 bps (0.05%). Keeps simulated fills realistic for Binance spot.

6. No partial fills — positions are sized once at entry and closed in full.

Usage
-----
    from backtest.engine import run, BacktestResult

    result = run(
        pair="BTC/USDT",
        df=df,                  # full historical DataFrame from data.fetch_ohlcv
        cfg=load_pair_config("BTC/USDT", config),
    )
    print(result.summary())
    print(result.trades_df())
"""

import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

import ccxt
import pandas as pd

from core.levels import get_sr_zones
from core.signals import Signal, evaluate_pair, risk_reward

log = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# Historical range fetcher (USDM futures, paginated)
# ─────────────────────────────────────────────────────────────────────────────

def fetch_range(
    pair:      str,
    start:     str,          # "YYYY-MM-DD"
    end:       str,          # "YYYY-MM-DD"
    timeframe: str  = "1h",
    market:    str  = "future",   # "spot" | "future"
    pause:     float = 0.2,       # seconds between paginated requests
) -> pd.DataFrame:
    """
    Fetch a full date-range of OHLCV candles by paginating ccxt requests.

    Binance returns max 1500 candles per call. Jan–Dec 2022 at 1h = 8760
    candles, so this function issues ~6 sequential requests and concatenates.

    Parameters
    ----------
    pair      : e.g. "ETH/USDT"
    start     : inclusive start date  "2022-01-01"
    end       : inclusive end date    "2022-12-31"
    timeframe : ccxt timeframe string
    market    : "future" for Binance USDM, "spot" for spot
    pause     : sleep between pages to respect rate limits

    Returns
    -------
    DataFrame indexed by UTC datetime, columns: open high low close volume
    Sorted ascending, duplicates dropped.
    """
    ex = ccxt.binance({
        "enableRateLimit": True,
        "options": {"defaultType": market},
    })

    since_ms = int(datetime.strptime(start, "%Y-%m-%d")
                   .replace(tzinfo=timezone.utc).timestamp() * 1000)
    until_ms  = int(datetime.strptime(end,   "%Y-%m-%d")
                   .replace(tzinfo=timezone.utc).timestamp() * 1000)
    # shift until to end of that day
    until_ms += 86_400_000 - 1

    candle_ms = _timeframe_to_ms(timeframe)
    limit     = 1500
    all_rows: list = []
    cursor    = since_ms

    log.info("Fetching %s %s %s → %s (%s)", market, pair, start, end, timeframe)

    while cursor < until_ms:
        try:
            batch = ex.fetch_ohlcv(pair, timeframe=timeframe,
                                   since=cursor, limit=limit)
        except ccxt.BaseError as exc:
            log.error("fetch_range error for %s at cursor %d: %s", pair, cursor, exc)
            raise

        if not batch:
            break

        all_rows.extend(batch)
        last_ts = batch[-1][0]

        # Stop when we've passed the end date or exchange returned nothing new
        if last_ts >= until_ms:
            break

        next_cursor = last_ts + candle_ms
        if next_cursor <= cursor:   # guard against infinite loop
            break
        cursor = next_cursor
        time.sleep(pause)

    if not all_rows:
        log.warning("%s  fetch_range returned no data", pair)
        return pd.DataFrame(columns=["open", "high", "low", "close", "volume"])

    cols = ["timestamp", "open", "high", "low", "close", "volume"]
    df   = pd.DataFrame(all_rows, columns=cols)
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    df.set_index("timestamp", inplace=True)
    df   = df[~df.index.duplicated(keep="last")].sort_index().astype(float)

    # Trim to requested window
    df = df[df.index <= pd.Timestamp(end, tz="UTC") + pd.Timedelta(days=1)]

    log.info("%s  fetched %d candles  %s → %s",
             pair, len(df), df.index[0].date(), df.index[-1].date())
    return df


def _timeframe_to_ms(tf: str) -> int:
    """Convert a ccxt timeframe string to milliseconds."""
    units = {"m": 60, "h": 3600, "d": 86400, "w": 604800}
    return int(tf[:-1]) * units[tf[-1]] * 1000


# ─────────────────────────────────────────────────────────────────────────────
# Result types
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class Trade:
    pair:        str
    side:        str            # 'BUY' | 'SELL'
    entry_time:  datetime
    exit_time:   datetime
    entry:       float
    exit_price:  float
    sl:          float
    tp:          float
    amount:      float          # base-asset units
    pnl:         float          # in quote currency (USDT)
    pnl_pct:     float          # % of entry value
    exit_reason: str            # 'TP' | 'SL' | 'END'
    rr:          Optional[float]


@dataclass
class BacktestResult:
    pair:            str
    initial_balance: float
    trades:          list[Trade]   = field(default_factory=list)
    equity_curve:    list[float]   = field(default_factory=list)

    # ── Derived statistics ────────────────────────────────────────────────────

    @property
    def final_balance(self) -> float:
        return self.equity_curve[-1] if self.equity_curve else self.initial_balance

    @property
    def total_return_pct(self) -> float:
        return (self.final_balance - self.initial_balance) / self.initial_balance * 100

    @property
    def total_trades(self) -> int:
        return len(self.trades)

    @property
    def win_rate(self) -> float:
        if not self.trades:
            return 0.0
        wins = sum(1 for t in self.trades if t.pnl > 0)
        return wins / len(self.trades) * 100

    @property
    def avg_rr(self) -> float:
        rrs = [t.rr for t in self.trades if t.rr is not None]
        return sum(rrs) / len(rrs) if rrs else 0.0

    @property
    def max_drawdown_pct(self) -> float:
        if not self.equity_curve:
            return 0.0
        peak = self.equity_curve[0]
        max_dd = 0.0
        for val in self.equity_curve:
            peak  = max(peak, val)
            dd    = (peak - val) / peak * 100
            max_dd = max(max_dd, dd)
        return max_dd

    @property
    def profit_factor(self) -> float:
        gross_win  = sum(t.pnl for t in self.trades if t.pnl > 0)
        gross_loss = abs(sum(t.pnl for t in self.trades if t.pnl < 0))
        return round(gross_win / gross_loss, 3) if gross_loss else float("inf")

    @property
    def expectancy(self) -> float:
        """Average PnL per trade in USDT."""
        if not self.trades:
            return 0.0
        return sum(t.pnl for t in self.trades) / len(self.trades)

    def summary(self) -> dict:
        return {
            "pair":             self.pair,
            "initial_balance":  round(self.initial_balance, 2),
            "final_balance":    round(self.final_balance, 2),
            "total_return_pct": round(self.total_return_pct, 2),
            "total_trades":     self.total_trades,
            "win_rate_pct":     round(self.win_rate, 1),
            "profit_factor":    self.profit_factor,
            "expectancy_usdt":  round(self.expectancy, 4),
            "max_drawdown_pct": round(self.max_drawdown_pct, 2),
            "avg_rr":           round(self.avg_rr, 2),
        }

    def trades_df(self) -> pd.DataFrame:
        """Return all trades as a DataFrame for notebook analysis."""
        if not self.trades:
            return pd.DataFrame()
        return pd.DataFrame([t.__dict__ for t in self.trades])

    def equity_df(self) -> pd.Series:
        """Equity curve as a Series for plotting."""
        return pd.Series(self.equity_curve, name="equity")


# ─────────────────────────────────────────────────────────────────────────────
# Engine
# ─────────────────────────────────────────────────────────────────────────────

def run(
    pair:            str,
    df:              pd.DataFrame,
    cfg:             dict,
    initial_balance: float = 10_000.0,
    slippage_bps:    float = 5.0,
) -> BacktestResult:
    """
    Walk-forward backtest for a single pair.

    Parameters
    ----------
    pair            : Symbol string e.g. "BTC/USDT" — used only for labelling.
    df              : Full historical OHLCV DataFrame from data.fetch_ohlcv().
                      More candles = better zone detection. Recommend 500+.
    cfg             : Flat config dict from utils.config.load_pair_config().
                      Keys used: swing_window, n_clusters, sr_threshold_pct,
                                 stop_loss_pct, take_profit_pct,
                                 risk_per_trade_pct.
    initial_balance : Starting USDT balance for simulation.
    slippage_bps    : One-way slippage in basis points applied to every fill.
                      5 bps ≈ Binance spot taker fee + minimal spread.

    Returns
    -------
    BacktestResult with full trade log and equity curve.
    """
    # ── Config ────────────────────────────────────────────────────────────────
    window          = int(cfg.get("swing_window",      5))
    n_clusters      = int(cfg.get("n_clusters",        4))
    threshold_pct   = float(cfg.get("sr_threshold_pct",  0.5))
    sl_pct          = float(cfg.get("stop_loss_pct",     2.0))
    tp_pct          = float(cfg.get("take_profit_pct",   4.0))
    risk_pct        = float(cfg.get("risk_per_trade_pct", 1.0))
    warmup          = max(2 * window + 1, 30)   # need enough bars for first zones
    slip_mult       = slippage_bps / 10_000

    result  = BacktestResult(pair=pair, initial_balance=initial_balance)
    balance = initial_balance
    result.equity_curve.append(balance)

    position: Optional[dict] = None  # {side, entry, amount, sl, tp, entry_time, signal}

    if len(df) < warmup + 1:
        log.warning("%s  only %d candles — need > %d for backtest", pair, len(df), warmup)
        return result

    log.info("%s  backtest start  candles=%d  warmup=%d", pair, len(df), warmup)

    # ── Walk-forward loop ─────────────────────────────────────────────────────
    for i in range(warmup, len(df)):
        bar        = df.iloc[i]
        bar_high   = float(bar["high"])
        bar_low    = float(bar["low"])
        bar_close  = float(bar["close"])
        bar_time   = df.index[i]

        # ── Step 1: check if existing position was stopped or targeted ────────
        if position is not None:
            exit_price, exit_reason = _check_exit(
                position, bar_high, bar_low, bar_close
            )

            if exit_price is not None:
                # Apply slippage on exit
                if exit_reason == "SL":
                    exit_price = _apply_slip(exit_price, position["side"], slip_mult, adverse=True)
                else:
                    exit_price = _apply_slip(exit_price, position["side"], slip_mult, adverse=False)

                pnl, pnl_pct = _calc_pnl(position, exit_price)
                balance += pnl
                balance  = max(balance, 0.0)   # floor at zero — no margin

                result.trades.append(Trade(
                    pair        = pair,
                    side        = position["side"],
                    entry_time  = position["entry_time"],
                    exit_time   = bar_time,
                    entry       = position["entry"],
                    exit_price  = exit_price,
                    sl          = position["sl"],
                    tp          = position["tp"],
                    amount      = position["amount"],
                    pnl         = round(pnl, 6),
                    pnl_pct     = round(pnl_pct, 4),
                    exit_reason = exit_reason,
                    rr          = risk_reward(position["signal"]),
                ))
                result.equity_curve.append(balance)
                log.debug(
                    "%s  %s  %s  exit=%.4f  pnl=%+.4f  balance=%.2f",
                    pair, exit_reason, bar_time, exit_price, pnl, balance,
                )
                position = None

        # ── Step 2: look for new entry (only when flat) ───────────────────────
        if position is None and balance > 0:
            history = df.iloc[:i]          # strictly prior bars — no look-ahead
            zones   = get_sr_zones(history, window=window, n_clusters=n_clusters)
            signal  = evaluate_pair(
                history, zones,
                threshold_pct   = threshold_pct,
                stop_loss_pct   = sl_pct,
                take_profit_pct = tp_pct,
            )

            if signal.action in ("BUY", "SELL"):
                amount = _size_position(balance, risk_pct, signal)

                if amount > 0:
                    # Apply entry slippage
                    fill = _apply_slip(
                        signal.entry, signal.action, slip_mult, adverse=True
                    )
                    position = {
                        "side":       signal.action,
                        "entry":      fill,
                        "amount":     amount,
                        "sl":         signal.stop_loss,
                        "tp":         signal.take_profit,
                        "entry_time": bar_time,
                        "signal":     signal,
                    }
                    log.debug(
                        "%s  ENTER %s  entry=%.4f  sl=%.4f  tp=%.4f  qty=%.6f",
                        pair, signal.action, fill, signal.stop_loss,
                        signal.take_profit, amount,
                    )

    # ── Close any position still open at end of data ─────────────────────────
    if position is not None:
        final_close = float(df["close"].iloc[-1])
        pnl, pnl_pct = _calc_pnl(position, final_close)
        balance += pnl

        result.trades.append(Trade(
            pair        = pair,
            side        = position["side"],
            entry_time  = position["entry_time"],
            exit_time   = df.index[-1],
            entry       = position["entry"],
            exit_price  = final_close,
            sl          = position["sl"],
            tp          = position["tp"],
            amount      = position["amount"],
            pnl         = round(pnl, 6),
            pnl_pct     = round(pnl_pct, 4),
            exit_reason = "END",
            rr          = risk_reward(position["signal"]),
        ))
        result.equity_curve.append(balance)

    log.info("%s  backtest done  %s", pair, result.summary())
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Multi-pair convenience wrapper
# ─────────────────────────────────────────────────────────────────────────────

def run_all(
    data_map:        dict[str, pd.DataFrame],
    config:          dict,
    initial_balance: float = 10_000.0,
    slippage_bps:    float = 5.0,
) -> dict[str, BacktestResult]:
    """
    Run backtests for all pairs in data_map.

    Parameters
    ----------
    data_map : {pair: DataFrame} as returned by data.fetch_all_pairs().
    config   : Full parsed config from utils.config.load_config().

    Returns
    -------
    {pair: BacktestResult}
    """
    from utils.config import load_pair_config   # local import avoids circular at module load

    results: dict[str, BacktestResult] = {}
    for pair, df in data_map.items():
        cfg = load_pair_config(pair, config)
        results[pair] = run(
            pair            = pair,
            df              = df,
            cfg             = cfg,
            initial_balance = initial_balance,
            slippage_bps    = slippage_bps,
        )

    _log_summary_table(results)
    return results


# ─────────────────────────────────────────────────────────────────────────────
# Private helpers
# ─────────────────────────────────────────────────────────────────────────────

def _check_exit(
    position: dict,
    bar_high: float,
    bar_low:  float,
    bar_close: float,
) -> tuple[Optional[float], str]:
    """
    Determine whether SL or TP was hit on this bar.

    Conservative rule: if both levels are inside the bar's range, SL wins.
    This avoids overstating returns on wide-range bars.

    Returns (exit_price, reason) or (None, "") if neither was hit.
    """
    side = position["side"]
    sl   = position["sl"]
    tp   = position["tp"]

    if side == "BUY":
        hit_sl = bar_low  <= sl
        hit_tp = bar_high >= tp
    else:  # SELL
        hit_sl = bar_high >= sl
        hit_tp = bar_low  <= tp

    if hit_sl:
        return sl, "SL"
    if hit_tp:
        return tp, "TP"
    return None, ""


def _size_position(balance: float, risk_pct: float, signal: Signal) -> float:
    """
    Fixed-fractional sizing: risk `risk_pct`% of balance on the SL distance.
    Returns 0 if the signal is degenerate (entry == sl).
    """
    sl_dist = abs(signal.entry - signal.stop_loss)
    if sl_dist == 0:
        return 0.0
    risk_amount = balance * (risk_pct / 100)
    return risk_amount / sl_dist


def _apply_slip(
    price:    float,
    side:     str,
    mult:     float,
    adverse:  bool,
) -> float:
    """
    Nudge a fill price by `mult` in the direction that hurts the trader.
    adverse=True  → entry fill (pays the spread)
    adverse=False → exit fill (favourable close, slippage still applied)
    """
    direction = 1 if (side == "BUY") == adverse else -1
    return round(price * (1 + direction * mult), 8)


def _calc_pnl(position: dict, exit_price: float) -> tuple[float, float]:
    """Return (pnl_usdt, pnl_pct) for a closed position."""
    entry  = position["entry"]
    amount = position["amount"]
    if position["side"] == "BUY":
        pnl = (exit_price - entry) * amount
    else:
        pnl = (entry - exit_price) * amount
    pnl_pct = (exit_price / entry - 1) * 100 * (1 if position["side"] == "BUY" else -1)
    return pnl, pnl_pct


def _log_summary_table(results: dict[str, "BacktestResult"]) -> None:
    """Log a compact multi-pair summary table at INFO level."""
    log.info("─── backtest summary ───────────────────────────────────────")
    log.info("%-12s  %6s  %7s  %5s  %6s  %7s",
             "pair", "trades", "return%", "wr%", "pf", "maxdd%")
    for pair, r in results.items():
        s = r.summary()
        log.info(
            "%-12s  %6d  %+7.2f  %5.1f  %6.3f  %7.2f",
            pair,
            s["total_trades"],
            s["total_return_pct"],
            s["win_rate_pct"],
            s["profit_factor"],
            s["max_drawdown_pct"],
        )
    log.info("────────────────────────────────────────────────────────────")
