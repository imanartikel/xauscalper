"""
XAUUSD SR Scalper - Telegram P&L Bot (Ubuntu/Linux)
Flask webhook server: terima data dari EA, simpan ke SQLite, kirim laporan harian
Tidak membutuhkan MetaTrader5 library

Setup di Ubuntu VPS:
  pip install -r requirements.txt
  python telegram_pnl_bot.py
"""

from flask import Flask, request, jsonify
import requests
import schedule
import threading
import sqlite3
import time
import logging
import os
from datetime import datetime, timedelta
from dotenv import load_dotenv

load_dotenv()

# ─────────────────────────────────────────────
# CONFIG
# ─────────────────────────────────────────────
BOT_TOKEN    = os.getenv("BOT_TOKEN",    "8696363714:AAFgZECObY9vnL93iygBHQyeAJR5YtF0BjI")
CHAT_ID      = os.getenv("CHAT_ID",      "208131918")
REPORT_HOUR  = int(os.getenv("REPORT_HOUR", "21"))
PORT         = int(os.getenv("PORT",        "5055"))
DB_PATH      = "trades.db"

# ─────────────────────────────────────────────
# LOGGING
# ─────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("bot.log", encoding="utf-8"),
        logging.StreamHandler()
    ]
)
log = logging.getLogger(__name__)

app = Flask(__name__)

# ─────────────────────────────────────────────
# DATABASE
# ─────────────────────────────────────────────
def init_db():
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS trades (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            event       TEXT NOT NULL,
            direction   TEXT,
            symbol      TEXT DEFAULT 'XAUUSD',
            lots        REAL,
            entry_price REAL,
            close_price REAL,
            sl          REAL,
            tp          REAL,
            profit      REAL DEFAULT 0,
            balance     REAL,
            equity      REAL,
            timestamp   TEXT NOT NULL
        )
    """)
    conn.commit()
    conn.close()
    log.info("Database initialized.")

def save_trade(data: dict):
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        INSERT INTO trades
            (event, direction, symbol, lots, entry_price, close_price, sl, tp, profit, balance, equity, timestamp)
        VALUES
            (:event, :direction, :symbol, :lots, :entry_price, :close_price, :sl, :tp, :profit, :balance, :equity, :timestamp)
    """, {
        "event":       data.get("event", ""),
        "direction":   data.get("direction", ""),
        "symbol":      data.get("symbol", "XAUUSD"),
        "lots":        float(data.get("lots", 0)),
        "entry_price": float(data.get("entry_price", 0)),
        "close_price": float(data.get("close_price", 0)),
        "sl":          float(data.get("sl", 0)),
        "tp":          float(data.get("tp", 0)),
        "profit":      float(data.get("profit", 0)),
        "balance":     float(data.get("balance", 0)),
        "equity":      float(data.get("equity", 0)),
        "timestamp":   data.get("timestamp", datetime.now().strftime("%Y-%m-%d %H:%M:%S"))
    })
    conn.commit()
    conn.close()

def get_today_summary():
    today = datetime.now().strftime("%Y-%m-%d")
    conn  = sqlite3.connect(DB_PATH)
    c     = conn.cursor()

    c.execute("""
        SELECT event, direction, lots, profit, balance, equity, timestamp
        FROM trades
        WHERE timestamp LIKE ? AND event IN ('CLOSE_TP3','CLOSE_SL','CLOSE_SIGNAL','CLOSE_TP1','CLOSE_TP2')
        ORDER BY timestamp ASC
    """, (f"{today}%",))
    closes = c.fetchall()

    c.execute("""
        SELECT COUNT(*), SUM(profit), MAX(balance), MAX(equity)
        FROM trades
        WHERE timestamp LIKE ? AND event IN ('CLOSE_TP3','CLOSE_SL','CLOSE_SIGNAL','CLOSE_TP1','CLOSE_TP2')
    """, (f"{today}%",))
    stats = c.fetchone()

    c.execute("""
        SELECT COUNT(*) FROM trades
        WHERE timestamp LIKE ? AND event = 'ENTRY'
    """, (f"{today}%",))
    entries = c.fetchone()[0]

    conn.close()
    return closes, stats, entries

# ─────────────────────────────────────────────
# TELEGRAM HELPER
# ─────────────────────────────────────────────
def send_telegram(message: str) -> bool:
    url     = f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage"
    payload = {"chat_id": CHAT_ID, "text": message, "parse_mode": "HTML"}
    try:
        r = requests.post(url, data=payload, timeout=10)
        if r.status_code == 200:
            log.info("Telegram sent OK")
            return True
        log.error(f"Telegram error: {r.status_code} - {r.text}")
        return False
    except Exception as e:
        log.error(f"Telegram exception: {e}")
        return False

