"""Единая схема закупки: к ней приводят данные всех площадок."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from typing import Any

# Все источники, которые поддерживает или планирует поддерживать сервис.
SOURCES = ("gias", "goszakupki", "icetrade", "butb")

# Поля, по которым считается хеш содержимого. Изменение любого из них
# означает, что карточку нужно показать заново (смена срока, цены, статуса).
HASH_FIELDS = (
    "title", "description", "customer", "customer_unp", "region", "industry",
    "procedure_type", "status", "is_open", "published_at", "deadline_at",
    "price", "currency", "etp_url", "documents",
)


@dataclass
class Tender:
    """Одна процедура закупки в терминах сервиса, независимо от площадки.

    Даты хранятся строками ISO-8601 с часовым поясом, сумма — числом в валюте
    ``currency``. Поле ``raw`` сохраняет исходную карточку площадки, чтобы
    можно было переразобрать архив без повторных запросов.
    """

    source: str
    external_id: str
    source_url: str
    title: str
    description: str = ""
    customer: str = ""
    customer_unp: str = ""
    customer_location: str = ""
    region: str = ""
    industry: str = ""
    procedure_type: str = ""
    status: str = ""
    is_open: bool = False
    published_at: str = ""
    deadline_at: str = ""
    price: float | None = None
    currency: str = "BYN"
    etp_url: str = ""
    documents: list[dict[str, Any]] = field(default_factory=list)
    documents_text: str = ""
    raw: dict[str, Any] = field(default_factory=dict)
    # Служебные поля локальной базы (в хеш содержимого не входят).
    # db_id заполняется при чтении из базы; hidden — метка «не показывать».
    db_id: int | None = None
    hidden: bool = False

    @property
    def key(self) -> tuple[str, str]:
        """Ключ уникальности записи: площадка + номер на площадке."""
        return (self.source, self.external_id)

    def content_hash(self) -> str:
        """Хеш значимых полей: по нему отслеживаются изменения карточки."""
        data = asdict(self)
        payload = {name: data[name] for name in HASH_FIELDS}
        blob = json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def document_urls(self) -> list[str]:
        return [str(d.get("url") or "") for d in self.documents if d.get("url")]


def coerce_tender(data: dict[str, Any]) -> Tender:
    """Собрать Tender из словаря (например, прочитанного из YAML или JSON).

    Неизвестные ключи игнорируются, отсутствующие получают значения по умолчанию,
    поэтому словарь из базы или конфига не обязан содержать все поля.
    """
    names = Tender.__dataclass_fields__.keys()
    return Tender(**{k: v for k, v in data.items() if k in names})
