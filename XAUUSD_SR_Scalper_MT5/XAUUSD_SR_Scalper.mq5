//+------------------------------------------------------------------+
//|                                          XAUUSD_SR_Scalper.mq5  |
//|                                         S/R Scalper for XAUUSD  |
//|                             Partial TP + Breakeven + Signal SL  |
//|                             + Telegram Notifications v1.20      |
//+------------------------------------------------------------------+
#property copyright "imanartikel"
#property version   "1.20"
#property strict

#include <Trade\Trade.mqh>
#include <Trade\PositionInfo.mqh>

//--- Input Parameters
input group "=== SYMBOL & RISK ==="
input double   InpRiskPercent     = 1.0;       // Risk per trade (% of balance)
input int      InpHardSLPips      = 20;        // Hard Stop Loss (pips)
input int      InpMagicNumber     = 20250407;  // Magic Number
input int      InpMaxSpreadPips   = 5;         // Max spread for entry (pips)

input group "=== PARTIAL TP LEVELS (pips) ==="
input int      InpTP1Pips         = 25;        // TP1 pips
input int      InpTP2Pips         = 45;        // TP2 pips
input int      InpTP3Pips         = 70;        // TP3 pips
input double   InpTP1ClosePct     = 0.30;      // TP1 close % (0.30 = 30%)
input double   InpTP2ClosePct     = 0.40;      // TP2 close % (0.40 = 40%)

input group "=== SESSION FILTER (Broker Time) ==="
input int      InpSessionStart    = 8;         // Session start hour
input int      InpSessionEnd      = 20;        // Session end hour

input group "=== FILTERS ==="
input int      InpATRPeriod       = 14;        // ATR Period (M5)
input double   InpATRMinThreshold = 0.5;       // Min ATR threshold (skip if below)
input int      InpCooldownMinutes = 30;        // Cooldown after trade close (minutes)
input int      InpSRLookback      = 20;        // S/R swing lookback candles (M30)
input double   InpSRTolerance     = 0.3;       // S/R touch tolerance (pips)

input group "=== SAFETY ==="
input double   InpMaxDailyLossPct = 3.0;       // Max daily loss % before EA stops
input int      InpTrailPips       = 10;        // Trailing stop pips (after TP1)

input group "=== TELEGRAM NOTIFICATIONS ==="
input string   InpTelegramToken   = "8696363714:AAFgZECObY9vnL93iygBHQyeAJR5YtF0BjI"; // Bot Token
input string   InpTelegramChatID  = "208131918"; // Chat ID
input bool     InpTelegramEnabled = true;      // Enable Telegram notifications

input group "=== VPS SERVER (P&L Tracker) ==="
input string   InpServerURL       = "";        // URL Flask VPS (contoh: http://1.2.3.4:5055/trade)
input bool     InpServerEnabled   = false;     // Enable kirim data ke VPS

//--- Global Variables
CTrade         trade;
CPositionInfo  posInfo;

int            hATR               = INVALID_HANDLE;
datetime       lastTradeCloseTime = 0;
double         dailyStartBalance  = 0;
datetime       lastDailyReset     = 0;
bool           tp1Hit             = false;
bool           tp2Hit             = false;
double         initialLots        = 0;

// Point multiplier for XAU (pips)
double         pipSize            = 0.1; // XAU 1 pip = 0.1 price units

