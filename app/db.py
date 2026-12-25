"""The Store (app/contracts.py) on SQLite (local, tests) and Postgres (production).

One SQL module for both: TEXT ids, ISO-8601 UTC TEXT times, TEXT JSON, INTEGER
booleans, `INSERT ... ON CONFLICT` and `UPDATE ... WHERE ... RETURNING` only.
SQL is written with `?` placeholders; never put a literal `?` or `%` in a query.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import itertools
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from cryptography.fernet import Fernet, InvalidToken
from pydantic import BaseModel, SecretStr

from app.contracts import (
    Conversation,
    Language,
    Message,
    NdrEvent,
    OutboxEntry,
    OutboxStatus,
    State,
    TimelineEvent,
    VersionConflict,
    tenant_id_for,
)

SCHEMA: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS tenants (
        tenant_id TEXT PRIMARY KEY, api_key_enc TEXT NOT NULL, created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS ndrs (
        tenant_id TEXT NOT NULL, ndr_id TEXT NOT NULL, awb TEXT NOT NULL,
        attempt_no INTEGER NOT NULL, attempted_at TEXT NOT NULL, data TEXT NOT NULL,
        PRIMARY KEY (tenant_id, ndr_id))""",
    "CREATE INDEX IF NOT EXISTS ndrs_awb ON ndrs (tenant_id, awb)",
    """CREATE TABLE IF NOT EXISTS conversations (
        id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, ndr_id TEXT NOT NULL,
        awb TEXT NOT NULL, brand TEXT NOT NULL, reason_code TEXT NOT NULL,
        channel TEXT NOT NULL, state TEXT NOT NULL, language TEXT NOT NULL,
        draft TEXT NOT NULL, outcome TEXT, needs_ops TEXT,
        unclear_count INTEGER NOT NULL, reminder_sent INTEGER NOT NULL,
        due_at TEXT, contacted_at TEXT, replied_at TEXT, resolved_at TEXT,
        version INTEGER NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE (tenant_id, ndr_id))""",
    "CREATE INDEX IF NOT EXISTS conversations_due ON conversations (due_at)",
    "CREATE INDEX IF NOT EXISTS conversations_state ON conversations (tenant_id, state)",
    """CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, sender TEXT NOT NULL,
        text TEXT NOT NULL, template_id TEXT, client_msg_id TEXT, at TEXT NOT NULL,
        seq TEXT NOT NULL,
        UNIQUE (conversation_id, client_msg_id))""",
    "CREATE INDEX IF NOT EXISTS messages_conversation ON messages (conversation_id, at)",
    """CREATE TABLE IF NOT EXISTS outbox (
        id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, ndr_id TEXT NOT NULL,
        awb TEXT NOT NULL, action TEXT NOT NULL, idempotency_key TEXT NOT NULL,
        body TEXT NOT NULL, conversation_id TEXT, status TEXT NOT NULL,
        attempts INTEGER NOT NULL, next_attempt_at TEXT NOT NULL, lease_until TEXT,
        last_error_code TEXT, result TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        UNIQUE (tenant_id, idempotency_key))""",
    """CREATE UNIQUE INDEX IF NOT EXISTS outbox_one_per_ndr ON outbox (tenant_id, ndr_id, action)
        WHERE status NOT IN ('rejected', 'cancelled')""",
    "CREATE INDEX IF NOT EXISTS outbox_due ON outbox (status, next_attempt_at)",
    """CREATE TABLE IF NOT EXISTS timeline (
        id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, awb TEXT NOT NULL, ndr_id TEXT NOT NULL,
        conversation_id TEXT, kind TEXT NOT NULL, data TEXT NOT NULL, at TEXT NOT NULL,
        seq TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS timeline_shipment ON timeline (tenant_id, awb)",
    "CREATE INDEX IF NOT EXISTS timeline_recent ON timeline (tenant_id, at)",
    """CREATE TABLE IF NOT EXISTS opt_outs (
        tenant_id TEXT NOT NULL, phone_hmac TEXT NOT NULL, awb TEXT NOT NULL, at TEXT NOT NULL,
        PRIMARY KEY (tenant_id, phone_hmac))""",
    """CREATE TABLE IF NOT EXISTS locks (
        name TEXT PRIMARY KEY, owner TEXT NOT NULL, expires_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS rate (
        tenant_id TEXT PRIMARY KEY, calls TEXT NOT NULL, blocked_until TEXT,
        version INTEGER NOT NULL)""",
    "CREATE TABLE IF NOT EXISTS cursors (name TEXT PRIMARY KEY, value TEXT NOT NULL)",
    # Telegram: link tokens only as hashes. BIGINT: chat and update ids exceed 32 bits.
    """CREATE TABLE IF NOT EXISTS telegram_links (
        token_hash TEXT PRIMARY KEY, conversation_id TEXT NOT NULL, expires_at TEXT NOT NULL,
        used_at TEXT)""",
    "CREATE INDEX IF NOT EXISTS telegram_links_conversation ON telegram_links (conversation_id)",
    """CREATE TABLE IF NOT EXISTS telegram_chats (
        chat_id BIGINT PRIMARY KEY, conversation_id TEXT NOT NULL UNIQUE)""",
    "CREATE TABLE IF NOT EXISTS telegram_updates (update_id BIGINT PRIMARY KEY, at TEXT NOT NULL)",
    "CREATE INDEX IF NOT EXISTS telegram_updates_at ON telegram_updates (at)",
    # The conversation a chat last lost to another chat. Never used to send.
    """CREATE TABLE IF NOT EXISTS telegram_stale (
        chat_id BIGINT PRIMARY KEY, conversation_id TEXT NOT NULL)""",
)

# Telegram retries an update for about a day: older claims are no longer needed.
TELEGRAM_UPDATES_KEPT = timedelta(days=7)


# -- encoding -----------------------------------------------------------------
def _ts(value: datetime) -> str:
    """Fixed-width UTC text, so string order is time order."""
    if value.tzinfo is None:
        raise ValueError("naive datetime: all stored times must be timezone-aware")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _dumps(value: Any) -> str:
    # Key order is preserved: an outbox body is resent exactly as first built.
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _row(model: BaseModel) -> dict[str, Any]:
    """One column per model field."""
    dumped = model.model_dump(mode="json")
    row: dict[str, Any] = {}
    for name in type(model).model_fields:
        raw, value = getattr(model, name), dumped[name]
        if isinstance(raw, datetime):
            value = _ts(raw)
        elif isinstance(raw, bool):
            value = int(raw)
        elif isinstance(value, (dict, list)):
            value = _dumps(value)
        row[name] = value
    return row


def _parse(model: type, row: dict[str, Any], json_columns: tuple[str, ...]) -> Any:
    data = {name: row[name] for name in model.model_fields}
    for name in json_columns:
        if data[name] is not None:
            data[name] = json.loads(data[name])
    return model.model_validate(data)


_counter = itertools.count()


def _seq() -> str:
    """Insertion-order tiebreaker for rows with the same `at`."""
    return f"{time.time_ns():020d}-{next(_counter) % 1_000_000:06d}"


# -- connection ---------------------------------------------------------------
class _Db:
    """One connection per process, guarded by a lock. Every statement commits,
    except inside `transaction()`."""

    PING_AFTER_S = 30.0

    def __init__(self, url: str) -> None:
        self.url = url
        self.is_postgres = url.startswith(("postgres://", "postgresql://"))
        if not self.is_postgres and not url.startswith("sqlite:///"):
            raise ValueError("DATABASE_URL must start with sqlite:/// or postgresql://")
        self._lock = threading.RLock()
        self._conn: Any = None
        self._last_used = 0.0
        self._in_transaction = False
        with self._lock:
            self._connect()

    def _connect(self) -> None:
        if self.is_postgres:
            import psycopg
            from psycopg.rows import dict_row

            # prepare_threshold=None: safe behind a transaction pooler.
            self._conn = psycopg.connect(self.url, autocommit=True, prepare_threshold=None,
                                         connect_timeout=10, row_factory=dict_row)
        else:
            path = self.url.removeprefix("sqlite:///")
            if path != ":memory:":
                Path(path).parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=10)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=FULL")  # the outbox must survive a crash
            self._conn = conn
        self._last_used = time.monotonic()

    def _ensure_alive(self) -> None:
        """Hosted Postgres drops idle connections: check before reusing one."""
        if not self.is_postgres:
            return
        if not (self._conn.closed or self._conn.broken):
            if time.monotonic() - self._last_used < self.PING_AFTER_S:
                return
            try:
                self._conn.execute("SELECT 1")
                return
            except Exception:
                pass
        try:
            self._conn.close()
        except Exception:
            pass
        self._connect()

    def all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        # Postgres rejects NUL in TEXT.
        params = tuple(p.replace("\x00", "") if isinstance(p, str) else p for p in params)
        if self.is_postgres:
            sql = sql.replace("?", "%s")
        with self._lock:
            if not self._in_transaction:  # never reconnect half way through one
                self._ensure_alive()
            cursor = self._conn.execute(sql, params or None if self.is_postgres else params)
            rows = [dict(r) for r in cursor.fetchall()] if cursor.description else []
            self._last_used = time.monotonic()
            return rows

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """All statements inside commit together or not at all. Not nestable."""
        with self._lock:
            self._ensure_alive()
            # IMMEDIATE: take SQLite's write lock up front, also against other processes.
            self._conn.execute("BEGIN" if self.is_postgres else "BEGIN IMMEDIATE")
            self._in_transaction = True
            try:
                yield
                self._conn.execute("COMMIT")
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except Exception:
                    pass  # keep the original error
                raise
            finally:
                self._in_transaction = False

    def one(self, sql: str, params: tuple = ()) -> dict[str, Any] | None:
        rows = self.all(sql, params)
        return rows[0] if rows else None

    def insert(self, table: str, row: dict[str, Any], suffix: str = "ON CONFLICT DO NOTHING",
               ) -> dict[str, Any] | None:
        """Returns the inserted row, or None if a uniqueness rule stopped it."""
        marks = ", ".join("?" * len(row))
        sql = f"INSERT INTO {table} ({', '.join(row)}) VALUES ({marks}) {suffix} RETURNING *"
        return self.one(sql, tuple(row.values()))

    def close(self) -> None:
        with self._lock:
            self._conn.close()


# -- repositories -------------------------------------------------------------
class _Tenants:
    def __init__(self, db: _Db, fernet: Fernet) -> None:
        self._db, self._fernet = db, fernet

    def register(self, api_key: SecretStr) -> str:
        tenant_id = tenant_id_for(api_key.get_secret_value())
        token = self._fernet.encrypt(api_key.get_secret_value().encode()).decode()
        self._db.insert(
            "tenants",
            {"tenant_id": tenant_id, "api_key_enc": token,
             "created_at": _ts(datetime.now(timezone.utc))},
            "ON CONFLICT (tenant_id) DO UPDATE SET api_key_enc = excluded.api_key_enc",
        )
        return tenant_id

    def api_key(self, tenant_id: str) -> SecretStr:
        row = self._db.one("SELECT api_key_enc FROM tenants WHERE tenant_id = ?", (tenant_id,))
        if row is None:
            raise KeyError(f"unknown tenant {tenant_id}")
        try:
            return SecretStr(self._fernet.decrypt(row["api_key_enc"].encode()).decode())
        except InvalidToken:
            raise RuntimeError("cannot decrypt tenant key: APP_SECRET_KEY changed?") from None


class _Ndrs:
    def __init__(self, db: _Db) -> None:
        self._db = db

    def upsert(self, tenant_id: str, ndr: NdrEvent) -> bool:
        row = {"tenant_id": tenant_id, "ndr_id": ndr.ndr_id, "awb": ndr.awb,
               "attempt_no": ndr.attempt_no, "attempted_at": _ts(ndr.attempted_at),
               "data": _dumps(ndr.model_dump(mode="json"))}
        if self._db.insert("ndrs", row) is not None:
            return True
        self._db.all(
            "UPDATE ndrs SET awb = ?, attempt_no = ?, attempted_at = ?, data = ? "
            "WHERE tenant_id = ? AND ndr_id = ?",
            (row["awb"], row["attempt_no"], row["attempted_at"], row["data"], tenant_id, ndr.ndr_id),
        )
        return False

    @staticmethod
    def _load(row: dict[str, Any] | None) -> NdrEvent | None:
        return NdrEvent.model_validate_json(row["data"]) if row else None

    def get(self, tenant_id: str, ndr_id: str) -> NdrEvent | None:
        return self._load(self._db.one(
            "SELECT data FROM ndrs WHERE tenant_id = ? AND ndr_id = ?", (tenant_id, ndr_id)))

    def by_awb(self, tenant_id: str, awb: str) -> NdrEvent | None:
        return self._load(self._db.one(
            "SELECT data FROM ndrs WHERE tenant_id = ? AND awb = ? "
            "ORDER BY attempted_at DESC, ndr_id DESC LIMIT 1", (tenant_id, awb)))

    def uncontacted(self, tenant_id: str, limit: int) -> list[NdrEvent]:
        rows = self._db.all(
            "SELECT n.data AS data FROM ndrs n LEFT JOIN conversations c "
            "ON c.tenant_id = n.tenant_id AND c.ndr_id = n.ndr_id "
            "WHERE n.tenant_id = ? AND c.id IS NULL "
            "ORDER BY n.attempt_no DESC, n.attempted_at DESC, n.ndr_id LIMIT ?",
            (tenant_id, limit))
        return [NdrEvent.model_validate_json(r["data"]) for r in rows]


class _Conversations:
    JSON = ("draft", "outcome")

    def __init__(self, db: _Db) -> None:
        self._db = db

    def _load(self, row: dict[str, Any]) -> Conversation:
        return _parse(Conversation, row, self.JSON)

    def create(self, conversation: Conversation) -> Conversation:
        row = self._db.insert("conversations", _row(conversation))
        if row is None:
            row = self._db.one(
                "SELECT * FROM conversations WHERE tenant_id = ? AND ndr_id = ?",
                (conversation.tenant_id, conversation.ndr_id))
        if row is None:
            raise ValueError("conversation id already used by another NDR")
        return self._load(row)

    def get(self, conversation_id: str) -> Conversation | None:
        row = self._db.one("SELECT * FROM conversations WHERE id = ?", (conversation_id,))
        return self._load(row) if row else None

    def save(self, conversation: Conversation) -> Conversation:
        saved = conversation.model_copy(update={"version": conversation.version + 1})
        row = _row(saved)
        for fixed in ("id", "tenant_id", "ndr_id", "created_at"):
            del row[fixed]
        assignments = ", ".join(f"{column} = ?" for column in row)
        updated = self._db.one(
            f"UPDATE conversations SET {assignments} WHERE id = ? AND version = ? RETURNING *",
            (*row.values(), conversation.id, conversation.version))
        if updated is None:
            raise VersionConflict(conversation.id)
        return self._load(updated)

    def search(self, tenant_id: str, *, state: State | None = None,
               reason_code: str | None = None, brand: str | None = None,
               language: Language | None = None, needs_ops: bool | None = None,
               limit: int = 100, offset: int = 0) -> list[Conversation]:
        where, params = ["tenant_id = ?"], [tenant_id]
        for column, value in (("state", state), ("reason_code", reason_code),
                              ("brand", brand), ("language", language)):
            if value is not None:
                where.append(f"{column} = ?")
                params.append(str(value))
        if needs_ops is not None:
            where.append("needs_ops IS NOT NULL" if needs_ops else "needs_ops IS NULL")
        rows = self._db.all(
            f"SELECT * FROM conversations WHERE {' AND '.join(where)} "
            "ORDER BY updated_at DESC, id LIMIT ? OFFSET ?", (*params, limit, offset))
        return [self._load(r) for r in rows]

    def due(self, now: datetime, limit: int) -> list[str]:
        rows = self._db.all(
            "SELECT id FROM conversations WHERE due_at IS NOT NULL AND due_at <= ? "
            "ORDER BY due_at, id LIMIT ?", (_ts(now), limit))
        return [r["id"] for r in rows]

    def add_message(self, message: Message) -> bool:
        return self._db.insert("messages", {**_row(message), "seq": _seq()}) is not None

    def messages(self, conversation_id: str) -> list[Message]:
        rows = self._db.all(
            "SELECT * FROM messages WHERE conversation_id = ? ORDER BY at, seq", (conversation_id,))
        return [_parse(Message, r, ()) for r in rows]


class _Outbox:
    JSON = ("body", "result")
    # Due now: never sent or unknown and past its retry time, or a dead worker's lease.
    DUE = ("((status IN ('pending', 'unknown') AND next_attempt_at <= ?) "
           "OR (status = 'sending' AND (lease_until IS NULL OR lease_until <= ?)))")
    # The key, body and identity of a write never change after it is persisted.
    MUTABLE = ("status", "attempts", "next_attempt_at", "lease_until", "last_error_code",
               "result", "updated_at")

    def __init__(self, db: _Db) -> None:
        self._db = db

    def _load(self, row: dict[str, Any]) -> OutboxEntry:
        return _parse(OutboxEntry, row, self.JSON)

    def add(self, entry: OutboxEntry) -> OutboxEntry:
        for _ in range(3):  # the blocking row may be rejected between insert and select
            row = self._db.insert("outbox", _row(entry))
            if row is None:
                row = self._db.one(
                    "SELECT * FROM outbox WHERE tenant_id = ? AND idempotency_key = ?",
                    (entry.tenant_id, entry.idempotency_key))
            if row is None:
                row = self._db.one(
                    "SELECT * FROM outbox WHERE tenant_id = ? AND ndr_id = ? AND action = ? "
                    "AND status NOT IN ('rejected', 'cancelled')",
                    (entry.tenant_id, entry.ndr_id, entry.action.value))
            if row is not None:
                return self._load(row)
        raise ValueError("could not add outbox entry (duplicate id?)")

    def get(self, entry_id: str) -> OutboxEntry | None:
        row = self._db.one("SELECT * FROM outbox WHERE id = ?", (entry_id,))
        return self._load(row) if row else None

    def lease(self, entry_id: str, *, now: datetime, until: datetime) -> OutboxEntry | None:
        row = self._db.one(
            "UPDATE outbox SET status = ?, lease_until = ?, updated_at = ? "
            f"WHERE id = ? AND {self.DUE} RETURNING *",
            (OutboxStatus.SENDING.value, _ts(until), _ts(now), entry_id, _ts(now), _ts(now)))
        return self._load(row) if row else None

    def update(self, entry: OutboxEntry) -> None:
        row = _row(entry)
        assignments = ", ".join(f"{column} = ?" for column in self.MUTABLE)
        updated = self._db.one(
            f"UPDATE outbox SET {assignments} WHERE id = ? RETURNING id",
            (*(row[c] for c in self.MUTABLE), entry.id))
        if updated is None:
            raise KeyError(f"unknown outbox entry {entry.id}")

    def due(self, now: datetime, limit: int) -> list[OutboxEntry]:
        rows = self._db.all(
            f"SELECT * FROM outbox WHERE {self.DUE} "
            "ORDER BY CASE WHEN action = 'opt-out' THEN 1 ELSE 0 END, created_at, id LIMIT ?",
            (_ts(now), _ts(now), limit))
        return [self._load(r) for r in rows]


class _Timeline:
    def __init__(self, db: _Db) -> None:
        self._db = db

    def append(self, event: TimelineEvent) -> None:
        self._db.insert("timeline", {**_row(event), "seq": _seq()})

    def for_shipment(self, tenant_id: str, awb: str) -> list[TimelineEvent]:
        """Oldest first."""
        rows = self._db.all(
            "SELECT * FROM timeline WHERE tenant_id = ? AND awb = ? ORDER BY at, seq",
            (tenant_id, awb))
        return [_parse(TimelineEvent, r, ("data",)) for r in rows]

    def recent(self, tenant_id: str, limit: int = 1000) -> list[TimelineEvent]:
        """Newest first."""
        rows = self._db.all(
            "SELECT * FROM timeline WHERE tenant_id = ? ORDER BY at DESC, seq DESC LIMIT ?",
            (tenant_id, limit))
        return [_parse(TimelineEvent, r, ("data",)) for r in rows]


class _OptOuts:
    def __init__(self, db: _Db, hmac_key: bytes) -> None:
        self._db, self._key = db, hmac_key

    def _digest(self, phone: str) -> str | None:
        digits = "".join(c for c in phone if c.isdigit())[-10:]  # ignores +91, spaces
        return hmac.new(self._key, digits.encode(), hashlib.sha256).hexdigest() if digits else None

    def add(self, tenant_id: str, phone: str, *, awb: str, at: datetime) -> None:
        digest = self._digest(phone)
        if digest is None:
            raise ValueError("opt-out needs a phone number")  # never drop one silently
        self._db.insert("opt_outs", {"tenant_id": tenant_id, "phone_hmac": digest,
                                     "awb": awb, "at": _ts(at)})

    def is_opted_out(self, tenant_id: str, phone: str) -> bool:
        digest = self._digest(phone)
        if digest is None:
            return False
        return self._db.one(
            "SELECT 1 AS found FROM opt_outs WHERE tenant_id = ? AND phone_hmac = ?",
            (tenant_id, digest)) is not None


class _Locks:
    def __init__(self, db: _Db) -> None:
        self._db = db

    def acquire(self, name: str, owner: str, *, now: datetime, ttl_s: int) -> bool:
        row = self._db.one(
            "INSERT INTO locks (name, owner, expires_at) VALUES (?, ?, ?) "
            "ON CONFLICT (name) DO UPDATE SET owner = excluded.owner, "
            "expires_at = excluded.expires_at WHERE locks.expires_at <= ? RETURNING name",
            (name, owner, _ts(now + timedelta(seconds=ttl_s)), _ts(now)))
        return row is not None

    def release(self, name: str, owner: str) -> None:
        self._db.all("DELETE FROM locks WHERE name = ? AND owner = ?", (name, owner))


class _RateLimit:
    def __init__(self, db: _Db) -> None:
        self._db = db

    def try_acquire(self, tenant_id: str, *, now: datetime, ceiling: int,
                    window_s: int = 60) -> float:
        window = timedelta(seconds=window_s)
        for _ in range(100):  # compare-and-set; retried only when another caller won
            row = self._db.one("SELECT * FROM rate WHERE tenant_id = ?", (tenant_id,))
            if row is None:
                self._db.insert("rate", {"tenant_id": tenant_id, "calls": "[]", "version": 0})
                continue
            if row["blocked_until"] and row["blocked_until"] > _ts(now):
                return (datetime.fromisoformat(row["blocked_until"]) - now).total_seconds()
            cutoff = _ts(now - window)
            calls = sorted(t for t in json.loads(row["calls"]) if t > cutoff)
            if len(calls) >= ceiling:
                if ceiling <= 0:
                    return float(window_s)
                frees_at = datetime.fromisoformat(calls[len(calls) - ceiling]) + window
                return max((frees_at - now).total_seconds(), 0.001)
            calls.append(_ts(now))
            if self._db.one(
                    "UPDATE rate SET calls = ?, version = version + 1 "
                    "WHERE tenant_id = ? AND version = ? RETURNING version",
                    (_dumps(calls), tenant_id, row["version"])) is not None:
                return 0.0
        return 0.5

    def block(self, tenant_id: str, until: datetime) -> None:
        self._db.one(
            "INSERT INTO rate (tenant_id, calls, blocked_until, version) VALUES (?, '[]', ?, 0) "
            "ON CONFLICT (tenant_id) DO UPDATE SET version = rate.version + 1, blocked_until = "
            "CASE WHEN rate.blocked_until IS NULL OR rate.blocked_until < excluded.blocked_until "
            "THEN excluded.blocked_until ELSE rate.blocked_until END RETURNING version",
            (tenant_id, _ts(until)))


class _Cursors:
    def __init__(self, db: _Db) -> None:
        self._db = db

    def get(self, name: str) -> str | None:
        row = self._db.one("SELECT value FROM cursors WHERE name = ?", (name,))
        return row["value"] if row else None

    def set(self, name: str, value: str) -> None:
        self._db.insert("cursors", {"name": name, "value": value},
                        "ON CONFLICT (name) DO UPDATE SET value = excluded.value")


class _Telegram:
    def __init__(self, db: _Db) -> None:
        self._db = db

    def add_link(self, token_hash: str, conversation_id: str, *,
                 expires_at: datetime, now: datetime) -> None:
        with self._db.transaction():
            self._db.all("DELETE FROM telegram_links WHERE conversation_id = ? AND used_at IS NULL",
                         (conversation_id,))
            self._db.insert("telegram_links", {"token_hash": token_hash,
                                               "conversation_id": conversation_id,
                                               "expires_at": _ts(expires_at)}, "")

    def redeem(self, token_hash: str, chat_id: int, *, now: datetime) -> str | None:
        with self._db.transaction():
            link = self._db.one(
                "UPDATE telegram_links SET used_at = ? WHERE token_hash = ? AND used_at IS NULL "
                "AND expires_at > ? RETURNING conversation_id", (_ts(now), token_hash, _ts(now)))
            if link is None:
                return None
            conversation_id = link["conversation_id"]
            old = self.chat_for(conversation_id)
            if old is not None and old != chat_id:
                self._db.insert(
                    "telegram_stale", {"chat_id": old, "conversation_id": conversation_id},
                    "ON CONFLICT (chat_id) DO UPDATE SET conversation_id = excluded.conversation_id")
            self._db.all("DELETE FROM telegram_chats WHERE chat_id = ? OR conversation_id = ?",
                         (chat_id, conversation_id))
            self._db.insert("telegram_chats",
                            {"chat_id": chat_id, "conversation_id": conversation_id}, "")
            return conversation_id

    def conversation_for(self, chat_id: int) -> str | None:
        row = self._db.one(
            "SELECT conversation_id FROM telegram_chats WHERE chat_id = ?", (chat_id,))
        return row["conversation_id"] if row else None

    def chat_for(self, conversation_id: str) -> int | None:
        row = self._db.one(
            "SELECT chat_id FROM telegram_chats WHERE conversation_id = ?", (conversation_id,))
        return int(row["chat_id"]) if row else None

    def stale_conversation_for(self, chat_id: int) -> str | None:
        """For a chat with no current binding: the conversation a newer link took
        from it. For incoming messages only; `chat_for` never returns that chat."""
        row = self._db.one(
            "SELECT conversation_id FROM telegram_stale WHERE chat_id = ? AND NOT EXISTS "
            "(SELECT 1 FROM telegram_chats WHERE telegram_chats.chat_id = telegram_stale.chat_id)",
            (chat_id,))
        return row["conversation_id"] if row else None

    def claim_update(self, update_id: int, *, now: datetime) -> bool:
        claimed = self._db.insert("telegram_updates",
                                  {"update_id": update_id, "at": _ts(now)}) is not None
        if claimed:
            self._db.all("DELETE FROM telegram_updates WHERE at < ?",
                         (_ts(now - TELEGRAM_UPDATES_KEPT),))
        return claimed


# -- store --------------------------------------------------------------------
class SqlStore:
    def __init__(self, db: _Db, secret_key: str) -> None:
        self._db = db
        fernet_key = hashlib.sha256(b"tenant-keys:" + secret_key.encode()).digest()
        hmac_key = hashlib.sha256(b"opt-out-phones:" + secret_key.encode()).digest()
        self.tenants = _Tenants(db, Fernet(base64.urlsafe_b64encode(fernet_key)))
        self.ndrs = _Ndrs(db)
        self.conversations = _Conversations(db)
        self.outbox = _Outbox(db)
        self.timeline = _Timeline(db)
        self.opt_outs = _OptOuts(db, hmac_key)
        self.locks = _Locks(db)
        self.rate = _RateLimit(db)
        self.cursors = _Cursors(db)
        self.telegram = _Telegram(db)

    def ping(self) -> None:
        self._db.all("SELECT 1 AS ok")

    def close(self) -> None:
        self._db.close()


def open_store(database_url: str, secret_key: str | SecretStr) -> SqlStore:
    """Connect and create any missing table. Safe to call on every cold start.

    There are no migrations: changing a column means a new database.
    """
    if isinstance(secret_key, SecretStr):
        secret_key = secret_key.get_secret_value()
    if not secret_key:
        raise ValueError("secret_key is required")
    db = _Db(database_url)
    for statement in SCHEMA:
        try:
            db.all(statement)
        except Exception:
            if not db.is_postgres:
                raise
            db.all(statement)  # two cold starts can collide on CREATE ... IF NOT EXISTS
    return SqlStore(db, secret_key)
