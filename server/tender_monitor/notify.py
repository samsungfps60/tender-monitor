"""Уведомления в Telegram через Bot API.

Для личного мониторинга достаточно одного метода sendMessage: сообщение в
HTML-разметке и кнопка со ссылкой на площадку. Библиотека aiogram нужна только
если планируется интерактивный бот с обработкой нажатий.
"""

from __future__ import annotations

import html
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

from .schema import Tender

log = logging.getLogger("tender_monitor.telegram")

API_BASE = "https://api.telegram.org"
MINSK_TZ = timezone(timedelta(hours=3))
SOURCE_TITLES = {"gias": "ГИАС", "goszakupki": "ЭТП goszakupki.by", "icetrade": "ИС «Тендеры»", "butb": "БУТБ"}
# Виды уведомлений; для каждой пары «закупка + фильтр» каждый вид отправляется один раз.
KIND_NEW, KIND_DIGEST, KIND_DEADLINE = "new", "digest", "deadline"


class TelegramError(Exception):
    """Telegram не принял сообщение."""


def fmt_money(price: float | None, currency: str = "BYN") -> str:
    if price is None:
        return "не указана"
    whole, _, frac = f"{price:,.2f}".partition(".")
    return f"{whole.replace(',', ' ')},{frac} {currency}"


def fmt_dt(value: str) -> str:
    """ISO-8601 → «09.12.2026 23:59» по минскому времени."""
    try:
        return datetime.fromisoformat(value).astimezone(MINSK_TZ).strftime("%d.%m.%Y %H:%M")
    except (TypeError, ValueError):
        return "не указан"


def _link(url: str) -> str:
    return html.escape(url)


def format_new(t: Tender, filter_name: str) -> str:
    lines = [
        f'🔔 <b>Новая закупка · фильтр «{html.escape(filter_name)}»</b>',
        f"<b>{html.escape(t.title)}</b>",
        "",
        f"№ {html.escape(t.external_id)} · {html.escape(SOURCE_TITLES.get(t.source, t.source))}",
        f"Заказчик: {html.escape(t.customer)}" + (f" (УНП {html.escape(t.customer_unp)})" if t.customer_unp else ""),
    ]
    if t.region:
        lines.append(f"Регион: {html.escape(t.region)}")
    if t.procedure_type:
        lines.append(f"Процедура: {html.escape(t.procedure_type)}")
    lines += [
        f"Сумма: {fmt_money(t.price, t.currency)}",
        f"Подача до: {fmt_dt(t.deadline_at)}",
        f"Статус: {html.escape(t.status)}",
    ]
    return "\n".join(lines)


def format_deadline(t: Tender, filter_name: str = "") -> str:
    title = f" · фильтр «{html.escape(filter_name)}»" if filter_name else ""
    return "\n".join([
        f"⏰ <b>Срок подачи заканчивается{title}</b>",
        f"<b>{html.escape(t.title)}</b>",
        "",
        f"№ {html.escape(t.external_id)} · {html.escape(t.customer)}",
        f"Подача до: {fmt_dt(t.deadline_at)}",
    ])


def format_digest(filter_name: str, tenders: list[Tender], hours: float = 24) -> str:
    period = "за сутки" if hours == 24 else f"за {hours:g} ч"
    lines = [f"📅 <b>Сводка {period} · фильтр «{html.escape(filter_name)}»</b>",
             f"Новых подходящих закупок: {len(tenders)}", ""]
    for t in tenders[:25]:
        lines.append(f"• <b>{html.escape(t.title[:160])}</b>")
        lines.append(f"   № {html.escape(t.external_id)} · {fmt_money(t.price, t.currency)} · "
                     f"до {fmt_dt(t.deadline_at)}")
    if len(tenders) > 25:
        lines.append(f"… и ещё {len(tenders) - 25} (полный список: команда search)")
    return "\n".join(lines)


class Telegram:
    """Отправка сообщений с соблюдением лимитов Telegram.

    Лимиты: не более одного сообщения в секунду в один чат и около 30 сообщений
    в секунду при рассылке. При ответе 429 Bot API сообщает в поле retry_after,
    сколько секунд подождать, — отправка повторяется после этой паузы.
    """

    def __init__(self, bot_token: str, chat_id: str, api_base: str = API_BASE,
                 min_interval: float = 1.1, timeout: float = 20.0, session: requests.Session | None = None):
        if not bot_token or not chat_id:
            raise TelegramError("Не заданы telegram.bot_token и telegram.chat_id (см. README, шаг 2)")
        self.api = f"{api_base.rstrip('/')}/bot{bot_token}"
        self.chat_id = str(chat_id)
        self.min_interval = min_interval
        self.timeout = timeout
        self.session = session or requests.Session()
        self._last_send = 0.0
        self.sent = 0

    def send_message(self, text: str, url: str = "", url_text: str = "Открыть на площадке") -> dict[str, Any]:
        if len(text) > 4096:
            text = text[:4090] + "\n…"
        payload: dict[str, Any] = {
            "chat_id": self.chat_id, "text": text,
            "parse_mode": "HTML", "disable_web_page_preview": True,
        }
        if url:
            payload["reply_markup"] = json.dumps({"inline_keyboard": [[{"text": url_text, "url": url}]]})
        for attempt in range(6):
            pause = self.min_interval - (time.monotonic() - self._last_send)
            if pause > 0:
                time.sleep(pause)
            resp = self.session.post(self.api + "/sendMessage", json=payload, timeout=self.timeout)
            data = resp.json()
            if data.get("ok"):
                self._last_send = time.monotonic()
                self.sent += 1
                return data["result"]
            if resp.status_code == 429 or data.get("error_code") == 429:
                wait = int((data.get("parameters") or {}).get("retry_after", 5)) + 1
                log.warning("Telegram: лимит отправки, пауза %d с", wait)
                time.sleep(min(wait, 60))
                continue
            raise TelegramError(f"{data.get('error_code')}: {data.get('description')}")
        raise TelegramError("Telegram: не удалось отправить сообщение после нескольких повторов")

    def test(self) -> dict[str, Any]:
        return self.send_message("✅ Связь работает. Это проверочное сообщение личного мониторинга закупок.")
