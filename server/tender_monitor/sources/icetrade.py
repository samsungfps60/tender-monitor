"""Коллектор ИС «Тендеры» (icetrade.by).

Проверка площадки из внешней сети показала две особенности, которые нужно
учесть в первом же скрипте:

1. Сервер отдаёт неполную цепочку сертификатов: лист выдан центром
   «GlobalSign GCC R46 AlphaSSL CA 2025», но сам промежуточный сертификат
   сервер не пересылает. Браузер дозагружает его сам, а requests и curl — нет
   и завершают соединение ошибкой проверки сертификата. Правильное решение —
   не отключать проверку, а дозаполнить цепочку: промежуточный сертификат
   скачивается с адреса из поля «CA Issuers» самого сертификата и добавляется
   к хранилищу доверия (функция build_ca_bundle).

2. На обычные запросы без браузера площадка отвечает «Access denied» (403).
   Это защита от автоматических клиентов. Коллектор не пытается её обойти:
   при отказе он останавливается и сообщает об этом.

Поэтому работа с icetrade.by построена так: команда probe проверяет доступ
из вашей сети, а разбор списка идёт по странице, сохранённой из браузера
командой parse-saved. Правила разбора (CSS-селекторы) задаются в config.yaml.
"""

from __future__ import annotations

import logging
import re
import ssl
import subprocess
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from ..http import PoliteSession
from ..schema import Tender
from . import Source

log = logging.getLogger("tender_monitor.icetrade")

BASE = "https://icetrade.by"
MINSK_TZ = timezone(timedelta(hours=3))
# Проверка доступа идёт с тем же идентификатором клиента, что и сбор:
# площадка должна видеть, кто к ней обращается.
PROBE_AGENT = "tender-monitor/0.1 (personal use)"
SELECTOR_FIELDS = ("title", "url", "number", "customer", "price", "deadline", "status")


# --------------------------------------------------------------------------
# Цепочка сертификатов
# --------------------------------------------------------------------------
def _system_roots_pem() -> str:
    try:
        import certifi  # noqa: PLC0415 - необязательная зависимость

        return Path(certifi.where()).read_text(encoding="utf-8")
    except Exception:  # noqa: BLE001 - берём системное хранилище
        for candidate in ("/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt"):
            if Path(candidate).exists():
                return Path(candidate).read_text(encoding="utf-8")
        raise RuntimeError("Не найдено хранилище корневых сертификатов; установите пакет certifi")


def _intermediate_url(leaf_pem: str) -> str:
    """Адрес промежуточного сертификата из поля CA Issuers листа."""
    try:
        from cryptography import x509
        from cryptography.x509.oid import AuthorityInformationAccessOID, ExtensionOID

        cert = x509.load_pem_x509_certificate(leaf_pem.encode())
        aia = cert.extensions.get_extension_for_oid(ExtensionOID.AUTHORITY_INFORMATION_ACCESS).value
        for desc in aia:
            if desc.access_method == AuthorityInformationAccessOID.CA_ISSUERS:
                return str(desc.access_location.value)
    except Exception:  # noqa: BLE001 - запасной путь через openssl
        pass
    out = subprocess.run(["openssl", "x509", "-noout", "-ext", "authorityInfoAccess"],
                         input=leaf_pem.encode(), capture_output=True, check=False).stdout.decode()
    match = re.search(r"CA Issuers\s*-\s*URI:(\S+)", out)
    if not match:
        raise RuntimeError("В сертификате сайта нет адреса промежуточного сертификата")
    return match.group(1)


def build_ca_bundle(host: str = "icetrade.by", port: int = 443, bundle_path: str | Path | None = None,
                    timeout: float = 20.0) -> dict[str, Any]:
    """Собрать хранилище доверия с заполненной цепочкой для ``host``.

    Возвращает отчёт: путь к файлу, адрес промежуточного сертификата и
    описание ошибки, если собрать не удалось.
    """
    report: dict[str, Any] = {"bundle": None, "intermediate_url": "", "error": ""}
    try:
        leaf_pem = ssl.get_server_certificate((host, port), timeout=timeout)
        url = _intermediate_url(leaf_pem)
        report["intermediate_url"] = url
        content = requests.get(url, timeout=timeout).content
        # Центр сертификации может отдать сертификат как в текстовом (PEM), так и в двоичном (DER) виде.
        if b"BEGIN CERTIFICATE" in content:
            intermediate = content.decode("ascii")
        else:
            intermediate = ssl.DER_cert_to_PEM_cert(content)
        target = Path(bundle_path) if bundle_path else Path(tempfile.gettempdir()) / f"{host}-ca-bundle.pem"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(_system_roots_pem() + "\n" + intermediate + "\n", encoding="utf-8")
        report["bundle"] = str(target)
    except Exception as exc:  # noqa: BLE001 - отчёт, а не аварийное завершение
        report["error"] = f"{type(exc).__name__}: {exc}"
    return report


