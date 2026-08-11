#!/bin/bash
echo "Starting AI Agent System on Linux Ubuntu..."

# Executability yetkisi ver
chmod +x orchestrator.py server.py

# Python bağımlılıklarını yükle
python3 -m pip install fastapi uvicorn python-telegram-bot >/dev/null 2>&1

# Web Dashboard'u arka planda başlat
python3 server.py &

# Arka planda Telegram Botunu Başlat
python3 telegram_bot.py &

echo "Server running at http://localhost:8000"