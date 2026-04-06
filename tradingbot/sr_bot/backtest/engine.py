"""
Walk-forward backtester.
Replays historical candles through the same signal + risk logic used in live trading.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import pandas as pd

from core.data import fetch_ohlcv
from core.levels import get_sr_zones
from core.signals import evaluate_pair
from core.risk import calculate_position_size

logger = logging.getLogger(__name__)


@dataclass
class Trade:
    pair: str
    side: str
    entry: float
    exit: float
    amount: float
    pnl: float
    entry_time: datetime
    exit_time: datetime
    exit_reason: str   # 'TP' | 'SL' | 'END'


@dataclass
class BacktestResult:
    pair: str
    trades: list[Trade] = field(default_factory=list)
    equity_curve: list[float] = field(default_factory=list)
    initial_balance: float = 10_000.0

    @property
    def final_balance(self) -> float:
        return self.equity_curve[-1] if self.equity_curve else self.initial_balance

    @property
    def total_return_pct(self) -> float:
        return (self.final_balance - self.initial_balance) / self.initial_balance * 100

    @property
    def win_rate(self) -> float:
        wins = sum(1 for t in self.trades if t.pnl > 0)
        return wins / len(self.trades) * 100 if self.trades else 0.0

    @property
    def max_drawdown_pct(self) -> float:
        if not self.equity_curve:
            return 0.0
        peak = self.equity_curve[0]
        max_dd = 0.0
        for v in self.equity_curve:
            peak = max(peak, v)
            dd = (peak - v) / peak * 100
            max_dd = max(max_dd, dd)
        return max_dd

    def summary(self) -> dict:
        return {
            "pair": self.pair,
            "trades": len(self.trades),
            "win_rate_pct": round(self.win_rate, 2),
            "total_return_pct": round(self.total_return_pct, 2),
            "max_drawdown_pct": round(self.max_drawdown_pct, 2),
            "final_balance": round(self.final_balance, 2),
        }


def run_backtest(
    pair: str,
    df: Optional[pd.DataFrame] = None,
    timeframe: str = "1h",
    limit: int = 1000,
    initial_balance: float = 10_000.0,
    risk_pct: float = 1.0,
    stop_loss_pct: float = 1.5,
    take_profit_pct: float = 3.0,
    sr_threshold_pct: float = 0.3,
    swing_window: int = 5,
    n_clusters: int = 5,
    warmup_bars: int = 100,   # bars used for initial S/R detection before trading starts
) -> BacktestResult:
    """
    Walk-forward backtest for a single pair.

    If `df` is provided, uses it directly (useful for tests).
    Otherwise fetches `limit` candles from the exchange.

    Strategy:
    - For each bar after `warmup_bars`, compute S/R zones from all prior bars.
    - If no position open, check for BUY/SELL signal.
    - If position open, check if current bar's high/low hits TP or SL.
    """
    if df is None:
        df = fetch_ohlcv(pair, timeframe=timeframe, limit=limit)

    result = BacktestResult(pair=pair, initial_balance=initial_balance)
    balance = initial_balance
    result.equity_curve.append(balance)

    position: Optional[dict] = None  # {side, entry, amount, sl, tp, entry_time}

    for i in range(warmup_bars, len(df)):
        bar = df.iloc[i]
        ts = df.index[i]

        # --- Check existing position exit ---
        if position is not None:
            high = float(bar["high"])
            low = float(bar["low"])

            hit_tp = (position["side"] == "buy" and high >= position["tp"]) or \
                     (position["side"] == "sell" and low <= position["tp"])
            hit_sl = (position["side"] == "buy" and low <= position["sl"]) or \
                     (position["side"] == "sell" and high >= position["sl"])

            exit_price: Optional[float] = None
            exit_reason = ""

            if hit_sl:
                exit_price = position["sl"]
                exit_reason = "SL"
            elif hit_tp:
                exit_price = position["tp"]
                exit_reason = "TP"

            if exit_price is not None:
                if position["side"] == "buy":
                    pnl = (exit_price - position["entry"]) * position["amount"]
                else:
                    pnl = (position["entry"] - exit_price) * position["amount"]

                balance += pnl
                result.trades.append(Trade(
                    pair=pair,
                    side=position["side"],
                    entry=position["entry"],
                    exit=exit_price,
                    amount=position["amount"],
                    pnl=pnl,
                    entry_time=position["entry_time"],
                    exit_time=ts,
                    exit_reason=exit_reason,
                ))
                result.equity_curve.append(balance)
                position = None
                continue

        # --- Look for new entry ---
        if position is None:
            history = df.iloc[:i]
            zones = get_sr_zones(history, window=swing_window, n_clusters=n_clusters)
            signal = evaluate_pair(
                history,
                zones,
                threshold_pct=sr_threshold_pct,
                stop_loss_pct=stop_loss_pct,
                take_profit_pct=take_profit_pct,
            )

            if signal.action in ("BUY", "SELL"):
                try:
                    qty = calculate_position_size(balance, risk_pct, signal.entry, signal.stop_loss)
                except ValueError:
                    continue

                position = {
                    "side": signal.action.lower(),
                    "entry": signal.entry,
                    "amount": qty,
                    "sl": signal.stop_loss,
                    "tp": signal.take_profit,
                    "entry_time": ts,
                }

        result.equity_curve.append(balance)

    # Close any open position at last bar's close
    if position is not None:
        last_close = float(df.iloc[-1]["close"])
        if position["side"] == "buy":
            pnl = (last_close - position["entry"]) * position["amount"]
        else:
            pnl = (position["entry"] - last_close) * position["amount"]
        balance += pnl
        result.trades.append(Trade(
            pair=pair,
            side=position["side"],
            entry=position["entry"],
            exit=last_close,
            amount=position["amount"],
            pnl=pnl,
            entry_time=position["entry_time"],
            exit_time=df.index[-1],
            exit_reason="END",
        ))
        result.equity_curve.append(balance)

    logger.info("Backtest %s complete — %s", pair, result.summary())
    return result
