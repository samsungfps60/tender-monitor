#!/usr/bin/env bash
# Локальный стенд tender-monitor одной командой:
#   http://127.0.0.1:8899  — сайт-агрегатор (та же страница, что на GitHub Pages)
#   http://127.0.0.1:3000  — сервер: ретранслятор поиска + версия с фильтрами
# Сайт сам находит ретранслятор и переходит в живой режим.
set -e
ROOT="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
cd "$ROOT/server"
python3 -c "import requests" 2>/dev/null || pip install --quiet -r requirements.txt
cd "$ROOT"
python3 -m http.server "${SITE_PORT:-8899}" --bind 127.0.0.1 &
SITE_PID=$!
trap 'kill $SITE_PID 2>/dev/null' EXIT
echo
echo "  сайт-агрегатор:  http://127.0.0.1:${SITE_PORT:-8899}"
echo "  ретранслятор:    http://127.0.0.1:${PORT:-3000}  (api/relay)"
echo
PORT="${PORT:-3000}" DATA_DIR="${DATA_DIR:-$ROOT/server/data}" exec python3 "$ROOT/server/webapp.py"
