"""Критерии выборки: один сохранённый фильтр — одно правило уведомлений.

Фильтр описывается в ``config.yaml`` и применяется дважды: при обходе новых
записей конвейером (уведомления) и при поиске по всей базе (команда search).
Слова ищутся по началу слова без учёта регистра, поэтому «компьютер» находит
и «компьютеры», и «компьютеров» — это заменяет морфологический словарь.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from typing import Any, Iterable

from . import db
from .schema import Tender

SEARCH_FIELDS = ("title", "description", "customer", "documents_text")


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _contains(text: str, keyword: str) -> bool:
    """True, если ``text`` содержит ключевую фразу с начала слова."""
    words = [re.escape(w) for w in re.split(r"\s+", _norm(keyword)) if w]
    if not words:
        return False
    pattern = r"(?<!\w)" + r"\s+".join(words)
    return re.search(pattern, text, flags=re.IGNORECASE | re.UNICODE) is not None


def _digits(text: str) -> str:
    return re.sub(r"\D", "", text or "")


def _parse_iso(value: str) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


@dataclass
class Criteria:
    """Сохранённый фильтр. Пустой список в поле означает «без ограничения»."""

    name: str = "без имени"
    sources: list[str] = field(default_factory=list)
    # хотя бы одно из слов / все слова / ни одного из слов
    keywords_any: list[str] = field(default_factory=list)
    keywords_all: list[str] = field(default_factory=list)
    keywords_none: list[str] = field(default_factory=list)
    # где искать слова: title, description, customer, documents_text
    search_fields: list[str] = field(default_factory=lambda: list(SEARCH_FIELDS[:3]))
    regions: list[str] = field(default_factory=list)
    customers_unp: list[str] = field(default_factory=list)
    customers_any: list[str] = field(default_factory=list)
    procedure_types: list[str] = field(default_factory=list)
    statuses: list[str] = field(default_factory=list)
    only_open: bool = True
    price_min: float | None = None
    price_max: float | None = None
    # отбрасывать закупки, до конца подачи которых осталось меньше N часов
    min_hours_before_deadline: float | None = None
    notify: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Criteria":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})

    # -- проверка записи ---------------------------------------------------
    def haystack(self, t: Tender) -> str:
        return " \n ".join(str(getattr(t, name) or "") for name in self.search_fields if name in SEARCH_FIELDS)

    def matches(self, t: Tender, now: datetime | None = None) -> tuple[bool, str]:
        """Вернуть (подходит ли запись, причина отказа). Причина пустая, если подходит."""
        if self.sources and t.source not in self.sources:
            return False, f"источник {t.source} вне фильтра"
        if self.only_open and not t.is_open:
            return False, f"закупка не открыта ({t.status or 'без статуса'})"
        if self.regions:
            place = f"{t.region} {t.customer_location}"
            if not any(_contains(place, r) for r in self.regions):
                return False, "регион не подходит"
        if self.customers_unp and _digits(t.customer_unp) not in {_digits(u) for u in self.customers_unp}:
            return False, "УНП заказчика не подходит"
        if self.customers_any and not any(_contains(t.customer, c) for c in self.customers_any):
            return False, "заказчик не подходит"
        if self.procedure_types and not any(_contains(t.procedure_type, p) for p in self.procedure_types):
            return False, f"тип процедуры не подходит ({t.procedure_type})"
        if self.statuses and not any(_contains(t.status, s) for s in self.statuses):
            return False, f"статус не подходит ({t.status})"
        # Сумма известна не у всех площадок: если она не указана, по сумме не отбрасываем.
        if self.price_min is not None or self.price_max is not None:
            if t.price is not None:
                if self.price_min is not None and t.price < self.price_min:
                    return False, "сумма меньше минимума"
                if self.price_max is not None and t.price > self.price_max:
                    return False, "сумма больше максимума"
        if self.min_hours_before_deadline is not None:
            deadline = _parse_iso(t.deadline_at)
            now = now or db.utcnow()
            if deadline is None or (deadline - now).total_seconds() < self.min_hours_before_deadline * 3600:
                return False, "до конца подачи осталось меньше заданного времени"
        text = self.haystack(t)
        if self.keywords_any and not any(_contains(text, k) for k in self.keywords_any):
            return False, "нет ни одного из ключевых слов"
        for k in self.keywords_all:
            if not _contains(text, k):
                return False, f"нет обязательного слова «{k}»"
        for k in self.keywords_none:
            if _contains(text, k):
                return False, f"найдено минус-слово «{k}»"
        return True, ""

    def explain(self, t: Tender, now: datetime | None = None) -> str:
        ok, reason = self.matches(t, now)
        return "подходит" if ok else f"не подходит: {reason}"

    # -- поисковый запрос по всей базе ---------------------------------------
    def query(self, limit: int = 200) -> db.Query:
        """Предфильтр в SQL: структурные поля и полнотекстовый поиск по словам.

        Окончательную проверку всё равно делает :meth:`matches`.
        """
        where: list[str] = []
        params: list[Any] = []
        if self.sources:
            where.append("t.source IN (%s)" % ",".join("?" for _ in self.sources))
            params.extend(self.sources)
        if self.only_open:
            where.append("t.is_open=1")
        if self.price_min is not None:
            where.append("(t.price IS NULL OR t.price >= ?)")
            params.append(self.price_min)
        if self.price_max is not None:
            where.append("(t.price IS NULL OR t.price <= ?)")
            params.append(self.price_max)
        if self.customers_unp:
            where.append("t.customer_unp IN (%s)" % ",".join("?" for _ in self.customers_unp))
            params.extend(_digits(u) for u in self.customers_unp)
        keywords = self.keywords_any or self.keywords_all
        cols = [c for c in self.search_fields if c in SEARCH_FIELDS]
        return db.Query(fts=db.fts_expression(keywords, cols) if keywords else None,
                        where=where, params=params, limit=limit)

    def select(self, storage: db.Storage, limit: int = 200) -> list[Tender]:
        """Найти в базе все записи, подходящие под фильтр (скрытые не показываются)."""
        q = self.query(limit=max(limit * 4, 1000))
        q.where = [*q.where, "t.hidden=0"]
        rows = storage.query(q)
        out = []
        for t in rows:
            ok, _ = self.matches(t)
            if ok:
                out.append(t)
                if len(out) >= limit:
                    break
        return out


def load_filters(items: Iterable[dict[str, Any]]) -> list[Criteria]:
    return [Criteria.from_dict(item) for item in items or []]
