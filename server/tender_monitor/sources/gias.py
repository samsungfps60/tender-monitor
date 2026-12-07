"""Коллектор ГИАС (gias.by) — государственной информационно-аналитической системы.

Публичные страницы ГИАС получают данные через открытый JSON-интерфейс, тот же
самый, что использует браузер. Авторизация не нужна, HTML разбирать не нужно:

    POST /search/api/v1/search/purchases        — список закупок с фильтрами
    GET  /purchase/api/v1/purchase/<id>         — карточка закупки с лотами
    GET  /purchase/api/v1/purchase/<id>/history — история изменений
    GET  /directory/api/v1/{справочник}         — регионы, виды процедур, отрасли

Тело поиска: page (с нуля), pageSize, sortField, sortOrder и фильтры:
contextTextSearch, purchaseState[], tenderForm[], organizatorRegion[],
dtCreateFrom/dtCreateTo (миллисекунды), requestDateFrom/requestDateTo,
sumLotSumLotFrom/sumLotSumLotTo, organizatorName, industry, sumLotOkpbs,
sumLotAppeal, holdBy.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Iterator

from ..http import PoliteSession
from ..schema import Tender
from . import Source

log = logging.getLogger("tender_monitor.gias")

BASE = "https://gias.by"
LIST_PATH = "/search/api/v1/search/purchases"
CARD_PATH = "/purchase/api/v1/purchase/{id}"
DIR_PATH = "/directory/api/v1/{name}"
PUBLIC_CARD_URL = BASE + "/gias/#/purchase/current/{id}"

# Коды состояний закупки и их названия (из словаря самого сайта).
STATE_NAMES = {
    1: "На рассмотрении в казначействе",
    2: "Отклонена казначейством",
    3: "Подача предложений",
    4: "Рассмотрение предложений",
    5: "Определение победителя",
    6: "Отменена",
    7: "Приостановлена",
    8: "Признана несостоявшейся",
    9: "Подписание договора",
    10: "Договор подписан",
    11: "Ожидание торгов",
    12: "Проводятся торги",
    13: "Предварительный отбор",
    14: "Утверждение конкурсных документов",
    15: "Подача документов/сведений",
    16: "Рассмотрение документов/сведений",
    17: "Завершена без выбора",
    18: "Завершена",
}
# Состояния, в которых ещё можно подать предложение. Остальные считаются закрытыми.
SUBMISSION_OPEN = frozenset({3, 15})
# Числовой код валюты по ISO 4217, каким его отдаёт ГИАС.
CURRENCY = {"933": "BYN", "974": "BYR", "643": "RUB", "840": "USD", "978": "EUR"}


def ms_to_iso(value: Any) -> str:
    """Миллисекунды эпохи → строка ISO-8601 (пустая строка, если времени нет)."""
    try:
        return datetime.fromtimestamp(int(value) / 1000, tz=timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError, OverflowError):
        return ""


def to_ms(dt: datetime) -> int:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


class GiasSource(Source):
    name = "gias"
    title = "ГИАС (gias.by)"

    def __init__(
        self,
        session: PoliteSession,
        page_size: int = 100,
        fetch_cards: bool = True,
        max_pages: int = 50,
        states: list[int] | None = None,
    ):
        self.session = session
        self.page_size = page_size
        self.fetch_cards = fetch_cards
        self.max_pages = max_pages
        # Отбор по статусу ещё на этапе списка (коды из STATE_NAMES). Много записей
        # ГИАС создаёт уже закрытыми («Договор подписан»), и запрашивать их карточки нет смысла.
        self.states = list(states) if states else None
        self.dirs: dict[str, dict[Any, str]] = {}

    # -- справочники -------------------------------------------------------
    def load_directories(self) -> None:
        self.dirs["procedure"] = {d["code"]: d["name"] for d in self.session.get_json(BASE + DIR_PATH.format(name="gos_proc"))}
        self.dirs["region"] = {d["id"]: d["title"] for d in self.session.get_json(BASE + DIR_PATH.format(name="regions"))}
        industries = self.session.get_json(BASE + DIR_PATH.format(name="industries_langs"))
        self.dirs["industry"] = {d["id"]: d["title"] for d in industries if d.get("lang") in (None, "ru")}

    # -- запросы к интерфейсу ------------------------------------------------
    def search(self, since: datetime | None = None, until: datetime | None = None, page: int = 0,
               page_size: int | None = None, extra: dict[str, Any] | None = None,
               sort_field: str = "dtCreate", sort_order: str = "DESC") -> dict[str, Any]:
        body: dict[str, Any] = {
            "page": page, "pageSize": page_size or self.page_size,
            "sortField": sort_field, "sortOrder": sort_order,
        }
        if since is not None:
            body["dtCreateFrom"] = to_ms(since)
        if until is not None:
            body["dtCreateTo"] = to_ms(until)
        body.update(extra or {})
        return self.session.post_json(BASE + LIST_PATH, payload=body)

    def iter_list(self, since: datetime | None = None, until: datetime | None = None,
                  extra: dict[str, Any] | None = None, max_pages: int | None = None) -> Iterator[dict[str, Any]]:
        """Перебрать записи списка по страницам до последней страницы."""
        limit = self.max_pages if max_pages is None else max_pages
        page = 0
        while page < limit:
            data = self.search(since=since, until=until, page=page, extra=extra)
            items = data.get("content") or []
            yield from items
            if data.get("last") or not items:
                return
            page += 1

    def card(self, purchase_gias_id: str) -> dict[str, Any]:
        return self.session.get_json(BASE + CARD_PATH.format(id=purchase_gias_id))

    # -- сборка ---------------------------------------------------------------
    def collect(self, since: datetime | None = None, until: datetime | None = None) -> list[Tender]:
        self.load_directories()
        extra = {"purchaseState": self.states} if self.states else None
        out: list[Tender] = []
        for item in self.iter_list(since=since, until=until, extra=extra):
            pid = item.get("purchaseGiasId")
            if not pid:
                continue
            data = self.card(pid) if self.fetch_cards else item
            out.append(self.normalize(data))
        log.info("ГИАС: получено %d записей (%d запросов)", len(out), self.session.requests_count)
        return out

    # -- приведение к общей схеме ----------------------------------------------
    def normalize(self, card: dict[str, Any]) -> Tender:
        org = card.get("organizator") or {}
        lots = card.get("lots") or []
        links = card.get("links") or []
        state = card.get("state")
        summ = card.get("sumLot") or {}
        region_id = org.get("region") if org.get("region") is not None else card.get("region")

        lot_lines = []
        for lot in lots:
            unit = (lot.get("unit") or {}).get("name") or ""
            lot_lines.append(
                f"Лот {lot.get('lotNumber', '')}. {lot.get('titleLot') or ''}"
                + (f" — {lot.get('volume')} {unit}" if lot.get("volume") is not None else "")
                + (f", {lot.get('price')} BYN за единицу" if lot.get("price") is not None else "")
                + (f"; поставка: {lot.get('deliveryLot')}" if lot.get("deliveryLot") else "")
            )
        parts = []
        if card.get("participantRequirements"):
            parts.append("Требования к участникам: " + str(card["participantRequirements"]).strip())
        if card.get("notes"):
            parts.append("Примечания: " + str(card["notes"]).strip())
        parts.extend(lot_lines)
        description = "\n".join(parts)
        procedure = card.get("tenderFormName") or self.dirs.get("procedure", {}).get(card.get("tenderForm"), "")
        status = card.get("stateName") or STATE_NAMES.get(state, "")
        okpd = sorted({code for lot in lots for code in (lot.get("codeOKPB") or [])})
        if okpd:
            description += "\nКоды ОКРБ: " + ", ".join(okpd)

        return Tender(
            source=self.name,
            external_id=str(card.get("publicPurchaseNumber") or card.get("purchaseGiasId") or ""),
            source_url=PUBLIC_CARD_URL.format(id=card.get("purchaseGiasId") or ""),
            title=(card.get("title") or "").strip(),
            description=description.strip(),
            customer=(org.get("name") or "").strip(),
            customer_unp=str(org.get("unp") or ""),
            customer_location=(org.get("location") or "").strip(),
            region=self.dirs.get("region", {}).get(region_id, "") or "",
            industry=self.dirs.get("industry", {}).get(card.get("industry"), "") or "",
            procedure_type=procedure,
            status=status,
            is_open=state in SUBMISSION_OPEN,
            published_at=ms_to_iso(card.get("public_datetime") or card.get("dtCreate")),
            deadline_at=ms_to_iso(card.get("requestDate")),
            price=summ.get("sumLot"),
            currency=CURRENCY.get(str(card.get("codeCurrencyToEtp") or "933"), "BYN"),
            etp_url=card.get("auctionUrl") or "",
            documents=[
                {"name": link.get("name") or "", "url": link.get("link") or "",
                 "description": link.get("description") or ""}
                for link in links if link.get("link")
            ],
            raw=card,
        )