//+------------------------------------------------------------------+
//| Send Trade Data to Ubuntu Flask Server                            |
//+------------------------------------------------------------------+
void NotifyServer(string event_name, string direction = "",
                  double lots = 0, double entry_price = 0, double close_price = 0,
                  double sl = 0, double tp = 0, double profit = 0)
{
   if(!InpServerEnabled || InpServerURL == "") return;

   double balance = AccountInfoDouble(ACCOUNT_BALANCE);
   double equity  = AccountInfoDouble(ACCOUNT_EQUITY);
   string ts      = TimeToString(TimeCurrent(), TIME_DATE | TIME_MINUTES | TIME_SECONDS);
   StringReplace(ts, ".", "-"); // format: 2025-04-07 10:00:00

   string params =
      "event="        + event_name +
      "&direction="   + direction +
      "&symbol="      + _Symbol +
      "&lots="        + DoubleToString(lots, 2) +
      "&entry_price=" + DoubleToString(entry_price, _Digits) +
      "&close_price=" + DoubleToString(close_price, _Digits) +
      "&sl="          + DoubleToString(sl, _Digits) +
      "&tp="          + DoubleToString(tp, _Digits) +
      "&profit="      + DoubleToString(profit, 2) +
      "&balance="     + DoubleToString(balance, 2) +
      "&equity="      + DoubleToString(equity, 2) +
      "&timestamp="   + ts;

   char   data[];
   char   result[];
   string headers = "Content-Type: application/x-www-form-urlencoded\r\n";
   string response_headers;
   StringToCharArray(params, data, 0, StringLen(params));

   int res = WebRequest("POST", InpServerURL, headers, 5000, data, result, response_headers);
   if(res == -1)
      Print("[Server] WebRequest Error: ", GetLastError(), " - Pastikan URL sudah diwhitelist di MT5");
}

//+------------------------------------------------------------------+
//| Send Telegram Message via WebRequest                              |
//+------------------------------------------------------------------+
void SendTelegram(string message)
{
   if(!InpTelegramEnabled) return;
   if(InpTelegramChatID == "" || InpTelegramToken == "") return;

   string url = "https://api.telegram.org/bot" + InpTelegramToken + "/sendMessage";
   string params = "chat_id=" + InpTelegramChatID + "&text=" + message + "&parse_mode=HTML";

   char   data[];
   char   result[];
   string headers = "Content-Type: application/x-www-form-urlencoded\r\n";
   string response_headers;

   StringToCharArray(params, data, 0, StringLen(params));

   int res = WebRequest("POST", url, headers, 5000, data, result, response_headers);
   if(res == -1)
      Print("[Telegram] WebRequest Error: ", GetLastError(), " - Pastikan URL sudah diwhitelist di Tools > Options > Expert Advisors");
}

//+------------------------------------------------------------------+
//| Build Telegram Signal Message                                     |
//+------------------------------------------------------------------+
string BuildEntryMessage(string direction, double lots, double entryPrice, double sl, double tp)
{
   double balance = AccountInfoDouble(ACCOUNT_BALANCE);
   double equity  = AccountInfoDouble(ACCOUNT_EQUITY);

   string emoji   = (direction == "BUY") ? "🟢" : "🔴";
   string sr_zone = (direction == "BUY") ? "Support" : "Resistance";

   string msg = emoji + " <b>SIGNAL " + direction + " - XAUUSD</b>\n";
   msg += "━━━━━━━━━━━━━━━━\n";
   msg += "📍 Zone: " + sr_zone + "\n";
   msg += "💰 Entry: " + DoubleToString(entryPrice, _Digits) + "\n";
   msg += "🛑 Stop Loss: " + DoubleToString(sl, _Digits) + " (-" + IntegerToString(InpHardSLPips) + " pips)\n";
   msg += "🎯 TP1: " + DoubleToString(NormalizeDouble(entryPrice + (direction == "BUY" ? 1 : -1) * InpTP1Pips * pipSize, _Digits), _Digits) + " (+" + IntegerToString(InpTP1Pips) + " pips)\n";
   msg += "🎯 TP2: " + DoubleToString(NormalizeDouble(entryPrice + (direction == "BUY" ? 1 : -1) * InpTP2Pips * pipSize, _Digits), _Digits) + " (+" + IntegerToString(InpTP2Pips) + " pips)\n";
   msg += "🎯 TP3: " + DoubleToString(NormalizeDouble(entryPrice + (direction == "BUY" ? 1 : -1) * InpTP3Pips * pipSize, _Digits), _Digits) + " (+" + IntegerToString(InpTP3Pips) + " pips)\n";
   msg += "━━━━━━━━━━━━━━━━\n";
   msg += "📊 Lots: " + DoubleToString(lots, 2) + " | Risk: " + DoubleToString(InpRiskPercent, 1) + "%\n";
   msg += "💵 Balance: $" + DoubleToString(balance, 2) + "\n";
   msg += "⏰ " + TimeToString(TimeCurrent(), TIME_DATE | TIME_MINUTES);

   return msg;
}

