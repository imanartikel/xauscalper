"""
Futures-aware walk-forward backtest engine (Binance USDM).

Differences from engine.py
---------------------------
1. Leverage  — position notional = qty × entry; margin = notional / leverage.
               Sizing still risks `risk_pct`% of balance per trade, but the
               leveraged quantity amplifies both gains and losses.

2. Cross margin liquidation price — entire wallet balance backs each position.
   Formula (Binance USDM cross margin, single position):

       LONG : liq = entry - (wallet_balance - notional × mmr) / qty
       SHORT: liq = entry + (wallet_balance - notional × mmr) / qty

   Where mmr = maintenance margin rate (0.4% default, Tier-1 on Binance).

3. Liquidation check — added as a third exit condition per bar, checked
   BEFORE SL/TP. If bar_low ≤ liq for a LONG (or bar_high ≥ liq for a SHORT),
   the position is closed at liq_price with the remaining balance floored at 0.

4. Futures data — fetched from Binance USDM via ccxt defaultType='future'.
   Symbols are identical (ETH/USDT) but funding rate, volume, and price
   discovery may differ slightly from spot.

5. Fees — futures taker fee is 0.04% (4 bps) vs spot ~0.1% (10 bps).
   Slippage default is 4 bps to match.

Margin model
------------
Cross margin: the whole wallet_balance backs every open position.
This means the liquidation buffer is the entire account, not just the trade's
allocated margin — liq prices are therefore MUCH further from entry than
isolated margin would give.

Example with $50 balance, 5× leverage, ETH at $3,000, 2% SL:
    risk_amount = $50 × 1% = $0.50
    sl_dist     = $3,000 × 0.02 = $60
    qty_spot    = $0.50 / $60 = 0.00833 ETH
    qty_futures = 0.00833 × 5 = 0.04167 ETH   (leverage scales qty)
    notional    = 0.04167 × $3,000 = $125
    margin_used = $125 / 5 = $25
    maint_margin= $125 × 0.004 = $0.50
    liq (LONG)  = $3,000 - ($50 - $0.50) / 0.04167 ≈ $3,000 - $1,188 = $1,812

The liq is ~40% below entry with 5× cross — very unlikely to hit on a
reasonable trade, but it will surface if balance erodes through losses.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

import ccxt
import pandas as pd

from core.levels import get_sr_zones
from core.signals import Signal, evaluate_pair, risk_reward

log = logging.getLogger(__name__)

# Binance USDM maintenance margin rate for Tier-1 (notional < $50k)
_DEFAULT_MMR        = 0.004   # 0.4 %
_FUTURES_SLIP_BPS   = 4.0     # 0.04% taker fee
_FUTURES_TIMEFRAME  = "1h"
_FUTURES_LIMIT      = 1000


# ─────────────────────────────────────────────────────────────────────────────
# Data types
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class FuturesTrade:
    pair:          str
    side:          str            # 'BUY' | 'SELL'
    entry_time:    datetime
    exit_time:     datetime
    entry:         float
    exit_price:    float
    sl:            float
    tp:            float
    liq_price:     float          # cross-margin liquidation price at entry
    amount:        float          # base-asset units (leveraged)
    notional:      float          # entry × amount
    margin_used:   float          # notional / leverage
    pnl:           float          # in USDT (leveraged)
    pnl_pct:       float          # % of margin_used
    exit_reason:   str            # 'TP' | 'SL' | 'LIQ' | 'END'
    liquidated:    bool
    rr:            Optional[float]


@dataclass
class FuturesResult:
    pair:            str
    initial_balance: float
    leverage:        int
    trades:          list[FuturesTrade] = field(default_factory=list)
    equity_curve:    list[float]        = field(default_factory=list)

    # ── Derived stats ─────────────────────────────────────────────────────────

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
        return sum(1 for t in self.trades if t.pnl > 0) / len(self.trades) * 100

    @property
    def liquidation_count(self) -> int:
        return sum(1 for t in self.trades if t.liquidated)

    @property
    def profit_factor(self) -> float:
        wins  = sum(t.pnl for t in self.trades if t.pnl > 0)
        losses= abs(sum(t.pnl for t in self.trades if t.pnl < 0))
        return round(wins / losses, 3) if losses else float("inf")

    @property
    def max_drawdown_pct(self) -> float:
        if not self.equity_curve:
            return 0.0
        peak, max_dd = self.equity_curve[0], 0.0
        for v in self.equity_curve:
            peak   = max(peak, v)
            max_dd = max(max_dd, (peak - v) / peak * 100)
        return max_dd

    @property
    def expectancy(self) -> float:
        if not self.trades:
            return 0.0
        return sum(t.pnl for t in self.trades) / len(self.trades)

    def summary(self) -> dict:
        return {
            "pair":              self.pair,
            "leverage":          f"{self.leverage}x",
            "initial_balance":   round(self.initial_balance, 2),
            "final_balance":     round(self.final_balance, 4),
            "total_return_pct":  round(self.total_return_pct, 2),
            "total_trades":      self.total_trades,
            "win_rate_pct":      round(self.win_rate, 1),
            "profit_factor":     self.profit_factor,
            "expectancy_usdt":   round(self.expectancy, 4),
            "max_drawdown_pct":  round(self.max_drawdown_pct, 2),
            "liquidations":      self.liquidation_count,
        }

    def trades_df(self) -> pd.DataFrame:
        if not self.trades:
            return pd.DataFrame()
        return pd.DataFrame([t.__dict__ for t in self.trades])


# ─────────────────────────────────────────────────────────────────────────────
# Liquidation price (cross margin)
# ─────────────────────────────────────────────────────────────────────────────

def calc_liquidation_price(
    side:           str,
    entry:          float,
    qty:            float,
    wallet_balance: float,
    mmr:            float = _DEFAULT_MMR,
) -> float:
    """
    Cross-margin liquidation price for a single open position.

    Derivation
    ----------
    Liquidation triggers when:
        wallet_balance + unrealised_pnl = maintenance_margin

    For LONG (unrealised_pnl = (liq - entry) × qty):
        wallet_balance + (liq - entry) × qty = entry × qty × mmr
        liq = entry - (wallet_balance - entry × qty × mmr) / qty

    For SHORT (unrealised_pnl = (entry - liq) × qty):
        wallet_balance - (liq - entry) × qty = entry × qty × mmr
        liq = entry + (wallet_balance - entry × qty × mmr) / qty

    Parameters
    ----------
    wallet_balance : Total account balance at time of entry (cross margin uses
                     the full balance as collateral, not just the trade margin).
    mmr            : Maintenance margin rate. Binance USDM Tier-1 = 0.4%.
    """
    maint_margin = entry * qty * mmr
    buffer       = wallet_balance - maint_margin

    if side == "BUY":
        liq = entry - buffer / qty
    else:
        liq = entry + buffer / qty

    return round(liq, 6)


# ─────────────────────────────────────────────────────────────────────────────
# Data fetching (Binance USDM futures)
# ─────────────────────────────────────────────────────────────────────────────

def fetch_futures_ohlcv(
    pair:      str,
    timeframe: str = _FUTURES_TIMEFRAME,
    limit:     int = _FUTURES_LIMIT,
) -> pd.DataFrame:
    """
    Fetch OHLCV from Binance USDM futures (public endpoint — no API key needed).
    """
    ex = ccxt.binance({
        "enableRateLimit": True,
        "options": {"defaultType": "future"},
    })
    try:
        raw = ex.fetch_ohlcv(pair, timeframe=timeframe, limit=limit)
    except ccxt.BadSymbol:
        log.error("Pair %s not found on Binance USDM futures", pair)
        raise

    cols = ["timestamp", "open", "high", "low", "close", "volume"]
    df   = pd.DataFrame(raw, columns=cols)
    df["timestamp"] = pd.to_datetime(df["timestamp"], unit="ms", utc=True)
    df.set_index("timestamp", inplace=True)
    df = df.astype(float)
    log.info("Fetched %d candles  %s [%s] futures", len(df), pair, timeframe)
    return df


# ─────────────────────────────────────────────────────────────────────────────
# Futures backtest engine
# ─────────────────────────────────────────────────────────────────────────────

def run_futures(
    pair:            str,
    df:              pd.DataFrame,
    cfg:             dict,
    initial_balance: float = 50.0,
    leverage:        int   = 5,
    mmr:             float = _DEFAULT_MMR,
    slippage_bps:    float = _FUTURES_SLIP_BPS,
    zone_refresh:    int   = 24,   # recompute S/R zones every N bars (24 = once/day on 1h)
) -> FuturesResult:
    """
    Walk-forward futures backtest with leverage and liquidation tracking.

    Key differences vs spot engine.run()
    -------------------------------------
    - qty is scaled by leverage (same risk amount, larger notional)
    - Liquidation price calculated per trade using cross-margin formula
    - Liquidation checked first on each bar (before SL/TP)
    - PnL is amplified by leverage via the larger qty
    - Balance floored at 0 on liquidation (no negative balance)

    Performance
    -----------
    zone_refresh controls how often S/R zones are recomputed. Default 24 means
    zones update once every 24 bars (once per day on 1h data). Zones are stable
    enough that daily refresh is indistinguishable from bar-by-bar in backtests
    but runs ~24x faster.
    """
    window        = int(cfg.get("swing_window",      5))
    n_clusters    = int(cfg.get("n_clusters",        4))
    threshold_pct = float(cfg.get("sr_threshold_pct",  0.5))
    sl_pct        = float(cfg.get("stop_loss_pct",     2.0))
    tp_pct        = float(cfg.get("take_profit_pct",   4.0))
    risk_pct      = float(cfg.get("risk_per_trade_pct", 1.0))
    market_bias   = str(cfg.get("market_bias", "both"))
    warmup        = max(2 * window + 1, 30)
    slip_mult     = slippage_bps / 10_000

    result  = FuturesResult(pair=pair, initial_balance=initial_balance, leverage=leverage)
    balance = initial_balance
    result.equity_curve.append(balance)

    position: Optional[dict] = None

    if len(df) < warmup + 1:
        log.warning("%s  only %d candles — need > %d", pair, len(df), warmup)
        return result

    log.info("%s  futures backtest  candles=%d  leverage=%dx  balance=$%.2f  bias=%s",
             pair, len(df), leverage, initial_balance, market_bias)

    # Zone cache — recomputed every zone_refresh bars, not every bar
    _cached_zones: list = []
    _zones_last_bar: int = -zone_refresh  # force compute on first bar

    for i in range(warmup, len(df)):
        bar       = df.iloc[i]
        bar_high  = float(bar["high"])
        bar_low   = float(bar["low"])
        bar_close = float(bar["close"])
        bar_time  = df.index[i]

        # ── Check open position exit (LIQ → SL → TP priority) ────────────────
        if position is not None:
            exit_price, exit_reason = _check_futures_exit(
                position, bar_high, bar_low, bar_close
            )

            if exit_price is not None:
                if exit_reason == "LIQ":
                    # Liquidation: lose entire remaining balance
                    pnl     = -balance
                    pnl_pct = -100.0
                    balance = 0.0
                else:
                    slip_adverse = (exit_reason == "SL")
                    exit_price   = _apply_slip(exit_price, position["side"], slip_mult, slip_adverse)
                    pnl          = _calc_pnl(position, exit_price)
                    pnl_pct      = pnl / (position["margin_used"]) * 100
                    balance      = max(balance + pnl, 0.0)

                result.trades.append(FuturesTrade(
                    pair        = pair,
                    side        = position["side"],
                    entry_time  = position["entry_time"],
                    exit_time   = bar_time,
                    entry       = position["entry"],
                    exit_price  = exit_price,
                    sl          = position["sl"],
                    tp          = position["tp"],
                    liq_price   = position["liq_price"],
                    amount      = position["amount"],
                    notional    = position["notional"],
                    margin_used = position["margin_used"],
                    pnl         = round(pnl, 6),
                    pnl_pct     = round(pnl_pct, 4),
                    exit_reason = exit_reason,
                    liquidated  = (exit_reason == "LIQ"),
                    rr          = risk_reward(position["signal"]),
                ))
                result.equity_curve.append(balance)
                position = None

                if balance <= 0:
                    log.warning("%s  account wiped at %s", pair, bar_time)
                    break

        # ── Look for new entry when flat ──────────────────────────────────────
        if position is None and balance > 0:
            # Refresh zone cache every zone_refresh bars (not every bar)
            if (i - _zones_last_bar) >= zone_refresh:
                history        = df.iloc[:i]
                _cached_zones  = get_sr_zones(history, window=window, n_clusters=n_clusters)
                _zones_last_bar = i

            history = df.iloc[:i]
            signal  = evaluate_pair(
                history, _cached_zones,
                threshold_pct   = threshold_pct,
                stop_loss_pct   = sl_pct,
                take_profit_pct = tp_pct,
                market_bias     = market_bias,
            )

            if signal.action in ("BUY", "SELL"):
                qty, notional, margin = _size_futures(balance, risk_pct, leverage, signal)

                if qty > 0 and margin <= balance:
                    fill = _apply_slip(signal.entry, signal.action, slip_mult, adverse=True)
                    liq  = calc_liquidation_price(signal.action, fill, qty, balance, mmr)

                    position = {
                        "side":       signal.action,
                        "entry":      fill,
                        "amount":     qty,
                        "notional":   notional,
                        "margin_used":margin,
                        "sl":         signal.stop_loss,
                        "tp":         signal.take_profit,
                        "liq_price":  liq,
                        "entry_time": bar_time,
                        "signal":     signal,
                    }
                    log.debug(
                        "%s  ENTER %s  entry=%.4f  sl=%.4f  tp=%.4f  liq=%.4f  qty=%.6f  margin=$%.4f",
                        pair, signal.action, fill, signal.stop_loss,
                        signal.take_profit, liq, qty, margin,
                    )

    # ── Close open position at end of data ────────────────────────────────────
    if position is not None:
        final_close = float(df["close"].iloc[-1])
        pnl         = _calc_pnl(position, final_close)
        pnl_pct     = pnl / position["margin_used"] * 100
        balance     = max(balance + pnl, 0.0)

        result.trades.append(FuturesTrade(
            pair        = pair,
            side        = position["side"],
            entry_time  = position["entry_time"],
            exit_time   = df.index[-1],
            entry       = position["entry"],
            exit_price  = final_close,
            sl          = position["sl"],
            tp          = position["tp"],
            liq_price   = position["liq_price"],
            amount      = position["amount"],
            notional    = position["notional"],
            margin_used = position["margin_used"],
            pnl         = round(pnl, 6),
            pnl_pct     = round(pnl_pct, 4),
            exit_reason = "END",
            liquidated  = False,
            rr          = risk_reward(position["signal"]),
        ))
        result.equity_curve.append(balance)

    log.info("%s  futures backtest done  %s", pair, result.summary())
    return result


# ─────────────────────────────────────────────────────────────────────────────
# Private helpers
# ─────────────────────────────────────────────────────────────────────────────

def _check_futures_exit(
    position: dict,
    bar_high: float,
    bar_low:  float,
    bar_close: float,
) -> tuple[Optional[float], str]:
    """
    Exit priority: LIQ > SL > TP.

    Liquidation is checked first — if the bar range breaches liq_price, the
    position is wiped regardless of where SL/TP sit. On a bar that hits both
    SL and liq, liq wins (conservative).
    """
    side      = position["side"]
    sl        = position["sl"]
    tp        = position["tp"]
    liq       = position["liq_price"]

    if side == "BUY":
        hit_liq = bar_low  <= liq
        hit_sl  = bar_low  <= sl
        hit_tp  = bar_high >= tp
    else:
        hit_liq = bar_high >= liq
        hit_sl  = bar_high >= sl
        hit_tp  = bar_low  <= tp

    if hit_liq:
        return liq, "LIQ"
    if hit_sl:
        return sl, "SL"
    if hit_tp:
        return tp, "TP"
    return None, ""


def _size_futures(
    balance:  float,
    risk_pct: float,
    leverage: int,
    signal:   Signal,
) -> tuple[float, float, float]:
    """
    Calculate leveraged position size.

    Returns (qty, notional, margin_used).

    With leverage, the same risk_amount buys `leverage` times more notional:
        risk_amount = balance × risk_pct / 100
        sl_dist     = |entry - stop_loss|
        qty         = (risk_amount × leverage) / sl_dist
        notional    = qty × entry
        margin_used = notional / leverage  (= risk_amount, as expected)
    """
    sl_dist = abs(signal.entry - signal.stop_loss)
    if sl_dist == 0:
        return 0.0, 0.0, 0.0

    risk_amount = balance * (risk_pct / 100)
    qty         = (risk_amount * leverage) / sl_dist
    notional    = qty * signal.entry
    margin      = notional / leverage

    return qty, notional, margin


def _apply_slip(price: float, side: str, mult: float, adverse: bool) -> float:
    direction = 1 if (side == "BUY") == adverse else -1
    return round(price * (1 + direction * mult), 8)


def _calc_pnl(position: dict, exit_price: float) -> float:
    entry  = position["entry"]
    amount = position["amount"]
    if position["side"] == "BUY":
        return round((exit_price - entry) * amount, 8)
    else:
        return round((entry - exit_price) * amount, 8)
