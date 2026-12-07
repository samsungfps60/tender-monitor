"""Настройки сервиса: файл config.yaml, переменные окружения для секретов."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

DEFAULT_CONFIG = """# Настройки личного мониторинга закупок.
# Относительные пути считаются от папки с этим файлом.
db_path: data/tenders.sqlite3
raw_dir: data/raw            # архив сырых ответов площадок (JSON, HTML)
store_raw: false             # true — продублировать сырой ответ и в базе (≈8 КБ на запись)

http:
  delay_seconds: 2.0         # пауза между любыми запросами к площадке
  retries: 3                 # повторы при сбоях соединения и ответах 429/5xx
  user_agent: "tender-monitor/0.1 (personal use)"   # только латиница

# За один запуск отправляется не больше сообщений на один фильтр.
max_notify_per_filter: 20

telegram:
  bot_token: ""              # токен от @BotFather либо переменная окружения TELEGRAM_BOT_TOKEN
  chat_id: ""                # идентификатор чата либо переменная окружения TELEGRAM_CHAT_ID

sources:
  gias:
    enabled: true
    page_size: 100
    fetch_cards: true        # false — только список: 1 запрос на 100 записей, но без региона и типа процедуры
    # states: [3, 15]        # собирать только закупки в этих статусах (3 «Подача предложений»,
                             # 15 «Подача документов/сведений»); без строки — все статусы
  icetrade:
    enabled: false           # включайте после проверки доступа: python -m tender_monitor probe icetrade
    list_url: ""             # адрес страницы списка объявлений
    pages: 1
    selectors:               # CSS-селекторы для разбора сохранённой страницы (см. README)
      row: ""
      title: ""
      url: ""
      number: ""
      customer: ""
      price: ""
      deadline: ""
      status: ""

# Фильтры. Каждому фильтру соответствуют свои уведомления.
filters:
  - name: "Компьютеры и оргтехника, Гродненская область"
    sources: [gias]
    keywords_any: ["компьютер", "принтер", "МФУ", "монитор", "ноутбук"]
    keywords_none: ["ремонт", "заправка", "обслуживание"]
    regions: ["Гродненская обл."]
    price_min: 500
    price_max: 500000
    min_hours_before_deadline: 24

  - name: "Подписка на периодические издания"
    sources: [gias]
    keywords_any: ["подписка на периодические", "подписка на печатные"]
"""


def load_config(path: str | Path) -> dict[str, Any]:
    config_path = Path(path)
    if not config_path.exists():
        raise FileNotFoundError(
            f"Нет файла настроек {config_path}. Создайте его командой: python -m tender_monitor init"
        )
    data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    telegram = data.setdefault("telegram", {}) or {}
    # Токен удобнее держать в переменной окружения, а не в файле.
    telegram["bot_token"] = telegram.get("bot_token") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    telegram["chat_id"] = str(telegram.get("chat_id") or os.environ.get("TELEGRAM_CHAT_ID", ""))
    data["telegram"] = telegram
    data.setdefault("filters", [])
    return data


def resolve_path(config_path: str | Path, value: str) -> str:
    """Относительный путь в настройках приводится к папке файла настроек."""
    path = Path(value)
    if not path.is_absolute():
        path = Path(config_path).resolve().parent / path
    path.parent.mkdir(parents=True, exist_ok=True)
    return str(path)