//+------------------------------------------------------------------+
//| Expert initialization                                             |
//+------------------------------------------------------------------+
int OnInit()
{
   trade.SetExpertMagicNumber(InpMagicNumber);
   trade.SetDeviationInPoints(30);
   
   //--- Dynamic Filling Mode Detection
   ENUM_ORDER_TYPE_FILLING filling = GetFillingMode();
   trade.SetTypeFilling(filling);

   pipSize = SymbolInfoDouble(_Symbol, SYMBOL_POINT) * 10;
   dailyStartBalance = AccountInfoDouble(ACCOUNT_BALANCE);
   lastDailyReset = iTime(_Symbol, PERIOD_D1, 0);

   //--- Initialize ATR handle once
   hATR = iATR(_Symbol, PERIOD_M5, InpATRPeriod);
   if(hATR == INVALID_HANDLE)
   {
      Print("[ERROR] Failed to create ATR handle.");
      return(INIT_FAILED);
   }

   Print("=== XAUUSD S/R Scalper v1.20 Initialized ===");
   Print("Risk: ", InpRiskPercent, "% | Hard SL: ", InpHardSLPips, " pips");
   Print("TP1: ", InpTP1Pips, " | TP2: ", InpTP2Pips, " | TP3: ", InpTP3Pips);
   Print("Filling Mode: ", EnumToString(filling));
   Print("Telegram Enabled: ", InpTelegramEnabled ? "YES" : "NO");

   //--- Send startup notification
   if(InpTelegramEnabled && InpTelegramChatID != "")
   {
      string msg = "🤖 <b>XAUUSD SR Scalper AKTIF</b>\n";
      msg += "━━━━━━━━━━━━━━━━\n";
      msg += "✅ EA berhasil diinisialisasi\n";
      msg += "📊 Balance: $" + DoubleToString(AccountInfoDouble(ACCOUNT_BALANCE), 2) + "\n";
      msg += "⚡ Risk/Trade: " + DoubleToString(InpRiskPercent, 1) + "%\n";
      msg += "🛡 Max Daily Loss: " + DoubleToString(InpMaxDailyLossPct, 1) + "%\n";
      msg += "⏰ Session: " + IntegerToString(InpSessionStart) + ":00 - " + IntegerToString(InpSessionEnd) + ":00\n";
      msg += "━━━━━━━━━━━━━━━━\n";
      msg += "🕐 " + TimeToString(TimeCurrent(), TIME_DATE | TIME_MINUTES);
      SendTelegram(msg);
   }

   return(INIT_SUCCEEDED);
}

//+------------------------------------------------------------------+
//| Expert deinitialization                                           |
//+------------------------------------------------------------------+
void OnDeinit(const int reason)
{
   if(hATR != INVALID_HANDLE) IndicatorRelease(hATR);

   if(InpTelegramEnabled && InpTelegramChatID != "")
   {
      string msg = "⛔ <b>XAUUSD SR Scalper BERHENTI</b>\n";
      msg += "Reason code: " + IntegerToString(reason) + "\n";
      msg += "Balance: $" + DoubleToString(AccountInfoDouble(ACCOUNT_BALANCE), 2) + "\n";
      msg += "🕐 " + TimeToString(TimeCurrent(), TIME_DATE | TIME_MINUTES);
      SendTelegram(msg);
   }

   Print("=== EA Stopped. Reason: ", reason, " ===");
}