# --------------------------------------------------------------------------
# robots.txt
# --------------------------------------------------------------------------
def parse_robots(text: str) -> list[tuple[set[str], list[tuple[str, str]]]]:
    """Разобрать robots.txt на группы: (набор User-agent, список правил)."""
    groups: list[tuple[set[str], list[tuple[str, str]]]] = []
    agents: set[str] = set()
    rules: list[tuple[str, str]] = []
    for raw in (text or "").splitlines():
        line = raw.split("#", 1)[0].strip()
        if ":" not in line:
            continue
        field, _, value = line.partition(":")
        field, value = field.strip().lower(), value.strip()
        if field == "user-agent":
            if rules:  # перед первым правилом новой группы
                groups.append((agents, rules))
                agents, rules = set(), []
            agents.add(value.lower())
        elif field in ("disallow", "allow", "crawl-delay"):
            rules.append((field, value))
    if agents or rules:
        groups.append((agents, rules))
    return groups


def robots_allows(text: str, url: str, user_agent: str = "*") -> bool:
    """Разрешает ли robots.txt запрос ``url`` для данного агента (нет файла — разрешено)."""
    path = urlparse(url).path or "/"
    best: tuple[int, bool] | None = None
    for agents, rules in parse_robots(text):
        if "*" not in agents and user_agent.lower() not in agents:
            continue
        for field, value in rules:
            if field not in ("disallow", "allow") or not value:
                continue
            if path.startswith(value):
                allow = field == "allow"
                # побеждает более длинное правило; при равной длине — разрешающее
                if best is None or len(value) > best[0] or (len(value) == best[0] and allow):
                    best = (len(value), allow)
    return True if best is None else best[1]


# --------------------------------------------------------------------------
# Проверка доступа
# --------------------------------------------------------------------------
def probe(host: str = "icetrade.by", bundle_path: str | Path | None = None) -> dict[str, Any]:
    """Проверить доступ к площадке из текущей сети и объяснить результат."""
    report: dict[str, Any] = {"host": host, "notes": []}
    try:
        requests.get(f"https://{host}/", timeout=20)
        report["tls_plain"] = "ок"
    except requests.exceptions.SSLError as exc:
        report["tls_plain"] = "ошибка проверки сертификата"
        report["notes"].append("1. Проверка сертификата не проходит: сервер отдаёт неполную цепочку.")
    except requests.RequestException as exc:
        report["tls_plain"] = f"нет соединения ({type(exc).__name__})"
        report["notes"].append("1. Соединение с сайтом не устанавливается из этой сети.")
        return report
    built = build_ca_bundle(host, bundle_path=bundle_path)
    report.update(built)
    if built["bundle"]:
        resp = requests.get(f"https://{host}/", timeout=20, verify=built["bundle"],
                            headers={"User-Agent": PROBE_AGENT})
        report["home_status"] = resp.status_code
        report["notes"].append(
            f"2. С заполненной цепочкой сертификатов сайт отвечает кодом {resp.status_code}.")
        if resp.status_code == 403:
            report["notes"].append("3. Ответ 403 «Access denied»: сайт закрывает доступ автоматическим "
                                   "клиентам. Обходить защиту нельзя; проверьте доступ из своей сети "
                                   "и правила пользования сайтом.")
        robots = requests.get(f"https://{host}/robots.txt", timeout=20, verify=built["bundle"],
                              headers={"User-Agent": PROBE_AGENT})
        report["robots_status"] = robots.status_code
        report["robots_allows"] = robots_allows(robots.text, f"https://{host}/")
        if robots.status_code == 200:
            report["notes"].append("4. robots.txt получен. Список страниц: разрешён."
                                   if report["robots_allows"] else
                                   "4. robots.txt получен. Список страниц: ЗАПРЕЩЁН правилом Disallow.")
        else:
            report["notes"].append(f"4. robots.txt отсутствует (код {robots.status_code}); "
                                   "явных запретов нет, но это не заменяет правила пользования сайтом.")
    else:
        report["notes"].append("2. Не удалось заполнить цепочку сертификатов: " + built["error"])
    return report


