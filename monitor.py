#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""tender-monitor: живой мониторинг закупок ГИАС одним файлом.

Скачайте этот файл и запустите:

    python3 monitor.py

и откройте http://127.0.0.1:3000 — тот же сайт-агрегатор, что на GitHub Pages,
но с живым поиском по площадке в реальном времени: сервер сам раздаёт страницу
и принимает поисковые запросы браузера (сайт и ретранслятор — один процесс,
без CORS). Ничего устанавливать не нужно: только Python 3.8+ и интернет.

Как это работает. Поисковый POST со сторонних страниц gias.by блокирует своей
CORS-настройкой (preflight отвечает 403), поэтому поиск выполняет этот маленький
сервер: строгий белый список полей, вежливая пауза 3 с между запросами к
площадке, повтор при сбое. Справочники и карточки браузер берёт с площадки сам
(GET разрешён). Сама страница загружается с GitHub Pages и кешируется рядом с
этим файлом, поэтому сайт работает даже при пропадании связи с GitHub.
"""
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

PORT = int(os.environ.get("PORT") or 3000)
SITE_ORIGIN = os.environ.get("SITE_ORIGIN") or "https://samsungfps60.github.io/tender-monitor"
RELAY_DELAY_S = 3.0
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
# Белый список полей поискового запроса: всё лишнее отбрасывается до отправки.
SEARCH_KEYS = {"page", "pageSize", "sortField", "sortOrder", "contextTextSearch",
               "purchaseState", "organizatorRegion", "dtCreateFrom", "dtCreateTo",
               "requestDateFrom", "requestDateTo"}
MIME = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
        ".json": "application/json; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".svg": "image/svg+xml", ".png": "image/png", ".py": "text/x-python; charset=utf-8"}
HEADERS = {
    # Кириллица в User-Agent недопустима (заголовки передаются в latin-1).
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36",
    "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
    "Accept-Language": "ru-RU,ru;q=0.9",
}

log = logging.getLogger("monitor")
_relay_lock = threading.Lock()
_relay_last = 0.0
_gias_last = 0.0


# ----------------------------------------------------------------------------
# Статика сайта: страница берётся с GitHub Pages и кешируется рядом с файлом
# ----------------------------------------------------------------------------
def cache_dir() -> str:
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".site-cache")
    os.makedirs(base, exist_ok=True)
    return base


def fetch_site_file(path: str) -> bytes | None:
    """Файл страницы: сначала сеть, при сбое — кеш. None = нет нигде."""
    rel = "index.html" if path in ("", "/") else path.lstrip("/")
    local = os.path.join(cache_dir(), rel.replace("/", "_"))
    try:
        req = urllib.request.Request(SITE_ORIGIN + "/" + rel, headers=HEADERS)
        with urllib.request.urlopen(req, timeout=20) as resp:
            body = resp.read()
        with open(local, "wb") as fh:
            fh.write(body)
        return body
    except Exception as exc:
        log.info("сеть недоступна (%s), беру из кеша: %s", exc, rel)
        if os.path.exists(local):
            with open(local, "rb") as fh:
                return fh.read()
        return None


# ----------------------------------------------------------------------------
# Ретранслятор поиска: белый список полей, пауза, повтор
# ----------------------------------------------------------------------------
def sanitize_search_payload(payload) -> dict | None:
    if not isinstance(payload, dict):
        return None
    out = {}
    for key, value in payload.items():
        if key not in SEARCH_KEYS:
            continue
        if key in ("page", "pageSize"):
            try:
                out[key] = max(0 if key == "page" else 1, min(int(value), 500 if key == "page" else 100))
            except (TypeError, ValueError):
                return None
        elif key in ("sortField", "sortOrder", "contextTextSearch"):
            out[key] = str(value)[:200]
        elif key in ("purchaseState", "organizatorRegion"):
            if not isinstance(value, list) or len(value) > 20:
                return None
            out[key] = [int(v) if key == "purchaseState" else str(v)[:64] for v in value]
        else:
            out[key] = str(value)[:20]
    out.setdefault("page", 0)
    out.setdefault("pageSize", 20)
    out["sortField"] = out.get("sortField") or "dtCreate"
    out["sortOrder"] = out.get("sortOrder") or "DESC"
    return out


def gias_request(method: str, url: str, payload: dict | None = None, retries: int = 3) -> dict:
    """Запрос к площадке: пауза 3 с между вызовами, повтор с нарастающей выдержкой."""
    global _gias_last
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    last_error = "нет попыток"
    for attempt in range(retries):
        with _relay_lock:
            pause = RELAY_DELAY_S - (time.monotonic() - _gias_last)
            if pause > 0:
                time.sleep(pause)
            _gias_last = time.monotonic()
        try:
            data = body if method == "POST" else None
            req = urllib.request.Request(url, data=data, headers=HEADERS, method=method)
            if method == "POST":
                req.add_header("Content-Type", "application/json")
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8", "replace"))
        except Exception as exc:
            last_error = str(exc)
            wait = 2.0 * (2 ** attempt)
            log.warning("площадка не ответила (%s), повтор через %.0f с", last_error, wait)
            time.sleep(wait)
    raise RuntimeError(last_error)


# ----------------------------------------------------------------------------
# HTTP-сервер: статика + /api/relay
# ----------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    server_version = "tender-monitor/1.0"

    def send_body(self, body: bytes, ctype: str, status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # Заголовки ниже полезны, если страницу открыли с публичного адреса GitHub Pages.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_json(self, obj, status: int = 200) -> None:
        self.send_body(json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8", status)

    def options(self) -> None:  # preflight — для публичной страницы
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_OPTIONS(self) -> None:
        self.options()

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        try:
            if path == "/api/health":
                return self.send_json({"ok": True, "mode": "monitor"})
            if path in ("", "/") or path.startswith("/assets/") or path.startswith("/data/"):
                body = fetch_site_file(path)
                if body is None:
                    page = ("<!doctype html><meta charset=utf-8><title>tender-monitor</title>"
                            "<p style='font-family:sans-serif;font-size:18px'>Нет связи с GitHub Pages, "
                            "чтобы взять страницу сайта. Проверьте интернет и перезапустите "
                            "<b>python3 monitor.py</b>. Поиск по площадке при этом мог бы работать — "
                            "но без страницы показывать его некуда.</p>")
                    return self.send_body(page.encode("utf-8"), "text/html; charset=utf-8", 502)
                ext = os.path.splitext(path)[1] or ".html"
                return self.send_body(body, MIME.get(ext, "application/octet-stream"))
            if path == "/monitor.py":
                with open(os.path.abspath(__file__), "rb") as fh:
                    return self.send_body(fh.read(), MIME[".py"])
            return self.send_json({"error": "нет такого адреса"}, 404)
        except Exception as exc:
            log.error("ошибка запроса %s: %s", path, exc, exc_info=True)
            return self.send_json({"error": str(exc)}, 500)

    def do_POST(self) -> None:
        try:
            if urlparse(self.path).path != "/api/relay":
                return self.send_json({"error": "нет такого адреса"}, 404)
            length = min(int(self.headers.get("Content-Length") or 0), 1_000_000)
            envelope = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
            kind = str(envelope.get("endpoint") or "")
            if kind == "search":
                payload = sanitize_search_payload(envelope.get("payload"))
                if payload is None:
                    return self.send_json({"error": "payload должен быть JSON-объектом с допустимыми полями"}, 400)
                return self.send_json(gias_request(
                    "POST", "https://gias.by/search/api/v1/search/purchases", payload))
            if kind == "card":
                gias_id = str(envelope.get("id") or "").strip()
                if not UUID_RE.match(gias_id):
                    return self.send_json({"error": "идентификатор закупки неверен"}, 400)
                return self.send_json(gias_request(
                    "GET", "https://gias.by/purchase/api/v1/purchase/" + gias_id))
            return self.send_json({"error": "неизвестный тип запроса"}, 400)
        except RuntimeError as exc:
            return self.send_json({"error": "площадка не ответила: " + str(exc)}, 504)
        except Exception as exc:
            log.error("ошибка ретранслятора: %s", exc, exc_info=True)
            return self.send_json({"error": str(exc)}, 500)

    def log_message(self, fmt, *args) -> None:
        log.info("%s - %s", self.address_string(), fmt % args)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    warm = threading.Thread(target=fetch_site_file, args=("/",), daemon=True)
    warm.start()  # страница качается в фоне, сервер поднимается сразу
    try:
        srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as exc:
        print(f"\n  Порт {PORT} занят ({exc}). Запустите на другом порту: PORT=3001 python3 monitor.py\n")
        sys.exit(1)
    print()
    print("  Живой мониторинг закупок ГИАС")
    print("  → откройте в браузере:  http://127.0.0.1:%d" % PORT)
    print("  → поиск идёт с вашей машины вживую; остановка — Ctrl+C")
    print()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n  Остановлено.")
        srv.server_close()


if __name__ == "__main__":
    main()