//+------------------------------------------------------------------+
//| Main tick function                                                |
//+------------------------------------------------------------------+
void OnTick()
{
   ResetDailyBalance();

   if(IsDailyLossExceeded()) return;

   //--- Check for open position and determine state
   if(HasOpenPosition())
   {
      ManageOpenPosition();
      return;
   }

   //--- Clean state when no position
   tp1Hit = false;
   tp2Hit = false;
   initialLots = 0;

   //--- Entry Filters
   if(!IsInSession()) return;
   if(!IsCooldownOver()) return;
   
   //--- Spread filter
   double spread = (SymbolInfoDouble(_Symbol, SYMBOL_ASK) - SymbolInfoDouble(_Symbol, SYMBOL_BID)) / pipSize;
   if(spread > InpMaxSpreadPips) return;

   if(!IsATRSufficient()) return;

   CheckForEntry();
}

//+------------------------------------------------------------------+
//| Entry Signal Logic                                                |
//+------------------------------------------------------------------+
void CheckForEntry()
{
   double srSupport = 0, srResistance = 0;
   DetectSRLevels(srSupport, srResistance);

   if(srSupport == 0 && srResistance == 0) return;

   double bid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   double ask = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double tolerance = InpSRTolerance * pipSize;

   //--- BUY at support
   if(srSupport > 0 && MathAbs(ask - srSupport) <= tolerance)
   {
      if(IsBullishRejection())
      {
         double sl   = NormalizeDouble(ask - InpHardSLPips * pipSize, _Digits);
         double tp   = NormalizeDouble(ask + InpTP3Pips * pipSize, _Digits);
         double lots = CalculateLotSize(InpHardSLPips * pipSize);

         if(lots > 0 && trade.Buy(lots, _Symbol, ask, sl, tp, "SR_Scalper_BUY"))
         {
            Print("[ENTRY] BUY at support. Lots: ", lots);
            initialLots = lots;
            SendTelegram(BuildEntryMessage("BUY", lots, ask, sl, tp));
            NotifyServer("ENTRY", "BUY", lots, ask, 0, sl, tp, 0);
         }
      }
   }

   //--- SELL at resistance
   if(srResistance > 0 && MathAbs(bid - srResistance) <= tolerance)
   {
      if(IsBearishRejection())
      {
         double sl   = NormalizeDouble(bid + InpHardSLPips * pipSize, _Digits);
         double tp   = NormalizeDouble(bid - InpTP3Pips * pipSize, _Digits);
         double lots = CalculateLotSize(InpHardSLPips * pipSize);

         if(lots > 0 && trade.Sell(lots, _Symbol, bid, sl, tp, "SR_Scalper_SELL"))
         {
            Print("[ENTRY] SELL at resistance. Lots: ", lots);
            initialLots = lots;
            SendTelegram(BuildEntryMessage("SELL", lots, bid, sl, tp));
            NotifyServer("ENTRY", "SELL", lots, bid, 0, sl, tp, 0);
         }
      }
   }
}

