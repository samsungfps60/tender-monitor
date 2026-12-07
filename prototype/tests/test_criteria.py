"""Критерии выборки: слова, минус-слова, регионы, сумма, срок, УНП."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from tender_monitor.criteria import Criteria
from tender_monitor.db import Storage
from tender_monitor.schema import Tender

NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
SOON = (NOW + timedelta(hours=30)).isoformat(timespec="seconds")
TOO_SOON = (NOW + timedelta(hours=2)).isoformat(timespec="seconds")


def make(number: str, title: str, **kwargs) -> Tender:
    base = dict(source="gias", external_id=number, source_url="", title=title, customer="ГУ «Гродненский центр»",
                customer_unp="591034011", customer_location="230023, Гродненская обл., г. Гродно", region="Гродненская обл.",
                procedure_type="открытый конкурс", status="Подача предложений", is_open=True, price=5000.0,
                deadline_at=SOON)
    base.update(kwargs)
    return Tender(**base)


def test_keywords_any_all_none():
    crit = Criteria(keywords_any=["компьютер", "принтер"], keywords_all=["поставка"],
                    keywords_none=["ремонт", "заправка"])
    assert crit.matches(make("1", "Поставка компьютеров и мониторов"), NOW)[0]
    assert crit.matches(make("2", "Поставка принтеров"), NOW)[0]
    assert not crit.matches(make("3", "Поставка бумаги"), NOW)[0]            # нет ни одного из слов
    assert not crit.matches(make("4", "Компьютеры в сборе"), NOW)[0]         # нет обязательного слова
    assert not crit.matches(make("5", "Поставка компьютеров, ремонт и заправка"), NOW)[0]  # минус-слово
    ok, reason = crit.matches(make("3", "Поставка бумаги"), NOW)
    assert reason == "нет ни одного из ключевых слов"


def test_words_are_found_by_prefix_and_case_insensitive():
    crit = Criteria(keywords_any=["МФУ"])
    assert crit.matches(make("1", "Закупка МФУ и картриджей"), NOW)[0]
    crit = Criteria(keywords_any=["бумаг"])
    assert crit.matches(make("2", "Поставка бумаги офсетной"), NOW)[0]   # «бумаг» находит «бумаги»
    assert not crit.matches(make("3", "Бумажные салфетки"), NOW)[0]      # начало слова другое: «бумаж-»


def test_structured_filters():
    crit = Criteria(regions=["Гродненская обл."], procedure_types=["открытый конкурс"], price_min=1000,
                    price_max=10000, min_hours_before_deadline=24, customers_unp=["591034011"])
    assert crit.matches(make("1", "Что угодно"), NOW)[0]
    assert not crit.matches(make("2", "Что угодно", region="Минская обл.", customer_location="г. Минск"), NOW)[0]
    assert not crit.matches(make("3", "Что угодно", procedure_type="электронный аукцион"), NOW)[0]
    assert not crit.matches(make("4", "Что угодно", price=500.0), NOW)[0]
    assert crit.matches(make("5", "Сумма не указана", price=None), NOW)[0]   # без суммы не отбрасываем
    assert not crit.matches(make("6", "Срок совсем скоро", deadline_at=TOO_SOON), NOW)[0]
    assert not crit.matches(make("7", "Другой заказчик", customer_unp="100000001"), NOW)[0]
    assert crit.matches(make("8", "УНП с пробелами", customer_unp=" 591034011 "), NOW)[0]


def test_only_open_and_statuses():
    assert not Criteria().matches(make("1", "Закрыта", is_open=False, status="Договор подписан"), NOW)[0]
    assert Criteria(only_open=False).matches(make("1", "Закрыта", is_open=False), NOW)[0]
    assert Criteria(statuses=["Подача"]).matches(make("2", "Открыта"), NOW)[0]
    assert not Criteria(statuses=["Отменена"]).matches(make("2", "Открыта"), NOW)[0]


def test_select_from_storage(storage: Storage):
    storage.upsert_many([
        make("1", "Поставка компьютеров"),
        make("2", "Ремонт компьютеров"),
        make("3", "Поставка бумаги"),
    ])
    crit = Criteria(name="тест", keywords_any=["компьютер"], keywords_none=["ремонт"])
    assert [t.external_id for t in crit.select(storage)] == ["1"]
