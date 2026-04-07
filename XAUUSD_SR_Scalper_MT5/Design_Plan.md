# XAUUSD S/R Scalper EA Implementation Plan

The objective is to set up a robust, optimized version of the provided XAUUSD Support/Resistance Scalper EA. The original code is well-structured but has some performance bottlenecks (indicator handle management) and can be improved for better reliability (lot size normalization).

## Research Findings & Analysis

1.  **Indicator Performance**: The current `IsATRSufficient` function creates a new `iATR` handle and releases it on every single tick. This causes high CPU usage and memory churn. Indicator handles should be initialized once in `OnInit`.
2.  **Lot Size Logic**: While the budget-based lot calculation is correct, the volume normalization should strictly follow the broker's `SYMBOL_VOLUME_STEP` and `SYMBOL_VOLUME_MIN/MAX`.
3.  **State Management**: Global variables like `tp1Hit` and `originalLots` will reset if the EA is reloaded or the terminal restarts. For a live trading environment, it is better to derive this state from the existing position attributes (e.g., volume vs. initial volume) or use `GlobalVariableSet`.
4.  **Filling Mode**: Using a hardcoded `ORDER_FILLING_IOC` can fail on some brokers (especially ECN or STP accounts that might only support `FOK` or `RETURN`). A dynamic filling mode detector is recommended.
5.  **Multi-Timeframe sync**: The S/R detection uses `PERIOD_M30` while entries use `PERIOD_M5`. This is a classic "Big Picture/Small Entry" approach, which is good.

## Proposed Changes

### Core Logic & Setup
#### [NEW] [XAUUSD_SR_Scalper.mq5](file:///C:/Users/62812/.gemini/antigravity/scratch/XAUUSD_SR_Scalper.mq5)
This will be the main file incorporating the original logic with the following refactored sections:

1.  **Indicator Handle Optimization**:
    - Add `int atrHandle` as a global variable.
    - Initialize `atrHandle = iATR(_Symbol, PERIOD_M5, InpATRPeriod)` in `OnInit`.
    - Release in `OnDeinit`.
2.  **Refined Volume Normalization**:
    - Implement a `NormalizeVolume` helper function that uses `SYMBOL_VOLUME_STEP`.
3.  **Dynamic Filling Mode**:
    - Add a function to check `SYMBOL_FILLING_MODE` and set the `CTrade` type accordingly.
4.  **Robust State Detection**:
    - Modify `ManageOpenPosition` to detect if partial closes have already occurred by comparing current position volume to the expected volume after TP1/TP2.

### Safety & Logging
- Improve `Print` statements with clearer timestamps and trade context.
- Add error handling for `trade.Buy()` and `trade.Sell()` calls.

## User Review Required

> [!IMPORTANT]
> **Filling Mode**: Many XAUUSD brokers have specific requirements for filling modes (IOC vs FOK). I will add a dynamic checker, but you should verify this with your broker's "Specification" tab if the EA fails to open trades.

> [!NOTE]
> **State Persistence**: Currently, if you restart MT5 while a trade is open, the EA will "forget" that it hit TP1 if it hasn't reached it again. Would you like me to implement a more permanent state tracker (using Terminal Global Variables)?

## Open Questions

1.  Should I add a "Maximum Spread" filter? Gold spreads can widen significantly during news.
2.  Do you want the S/R lookback to be configurable per timeframe, or is M30 hardcoded as your preference?

## Verification Plan

### Automated Tests
- Syntax verification (I will check for common MQL5 errors).
- Functional logic check: ensuring partial TP logic handles volume steps correctly.

### Manual Verification
- The user should test this on a **Demo Account** first to verify the S/R detection matches their expectations on the chart.
