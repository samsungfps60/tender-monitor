"""Коллекторы площадок. Каждый приводит свои данные к общей схеме Tender."""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime
from typing import Iterable

from ..schema import Tender


class Source(ABC):
    """Интерфейс коллектора: метод collect возвращает записи Tender."""

    name: str = ""
    title: str = ""

    @abstractmethod
    def collect(self, since: datetime | None = None) -> Iterable[Tender]:
        """Собрать записи, появившиеся не раньше ``since`` (None — все доступные)."""
