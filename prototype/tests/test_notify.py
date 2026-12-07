"""Уведомления: формат сообщений и обмен с Bot API на локальном имитаторе."""

from __future__ import annotations

import json

import pytest

from tender_monitor.notify import Telegram, TelegramError, fmt_dt, fmt_money, format_deadline, format_digest, format_new
from tender_monitor.schema import Tender

TENDER = Tender(
    source="gias", external_id="4946253", source_url="https://gias.by/gias/#/purchase/current/abc",
    title="Компьютер, монитор и периферийное оборудование <для ГУК> & партнёров",
    customer='Государственное учреждение "Гродненский центр"', customer_unp="591034011", region="Гродненская обл.",
    procedure_type="Закупка из одного источника на ЭТП", status="Подача документов/сведений", is_open=True,
    deadline_at="2026-12-09T20:59:59+00:00", price=8440.9,
)


def api_base(server) -> str:
    return f"http://127.0.0.1:{server.server_address[1]}"


def test_helpers_format_numbers_and_dates():
    assert fmt_money(8440.9) == "8 440,90 BYN"
    assert fmt_money(1234567.5) == "1 234 567,50 BYN"
    assert fmt_money(None) == "не указана"
    assert fmt_dt("2026-12-09T20:59:59+00:00") == "09.12.2026 23:59"   # минское время
    assert fmt_dt("") == "не указан"


def test_message_is_html_with_escaped_text():
    text = format_new(TENDER, "Компьютеры")
    assert "Новая закупка · фильтр «Компьютеры»" in text
    assert "<b>Компьютер, монитор и периферийное оборудование &lt;для ГУК&gt; &amp; партнёров</b>" in text
    assert "8 440,90 BYN" in text and "09.12.2026 23:59" in text and "УНП 591034011" in text


def test_send_message_passes_chat_markup_and_button(fake_telegram):
    tg = Telegram("123:ABC", "42", api_base=api_base(fake_telegram), min_interval=0)
    result = tg.send_message(format_new(TENDER, "Фильтр"), url=TENDER.source_url)
    path, body = fake_telegram.requests[0]
    assert path == "/bot123:ABC/sendMessage"
    assert body["chat_id"] == "42" and body["parse_mode"] == "HTML"
    assert body["disable_web_page_preview"] is True
    button = json.loads(body["reply_markup"])["inline_keyboard"][0][0]
    assert button == {"text": "Открыть на площадке", "url": TENDER.source_url}
    assert result["message_id"] == 1


def test_send_message_waits_after_429_and_retries(fake_telegram):
    fake_telegram.fail_first = True
    tg = Telegram("123:ABC", "42", api_base=api_base(fake_telegram), min_interval=0)
    result = tg.send_message("первое сообщение")
    assert result["message_id"] == 2 and len(fake_telegram.requests) == 2


def test_api_error_is_reported(fake_telegram):
    fake_telegram.error = (400, "Bad Request: chat not found")
    tg = Telegram("123:ABC", "42", api_base=api_base(fake_telegram), min_interval=0)
    with pytest.raises(TelegramError, match="chat not found"):
        tg.send_message("привет")


def test_missing_token_is_an_error():
    with pytest.raises(TelegramError):
        Telegram("", "42")


def test_digest_and_deadline_messages():
    digest = format_digest("Фильтр", [TENDER] * 30)
    assert "Новых подходящих закупок: 30" in digest and "и ещё 5" in digest
    assert "Сводка за сутки" in digest and "за 2 ч" not in digest
    assert "Сводка за 2 ч" in format_digest("Фильтр", [TENDER], hours=2)
    reminder = format_deadline(TENDER, "Фильтр")
    assert "Срок подачи заканчивается" in reminder and "09.12.2026 23:59" in reminder