//+------------------------------------------------------------------+
//| Position Management (Partial TP, BE, Trailing)                   |
//+------------------------------------------------------------------+
void ManageOpenPosition()
{
   if(!posInfo.Select(_Symbol) || posInfo.Magic() != InpMagicNumber) return;

   double openPrice  = posInfo.PriceOpen();
   double currentBid = SymbolInfoDouble(_Symbol, SYMBOL_BID);
   double currentAsk = SymbolInfoDouble(_Symbol, SYMBOL_ASK);
   double currentSL  = posInfo.StopLoss();
   double currentVol = posInfo.Volume();
   ENUM_POSITION_TYPE type = posInfo.PositionType();

   //--- Resolve initial lots/state if restarted
   if(initialLots == 0) 
   {
      initialLots = currentVol;
      if(type == POSITION_TYPE_BUY  && currentSL > openPrice) tp1Hit = true;
      if(type == POSITION_TYPE_SELL && currentSL < openPrice && currentSL > 0) tp1Hit = true;
   }

   double pips = (type == POSITION_TYPE_BUY) ? (currentBid - openPrice) / pipSize : (openPrice - currentAsk) / pipSize;

   //--- Persistent state detection: checking volume remaining
   double tp2TargetVol = NormalizeVolume(initialLots * (1.0 - InpTP1ClosePct - InpTP2ClosePct));

   if(!tp1Hit && pips >= InpTP1Pips)
   {
      double closeVol = NormalizeVolume(initialLots * InpTP1ClosePct);
      if(trade.PositionClosePartial(_Symbol, closeVol))
      {
         tp1Hit = true;
         double beSL = (type == POSITION_TYPE_BUY) ? openPrice + 2*pipSize : openPrice - 2*pipSize;
         trade.PositionModify(_Symbol, beSL, posInfo.TakeProfit());
         Print("[TP1] Hit. Moved to Breakeven (+2 pips).");

         string dir = (type == POSITION_TYPE_BUY) ? "BUY" : "SELL";
         string msg = "✅ <b>TP1 HIT - " + dir + " XAUUSD</b>\n";
         msg += "━━━━━━━━━━━━━━━━\n";
         msg += "📍 Partial Close: " + DoubleToString(closeVol, 2) + " lots (30%)\n";
         msg += "💰 TP1 Price: " + DoubleToString(currentBid, _Digits) + "\n";
         msg += "🔒 SL pindah ke Breakeven +" + IntegerToString(2) + " pips\n";
         msg += "📊 Sisa posisi: " + DoubleToString(currentVol - closeVol, 2) + " lots\n";
         msg += "💵 Equity: $" + DoubleToString(AccountInfoDouble(ACCOUNT_EQUITY), 2) + "\n";
         msg += "⏰ " + TimeToString(TimeCurrent(), TIME_DATE | TIME_MINUTES);
         SendTelegram(msg);
         NotifyServer("CLOSE_TP1", (type == POSITION_TYPE_BUY ? "BUY" : "SELL"),
                      closeVol, openPrice, currentBid, beSL, posInfo.TakeProfit(), 0);
      }
   }

   if(tp1Hit && !tp2Hit && currentVol > tp2TargetVol && pips >= InpTP2Pips)
   {
      double closeVol = NormalizeVolume(initialLots * InpTP2ClosePct);
      if(trade.PositionClosePartial(_Symbol, closeVol))
      {
         tp2Hit = true;
         Print("[TP2] Hit.");

         string dir = (type == POSITION_TYPE_BUY) ? "BUY" : "SELL";
         string msg = "✅✅ <b>TP2 HIT - " + dir + " XAUUSD</b>\n";
         msg += "━━━━━━━━━━━━━━━━\n";
         msg += "📍 Partial Close: " + DoubleToString(closeVol, 2) + " lots (40%)\n";
         msg += "💰 TP2 Price: " + DoubleToString(currentBid, _Digits) + "\n";
         msg += "🚀 Trailing stop aktif - mengejar TP3!\n";
         msg += "📊 Sisa posisi: " + DoubleToString(currentVol - closeVol, 2) + " lots\n";
         msg += "💵 Equity: $" + DoubleToString(AccountInfoDouble(ACCOUNT_EQUITY), 2) + "\n";
         msg += "⏰ " + TimeToString(TimeCurrent(), TIME_DATE | TIME_MINUTES);
         SendTelegram(msg);
         NotifyServer("CLOSE_TP2", (type == POSITION_TYPE_BUY ? "BUY" : "SELL"),
                      closeVol, openPrice, currentBid, currentSL, posInfo.TakeProfit(), 0);
      }
   }

   //--- Trailing Stop after TP1
   if(tp1Hit)
   {
      double trailDist = InpTrailPips * pipSize;
      if(type == POSITION_TYPE_BUY)
      {
         double newSL = NormalizeDouble(currentBid - trailDist, _Digits);
         if(newSL > currentSL + pipSize) trade.PositionModify(_Symbol, newSL, posInfo.TakeProfit());
      }
      else
      {
         double newSL = NormalizeDouble(currentAsk + trailDist, _Digits);
         if(newSL < currentSL - pipSize && currentSL > 0) trade.PositionModify(_Symbol, newSL, posInfo.TakeProfit());
      }
   }

   //--- Signal-based early close (before TP1)
   if(!tp1Hit)
   {
      if((type == POSITION_TYPE_BUY && IsBearishRejection()) || (type == POSITION_TYPE_SELL && IsBullishRejection()))
      {
         Print("[SIGNAL SL] Closing early due to opposite rejection.");

         double closePrice = (type == POSITION_TYPE_BUY) ? currentBid : currentAsk;
         double plPips     = (type == POSITION_TYPE_BUY) ? (closePrice - openPrice) / pipSize : (openPrice - closePrice) / pipSize;

         string dir = (type == POSITION_TYPE_BUY) ? "BUY" : "SELL";
         string emoji = plPips >= 0 ? "🟡" : "🔴";
         string msg = emoji + " <b>SIGNAL CLOSE (Pre-TP1) - " + dir + " XAUUSD</b>\n";
         msg += "━━━━━━━━━━━━━━━━\n";
         msg += "⚠️ Sinyal berlawanan terdeteksi\n";
         msg += "💰 Close Price: " + DoubleToString(closePrice, _Digits) + "\n";
         msg += "📊 Hasil: " + (plPips >= 0 ? "+" : "") + DoubleToString(plPips, 1) + " pips\n";
         msg += "💵 Equity: $" + DoubleToString(AccountInfoDouble(ACCOUNT_EQUITY), 2) + "\n";
         msg += "⏰ " + TimeToString(TimeCurrent(), TIME_DATE | TIME_MINUTES);
         SendTelegram(msg);
         NotifyServer("CLOSE_SIGNAL", dir, currentVol, openPrice, closePrice,
                      currentSL, posInfo.TakeProfit(), plPips * pipSize);

         trade.PositionClose(_Symbol);
         lastTradeCloseTime = TimeCurrent();
      }
   }
}

