"""Общие приспособления для тестов: временная база, образцы ответов ГИАС, имитатор Telegram."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from tender_monitor.db import Storage

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


@pytest.fixture
def storage(tmp_path: Path):
    store = Storage(str(tmp_path / "test.sqlite3"))
    yield store
    store.close()


class FakeSession:
    """Заменяет HTTP-клиент коллектора ГИАС: отвечает данными из папки fixtures."""

    def __init__(self, pages: list[dict[str, Any]], cards: dict[str, dict[str, Any]] | None = None):
        self.pages = pages
        self.cards = cards or {}
        self.requests: list[tuple[str, Any]] = []
        self.requests_count = 0

    def get_json(self, url: str) -> Any:
        self.requests_count += 1
        self.requests.append(("GET", url))
        if url.endswith("/gos_proc"):
            return load_fixture("gias_gos_proc.json")
        if url.endswith("/regions"):
            return load_fixture("gias_regions.json")
        if url.endswith("/industries_langs"):
            return [{"id": 117, "lang": "ru", "title": "Другое", "uuid": "x"}]
        pid = url.rsplit("/", 1)[-1]
        if pid in self.cards:
            return self.cards[pid]
        return load_fixture("gias_card.json")

    def post_json(self, url: str, payload: dict[str, Any]) -> Any:
        self.requests_count += 1
        self.requests.append(("POST", payload))
        return self.pages[payload["page"]]


@pytest.fixture
def gias_pages() -> list[dict[str, Any]]:
    """Список из образца делится на две страницы по 3 и 2 записи."""
    content = load_fixture("gias_list.json")["content"]
    return [
        {"content": content[:3], "last": False, "totalElements": len(content)},
        {"content": content[3:], "last": True, "totalElements": len(content)},
    ]


class _FakeTelegramHandler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:  # noqa: N802 - имя метода из BaseHTTPRequestHandler
        server: FakeTelegramServer = self.server  # type: ignore[assignment]
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length) or b"{}")
        server.requests.append((self.path, body))
        if server.error:
            self._reply(server.error[0], {"ok": False, "error_code": server.error[0],
                                          "description": server.error[1]})
            return
        if server.fail_first and len(server.requests) == 1:
            self._reply(429, {"ok": False, "error_code": 429, "description": "Too Many Requests",
                              "parameters": {"retry_after": 1}})
            return
        self._reply(200, {"ok": True, "result": {"message_id": len(server.requests)}})

    def _reply(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args: Any) -> None:  # без вывода в консоль тестов
        pass


class FakeTelegramServer(HTTPServer):
    def __init__(self, *args: Any, **kwargs: Any):
        super().__init__(*args, **kwargs)
        self.requests: list[tuple[str, dict[str, Any]]] = []
        self.fail_first = False
        self.error: tuple[int, str] | None = None


@pytest.fixture
def fake_telegram():
    """Локальный имитатор Bot API: записывает запросы, умеет ответить 429 один раз."""
    server = FakeTelegramServer(("127.0.0.1", 0), _FakeTelegramHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
