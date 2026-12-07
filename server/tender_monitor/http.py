"""Аккуратный HTTP-клиент: пауза между запросами, повторы с паузой, архив ответов.

Правила, которым следует клиент:
- не чаще одного запроса в ``delay`` секунд (щадящий режим для площадки);
- повторы только при сбоях соединения и ответах 429/5xx, с растущей паузой;
- ответ 403 не повторяется и не обходится: он означает, что площадка не хочет
  автоматических обращений, и коллектор обязан остановиться;
- каждое полученное тело сохраняется в архив, чтобы разобрать его заново
  можно было без повторного запроса.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import datetime, timezone
from typing import Any

import requests


class AccessDenied(Exception):
    """Площадка отказала в доступе (403, 401) — обходить это нельзя."""


class FetchError(Exception):
    """Не удалось получить ответ после всех повторов."""


class PoliteSession:
    def __init__(
        self,
        delay: float = 2.0,
        retries: int = 3,
        backoff: float = 2.0,
        timeout: float = 30.0,
        user_agent: str = "",
        verify: str | bool = True,
        archive_dir: str | None = None,
    ):
        # В заголовках допустим только latin-1: кириллица в User-Agent вызывает ошибку.
        self.user_agent = user_agent.encode("latin-1", "ignore").decode("latin-1")
        self.delay = delay
        self.retries = retries
        self.backoff = backoff
        self.timeout = timeout
        self.verify = verify
        self.archive_dir = archive_dir
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": self.user_agent,
            "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
            "Accept-Language": "ru-RU,ru;q=0.9",
        })
        self._last_request = 0.0
        self.requests_count = 0

    # -- служебное -----------------------------------------------------------
    def _throttle(self) -> None:
        pause = self.delay - (time.monotonic() - self._last_request)
        if pause > 0:
            time.sleep(pause)
        self._last_request = time.monotonic()

    def _archive(self, method: str, url: str, resp: requests.Response) -> str | None:
        if not self.archive_dir:
            return None
        os.makedirs(self.archive_dir, exist_ok=True)
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        name = f"{digest}.bin"
        with open(os.path.join(self.archive_dir, name), "wb") as fh:
            fh.write(resp.content)
        meta = {
            "url": url, "method": method, "status": resp.status_code,
            "content_type": resp.headers.get("content-type", ""),
            "fetched_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "sha256": hashlib.sha256(resp.content).hexdigest(),
        }
        with open(os.path.join(self.archive_dir, name + ".json"), "w", encoding="utf-8") as fh:
            json.dump(meta, fh, ensure_ascii=False, indent=1)
        return name

    # -- запросы ---------------------------------------------------------------
    def request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        """Выполнить запрос с паузой и повторами; вернуть ответ с кодом 2xx."""
        kwargs.setdefault("timeout", self.timeout)
        kwargs.setdefault("verify", self.verify)
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            self._throttle()
            try:
                resp = self.session.request(method, url, **kwargs)
            except requests.RequestException as exc:
                last_error = FetchError(f"{method} {url}: сбой соединения — {exc}")
                resp = None
            else:
                self.requests_count += 1
                self._archive(method, url, resp)
                if 200 <= resp.status_code < 300:
                    return resp
                if resp.status_code in (401, 403):
                    raise AccessDenied(
                        f"{method} {url}: ответ {resp.status_code}. Площадка закрывает доступ "
                        "автоматическим клиентам; обходить это нельзя, коллектор остановлен."
                    )
                if resp.status_code == 404:
                    return resp  # отсутствие страницы — не ошибка сети, пусть решает вызывающий
                last_error = FetchError(f"{method} {url}: ответ {resp.status_code}")
            if attempt < self.retries:
                time.sleep(self.backoff * (2 ** attempt))
        raise last_error or FetchError(f"{method} {url}: нет ответа")

    def get(self, url: str, **kwargs: Any) -> requests.Response:
        return self.request("GET", url, **kwargs)

    def post(self, url: str, **kwargs: Any) -> requests.Response:
        return self.request("POST", url, **kwargs)

    def get_json(self, url: str, **kwargs: Any) -> Any:
        return self.get(url, **kwargs).json()

    def post_json(self, url: str, payload: dict[str, Any], **kwargs: Any) -> Any:
        return self.post(url, json=payload, **kwargs).json()

    def close(self) -> None:
        self.session.close()
