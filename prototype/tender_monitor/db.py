"""Хранилище: SQLite + полнотекстовый поиск FTS5.

Для личного сервиса этого достаточно: база — один файл, без сервера и
настройки. Полнотекстовый индекс ``tenders_fts`` хранит только лексемы и
синхронизируется с таблицей ``tenders`` триггерами, поэтому обычные
INSERT и UPDATE остаются единственной точкой записи. Сырые ответы
площадок остаются в архиве на диске и в базу по умолчанию не попадают.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass, fields
from datetime import datetime, timezone
from typing import Any, Iterable

from .schema import Tender

DATA_COLUMNS = (
    "source", "external_id", "source_url", "title", "description", "customer",
    "customer_unp", "customer_location", "region", "industry", "procedure_type",
    "status", "is_open", "published_at", "deadline_at", "price", "currency",
    "etp_url", "documents", "documents_text", "raw",
)
# Колонки, которые напрямую становятся полями Tender (служебные колонки исключены).
TENDER_DATA_COLUMNS = tuple(c for c in DATA_COLUMNS if c in {f.name for f in fields(Tender)})

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenders (
    id               INTEGER PRIMARY KEY,
    source           TEXT NOT NULL,
    external_id      TEXT NOT NULL,
    source_url       TEXT NOT NULL DEFAULT '',
    title            TEXT NOT NULL,
    description      TEXT NOT NULL DEFAULT '',
    customer         TEXT NOT NULL DEFAULT '',
    customer_unp     TEXT NOT NULL DEFAULT '',
    customer_location TEXT NOT NULL DEFAULT '',
    region           TEXT NOT NULL DEFAULT '',
    industry         TEXT NOT NULL DEFAULT '',
    procedure_type   TEXT NOT NULL DEFAULT '',
    status           TEXT NOT NULL DEFAULT '',
    is_open          INTEGER NOT NULL DEFAULT 0,
    published_at     TEXT NOT NULL DEFAULT '',
    deadline_at      TEXT NOT NULL DEFAULT '',
    price            REAL,
    currency         TEXT NOT NULL DEFAULT 'BYN',
    etp_url          TEXT NOT NULL DEFAULT '',
    documents        TEXT NOT NULL DEFAULT '[]',
    documents_text   TEXT NOT NULL DEFAULT '',
    raw              TEXT NOT NULL DEFAULT '{}',
    content_hash     TEXT NOT NULL DEFAULT '',
    first_seen_at    TEXT NOT NULL,
    last_seen_at     TEXT NOT NULL,
    changed_at       TEXT NOT NULL DEFAULT '',
    hidden           INTEGER NOT NULL DEFAULT 0,
    stage            TEXT NOT NULL DEFAULT ''
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_tenders_source_ext ON tenders(source, external_id);
CREATE INDEX IF NOT EXISTS ix_tenders_first_seen ON tenders(first_seen_at);
CREATE INDEX IF NOT EXISTS ix_tenders_deadline ON tenders(is_open, deadline_at);

CREATE VIRTUAL TABLE IF NOT EXISTS tenders_fts USING fts5(
    title, description, customer, documents_text,
    content='tenders', tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS tenders_fts_ai AFTER INSERT ON tenders BEGIN
    INSERT INTO tenders_fts(rowid, title, description, customer, documents_text)
    VALUES (new.id, new.title, new.description, new.customer, new.documents_text);
END;
CREATE TRIGGER IF NOT EXISTS tenders_fts_ad AFTER DELETE ON tenders BEGIN
    INSERT INTO tenders_fts(tenders_fts, rowid, title, description, customer, documents_text)
    VALUES ('delete', old.id, old.title, old.description, old.customer, old.documents_text);
END;
-- Индекс пересобирается, только когда изменилось индексируемое поле. Иначе
-- обновление времени «последнего просмотра» на каждом проходе стоило бы
-- столько же, сколько вставка записи. Триггер пересоздаётся при каждом
-- подключении, чтобы базы, созданные старой версией, получили новое правило.
DROP TRIGGER IF EXISTS tenders_fts_au;
CREATE TRIGGER tenders_fts_au AFTER UPDATE OF title, description, customer, documents_text ON tenders
WHEN old.title IS NOT new.title OR old.description IS NOT new.description
  OR old.customer IS NOT new.customer OR old.documents_text IS NOT new.documents_text
BEGIN
    INSERT INTO tenders_fts(tenders_fts, rowid, title, description, customer, documents_text)
    VALUES ('delete', old.id, old.title, old.description, old.customer, old.documents_text);
    INSERT INTO tenders_fts(rowid, title, description, customer, documents_text)
    VALUES (new.id, new.title, new.description, new.customer, new.documents_text);
END;

CREATE TABLE IF NOT EXISTS notifications (
    id          INTEGER PRIMARY KEY,
    tender_id   INTEGER NOT NULL REFERENCES tenders(id),
    filter_name TEXT NOT NULL,
    kind        TEXT NOT NULL,
    sent_at     TEXT NOT NULL,
    message_id  TEXT NOT NULL DEFAULT '',
    UNIQUE(tender_id, filter_name, kind)
);

CREATE TABLE IF NOT EXISTS state (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def now_iso() -> str:
    return iso(utcnow())


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(SCHEMA)
    return conn


@dataclass
class UpsertResult:
    new: list[int]
    changed: list[int]
    unchanged: list[int]

    def summary(self) -> str:
        return f"новых: {len(self.new)}, изменённых: {len(self.changed)}, без изменений: {len(self.unchanged)}"


@dataclass
class Query:
    """Готовые условия выборки: полнотекстовый запрос плюс обычные фильтры."""

    fts: str | None = None
    where: list[str] = None  # type: ignore[assignment]
    params: list[Any] = None  # type: ignore[assignment]
    order: str = "first_seen_at DESC"
    limit: int = 200


class Storage:
    """Хранилище в одном файле SQLite.

    ``store_raw`` продублировать сырой ответ площадки в базе. По умолчанию
    он выключен: сырой ответ в 15 раз больше полезных полей и уже сохранён
    в архиве ``raw_dir``, а база хранит только приведённые к схеме данные.
    """

    def __init__(self, path: str, store_raw: bool = False):
        self.path = path
        self.store_raw = store_raw
        self.conn = connect(path)

    def close(self) -> None:
        self.conn.close()

    # -- запись ---------------------------------------------------------
    def upsert_many(self, tenders: Iterable[Tender], now: str | None = None) -> UpsertResult:
        """Записать записи, различая новые, изменёншиеся и неизменённые.

        Уникальность — по паре (source, external_id). Если хеш содержимого
        совпал, обновляется только время последнего просмотра; если изменился —
        перезаписываются данные и фиксируется время изменения.
        """
        now = now or now_iso()
        res = UpsertResult(new=[], changed=[], unchanged=[])
        cols = ", ".join(DATA_COLUMNS)
        marks = ", ".join("?" for _ in DATA_COLUMNS)
        set_clause = ", ".join(f"{c}=?" for c in DATA_COLUMNS)
        with self.conn:
            for t in tenders:
                values = self._values(t)
                h = t.content_hash()
                row = self.conn.execute(
                    "SELECT id, content_hash FROM tenders WHERE source=? AND external_id=?",
                    t.key,
                ).fetchone()
                if row is None:
                    cur = self.conn.execute(
                        f"INSERT INTO tenders ({cols}, content_hash, first_seen_at, last_seen_at) "
                        f"VALUES ({marks}, ?, ?, ?)",
                        (*values, h, now, now),
                    )
                    res.new.append(int(cur.lastrowid))
                elif row["content_hash"] != h:
                    self.conn.execute(
                        f"UPDATE tenders SET {set_clause}, content_hash=?, last_seen_at=?, changed_at=? WHERE id=?",
                        (*values, h, now, now, row["id"]),
                    )
                    res.changed.append(int(row["id"]))
                else:
                    self.conn.execute("UPDATE tenders SET last_seen_at=? WHERE id=?", (now, row["id"]))
                    res.unchanged.append(int(row["id"]))
        return res

    def _values(self, t: Tender) -> tuple:
        data = {
            "source": t.source,
            "external_id": t.external_id,
            "source_url": t.source_url,
            "title": t.title,
            "description": t.description,
            "customer": t.customer,
            "customer_unp": t.customer_unp or "",
            "customer_location": t.customer_location,
            "region": t.region,
            "industry": t.industry,
            "procedure_type": t.procedure_type,
            "status": t.status,
            "is_open": int(bool(t.is_open)),
            "published_at": t.published_at,
            "deadline_at": t.deadline_at,
            "price": t.price,
            "currency": t.currency,
            "etp_url": t.etp_url,
            "documents": json.dumps(t.documents, ensure_ascii=False),
            "documents_text": t.documents_text or "",
            "raw": json.dumps(t.raw, ensure_ascii=False, default=str) if self.store_raw and t.raw else "{}",
        }
        return tuple(data[c] for c in DATA_COLUMNS)

    @staticmethod
    def _to_tender(row: sqlite3.Row) -> Tender:
        data = {c: row[c] for c in TENDER_DATA_COLUMNS}
        data["is_open"] = bool(row["is_open"])
        data["documents"] = json.loads(row["documents"] or "[]")
        data["raw"] = json.loads(row["raw"]) if row["raw"] and row["raw"] != "{}" else {}
        return Tender(db_id=int(row["id"]), hidden=bool(row["hidden"]), **data)

    # -- чтение ---------------------------------------------------------
    def by_ids(self, ids: Iterable[int], include_hidden: bool = False) -> list[Tender]:
        ids = list(ids)
        if not ids:
            return []
        marks = ",".join("?" for _ in ids)
        sql = f"SELECT * FROM tenders WHERE id IN ({marks})"
        if not include_hidden:
            sql += " AND hidden=0"
        rows = self.conn.execute(sql, ids)
        return [self._to_tender(r) for r in rows]

    def set_hidden(self, ids: Iterable[int], hidden: bool = True) -> int:
        """Пометить записи как скрытые (или вернуть их)."""
        ids = [int(i) for i in ids]
        if not ids:
            return 0
        marks = ",".join("?" for _ in ids)
        with self.conn:
            cur = self.conn.execute(f"UPDATE tenders SET hidden=? WHERE id IN ({marks})", (int(hidden), *ids))
        return cur.rowcount

    def query(self, q: Query) -> list[Tender]:
        """Выборка с полнотекстовым предфильтром и обычными условиями.

        Условия в ``where`` — готовые SQL-фрагменты с именами колонок, где
        таблица ``tenders`` имеет псевдоним ``t`` (например, ``t.price >= ?``).
        """
        where = list(q.where or [])
        params = list(q.params or [])
        if q.fts:
            sql = ("SELECT t.* FROM tenders_fts f JOIN tenders t ON t.id = f.rowid "
                   "WHERE f.tenders_fts MATCH ?")
            params = [q.fts, *params]
        else:
            sql = "SELECT t.* FROM tenders t"
        if where:
            sql += (" AND " if q.fts else " WHERE ") + " AND ".join(where)
        sql += f" ORDER BY {q.order} LIMIT {int(q.limit)}"
        rows = self.conn.execute(sql, params).fetchall()
        return [self._to_tender(r) for r in rows]

    def new_since(self, since_iso: str, sources: Iterable[str] = ()) -> list[Tender]:
        where, params = ["t.first_seen_at >= ?"], [since_iso]
        if sources:
            where.append("t.source IN (%s)" % ",".join("?" for _ in sources))
            params.extend(sources)
        return self.query(Query(where=where, params=params, limit=100000))

    def open_with_deadline(self, deadline_from: str, deadline_to: str) -> list[Tender]:
        """Открытые закупки, у которых срок подачи попадает в интервал."""
        return self.query(Query(
            where=["t.is_open=1", "t.deadline_at <> ''", "t.deadline_at >= ?", "t.deadline_at <= ?"],
            params=[deadline_from, deadline_to], order="t.deadline_at ASC", limit=100000,
        ))

    def stats(self) -> dict[str, Any]:
        out = {"total": self.conn.execute("SELECT COUNT(*) FROM tenders").fetchone()[0]}
        out["by_source"] = {
            r["source"]: r["n"] for r in self.conn.execute(
                "SELECT source, COUNT(*) n FROM tenders GROUP BY source ORDER BY n DESC")
        }
        out["open"] = self.conn.execute("SELECT COUNT(*) FROM tenders WHERE is_open=1").fetchone()[0]
        out["notified"] = self.conn.execute("SELECT COUNT(*) FROM notifications").fetchone()[0]
        return out

    # -- журнал уведомлений ----------------------------------------------
    def was_notified(self, tender_id: int, filter_name: str, kind: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM notifications WHERE tender_id=? AND filter_name=? AND kind=?",
            (tender_id, filter_name, kind),
        ).fetchone()
        return row is not None

    def mark_notified(self, tender_id: int, filter_name: str, kind: str, message_id: str = "") -> None:
        self.conn.execute(
            "INSERT OR IGNORE INTO notifications (tender_id, filter_name, kind, sent_at, message_id) "
            "VALUES (?, ?, ?, ?, ?)",
            (tender_id, filter_name, kind, now_iso(), str(message_id)),
        )
        self.conn.commit()

    # -- служебное состояние ---------------------------------------------
    def get_state(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO state (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.conn.commit()


def fts_expression(keywords: Iterable[str], columns: Iterable[str]) -> str | None:
    """Собрать выражение FTS5: хотя бы одно из слов (по префиксу) в заданных колонках.

    Слова приводятся к лексемам, поэтому запрос не ломается на кавычках и
    знаках препинания. Префиксный поиск («компьютер*») покрывает большинство
    русских окончаний без морфологического словаря.
    """
    terms = []
    for kw in keywords:
        tokens = re.findall(r"\w+", kw or "", flags=re.UNICODE)
        if not tokens:
            continue
        terms.append('"' + " ".join(tokens) + '"*')
    if not terms:
        return None
    cols = " ".join(c for c in columns if re.fullmatch(r"\w+", c))
    prefix = "{%s} : " % cols if cols else ""
    return prefix + "(" + " OR ".join(terms) + ")"