//+------------------------------------------------------------------+
//| S/R Level Detection (M30 Swings)                                 |
//+------------------------------------------------------------------+
void DetectSRLevels(double &support, double &resistance)
{
   support = 0; resistance = 0;
   double price = SymbolInfoDouble(_Symbol, SYMBOL_BID);

   for(int i = 2; i < InpSRLookback; i++)
   {
      double h0 = iHigh(_Symbol, PERIOD_M30, i), h1 = iHigh(_Symbol, PERIOD_M30, i+1), h2 = iHigh(_Symbol, PERIOD_M30, i-1);
      double l0 = iLow(_Symbol, PERIOD_M30, i),  l1 = iLow(_Symbol, PERIOD_M30, i+1),  l2 = iLow(_Symbol, PERIOD_M30, i-1);

      if(h0 > h1 && h0 > h2) // Swing High
         if(h0 > price && (resistance == 0 || h0 < resistance)) resistance = h0;

      if(l0 < l1 && l0 < l2) // Swing Low
         if(l0 < price && (support == 0 || l0 > support)) support = l0;
   }
}

//+------------------------------------------------------------------+
//| Candle Rejection (M5 Logic)                                      |
//+------------------------------------------------------------------+
bool IsBullishRejection()
{
   double o1 = iOpen(_Symbol, PERIOD_M5, 1), c1 = iClose(_Symbol, PERIOD_M5, 1);
   double h1 = iHigh(_Symbol, PERIOD_M5, 1), l1 = iLow(_Symbol, PERIOD_M5, 1);
   double o2 = iOpen(_Symbol, PERIOD_M5, 2), c2 = iClose(_Symbol, PERIOD_M5, 2);

   bool engulfing = (c1 > o1 && c2 < o2 && c1 > o2 && o1 < c2);
   bool pinbar    = (c1 > o1 && (MathMin(o1, c1) - l1) >= 2 * MathAbs(c1 - o1));
   return engulfing || pinbar;
}

bool IsBearishRejection()
{
   double o1 = iOpen(_Symbol, PERIOD_M5, 1), c1 = iClose(_Symbol, PERIOD_M5, 1);
   double h1 = iHigh(_Symbol, PERIOD_M5, 1), l1 = iLow(_Symbol, PERIOD_M5, 1);
   double o2 = iOpen(_Symbol, PERIOD_M5, 2), c2 = iClose(_Symbol, PERIOD_M5, 2);

   bool engulfing = (c1 < o1 && c2 > o2 && c1 < o2 && o1 > c2);
   bool pinbar    = (c1 < o1 && (h1 - MathMax(o1, c1)) >= 2 * MathAbs(c1 - o1));
   return engulfing || pinbar;
}

