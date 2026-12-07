"""Демонстрационный сайт сервиса tender-monitor.

Тот же конвейер, что и в командной строке, но с управлением из браузера:
сбор закупок ГИАС по кнопке, хранение в SQLite, фильтры по критериям и
предпросмотр уведомлений Telegram в точном формате прототипа. Кроме того,
есть живой поиск: запрос пользователя отправляется в открытый интерфейс
gias.by в момент нажатия, результаты показываются сразу и по желанию
сохраняются в базу.

Настоящая отправка в Telegram на сайте не выполняется: для неё нужен токен
бота, а секреты на сервер сайта не загружаются. Предпросмотр формируется
тем же кодом, что и настоящие сообщения (tender_monitor.notify).

Запуск:  python3 -m webapp   (порт из $PORT, данные в $DATA_DIR)
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import traceback
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from tender_monitor import db
from tender_monitor.criteria import SEARCH_FIELDS, Criteria
from tender_monitor.http import AccessDenied, FetchError, PoliteSession
from tender_monitor.notify import format_deadline, format_digest, format_new
from tender_monitor.pipeline import Pipeline, plain_text
from tender_monitor.schema import Tender
from tender_monitor.sources.gias import GiasSource

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("DATA_DIR") or BASE_DIR / "data")
DB_PATH = DATA_DIR / "tenders.sqlite3"
FILTERS_PATH = DATA_DIR / "filters.json"
PAGE_FILE = BASE_DIR / "page.html"
PORT = int(os.environ.get("PORT") or 3000)
# Папка сайта-агрегатора (index.html, assets/, data/). Если задана — сервер
# раздаёт и сайт: один процесс на одном порту, браузер не встречает ни CORS,
# ни Private Network Access.
SITE_DIR = os.environ.get("SITE_DIR") or ""
SITE_MIME = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
             ".json": "application/json; charset=utf-8", ".css": "text/css; charset=utf-8",
             ".svg": "image/svg+xml", ".png": "image/png", ".map": "application/json"}

# Демо-фильтры создаются при первом запуске; дальше список живёт в $DATA_DIR.
DEMO_FILTERS = [
    {
        "name": "Компьютеры и оргтехника, Гродненская область",
        "sources": ["gias"],
        "keywords_any": ["компьютер", "принтер", "МФУ", "монитор", "ноутбук"],
        "keywords_none": ["ремонт", "заправка", "обслуживание"],
        "regions": ["Гродненская обл."],
        "price_min": 500,
        "price_max": 500000,
        "min_hours_before_deadline": 24,
    },
    {
        "name": "Подписка на периодические издания",
        "sources": ["gias"],
        "keywords_any": ["подписка на периодические", "подписка на печатные"],
    },
    {
        # Демонстрационный фильтр без ограничения по сроку: показывает подходящие
        # записи даже тогда, когда у первого фильтра сроки уже прошли.
        "name": "Мебель для учреждений (демо)",
        "sources": ["gias"],
        "keywords_any": ["стол", "стул", "кресл", "мебель"],
        "price_min": 100,
    },
]

USER_AGENT = "tender-monitor/0.1 (demo site)"
PAGE_SIZE = 20          # записей на страницу списка ГИАС
MAX_PAGES = 2           # страниц за один сбор: не больше 40 карточек за раз
COLLECT_COOLDOWN_S = 180  # пауза между запусками сбора, чтобы не беспокоить площадку
MAX_BODY = 32768

# Живой поиск: один запрос пользователя = страница списка + карточки.
LIVE_COOLDOWN_S = 15      # минимальная пауза между живыми поисками
LIVE_DELAY = 0.5          # пауза между запросами к площадке внутри одного поиска
LIVE_DEFAULT_CARDS = 20   # сколько карточек раскрывать по умолчанию
LIVE_MAX_CARDS = 40       # и максимум за один поиск
LIVE_CACHE_TTL_S = 1800   # сколько времени можно сохранять результаты последнего поиска

log = logging.getLogger("webapp")


def _utf8(value: str) -> str:
    """Строка запроса HTTP приходит в latin-1; кириллицу надо декодировать заново.

    Значения, корректно переданные с %-кодированием, parse_qs декодирует сам;
    повторное преобразование нужно только «сырым» байтам UTF-8.
    """
    try:
        return value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def decode_query(qs: dict) -> dict:
    return {k: [_utf8(v) for v in vs] for k, vs in qs.items()}


class LockingStorage(db.Storage):
    """Хранилище с общим замком: один файл SQLite на несколько потоков."""

    def __init__(self, path: str):
        # Как db.connect(), но с check_same_thread=False: обработчики запросов
        # и поток сбора работают с одной базой по очереди, под замком.
        self.path = path
        self.store_raw = False
        self._lock = threading.RLock()
        conn = sqlite3.connect(path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(db.SCHEMA)
        self.conn = conn

    def _l(self, name, *a, **kw):
        with self._lock:
            return getattr(db.Storage, name)(self, *a, **kw)

    def upsert_many(self, *a, **kw):
        return self._l("upsert_many", *a, **kw)

    def by_ids(self, *a, **kw):
        return self._l("by_ids", *a, **kw)

    def query(self, *a, **kw):
        return self._l("query", *a, **kw)

    def new_since(self, *a, **kw):
        return self._l("new_since", *a, **kw)

    def open_with_deadline(self, *a, **kw):
        return self._l("open_with_deadline", *a, **kw)

    def stats(self, *a, **kw):
        return self._l("stats", *a, **kw)

    def was_notified(self, *a, **kw):
        return self._l("was_notified", *a, **kw)

    def mark_notified(self, *a, **kw):
        return self._l("mark_notified", *a, **kw)

    def get_state(self, *a, **kw):
        return self._l("get_state", *a, **kw)

    def set_state(self, *a, **kw):
        return self._l("set_state", *a, **kw)


class Collector:
    """Сбор в фоновом потоке с журналом для страницы."""

    def __init__(self, storage: LockingStorage):
        self.storage = storage
        self.lock = threading.RLock()
        self.running = False
        self.phase = "ожидание"
        self.log_lines: list[str] = []
        self.started_at = ""
        self.finished_at = ""
        self.requests = 0
        self.error = ""
        self.last_report = ""
        self._session: PoliteSession | None = None

    def snapshot(self) -> dict:
        with self.lock:
            live = self._session.requests_count if self._session is not None else self.requests
            return {
                "running": self.running, "phase": self.phase,
                "log": self.log_lines[-120:], "requests": max(self.requests, live),
                "started_at": self.started_at, "finished_at": self.finished_at,
                "error": self.error, "last_report": self.last_report,
            }

    def say(self, line: str) -> None:
        log.info("%s", line)
        with self.lock:
            self.log_lines.append(f"{time.strftime('%H:%M:%S')} {line}")

    def can_start(self) -> str:
        with self.lock:
            if self.running:
                return "сбор уже идёт"
            return ""

    def start(self, hours: float) -> None:
        with self.lock:
            self.running = True
            self.phase = "подготовка"
            self.started_at = db.now_iso()
            self.finished_at = ""
            self.requests = 0
            self.error = ""
            self.log_lines = []
        threading.Thread(target=self._run, args=(hours,), daemon=True).start()

    def _run(self, hours: float) -> None:
        try:
            session = PoliteSession(delay=2.0, retries=3, user_agent=USER_AGENT,
                                    archive_dir=str(DATA_DIR / "raw"))
            with self.lock:
                self._session = session
                self.phase = "сбор"
            self.say(f"запрос закупок, созданных за последние {hours:g} ч "
                     f"(до {MAX_PAGES} страниц по {PAGE_SIZE} записей)")
            # Окно сбора подстраивается под выбор на странице: момент прошлого
            # запуска сдвигается назад так, чтобы захватить выбранный период.
            self.storage.set_state("last_run", db.iso(db.utcnow() - timedelta(hours=hours)))
            filters = load_site_filters()
            pipeline = Pipeline(self.storage, notifier=None)
            report = pipeline.run(build_sources(session), filters, first_run_hours=hours, notify=False)
            self.say(f"запросов к площадке: {session.requests_count}")
            self.say("конвейер: " + report.summary())
            with self.lock:
                self.requests = session.requests_count
                self.last_report = report.summary()
                self.phase = "готово"
                self.finished_at = db.now_iso()
        except Exception as exc:  # сбор не должен ронять сервер
            log.error("сбор завершился ошибкой: %s", exc, exc_info=True)
            with self.lock:
                self.error = str(exc)
                self.phase = "ошибка"
                self.finished_at = db.now_iso()
            self.say("ошибка: " + str(exc))
        finally:
            with self.lock:
                self.running = False


def build_sources(session: PoliteSession) -> list:
    return [GiasSource(session, page_size=PAGE_SIZE, fetch_cards=True, max_pages=MAX_PAGES)]


def load_site_filters() -> list[Criteria]:
    if FILTERS_PATH.exists():
        try:
            data = json.loads(FILTERS_PATH.read_text(encoding="utf-8"))
            return [coerce_filter(item) for item in data]
        except (ValueError, TypeError):
            pass
    return [coerce_filter(item) for item in DEMO_FILTERS]


def save_filters(filters: list[Criteria]) -> None:
    FILTERS_PATH.write_text(
        json.dumps([{k: v for k, v in c.__dict__.items()} for c in filters], ensure_ascii=False, indent=1),
        encoding="utf-8")


def coerce_filter(data: dict) -> Criteria:
    """Привести фильтр из JSON к безопасным типам; неизвестные поля отбрасываются."""
    def strs(value, limit=20) -> list[str]:
        if not isinstance(value, list):
            return []
        return [str(v)[:200] for v in value[:limit] if str(v).strip()]

    def num(value):
        try:
            return None if value in (None, "") else float(value)
        except (TypeError, ValueError):
            return None

    f = Criteria()
    f.name = str(data.get("name") or "").strip()[:120] or "без имени"
    f.sources = [s for s in strs(data.get("sources")) if s in ("gias", "goszakupki", "icetrade", "butb")]
    f.keywords_any = strs(data.get("keywords_any"))
    f.keywords_all = strs(data.get("keywords_all"))
    f.keywords_none = strs(data.get("keywords_none"))
    f.search_fields = [s for s in strs(data.get("search_fields")) if s in SEARCH_FIELDS] or list(SEARCH_FIELDS[:3])
    f.regions = strs(data.get("regions"))
    f.customers_unp = strs(data.get("customers_unp"))
    f.customers_any = strs(data.get("customers_any"))
    f.procedure_types = strs(data.get("procedure_types"))
    f.statuses = strs(data.get("statuses"))
    f.only_open = bool(data.get("only_open", True))
    f.price_min = num(data.get("price_min"))
    f.price_max = num(data.get("price_max"))
    hours = num(data.get("min_hours_before_deadline"))
    f.min_hours_before_deadline = hours if hours and hours > 0 else None
    f.notify = bool(data.get("notify", True))
    return f


def tender_json(t) -> dict:
    return {
        "db_id": t.db_id, "source": t.source, "external_id": t.external_id,
        "source_url": t.source_url, "etp_url": t.etp_url,
        "title": t.title, "customer": t.customer, "customer_unp": t.customer_unp,
        "region": t.region, "procedure_type": t.procedure_type, "status": t.status,
        "is_open": bool(t.is_open), "published_at": t.published_at, "deadline_at": t.deadline_at,
        "price": t.price, "currency": t.currency,
        "documents": [{"name": d.get("name") or "", "url": d.get("url") or ""} for d in t.documents],
        "description": t.description,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "tender-monitor-demo/0.1"
    storage: LockingStorage = None       # присваивается в main()
    collector: Collector = None

    # -- утилиты -----------------------------------------------------------
    def send_json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code, "OK" if code == 200 else "")
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # CORS: сайт-агрегатор (GitHub Pages или файл) зовёт ретранслятор с другого
        # источника — открытый ответ только для JSON-интерфейса этого сервера.
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self) -> None:
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, DELETE, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, Accept")
        # Private Network Access: публичная страница (GitHub Pages) при обращении
        # к локальному ретранслятору требует явного разрешения от сервера.
        self.send_header("Access-Control-Allow-Private-Network", "true")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def send_page(self) -> None:
        body = PAGE_FILE.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_site_file(self, path: str) -> None:
        rel = "index.html" if path == "/" else path.lstrip("/")
        target = (Path(SITE_DIR) / rel).resolve()
        base = Path(SITE_DIR).resolve()
        if not (target.is_relative_to(base) and target.is_file()):
            return self.send_json({"error": "нет такого адреса"}, 404)
        body = target.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", SITE_MIME.get(target.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self) -> dict:
        length = min(int(self.headers.get("Content-Length") or 0), MAX_BODY)
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return {}

    def log_message(self, fmt, *args):  # тихий журнал в stdout
        log.info("%s - %s", self.address_string(), fmt % args)

    # -- обработка ----------------------------------------------------------
    def do_GET(self) -> None:
        url = urlparse(self.path)
        path, query = url.path, decode_query(parse_qs(url.query, keep_blank_values=True))
        try:
            if SITE_DIR and (path == "/" or path.startswith("/assets/") or path.startswith("/data/")):
                return self.send_site_file(path)
            if path == "/" or path == "/ui":
                return self.send_page()
            if path == "/robots.txt":
                body = b"User-agent: *\nDisallow: /\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                return self.end_headers()
            if path == "/api/state":
                return self.send_json(self.api_state())
            if path == "/api/tenders":
                return self.send_json(self.api_tenders(query))
            if path == "/api/collect":
                return self.send_json(self.collector.snapshot())
            if path == "/api/tender":
                return self.send_json(self.api_tender(query))
            if path == "/api/preview":
                return self.send_json(self.api_preview(query))
            if path == "/api/digest":
                return self.send_json(self.api_digest(query))
            if path == "/api/reminders":
                return self.send_json(self.api_reminders())
            if path == "/api/health":
                return self.send_json({"ok": True})
            self.send_json({"error": "нет такого адреса"}, 404)
        except Exception as exc:
            log.error("ошибка запроса %s: %s", path, exc, exc_info=True)
            self.send_json({"error": str(exc)}, 500)

    def do_POST(self) -> None:
        url = urlparse(self.path)
        try:
            if url.path == "/api/collect":
                return self.api_collect_start()
            if url.path == "/api/search-live":
                return self.api_search_live()
            if url.path == "/api/save-live":
                return self.api_save_live()
            if url.path == "/api/relay":
                return self.api_relay()
            if url.path == "/api/filters":
                return self.api_filter_add()
            if url.path == "/api/filters/evaluate":
                return self.api_filter_evaluate()
            self.send_json({"error": "нет такого адреса"}, 404)
        except Exception as exc:
            log.error("ошибка запроса %s: %s", url.path, exc, exc_info=True)
            self.send_json({"error": str(exc)}, 500)

    def do_DELETE(self) -> None:
        url = urlparse(self.path)
        if url.path == "/api/filters":
            name = (decode_query(parse_qs(url.query, keep_blank_values=True)).get("name") or [""])[0]
            filters = load_site_filters()
            rest = [f for f in filters if f.name != name]
            if len(rest) == len(filters):
                return self.send_json({"error": "фильтр не найден"}, 404)
            save_filters(rest)
            return self.send_json({"ok": True, "count": len(rest)})
        self.send_json({"error": "нет такого адреса"}, 404)

    # -- обработчики API ------------------------------------------------------
    def api_state(self) -> dict:
        stats = self.storage.stats()
        filters = []
        for f in load_site_filters():
            found = f.select(self.storage, limit=200)
            filters.append({"name": f.name, "filter": f.__dict__, "matched": len(found),
                            "ids": [t.db_id for t in found[:200]]})
        return {"stats": stats, "filters": filters, "collector": self.collector.snapshot(),
                "now": db.now_iso(), "limits": {"page_size": PAGE_SIZE, "max_pages": MAX_PAGES,
                                                "cooldown_s": COLLECT_COOLDOWN_S}}

    def api_tenders(self, query) -> list:
        text = (query.get("query") or [""])[0].strip()[:200]
        only_open = (query.get("open") or [""])[0] == "1"
        limit = min(int((query.get("limit") or ["60"])[0] or 60), 200)
        words = [w for w in text.replace(",", " ").split() if w][:8]
        fts = db.fts_expression(words, ["title", "description", "customer"]) if words else None
        where, params = [], []
        if only_open:
            where.append("t.is_open=1")
        q = db.Query(fts=fts, where=where, params=params, order="first_seen_at DESC", limit=limit)
        return [tender_json(t) for t in self.storage.query(q)]

    def api_tender(self, query) -> dict:
        try:
            db_id = int((query.get("id") or ["0"])[0])
        except ValueError:
            db_id = 0
        rows = self.storage.by_ids([db_id])
        if not rows:
            return {"error": "запись не найдена"}
        return tender_json(rows[0])

    def api_preview(self, query) -> dict:
        try:
            db_id = int((query.get("id") or ["0"])[0])
        except ValueError:
            db_id = 0
        name = (query.get("filter") or [""])[0][:120]
        rows = self.storage.by_ids([db_id])
        if not rows:
            return {"error": "запись не найдена"}
        t = rows[0]
        markup = format_new(t, name)
        return {"html": markup, "plain": plain_text(markup),
                "url": t.source_url or t.etp_url, "chars": len(plain_text(markup))}

    def api_digest(self, query) -> dict:
        name = (query.get("filter") or [""])[0][:120]
        filters = {f.name: f for f in load_site_filters()}
        crit = filters.get(name)
        if crit is None:
            return {"error": "фильтр не найден"}
        rows = self.storage.new_since(db.iso(db.utcnow() - timedelta(hours=24)))
        matched = [t for t in rows if crit.matches(t)[0]]
        markup = format_digest(crit.name, matched, 24)
        return {"html": markup, "plain": plain_text(markup), "matched": len(matched)}

    def api_reminders(self) -> dict:
        now = db.utcnow()
        rows = self.storage.open_with_deadline(db.iso(now), db.iso(now + timedelta(hours=24)))
        return {"count": len(rows),
                "items": [{"plain": plain_text(format_deadline(t)), "url": t.source_url or t.etp_url,
                           "title": t.title[:120]} for t in rows[:10]]}

    def api_collect_start(self) -> None:
        global _last_collect_ts
        body = self.read_json()
        try:
            hours = float(body.get("hours") or 24)
        except (TypeError, ValueError):
            hours = 24
        hours = max(1.0, min(hours, 120.0))
        problem = self.collector.can_start()
        if not problem:
            with _collect_lock:
                if time.monotonic() - _last_collect_ts < COLLECT_COOLDOWN_S:
                    problem = f"слишком часто: подождите {int(COLLECT_COOLDOWN_S - (time.monotonic() - _last_collect_ts))} с"
        if problem:
            return self.send_json({"error": problem}, 429)
        with _collect_lock:
            _last_collect_ts = time.monotonic()
        self.collector.start(hours)
        self.send_json({"ok": True, "hours": hours})

    def api_filter_add(self) -> None:
        body = self.read_json()
        f = coerce_filter(body)
        filters = load_site_filters()
        if any(x.name == f.name for x in filters):
            return self.send_json({"error": "фильтр с таким названием уже есть"}, 400)
        filters.append(f)
        save_filters(filters)
        self.send_json({"ok": True, "count": len(filters), "name": f.name})

    def api_filter_evaluate(self) -> None:
        body = self.read_json()
        f = coerce_filter(body)
        found = f.select(self.storage, limit=200)
        self.send_json({"name": f.name, "matched": len(found),
                        "ids": [t.db_id for t in found[:200]],
                        "examples": [tender_json(t) for t in found[:10]]})

    # -- живой поиск -----------------------------------------------------------
    def api_search_live(self) -> None:
        """Отправить запрос пользователя в открытый интерфейс ГИАС прямо сейчас.

        Слова уходят в contextTextSearch (поиск самого сайта), регион сверяется
        со справочником ГИАС, остальные условия (открытая подача, границы суммы)
        проверяются после нормализации. Найденное показывается сразу и хранится
        в памяти, пока пользователь не решит сохранить его в базу.
        """
        global _last_live_ts, _live_cache
        body = self.read_json()
        text = str(body.get("query") or "").strip()[:200]
        region_text = str(body.get("region") or "").strip()[:120]
        try:
            limit = int(body.get("limit") or LIVE_DEFAULT_CARDS)
        except (TypeError, ValueError):
            limit = LIVE_DEFAULT_CARDS
        limit = max(5, min(limit, LIVE_MAX_CARDS))
        only_open = bool(body.get("only_open", True))
        try:
            price_min = None if body.get("price_min") in (None, "") else float(body["price_min"])
            price_max = None if body.get("price_max") in (None, "") else float(body["price_max"])
        except (TypeError, ValueError):
            return self.send_json({"error": "границы суммы должны быть числами"}, 400)

        with _live_lock:
            wait = LIVE_COOLDOWN_S - (time.monotonic() - _last_live_ts)
            if wait > 0:
                return self.send_json(
                    {"error": f"слишком часто: подождите {int(wait) + 1} с"}, 429)
            _last_live_ts = time.monotonic()

        started = time.monotonic()
        session = PoliteSession(delay=LIVE_DELAY, retries=2, user_agent=USER_AGENT)
        try:
            src = GiasSource(session, page_size=limit, fetch_cards=True, max_pages=1)
            src.load_directories()
            extra: dict[str, Any] = {}
            if text:
                extra["contextTextSearch"] = text
            region_ids: list[Any] = []
            if region_text:
                low = region_text.casefold()
                titles = {rid: str(title).casefold() for rid, title in src.dirs["region"].items()}
                region_ids = [rid for rid, tl in titles.items() if low in tl or tl in low]
                if not region_ids:
                    # «Гродно» и «Гродненская обл.» не подстроки друг друга: связываем
                    # их общим корнем (Минск→Минская, Гомель→Гомельская, Гродно→Гродненская).
                    import os
                    region_ids = [rid for rid, tl in titles.items()
                                  if len(os.path.commonprefix([low, tl])) >= 4
                                  and len(os.path.commonprefix([low, tl])) >= len(low) - 2]
                if region_ids:
                    extra["organizatorRegion"] = region_ids
            if only_open:
                # 3 = «Подача предложений», 15 = «Подача документов/сведений»:
                # состояния, в которых ещё можно подать предложение.
                extra["purchaseState"] = [3, 15]
            data = src.search(page=0, extra=extra or None)
            items = [it for it in (data.get("content") or []) if it.get("purchaseGiasId")][:limit]
            tenders = [src.normalize(src.card(it["purchaseGiasId"])) for it in items]
        except AccessDenied as exc:
            return self.send_json({"error": str(exc)}, 502)
        except FetchError as exc:
            return self.send_json({"error": f"площадка не ответила: {exc}"}, 504)
        finally:
            session.close()

        def keep(t: Tender) -> bool:
            if only_open and not t.is_open:
                return False
            if only_open and t.deadline_at:
                # ГИАС держит часть старых закупок в состоянии «подача открыта»
                # годами; если срок подачи уже прошёл, фактически подать нечего.
                try:
                    if datetime.fromisoformat(t.deadline_at) < db.utcnow():
                        return False
                except ValueError:
                    pass
            if region_text and not region_ids:
                place = f"{t.region} {t.customer_location}".casefold()
                if region_text.casefold() not in place:
                    return False
            if price_min is not None and (t.price is None or t.price < price_min):
                return False
            if price_max is not None and (t.price is None or t.price > price_max):
                return False
            return True

        tenders = [t for t in tenders if keep(t)]

        known: set[str] = set()
        if tenders:
            ext = [t.external_id for t in tenders]
            marks = ",".join("?" * len(ext))
            rows = self.storage.query(db.Query(
                where=[f"t.source='gias' AND t.external_id IN ({marks})"],
                params=ext, limit=len(ext)))
            known = {t.external_id for t in rows}

        with _live_lock:
            _live_cache = {"at": time.monotonic(), "tenders": tenders}

        self.send_json({
            "count": len(tenders),
            "known": len(known & {t.external_id for t in tenders}),
            "requests": session.requests_count,
            "took_ms": int((time.monotonic() - started) * 1000),
            "items": [tender_json(t) for t in tenders],
            "note": "" if (region_ids or not region_text)
                    else "регион не найден в справочнике ГИАС — проверено по названию записи",
        })

    def api_save_live(self) -> None:
        """Сохранить результаты последнего живого поиска в базу."""
        global _live_cache
        with _live_lock:
            cache = dict(_live_cache)
            fresh = bool(cache) and time.monotonic() - cache["at"] <= LIVE_CACHE_TTL_S
        if not fresh:
            return self.send_json(
                {"error": "результаты живого поиска устарели — выполните поиск заново"}, 410)
        tenders = cache["tenders"]
        if not tenders:
            return self.send_json({"error": "последний поиск не нашёл закупок"}, 400)
        res = self.storage.upsert_many(tenders)
        self.send_json({"ok": True, "new": len(res.new), "changed": len(res.changed),
                        "unchanged": len(res.unchanged), "total": len(tenders)})

    # -- ретранслятор для сайта-агрегатора ------------------------------------
    def api_relay(self) -> None:
        """Прокси для статического сайта на GitHub Pages.

        Браузер не может отправить поисковый POST на gias.by напрямую: площадка
        отвечает на preflight 403. Справочники и карточки сайт берёт сам (GET
        разрешён CORS-заголовком Access-Control-Allow-Origin: *), а поиск идёт
        сюда: маленький белый список полей, вежливая пауза между запросами.
        """
        global _relay_last
        body = self.read_json()
        kind = str(body.get("endpoint") or "")
        with _relay_lock:
            wait = RELAY_DELAY_S - (time.monotonic() - _relay_last)
            if wait > 0:
                time.sleep(wait)
            _relay_last = time.monotonic()
        session = get_relay_session()
        try:
            if kind == "search":
                payload = sanitize_search_payload(body.get("payload"))
                if payload is None:
                    return self.send_json({"error": "payload должен быть JSON-объектом с допустимыми полями"}, 400)
                return self.send_json(
                    session.post_json("https://gias.by/search/api/v1/search/purchases", payload=payload))
            if kind == "card":
                gias_id = str(body.get("id") or "").strip()
                if not UUID_RE.match(gias_id):
                    return self.send_json({"error": "идентификатор закупки неверен"}, 400)
                return self.send_json(
                    session.get_json("https://gias.by/purchase/api/v1/purchase/" + gias_id))
            return self.send_json({"error": "неизвестный тип запроса"}, 400)
        except AccessDenied as exc:
            return self.send_json({"error": str(exc)}, 502)
        except FetchError as exc:
            return self.send_json({"error": f"площадка не ответила: {exc}"}, 504)


_collect_lock = threading.Lock()
_last_collect_ts = 0.0
_live_lock = threading.Lock()
_last_live_ts = 0.0
_live_cache: dict = {}

# Ретранслятор: один сессия на процесс, пауза между запросами, строгие поля.
RELAY_DELAY_S = 3.0
_relay_lock = threading.Lock()
_relay_last = 0.0
_relay_session: PoliteSession | None = None
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
SEARCH_KEYS = {"page", "pageSize", "sortField", "sortOrder", "contextTextSearch",
               "purchaseState", "organizatorRegion", "dtCreateFrom", "dtCreateTo",
               "requestDateFrom", "requestDateTo"}


def get_relay_session() -> PoliteSession:
    global _relay_session
    with _relay_lock:
        if _relay_session is None:
            _relay_session = PoliteSession(delay=0.4, retries=2, user_agent=USER_AGENT)
        return _relay_session


def sanitize_search_payload(payload: Any) -> dict | None:
    """Оставить только известные поля поиска и безопасные значения."""
    if not isinstance(payload, dict):
        return None
    out: dict[str, Any] = {}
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
    if "page" not in out:
        out["page"] = 0
    if "pageSize" not in out:
        out["pageSize"] = 20
    out["sortField"] = out.get("sortField") or "dtCreate"
    out["sortOrder"] = out.get("sortOrder") or "DESC"
    return out


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not DB_PATH.exists():
        seed = BASE_DIR / "seed" / "tenders.sqlite3"
        if seed.exists():
            shutil.copyfile(seed, DB_PATH)
            log.info("база скопирована из снимка: %s", DB_PATH)
    storage = LockingStorage(str(DB_PATH))
    if not FILTERS_PATH.exists():
        save_filters(load_site_filters())
        log.info("созданы демо-фильтры: %s", FILTERS_PATH)

    Handler.storage = storage
    Handler.collector = Collector(storage)
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    log.info("сайт запущен на http://0.0.0.0:%d, база: %s", PORT, DB_PATH)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        storage.close()


if __name__ == "__main__":
    main()
