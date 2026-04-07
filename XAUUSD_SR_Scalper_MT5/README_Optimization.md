# Walkthrough: XAUUSD SR Scalper EA Optimization

I have completed the optimization of the **XAUUSD SR Scalper EA**. The code is now more robust, performant, and ready for deployment on a MetaTrader 5 demo account.

## Key Improvements

### 1. Performance Optimization
Instead of creating and releasing indicator handles on every tick, the EA now initializes the **ATR handle** once during `OnInit` and releases it in `OnDeinit`. This significantly reduces CPU overhead.

### 2. Broker Compatibility
- **Dynamic Filling Mode**: Added `GetFillingMode()` to automatically detect whether your broker requires `FOK`, `IOC`, or `RETURN` filling modes.
- **Robust Volume Normalization**: Implemented `NormalizeVolume()` which strictly respects your broker's `SYMBOL_VOLUME_STEP`, `SYMBOL_VOLUME_MIN`, and `SYMBOL_VOLUME_MAX`.

### 3. State Persistence (Restart Safety)
Modified the position management logic to be "restart aware":
- If the EA is reloaded while a trade is open, it checks the current **Stop Loss** level.
- If the SL is already at or beyond breakeven, it correctly identifies that **TP1** was already hit, preventing the EA from trying to close another partial lot of the same position.

### 4. Added Safety Filters
- **Spread Filter**: Added `InpMaxSpreadPips` to prevent entries during high-volatility news events when spreads widen.
- **Improved Breakeven**: The breakeven move now sets the SL to **Entry + 2 pips** to cover commissions/swap.

## Finalized Code

The source code is available here:
[XAUUSD_SR_Scalper.mq5](file:///C:/Users/62812/.gemini/antigravity/scratch/XAUUSD_SR_Scalper.mq5)

## How to Deploy
1. Copy the code from the file above.
2. Open your MT5 MetaEditor.
3. Create a new Expert Advisor and paste the code.
4. Compile (F7) and ensure there are 0 errors.
5. Attach to an **XAUUSD M5** chart.

> [!WARNING]
> **Always test on a Demo Account first.** While the logic is robust, trading Gold (XAUUSD) involves high volatility. Ensure the SL and TP levels match your risk appetite.

> [!TIP]
> The EA detects S/R levels on the **M30** timeframe but executes entries on the **M5** timeframe. This multi-timeframe approach helps filter out noise.