# --------------------------------------------------------------------------
# Разбор сохранённых страниц
# --------------------------------------------------------------------------
def parse_price(text: str) -> float | None:
    """«2 678,50 BYN», «2678.50 руб.», «1 234 567» → число."""
    match = re.search(r"\d[\d\s\u00a0]*(?:[.,]\d+)?", text or "")
    if not match:
        return None
    value = re.sub(r"[\s\u00a0]", "", match.group(0))
    head, sep, tail = value.rpartition("," if "," in value else ".")
    if sep and len(tail) in (1, 2) and head.isdigit():
        return float(f"{head}.{tail}")
    digits = re.sub(r"\D", "", value)
    return float(digits) if digits else None


def parse_datetime(text: str) -> str:
    """«09.12.2026 17:00» или «09.12.2026» → ISO-8601 по минскому времени."""
    match = re.search(r"(\d{2})\.(\d{2})\.(\d{4})(?:\s+(\d{1,2}):(\d{2}))?", text or "")
    if not match:
        return ""
    day, month, year, hour, minute = match.groups()
    try:
        dt = datetime(int(year), int(month), int(day), int(hour or 23), int(minute or 59), tzinfo=MINSK_TZ)
    except ValueError:
        return ""
    return dt.isoformat(timespec="minutes")


class IcetradeSource(Source):
    """Коллектор работает только если включён в настройке и доступ не закрыт."""

    name = "icetrade"
    title = "ИС «Тендеры» (icetrade.by)"

    def __init__(self, session: PoliteSession, list_url: str = "", selectors: dict[str, str] | None = None,
                 enabled: bool = False, pages: int = 1, page_param: str = "page"):
        self.session = session
        self.list_url = list_url
        self.selectors = dict(selectors or {})
        self.enabled = enabled
        self.pages = pages
        self.page_param = page_param

    def collect(self, since: datetime | None = None) -> Iterable[Tender]:
        if not self.enabled:
            log.warning("icetrade: коллектор выключен в настройках (sources.icetrade.enabled: false)")
            return []
        if not self.list_url or not self.selectors.get("row"):
            log.warning("icetrade: не заданы sources.icetrade.list_url и selectors.row — см. README")
            return []
        # Сначала сверяемся с robots.txt: если список закрыт правилом Disallow, сбор не ведём.
        robots = self.session.get(BASE + "/robots.txt")
        if robots.status_code == 200 and not robots_allows(robots.text, self.list_url):
            log.warning("icetrade: robots.txt запрещает автоматический доступ к списку — сбор остановлен")
            return []
        out: list[Tender] = []
        for page in range(1, self.pages + 1):
            resp = self.session.get(self.list_url, params={self.page_param: page})
            out.extend(self.parse_html(resp.text, base_url=resp.url))
        return out

    def parse_html(self, html: str, base_url: str = BASE) -> list[Tender]:
        """Разобрать HTML списка по CSS-селекторам из настройки."""
        sel = self.selectors
        if not sel.get("row"):
            raise ValueError("Не задан селектор строки списка (sources.icetrade.selectors.row)")
        soup = BeautifulSoup(html, "lxml")

        def field(row: Any, name: str) -> str:
            css = sel.get(name) or ""
            if not css:
                return ""
            element = row.select_one(css) if css else None
            return element.get_text(" ", strip=True) if element else ""

        records: list[Tender] = []
        for row in soup.select(sel["row"]):
            link = row.select_one(sel["url"]) if sel.get("url") else None
            url = urljoin(base_url, link.get("href")) if link and link.get("href") else ""
            number = field(row, "number") or (urlparse(url).path.rstrip("/").rsplit("/", 1)[-1] if url else "")
            records.append(Tender(
                source=self.name,
                external_id=number or url,
                source_url=url,
                title=field(row, "title"),
                customer=field(row, "customer"),
                price=parse_price(field(row, "price")),
                deadline_at=parse_datetime(field(row, "deadline")),
                status=field(row, "status"),
                is_open="отмен" not in field(row, "status").lower(),
            ))
        return records

    def parse_file(self, path: str | Path) -> list[Tender]:
        """Разобрать страницу, сохранённую из браузера («Сохранить как…», «Веб-страница, только HTML»)."""
        raw = Path(path).read_bytes()
        text = None
        for encoding in ("utf-8", "windows-1251"):
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        return self.parse_html(text or raw.decode("utf-8", errors="replace"))


def describe(report: dict[str, Any]) -> str:
    return "\n".join(report.get("notes") or ["Проверка не выполнена."]) + (
        f"\nФайл хранилища доверия: {report['bundle']}" if report.get("bundle") else "")
