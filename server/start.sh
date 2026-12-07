#!/usr/bin/env bash
# Локальный сервер tender-monitor + ретранслятор поиска для сайта-агрегатора.
# Сайт с GitHub Pages сам найдёт ретранслятор на http://127.0.0.1:3000.
set -e
cd "$(dirname "$0")"
python3 -c "import requests" 2>/dev/null || pip install --quiet -r requirements.txt
export PORT="${PORT:-3000}"
export DATA_DIR="${DATA_DIR:-./data}"
exec python3 -m webapp
