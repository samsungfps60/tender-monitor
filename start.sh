#!/usr/bin/env bash
# Локальный стенд tender-monitor: сайт-агрегатор + ретранслятор поиска одним процессом.
# Откройте http://127.0.0.1:3000 — тот же сайт, что на GitHub Pages, но с живым поиском.
set -e
ROOT="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
cd "$ROOT/server"
python3 -c "import requests" 2>/dev/null || pip install --quiet -r requirements.txt
echo
echo "  сайт + ретранслятор:  http://127.0.0.1:${PORT:-3000}"
echo
SITE_DIR="$ROOT" PORT="${PORT:-3000}" DATA_DIR="${DATA_DIR:-$ROOT/server/data}" exec python3 "$ROOT/server/webapp.py"