# ─────────────────────────────────────────────
# FLASK WEBHOOK ENDPOINT
# ─────────────────────────────────────────────
@app.route("/trade", methods=["POST"])
def receive_trade():
    """Terima data trade dari EA via WebRequest."""
    try:
        data = request.form.to_dict()
        event = data.get("event", "")
        log.info(f"Trade event received: {event} | {data}")
        save_trade(data)
        return jsonify({"ok": True, "event": event}), 200
    except Exception as e:
        log.error(f"Error receiving trade: {e}")
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route("/health", methods=["GET"])
def health():
    """Cek apakah server nyala."""
    return jsonify({"ok": True, "status": "running", "time": datetime.now().isoformat()}), 200

# ─────────────────────────────────────────────
# DAILY P&L REPORT
# ─────────────────────────────────────────────
def job_daily_report():
    log.info("Mengirim laporan harian P&L...")
    closes, stats, entries = get_today_summary()
    today = datetime.now().strftime("%d %b %Y")

    total_trades  = stats[0] or 0
    total_profit  = stats[1] or 0.0
    latest_bal    = stats[2] or 0.0
    latest_equity = stats[3] or 0.0
    wins          = [c for c in closes if c[3] > 0]
    losses        = [c for c in closes if c[3] <= 0]
    winrate       = (len(wins) / total_trades * 100) if total_trades > 0 else 0
    best          = max((c[3] for c in closes), default=0)
    worst         = min((c[3] for c in closes), default=0)

    if total_trades == 0:
        msg  = f"📊 <b>LAPORAN HARIAN - {today}</b>\n"
        msg += "━━━━━━━━━━━━━━━━\n"
        msg += "💤 Tidak ada trade hari ini.\n"
        msg += "━━━━━━━━━━━━━━━━\n"
        msg += f"⏰ {datetime.now().strftime('%H:%M WIB')}"
    else:
        pnl_emoji = "📈" if total_profit >= 0 else "📉"
        pnl_sign  = "+" if total_profit >= 0 else ""
        msg  = f"📊 <b>LAPORAN HARIAN - {today}</b>\n"
        msg += "━━━━━━━━━━━━━━━━\n"
        msg += f"{pnl_emoji} <b>P&amp;L: {pnl_sign}${total_profit:.2f}</b>\n"
        msg += "━━━━━━━━━━━━━━━━\n"
        msg += f"📋 Total Entry: {entries}\n"
        msg += f"📋 Total Close: {total_trades}\n"
        msg += f"✅ Win: {len(wins)}  ❌ Loss: {len(losses)}\n"
        msg += f"🎯 Win Rate: {winrate:.1f}%\n"
        msg += f"🏆 Best: +${best:.2f}  💔 Worst: ${worst:.2f}\n"
        msg += "━━━━━━━━━━━━━━━━\n"
        if latest_bal > 0:
            msg += f"💵 Balance: ${latest_bal:.2f}\n"
            msg += f"📊 Equity:  ${latest_equity:.2f}\n"
            msg += "━━━━━━━━━━━━━━━━\n"

        # Detail tiap trade
        if closes:
            msg += "📝 <b>Detail Trade:</b>\n"
            for i, c in enumerate(closes, 1):
                evt, direction, lots, profit, _, _, ts = c
                sign  = "+" if profit >= 0 else ""
                emoji = "✅" if profit >= 0 else "❌"
                time_str = ts[11:16] if len(ts) > 10 else ts
                msg += f"  {i}. {emoji} {direction} {lots:.2f}lot → {sign}${profit:.2f} ({time_str})\n"

    msg += f"\n🤖 @mt5scalpiman_bot"
    send_telegram(msg)

# ─────────────────────────────────────────────
# SCHEDULER (berjalan di thread terpisah)
# ─────────────────────────────────────────────
def run_scheduler():
    schedule.every().day.at(f"{REPORT_HOUR:02d}:00").do(job_daily_report)
    log.info(f"Scheduler aktif: laporan harian jam {REPORT_HOUR:02d}:00")
    while True:
        schedule.run_pending()
        time.sleep(30)

# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────
if __name__ == "__main__":
    log.info("=" * 50)
    log.info("XAUUSD SR Scalper - Telegram P&L Bot (Ubuntu)")
    log.info("=" * 50)

    init_db()

    # Start scheduler di background thread
    t = threading.Thread(target=run_scheduler, daemon=True)
    t.start()

    # Kirim startup message
    msg  = "🤖 <b>P&amp;L Bot AKTIF (Ubuntu VPS)</b>\n"
    msg += "━━━━━━━━━━━━━━━━\n"
    msg += f"✅ Server berjalan di port {PORT}\n"
    msg += f"📡 Endpoint: POST /trade\n"
    msg += f"📅 Laporan harian: {REPORT_HOUR:02d}:00 WIB\n"
    msg += "━━━━━━━━━━━━━━━━\n"
    msg += f"⏰ {datetime.now().strftime('%d %b %Y %H:%M WIB')}"
    send_telegram(msg)

    log.info(f"Flask server running on port {PORT}")
    app.run(host="0.0.0.0", port=PORT, debug=False)
