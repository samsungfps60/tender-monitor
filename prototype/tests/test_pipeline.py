"""Конвейер целиком: собрать → сохранить → отобрать → отправить (Telegram имитируется)."""

from __future__ import annotations

from datetime import timedelta

from tender_monitor.criteria import Criteria
from tender_monitor.db import utcnow
from tender_monitor.notify import KIND_DEADLINE, KIND_DIGEST, KIND_NEW, Telegram
from tender_monitor.pipeline import Pipeline
from tender_monitor.schema import Tender
from tender_monitor.sources import Source

DEADLINE = (utcnow() + timedelta(hours=30)).isoformat(timespec="seconds")


def make(number: str, title: str, **kwargs) -> Tender:
    base = dict(source="gias", external_id=number, source_url=f"https://example.test/{number}", title=title,
                is_open=True, status="Подача предложений", deadline_at=DEADLINE, price=1000.0)
    base.update(kwargs)
    return Tender(**base)


class FakeSource(Source):
    name = "gias"
    title = "Тестовая площадка"

    def __init__(self, records: list[Tender]):
        self.records = records

    def collect(self, since=None):
        return list(self.records)


class FailingSource(Source):
    name = "icetrade"
    title = "Площадка без доступа"

    def collect(self, since=None):
        from tender_monitor.http import AccessDenied

        raise AccessDenied("GET https://example.test: ответ 403")


def telegram_for(server) -> Telegram:
    return Telegram("1:ABC", "42", api_base=f"http://127.0.0.1:{server.server_address[1]}", min_interval=0)


def test_run_stores_matches_and_notifies_each_once(storage, fake_telegram):
    pipe = Pipeline(storage, telegram_for(fake_telegram))
    crit = Criteria(name="компьютеры", keywords_any=["компьютер"])
    source = FakeSource([make("1", "Поставка компьютеров"), make("2", "Поставка бумаги"),
                         make("3", "Ремонт компьютеров")])
    report = pipe.run([source], [crit], first_run_hours=24)
    assert report.collected == {"gias": 3} and len(report.upsert.new) == 3
    assert report.matched == {"компьютеры": 2} and report.sent == 2 and report.failed == 0
    assert len(fake_telegram.requests) == 2 and storage.stats()["notified"] == 2
    assert storage.get_state("last_run")

    again = pipe.run([source], [crit])          # ничего не изменилось — новых уведомлений нет
    assert again.sent == 0 and len(fake_telegram.requests) == 2
    assert len(again.upsert.unchanged) == 3


def test_changed_record_is_saved_but_not_resent(storage, fake_telegram):
    pipe = Pipeline(storage, telegram_for(fake_telegram))
    crit = Criteria(name="всё открытое")
    pipe.run([FakeSource([make("1", "Старое название")])], [crit])
    report = pipe.run([FakeSource([make("1", "Новое название", price=2000.0)])], [crit])
    assert len(report.upsert.changed) == 1 and report.sent == 0 and report.skipped == 1
    assert storage.by_ids(report.upsert.changed)[0].title == "Новое название"


def test_source_without_access_does_not_stop_other_sources(storage, caplog):
    pipe = Pipeline(storage, None)
    report = pipe.run([FailingSource(), FakeSource([make("1", "Запись")])], [Criteria(name="всё", notify=False)])
    assert report.collected == {"gias": 1}
    assert any("ответ 403" in rec.message for rec in caplog.records)


def test_without_telegram_messages_go_to_console_and_stay_unsent(storage, capsys):
    pipe = Pipeline(storage, None)
    pipe.run([FakeSource([make("1", "Поставка компьютеров")])], [Criteria(name="к", keywords_any=["компьютер"])])
    assert "Поставка компьютеров" in capsys.readouterr().out
    assert storage.stats()["notified"] == 0


def test_notify_limit_per_first_run(storage, capsys):
    pipe = Pipeline(storage, None, max_notify_per_filter=2)
    records = [make(str(i), f"Компьютеры, партия {i}") for i in range(5)]
    report = pipe.run([FakeSource(records)], [Criteria(name="к", keywords_any=["компьютер"])])
    assert report.sent == 2 and report.skipped == 3            # остальные сохранены, но не отправлены
    assert len(storage.stats()["by_source"]) == 1 and storage.stats()["total"] == 5


def test_digest_sends_one_message_per_filter(storage, fake_telegram):
    pipe = Pipeline(storage, telegram_for(fake_telegram))
    crit = Criteria(name="к", keywords_any=["компьютер"])
    pipe.run([FakeSource([make("1", "Компьютеры"), make("2", "Бумага")])], [crit], notify=False)
    assert pipe.digest([crit], hours=24) == 1
    assert "Новых подходящих закупок: 1" in fake_telegram.requests[0][1]["text"]


def test_deadline_reminder_is_sent_once(storage, fake_telegram):
    pipe = Pipeline(storage, telegram_for(fake_telegram))
    pipe.run([FakeSource([make("1", "Компьютеры", deadline_at=(utcnow() + timedelta(hours=20)).isoformat(timespec="seconds")),
                          make("2", "Бумага", is_open=False)])], [], notify=False)
    assert pipe.remind(hours_before=24) == 1
    assert pipe.remind(hours_before=24) == 0                     # повторно не напоминаем
    assert "Срок подачи заканчивается" in fake_telegram.requests[0][1]["text"]
    kinds = [r[0] for r in storage.conn.execute("SELECT kind FROM notifications")]
    assert kinds == [KIND_DEADLINE]
