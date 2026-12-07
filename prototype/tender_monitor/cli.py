"""Командная строка сервиса: python -m tender_monitor <команда>.

    init            создать config.yaml и базу данных
    probe           проверить доступ к площадке (gias или icetrade)
    run             собрать новые закупки и отправить уведомления по фильтрам
    search          найти закупки в локальной базе по критериям
    digest          сводка по фильтрам за сутки
    remind          напоминания об истекающих сроках подачи
    test-telegram   отправить проверочное сообщение
    parse-saved     разобрать страницу icetrade.by, сохранённую из браузера
    stats           сколько записей в базе
    hide / unhide   скрыть запись или вернуть её
"""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path
from typing import Any

from . import __version__, db
from .config import DEFAULT_CONFIG, load_config, resolve_path
from .criteria import Criteria, load_filters
from .http import AccessDenied, FetchError, PoliteSession
from .notify import Telegram, fmt_dt, fmt_money
from .pipeline import Pipeline
from .schema import SOURCES, Tender
from .sources import Source
from .sources.gias import BASE as GIAS_BASE
from .sources.gias import GiasSource
from .sources.icetrade import IcetradeSource, build_ca_bundle, describe, probe as probe_icetrade

log = logging.getLogger("tender_monitor")


def setup_logging(verbose: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")


class App:
    """Связывает настройки, базу данных, коллекторы и уведомления."""

    def __init__(self, config_path: str):
        self.config_path = Path(config_path)
        self.config = load_config(self.config_path)
        db_path = resolve_path(self.config_path, self.config.get("db_path") or "data/tenders.sqlite3")
        self.storage = db.Storage(db_path, store_raw=bool(self.config.get("store_raw", False)))

    def session(self, archive: bool = True, verify: str | bool = True) -> PoliteSession:
        http = self.config.get("http") or {}
        archive_dir = resolve_path(self.config_path, self.config.get("raw_dir") or "data/raw") if archive else None
        return PoliteSession(delay=float(http.get("delay_seconds", 2.0)), retries=int(http.get("retries", 3)),
                             user_agent=str(http.get("user_agent") or "tender-monitor/0.1"),
                             verify=verify, archive_dir=archive_dir)

    def sources(self) -> list[Source]:
        out: list[Source] = []
        for name, cfg in (self.config.get("sources") or {}).items():
            cfg = cfg or {}
            if not cfg.get("enabled"):
                continue
            if name == "gias":
                out.append(GiasSource(self.session(), page_size=int(cfg.get("page_size", 100)),
                                      fetch_cards=bool(cfg.get("fetch_cards", True)),
                                      states=cfg.get("states") or None))
            elif name == "icetrade":
                # Для icetrade.by нужно заранее собрать хранилище доверия с полной цепочкой.
                bundle_path = resolve_path(self.config_path, "data/ca-bundle.pem")
                bundle = build_ca_bundle(bundle_path=bundle_path)["bundle"]
                out.append(IcetradeSource(self.session(verify=bundle or True),
                                          list_url=str(cfg.get("list_url") or ""),
                                          selectors=cfg.get("selectors") or {}, enabled=True,
                                          pages=int(cfg.get("pages", 1))))
            else:
                log.warning("Неизвестный источник в настройках: %s", name)
        return out

    def telegram(self) -> Telegram | None:
        tg = self.config.get("telegram") or {}
        if not tg.get("bot_token") or not tg.get("chat_id"):
            return None
        return Telegram(str(tg["bot_token"]), str(tg["chat_id"]))

    def pipeline(self) -> Pipeline:
        return Pipeline(self.storage, self.telegram(),
                        max_notify_per_filter=int(self.config.get("max_notify_per_filter", 20)))


def print_tenders(rows: list[Tender]) -> None:
    for t in rows:
        print(f"[{t.db_id}] №{t.external_id} · {fmt_money(t.price, t.currency)} · до {fmt_dt(t.deadline_at)}")
        print(f"     {t.title[:120]}")
        print(f"     {t.customer[:100]}" + (f" (УНП {t.customer_unp})" if t.customer_unp else ""))
        meta = [p for p in (t.region, t.procedure_type, t.status) if p]
        if meta:
            print(f"     {' | '.join(meta)}")
        print()


def cmd_init(args: argparse.Namespace) -> int:
    path = Path(args.config)
    if not path.exists():
        path.write_text(DEFAULT_CONFIG, encoding="utf-8")
        print(f"Создан файл настроек: {path}")
    else:
        print(f"Файл настроек уже существует: {path}")
    App(args.config).storage.close()
    print("База данных создана. Дальше:")
    print("  1. Откройте config.yaml и настройте фильтры в разделе filters.")
    print("  2. Проверьте доступ к площадкам: python -m tender_monitor probe gias")
    print("  3. Запустите сбор:             python -m tender_monitor run --no-notify")
    return 0


def cmd_probe(args: argparse.Namespace) -> int:
    if args.source == "icetrade":
        bundle_path = Path(args.config).resolve().parent / "data" / "ca-bundle.pem"
        report = probe_icetrade(bundle_path=bundle_path)
        print(describe(report))
        return 0
    app = App(args.config)
    try:
        session = app.session(archive=False)
        data = session.post_json(GIAS_BASE + "/search/api/v1/search/purchases",
                                 payload={"page": 0, "pageSize": 1, "sortField": "dtCreate", "sortOrder": "DESC"})
        robots = session.get(GIAS_BASE + "/robots.txt")
    except (AccessDenied, FetchError) as exc:
        print(f"ГИАС недоступен: {exc}")
        return 1
    print(f"ГИАС отвечает. Всего закупок в системе: {data.get('totalElements')}. robots.txt: код {robots.status_code}.")
    return 0


def app_filters(app: App) -> list[Criteria]:
    return load_filters(app.config.get("filters"))


def cmd_run(args: argparse.Namespace) -> int:
    app = App(args.config)
    sources = app.sources()
    if args.source:
        wanted = set(args.source)
        sources = [s for s in sources if s.name in wanted]
    if not sources:
        print("Нет включённых источников. Проверьте раздел sources в config.yaml.")
        return 1
    report = app.pipeline().run(sources, app_filters(app), first_run_hours=args.hours, notify=not args.no_notify)
    print(report.summary())
    if app.telegram() is None and not args.no_notify:
        print("Telegram не настроен: подходящие закупки выведены выше (config.yaml → telegram).")
    return 0


def cmd_search(args: argparse.Namespace) -> int:
    app = App(args.config)
    if args.filter:
        crit = next((c for c in app_filters(app) if c.name == args.filter), None)
        if crit is None:
            print(f"Фильтр «{args.filter}» не найден в config.yaml")
            return 1
        crit.only_open = not args.all
    else:
        crit = Criteria(
            name="поиск", sources=args.source or [], keywords_any=(args.query or "").split(),
            keywords_none=args.none or [], regions=args.region or [], customers_unp=args.unp or [],
            customers_any=args.customer or [], procedure_types=args.procedure_type or [],
            statuses=args.status or [], only_open=not args.all,
            price_min=args.price_min, price_max=args.price_max,
        )
    rows = crit.select(app.storage, limit=args.limit)
    print(f"Найдено: {len(rows)}" + (" (показаны первые %d)" % args.limit if len(rows) == args.limit else ""))
    print_tenders(rows)
    return 0


def cmd_digest(args: argparse.Namespace) -> int:
    app = App(args.config)
    n = app.pipeline().digest(app_filters(app), hours=args.hours, send=not args.no_send)
    print(f"Сводок отправлено: {n}")
    return 0


def cmd_remind(args: argparse.Namespace) -> int:
    app = App(args.config)
    n = app.pipeline().remind(hours_before=args.hours, send=not args.no_send)
    print(f"Напоминаний отправлено: {n}")
    return 0


def cmd_test_telegram(args: argparse.Namespace) -> int:
    tg = App(args.config).telegram()
    if tg is None:
        print("Telegram не настроен: укажите telegram.bot_token и telegram.chat_id в config.yaml "
              "или переменные окружения TELEGRAM_BOT_TOKEN и TELEGRAM_CHAT_ID.")
        return 1
    try:
        result = tg.test()
    except Exception as exc:  # noqa: BLE001 - пользователю нужен текст ошибки API
        print(f"Не удалось отправить сообщение: {exc}")
        return 1
    print(f"Сообщение доставлено, id сообщения: {result.get('message_id')}.")
    return 0


def cmd_parse_saved(args: argparse.Namespace) -> int:
    app = App(args.config)
    cfg = (app.config.get("sources") or {}).get(args.source) or {}
    source = IcetradeSource(app.session(archive=False), list_url=str(cfg.get("list_url") or ""),
                            selectors=cfg.get("selectors") or {}, enabled=True)
    try:
        rows = source.parse_file(args.path)
    except ValueError as exc:
        print(f"{exc}. Заполните раздел sources.icetrade.selectors в config.yaml.")
        return 1
    print(f"Распознано записей: {len(rows)}")
    print_tenders(rows)
    if args.save and rows:
        print("Сохранено в базу:", app.storage.upsert_many(rows).summary())
    return 0


def cmd_hide(args: argparse.Namespace) -> int:
    app = App(args.config)
    n = app.storage.set_hidden(args.ids, hidden=not args.unhide)
    print(f"Изменено записей: {n}")
    return 0


def cmd_stats(args: argparse.Namespace) -> int:
    stats = App(args.config).storage.stats()
    print(f"Всего записей: {stats['total']}, в том числе открытых: {stats['open']}, уведомлений отправлено: {stats['notified']}")
    for name, count in stats["by_source"].items():
        print(f"  {name}: {count}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="tender_monitor", description="Личный мониторинг закупок Республики Беларусь")
    parser.add_argument("--config", default="config.yaml", help="файл настроек (по умолчанию config.yaml)")
    parser.add_argument("-v", "--verbose", action="store_true", help="подробный журнал")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", help="создать config.yaml и базу данных").set_defaults(func=cmd_init)

    p = sub.add_parser("probe", help="проверить доступ к площадке")
    p.add_argument("source", choices=["gias", "icetrade"])
    p.set_defaults(func=cmd_probe)

    p = sub.add_parser("run", help="собрать новые закупки и отправить уведомления")
    p.add_argument("--no-notify", action="store_true", help="только собрать и сохранить, ничего не отправляя")
    p.add_argument("--hours", type=float, default=24.0, help="окно первого запуска в часах (по умолчанию 24)")
    p.add_argument("--source", action="append", choices=list(SOURCES), help="собрать только указанные источники")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("search", help="поиск по локальной базе")
    p.add_argument("query", nargs="?", default="", help="ключевые слова через пробел (хотя бы одно)")
    p.add_argument("--filter", help="имя фильтра из config.yaml")
    p.add_argument("--none", action="append", help="минус-слово")
    p.add_argument("--region", action="append", help="регион, например «Гродненская обл.»")
    p.add_argument("--unp", action="append", help="УНП заказчика")
    p.add_argument("--customer", action="append", help="часть названия заказчика")
    p.add_argument("--procedure-type", action="append", help="вид процедуры")
    p.add_argument("--status", action="append", help="статус закупки")
    p.add_argument("--price-min", type=float)
    p.add_argument("--price-max", type=float)
    p.add_argument("--source", action="append", choices=list(SOURCES))
    p.add_argument("--all", action="store_true", help="показывать и закрытые закупки")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("digest", help="сводка за сутки")
    p.add_argument("--hours", type=float, default=24.0)
    p.add_argument("--no-send", action="store_true", help="вывести сводку в консоль")
    p.set_defaults(func=cmd_digest)

    p = sub.add_parser("remind", help="напоминания об истекающих сроках")
    p.add_argument("--hours", type=float, default=24.0, help="за сколько часов до конца подачи напоминать")
    p.add_argument("--no-send", action="store_true", help="вывести напоминания в консоль")
    p.set_defaults(func=cmd_remind)

    sub.add_parser("test-telegram", help="отправить проверочное сообщение").set_defaults(func=cmd_test_telegram)

    p = sub.add_parser("parse-saved", help="разобрать страницу, сохранённую из браузера")
    p.add_argument("path", help="файл HTML, сохранённый командой «Сохранить как…» в браузере")
    p.add_argument("--source", default="icetrade", choices=list(SOURCES))
    p.add_argument("--save", action="store_true", help="сохранить распознанные записи в базу")
    p.set_defaults(func=cmd_parse_saved)

    p = sub.add_parser("hide", help="скрыть записи по их номерам в базе")
    p.add_argument("ids", nargs="+", type=int)
    p.add_argument("--unhide", action="store_true", help="вернуть скрытые записи")
    p.set_defaults(func=cmd_hide)

    sub.add_parser("stats", help="число записей в базе").set_defaults(func=cmd_stats)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    setup_logging(args.verbose)
    try:
        return int(args.func(args))
    except KeyboardInterrupt:
        return 130
    except FileNotFoundError as exc:
        print(exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