//+------------------------------------------------------------------+
//| Utility & Calculation Functions                                   |
//+------------------------------------------------------------------+
double CalculateLotSize(double slDistance)
{
   double tickVal = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_VALUE);
   double tickSz  = SymbolInfoDouble(_Symbol, SYMBOL_TRADE_TICK_SIZE);
   if(tickVal <= 0 || tickSz <= 0 || slDistance <= 0) return 0;

   double risk = AccountInfoDouble(ACCOUNT_BALANCE) * InpRiskPercent / 100.0;
   double lots = risk / ((slDistance / tickSz) * tickVal);
   return NormalizeVolume(lots);
}

double NormalizeVolume(double lots)
{
   double minLot = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MIN);
   double maxLot = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_MAX);
   double step   = SymbolInfoDouble(_Symbol, SYMBOL_VOLUME_STEP);
   
   double normalized = MathFloor(lots / step) * step;
   if(normalized < minLot) normalized = minLot;
   if(normalized > maxLot) normalized = maxLot;
   return NormalizeDouble(normalized, 2);
}

ENUM_ORDER_TYPE_FILLING GetFillingMode()
{
   long filling = SymbolInfoInteger(_Symbol, SYMBOL_FILLING_MODE);
   if((filling & SYMBOL_FILLING_FOK) != 0) return ORDER_FILLING_FOK;
   if((filling & SYMBOL_FILLING_IOC) != 0) return ORDER_FILLING_IOC;
   return ORDER_FILLING_RETURN;
}

bool IsATRSufficient()
{
   double atr[1];
   if(CopyBuffer(hATR, 0, 1, 1, atr) <= 0) return false;
   return (atr[0] / pipSize) >= InpATRMinThreshold;
}

bool IsInSession()
{
   MqlDateTime dt; TimeToStruct(TimeCurrent(), dt);
   return (dt.hour >= InpSessionStart && dt.hour < InpSessionEnd);
}

bool IsCooldownOver() { return (lastTradeCloseTime == 0 || (TimeCurrent() - lastTradeCloseTime) >= InpCooldownMinutes * 60); }

bool HasOpenPosition()
{
   for(int i = PositionsTotal() - 1; i >= 0; i--)
      if(posInfo.SelectByIndex(i) && posInfo.Symbol() == _Symbol && posInfo.Magic() == InpMagicNumber) return true;
   return false;
}

void ResetDailyBalance()
{
   datetime d = iTime(_Symbol, PERIOD_D1, 0);
   if(d != lastDailyReset) { dailyStartBalance = AccountInfoDouble(ACCOUNT_BALANCE); lastDailyReset = d; }
}

bool IsDailyLossExceeded()
{
   double loss = (dailyStartBalance - AccountInfoDouble(ACCOUNT_BALANCE)) / dailyStartBalance * 100.0;
   if(loss >= InpMaxDailyLossPct)
   {
      static datetime lastWarn = 0;
      if(TimeCurrent() - lastWarn > 3600) // warn max 1x per jam
      {
         lastWarn = TimeCurrent();
         string msg = "🚨 <b>DAILY LOSS LIMIT TERCAPAI!</b>\n";
         msg += "━━━━━━━━━━━━━━━━\n";
         msg += "❌ EA berhenti trading hari ini\n";
         msg += "📉 Loss: " + DoubleToString(loss, 2) + "% (Limit: " + DoubleToString(InpMaxDailyLossPct, 1) + "%)\n";
         msg += "💵 Balance: $" + DoubleToString(AccountInfoDouble(ACCOUNT_BALANCE), 2) + "\n";
         msg += "⏰ " + TimeToString(TimeCurrent(), TIME_DATE | TIME_MINUTES);
         SendTelegram(msg);
      }
      return true;
   }
   return false;
}
