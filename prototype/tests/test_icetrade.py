"""icetrade.by: правила robots.txt, разбор чисел и дат, разбор сохранённой страницы."""

from __future__ import annotations

from tender_monitor.schema import Tender
from tender_monitor.sources.icetrade import IcetradeSource, parse_datetime, parse_price, robots_allows

# Синтетический пример разметки: реальные селекторы берутся со страницы,
# сохранённой из браузера (см. README). Структура сайта в примере не используется.
SAMPLE_HTML = """<html><body><table>
<tr class="row">
  <td><a href="/public/ru/announce/view/123">Поставка компьютеров</a></td>
  <td class="cust">ГУ «Пример»</td><td class="price">1 500,00 BYN</td>
  <td class="dl">10.12.2026 17:00</td><td class="st">Приём заявок</td>
</tr>
<tr class="row">
  <td><a href="/public/ru/announce/view/124">Поставка бумаги</a></td>
  <td class="cust">ГУ «Другое»</td><td class="price">—</td>
  <td class="dl">11.12.2026</td><td class="st">Отменена</td>
</tr>
</table></body></html>"""

SELECTORS = {"row": "tr.row", "title": "a", "url": "a", "customer": ".cust", "price": ".price",
             "deadline": ".dl", "status": ".st"}


def test_robots_disallow_and_allow():
    text = "User-agent: *\nDisallow: /search\nDisallow: /private\nAllow: /search/open\n"
    assert not robots_allows(text, "https://icetrade.by/search?page=1")
    assert robots_allows(text, "https://icetrade.by/search/open")
    assert robots_allows(text, "https://icetrade.by/public/list")


def test_robots_other_agent_group_and_missing_file():
    text = "User-agent: Googlebot\nDisallow: /\n\nUser-agent: *\nAllow: /\n"
    assert robots_allows(text, "https://icetrade.by/anything")     # группа другого агента не влияет
    assert robots_allows("", "https://icetrade.by/")                # файла нет — явных запретов нет
    assert not robots_allows("User-agent: *\nDisallow: /\n", "https://icetrade.by/")


def test_price_and_date_parsing():
    assert parse_price("2 678,50 BYN") == 2678.5
    assert parse_price("1 234 567 руб.") == 1234567.0
    assert parse_price("8440.90 BYN") == 8440.9
    assert parse_price("—") is None
    assert parse_datetime("09.12.2026 17:00") == "2026-12-09T17:00+03:00"
    assert parse_datetime("09.12.2026") == "2026-12-09T23:59+03:00"
    assert parse_datetime("срок уточняется") == ""


def test_parse_saved_page_with_selectors():
    source = IcetradeSource(None, list_url="https://icetrade.by/list", selectors=SELECTORS)
    rows = source.parse_html(SAMPLE_HTML, base_url="https://icetrade.by/list")
    assert [(r.external_id, r.price, r.is_open) for r in rows] == [("123", 1500.0, True), ("124", None, False)]
    first: Tender = rows[0]
    assert first.source == "icetrade" and first.title == "Поставка компьютеров"
    assert first.source_url == "https://icetrade.by/public/ru/announce/view/123"
    assert first.deadline_at == "2026-12-10T17:00+03:00"


def test_disabled_or_unconfigured_source_collects_nothing():
    assert IcetradeSource(None, enabled=False).collect() == []
    assert IcetradeSource(None, enabled=True).collect() == []       # нет адреса списка и селекторов
