#!/bin/bash
set -euo pipefail

echo "Starting AI Agent System on Linux Ubuntu..."

# Executability yetkisi ver
chmod +x orchestrator.py server.py

# Bildirilen Python bağımlılıklarını doğrulanabilir sürüm aralıklarıyla yükle.
# Hatalar bilinçli olarak gizlenmez; başarısız kurulum sistemi başlatmayı durdurur.
python3 -m pip install --disable-pip-version-check -r requirements.txt

# Web Dashboard'u arka planda başlat
python3 server.py &

# Arka planda Telegram Botunu Başlat
python3 telegram_bot.py &

echo "Server running at http://localhost:8000"
