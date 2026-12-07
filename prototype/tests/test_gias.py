"""Коллектор ГИАС на реальных образцах ответов (без обращений к сайту)."""

from __future__ import annotations

from datetime import datetime, timezone

from conftest import FakeSession, load_fixture

from tender_monitor.sources.gias import GiasSource, ms_to_iso, to_ms

OPEN_ID = "8483400c-4cc6-4bb4-a7a5-c39679b85e2b"


def source_with(session: FakeSession) -> GiasSource:
    src = GiasSource(session)
    src.load_directories()
    return src


def test_normalize_real_open_card():
    src = source_with(FakeSession(pages=[]))
    t = src.normalize(load_fixture("gias_card_open.json"))
    assert (t.source, t.external_id) == ("gias", "4946253")
    assert t.title.startswith("Компьютер, монитор и периферийное оборудование")
    assert t.customer_unp == "591034011" and t.customer.startswith("Государственное учреждение")
    assert t.customer_location.startswith("230023, Гродненская обл.")
    assert t.region == "Гродненская обл."            # код региона 4 → название из справочника
    assert t.procedure_type == "Закупка из одного источника на ЭТП"
    assert t.status == "Подача документов/сведений" and t.is_open
    assert t.price == 8440.9 and t.currency == "BYN"
    assert t.published_at.startswith("2026-12-06T14:53") and t.published_at.endswith("+00:00")
    assert t.deadline_at == "2026-12-07T20:59:59+00:00"   # 23:59 по минскому времени
    assert t.etp_url == "https://goszakupki.by/single-source/view/3913816"
    assert t.source_url == "https://gias.by/gias/#/purchase/current/" + OPEN_ID
    assert len(t.documents) == 3 and all(d["url"].startswith("https://") for d in t.documents)
    assert "Лот 1. Системный блок" in t.description
    assert "26.20.15.000" in t.description            # коды ОКРБ из лотов


def test_normalize_closed_card_with_null_lists():
    t = source_with(FakeSession(pages=[])).normalize(load_fixture("gias_card.json"))
    assert t.external_id == "4946254" and not t.is_open and t.status == "Договор подписан"
    assert t.deadline_at == "" and t.documents == []   # links = null, requestDate = null


def test_time_conversion():
    assert ms_to_iso(1796677199000) == "2026-12-07T20:59:59+00:00"
    assert ms_to_iso(None) == ""
    moment = datetime(2026, 12, 1, tzinfo=timezone.utc)
    assert ms_to_iso(to_ms(moment)) == "2026-12-01T00:00:00+00:00"   # прямое и обратное преобразование


def test_iter_list_follows_pages(gias_pages):
    session = FakeSession(gias_pages)
    items = list(GiasSource(session).iter_list())
    assert len(items) == 5
    assert [p["page"] for kind, p in session.requests if kind == "POST"] == [0, 1]


def test_collect_requests_card_for_every_item(gias_pages):
    session = FakeSession(gias_pages, cards={OPEN_ID: load_fixture("gias_card_open.json")})
    since = datetime(2026, 12, 1, tzinfo=timezone.utc)
    rows = GiasSource(session, page_size=3).collect(since=since)
    assert len(rows) == 5
    posts = [payload for kind, payload in session.requests if kind == "POST"]
    assert posts[0]["dtCreateFrom"] == to_ms(since) and posts[0]["pageSize"] == 3
    assert "dtCreateTo" not in posts[0]
    opened = [t for t in rows if t.external_id == "4946253"][0]
    assert opened.is_open and len(opened.documents) == 3
