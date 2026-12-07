"""Конвейер: собрать → сохранить → отобрать по критериям → отправить уведомление.

Каждый этап ничего не знает об источнике данных, поэтому новая площадка —
это только новый коллектор, а фильтры и уведомления остаются прежними.

    run()       — фоновый запуск по расписанию: новые и изменённые записи
                  по всем фильтрам, уведомление на каждую подходящую закупку
    digest()    — ежедневная сводка по фильтрам за прошедшие сутки
    remind()    — напоминание о закупках, у которых заканчивается срок подачи
"""

from __future__ import annotations

import html
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Callable, Iterable

from . import db
from .criteria import Criteria
from .http import AccessDenied, FetchError
from .notify import KIND_DEADLINE, KIND_DIGEST, KIND_NEW, Telegram, TelegramError, format_deadline, format_digest, format_new
from .schema import Tender
from .sources import Source

log = logging.getLogger("tender_monitor.pipeline")


def plain_text(markup: str) -> str:
    """Убрать HTML-разметку из сообщения, когда оно выводится в консоль."""
    return html.unescape(re.sub(r"</?b>", "", markup))


@dataclass
class RunReport:
    since: datetime | None = None
    collected: dict[str, int] = field(default_factory=dict)
    upsert: db.UpsertResult | None = None
    matched: dict[str, int] = field(default_factory=dict)
    sent: int = 0
    failed: int = 0
    skipped: int = 0   # уже отправлялись ранее

    def summary(self) -> str:
        parts = [f"собрано: {self.collected or 'ничего'}"]
        if self.upsert is not None:
            parts.append(self.upsert.summary())
        if self.matched:
            parts.append("подходит по фильтрам: " + ", ".join(f"«{k}» — {v}" for k, v in self.matched.items()))
        parts.append(f"уведомлений отправлено: {self.sent}, ошибок: {self.failed}, пропущено как отправленные: {self.skipped}")
        return "; ".join(parts)


class Pipeline:
    def __init__(self, storage: db.Storage, notifier: Telegram | None = None, overlap_hours: float = 1.0,
                 max_notify_per_filter: int = 20):
        self.storage = storage
        self.notifier = notifier
        # окно захвата расширяется назад, чтобы не пропустить запись, созданную в момент прошлого запуска
        self.overlap = timedelta(hours=overlap_hours)
        self.max_notify = max_notify_per_filter

    # -- этап 1 и 2: сбор и сохранение ---------------------------------------
    def collect(self, sources: Iterable[Source], since: datetime | None) -> tuple[list[Tender], dict[str, int]]:
        collected: list[Tender] = []
        per_source: dict[str, int] = {}
        for source in sources:
            try:
                records = list(source.collect(since=since))
            except AccessDenied as exc:
                log.error("%s: %s", source.title, exc)
                continue
            except FetchError as exc:
                log.error("%s: %s", source.title, exc)
                continue
            per_source[source.name] = len(records)
            collected.extend(records)
        return collected, per_source

    # -- этап 3 и 4: отбор и уведомления --------------------------------------
    def _deliver(self, filter_name: str, tenders: list[Tender], kind: str,
                 formatter: Callable[[Tender, str], str]) -> tuple[int, int, int]:
        """Отправить по одному сообщению на запись; возвращает (отправлено, ошибок, пропущено).

        Если Telegram не настроен, сообщения печатаются в консоль и не
        помечаются как отправленные — их можно будет отправить позже.
        """
        sent = failed = skipped = 0
        for t in tenders:
            if t.db_id is None or self.storage.was_notified(t.db_id, filter_name, kind):
                skipped += 1
                continue
            if self.notifier is None:
                print(plain_text(formatter(t, filter_name)))
                print("-" * 60)
                sent += 1
                continue
            try:
                result = self.notifier.send_message(formatter(t, filter_name), url=t.source_url or t.etp_url)
            except TelegramError as exc:
                log.error("Telegram: %s", exc)
                failed += 1
                continue
            self.storage.mark_notified(t.db_id, filter_name, kind, str(result.get("message_id", "")))
            sent += 1
        return sent, failed, skipped

    def run(self, sources: Iterable[Source], filters: list[Criteria], first_run_hours: float = 24,
            notify: bool = True) -> RunReport:
        """Один проход конвейера. Возвращает отчёт о собранных и отправленном."""
        report = RunReport()
        now = db.utcnow()
        last_run = self.storage.get_state("last_run")
        since = (datetime.fromisoformat(last_run) - self.overlap) if last_run else (now - timedelta(hours=first_run_hours))
        report.since = since

        collected, per_source = self.collect(sources, since)
        report.collected = per_source
        report.upsert = self.storage.upsert_many(collected)
        candidates = self.storage.by_ids(report.upsert.new + report.upsert.changed)

        for crit in filters:
            matched = [t for t in candidates if crit.matches(t, now)[0]]
            report.matched[crit.name] = len(matched)
            if not (notify and crit.notify):
                continue
            # За один запуск отправляем не больше max_notify сообщений на фильтр: при первом
            # запуске окно в сутки может дать сотни совпадений.
            limit = self.max_notify
            sent, failed, skipped = self._deliver(crit.name, matched[:limit], KIND_NEW, format_new)
            report.sent += sent
            report.failed += failed
            report.skipped += skipped
            rest = len(matched) - limit
            if rest > 0:
                report.skipped += rest
                log.info("Фильтр «%s»: ещё %d подходящих записей сохранены без уведомления (лимит %d за запуск)",
                         crit.name, rest, limit)
        self.storage.set_state("last_run", db.iso(now))
        log.info("Конвейер: %s", report.summary())
        return report

    def digest(self, filters: list[Criteria], hours: float = 24, send: bool = True) -> int:
        """Сводка по каждому фильтру за последние ``hours`` часов; возвращает число отправленных сообщений."""
        since = db.iso(db.utcnow() - timedelta(hours=hours))
        rows = self.storage.new_since(since)
        messages = 0
        for crit in filters:
            matched = [t for t in rows if crit.matches(t)[0]]
            if not matched:
                continue
            text = format_digest(crit.name, matched, hours)
            if not send or self.notifier is None:
                print(plain_text(text))
                continue
            try:
                result = self.notifier.send_message(text)
            except TelegramError as exc:
                log.error("Telegram: %s", exc)
                continue
            for t in matched:
                if t.db_id is not None:
                    self.storage.mark_notified(t.db_id, crit.name, KIND_DIGEST, str(result.get("message_id", "")))
            messages += 1
        return messages

    def remind(self, hours_before: float = 24, send: bool = True) -> int:
        """Напомнить об открытых закупках, срок подачи которых истекает в ближайшие ``hours_before`` часов."""
        now = db.utcnow()
        rows = self.storage.open_with_deadline(db.iso(now), db.iso(now + timedelta(hours=hours_before)))
        sent = 0
        for t in rows:
            if t.db_id is None or self.storage.was_notified(t.db_id, "", KIND_DEADLINE):
                continue
            if not send:
                print(plain_text(format_deadline(t, "")))
                continue
            delivered, _, _ = self._deliver("", [t], KIND_DEADLINE, format_deadline)
            sent += delivered
        return sent
