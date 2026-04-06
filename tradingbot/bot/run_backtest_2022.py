"""
Bear Market 2022 — Full SHORT Futures Backtest
===============================================
Pairs  : NEAR/USDT, LINK/USDT, XRP/USDT  (HBAR excluded — slim USDM history)
Period : 2022-01-01 → 2022-12-31
Mode   : Futures (Binance USDM), SHORT only, 5× leverage, cross margin
Output : Terminal (rich summary table + per-trade details)

Run from the bot/ directory:
    python run_backtest_2022.py

or from anywhere:
    python bot/run_backtest_2022.py
"""

import logging
import sys
from pathlib import Path

# ── Path setup ────────────────────────────────────────────────────────────────
_BOT_DIR = Path(__file__).parent
sys.path.insert(0, str(_BOT_DIR))

# ── Internal imports ──────────────────────────────────────────────────────────
from backtest.engine import fetch_range
from backtest.futures_engine import run_futures, FuturesResult

# ── Logging — INFO to terminal, no file ───────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────────────────────────────

START_DATE = "2022-01-01"
END_DATE   = "2022-12-31"
TIMEFRAME  = "1h"

# Pairs to test — HBAR skipped (limited USDM perpetual history in 2022)
PAIRS = [
    "NEAR/USDT",
    "LINK/USDT",
    "XRP/USDT",
]

# Futures backtest config — mirrors config/pairs.yaml global
CFG = {
    "swing_window":       5,
    "n_clusters":         4,
    "sr_threshold_pct":   0.5,
    "stop_loss_pct":      3.5,
    "take_profit_pct":    7.0,
    "risk_per_trade_pct": 1.0,
    "market_bias":        "short",   # ← FULL SHORT only
}

INITIAL_BALANCE = 50.0   # USDT
LEVERAGE        = 5      # 5× cross margin


# ─────────────────────────────────────────────────────────────────────────────
# Helpers
# ─────────────────────────────────────────────────────────────────────────────

SEP  = "-" * 70
SEP2 = "=" * 70


def _print_summary(result: FuturesResult) -> None:
    s = result.summary()
    pair_label = f"  {s['pair']}  "
    print(f"\n{'=' * 70}")
    print(f"{pair_label:^70}")
    print(f"{'=' * 70}")
    print(f"  Leverage          : {s['leverage']}")
    print(f"  Initial Balance   : ${s['initial_balance']:.2f}")
    print(f"  Final Balance     : ${s['final_balance']:.4f}")
    print(f"  Total Return      : {s['total_return_pct']:+.2f}%")
    print(f"  Total Trades      : {s['total_trades']}")
    print(f"  Win Rate          : {s['win_rate_pct']:.1f}%")
    print(f"  Profit Factor     : {s['profit_factor']}")
    print(f"  Expectancy        : ${s['expectancy_usdt']:.4f} / trade")
    print(f"  Max Drawdown      : {s['max_drawdown_pct']:.2f}%")
    print(f"  Liquidations      : {s['liquidations']}")


def _print_trades(result: FuturesResult) -> None:
    df = result.trades_df()
    if df.empty:
        print("  (no trades)")
        return

    cols = ["entry_time", "exit_time", "side", "entry", "exit_price",
            "sl", "tp", "pnl", "exit_reason", "liquidated"]
    df_show = df[cols].copy()
    df_show["entry_time"] = df_show["entry_time"].astype(str).str[:16]
    df_show["exit_time"]  = df_show["exit_time"].astype(str).str[:16]
    for col in ["entry", "exit_price", "sl", "tp"]:
        df_show[col] = df_show[col].map(lambda x: f"{x:.4f}")
    df_show["pnl"] = df_show["pnl"].map(lambda x: f"{x:+.4f}")

    print()
    print(df_show.to_string(index=True))
    print()


def _print_comparison(results: dict[str, FuturesResult]) -> None:
    print(f"\n{SEP2}")
    print(f"{'  BEAR MARKET 2022 - FULL SHORT FUTURES - COMPARISON  ':^70}")
    print(f"{SEP2}")
    hdr = f"{'Pair':<14} {'Trades':>7} {'Return%':>9} {'WR%':>6} {'PF':>7} {'MaxDD%':>8} {'Liq':>5}"
    print(hdr)
    print(SEP)
    for pair, r in results.items():
        s = r.summary()
        ret_str = f"{s['total_return_pct']:+.2f}%"
        print(
            f"{pair:<14} {s['total_trades']:>7} {ret_str:>9} "
            f"{s['win_rate_pct']:>5.1f}% {s['profit_factor']:>7} "
            f"{s['max_drawdown_pct']:>7.2f}% {s['liquidations']:>5}"
        )
    print(SEP2)


# ─────────────────────────────────────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────────────────────────────────────

def main() -> None:
    results: dict[str, FuturesResult] = {}

    for pair in PAIRS:
        print(f"\n{SEP}")
        print(f"  Fetching {pair}  [{START_DATE} → {END_DATE}]  {TIMEFRAME}")
        print(SEP)

        # ── Fetch historical data ─────────────────────────────────────────────
        try:
            df = fetch_range(
                pair      = pair,
                start     = START_DATE,
                end       = END_DATE,
                timeframe = TIMEFRAME,
                market    = "future",
            )
        except Exception as exc:
            log.error("  %s  SKIPPED — fetch error: %s", pair, exc)
            continue

        if df.empty:
            log.warning("  %s  SKIPPED — no data returned", pair)
            continue

        log.info("  %s  %d candles  %s → %s",
                 pair, len(df), df.index[0].date(), df.index[-1].date())

        # ── Run futures backtest ──────────────────────────────────────────────
        result = run_futures(
            pair            = pair,
            df              = df,
            cfg             = CFG,
            initial_balance = INITIAL_BALANCE,
            leverage        = LEVERAGE,
        )

        results[pair] = result

        # ── Per-pair output ───────────────────────────────────────────────────
        _print_summary(result)
        print(f"\n  --- Trade Log ({result.total_trades} trades) ---")
        _print_trades(result)

    # ── Cross-pair comparison ─────────────────────────────────────────────────
    if results:
        _print_comparison(results)
    else:
        print("\n[!] No results — all pairs skipped.")


if __name__ == "__main__":
    main()
