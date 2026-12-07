"""Хранилище: уникальность, изменения, полнотекстовый поиск."""

from __future__ import annotations

from tender_monitor.db import Query, Storage, fts_expression
from tender_monitor.schema import Tender


def make(number: str, title: str, **kwargs) -> Tender:
    base = dict(source="gias", external_id=number, source_url=f"https://example.test/{number}",
                title=title, customer="Государственное учреждение «Пример»", customer_unp="100000001",
                is_open=True, deadline_at="2026-12-09T20:59:59+00:00", price=1000.0)
    base.update(kwargs)
    return Tender(**base)


def test_upsert_distinguishes_new_changed_unchanged(storage: Storage):
    first = storage.upsert_many([make("1", "Поставка компьютеров"), make("2", "Поставка бумаги")])
    assert len(first.new) == 2 and not first.changed and not first.unchanged

    again = storage.upsert_many([make("1", "Поставка компьютеров"), make("2", "Поставка бумаги")])
    assert len(again.unchanged) == 2 and not again.new and not again.changed

    changed = storage.upsert_many([make("1", "Поставка компьютеров", price=2000.0)])
    assert len(changed.changed) == 1 and not changed.new

    rows = storage.by_ids(changed.changed)
    assert rows[0].price == 2000.0
    assert storage.stats()["total"] == 2  # дублей не появилось


def test_full_text_search_by_word_prefix(storage: Storage):
    storage.upsert_many([
        make("1", "Поставка компьютеров и мониторов"),
        make("2", "Ремонт принтеров"),
        make("3", "Подписка на периодические издания"),
    ])

    def find(keywords, columns=("title", "description", "customer")):
        return sorted(t.external_id for t in storage.query(Query(fts=fts_expression(keywords, columns))))

    assert find(["компьютер"]) == ["1"]          # «компьютер» находит «компьютеров»
    assert find(["компьютер", "принтер"]) == ["1", "2"]  # хотя бы одно из слов
    assert find(["подписка на периодические"]) == ["3"]  # фраза из нескольких слов
    assert find(["бумага"]) == []
    assert find(["пример"], columns=("customer",)) == ["1", "2", "3"]  # поиск по заказчику
    assert find(["пример"], columns=("title",)) == []       # в названии заказчика нет


def test_hidden_records_are_not_returned(storage: Storage):
    res = storage.upsert_many([make("1", "Первая"), make("2", "Вторая")])
    assert storage.set_hidden(res.new[:1]) == 1
    visible = storage.by_ids(res.new)
    assert [t.external_id for t in visible] == ["2"]
    assert storage.set_hidden(res.new[:1], hidden=False) == 1
    assert len(storage.by_ids(res.new)) == 2


def test_open_with_deadline_filters_closed_and_out_of_range(storage: Storage):
    storage.upsert_many([
        make("1", "Срок скоро", deadline_at="2026-12-07T10:00:00+00:00"),
        make("2", "Срок далеко", deadline_at="2026-12-20T10:00:00+00:00"),
        make("3", "Уже закрыта", deadline_at="2026-12-07T10:00:00+00:00", is_open=False),
    ])
    rows = storage.open_with_deadline("2026-12-06T00:00:00+00:00", "2026-12-08T00:00:00+00:00")
    assert [t.external_id for t in rows] == ["1"]
