@echo off
title XAUUSD Scalper - Telegram Bot
echo ========================================
echo  XAUUSD SR Scalper - Telegram P^&L Bot
echo ========================================
echo.

:: Install dependencies kalau belum ada
pip install -r requirements.txt --quiet

echo Memulai bot...
echo (Tekan Ctrl+C untuk stop)
echo.

python telegram_pnl_bot.py

echo.
echo Bot berhenti. Tekan tombol apapun untuk keluar.
pause
