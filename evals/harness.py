"""The real app (eval hooks, agent, outbox, guard, redactor) with a fake TMS and a
fixed clock. LLM off. Nothing here reads .env or reaches the network: every
setting is forced below, before app.main is imported.
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = ROOT / ".pytest_cache" / "qa_tmp"
TMP.mkdir(parents=True, exist_ok=True)
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import Settings, load_settings  # noqa: E402

FORCED = {
    "DATABASE_URL": f"sqlite:///{(TMP / 'import.db').as_posix()}",
    "APP_SECRET_KEY": "qa-not-a-secret",
    "TMS_BASE_URL": "http://tms.test",
    "ENABLE_EVAL_HOOKS": "1",
    "TICK_INTERVAL_S": "0",
    "LOG_LEVEL": "CRITICAL",
    "AUTO_CONTACT": "false",
}


def forced_environ(**extra: str) -> dict[str, str]:
    blank = {name.upper(): "" for name in Settings.model_fields}
    return {**blank, **FORCED, **extra}


os.environ.update(forced_environ())

# Speed only. Loading the CA bundle per app costs seconds, and fsync per insert
# more. synchronous=OFF still survives a killed process (not a power cut), which
# is all the restart tests claim.
import functools  # noqa: E402

import httpx  # noqa: E402
import httpx._transports.default as _transport  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db as _db  # noqa: E402

_transport.create_ssl_context = functools.lru_cache(maxsize=None)(_transport.create_ssl_context)
_connect = _db._Db._connect


def _fast_connect(self) -> None:
    _connect(self)
    if not self.is_postgres:
        self._conn.execute("PRAGMA synchronous=OFF")


_db._Db._connect = _fast_connect

from app.main import create_app  # noqa: E402
from tests.tms.fake_tms import KEY, FakeTms, _error  # noqa: E402

IST = timezone(timedelta(hours=5, minutes=30))
NOWS = {  # all 10:00 IST
    "tue": datetime(2026, 12, 22, 10, tzinfo=IST),
    "fri": datetime(2026, 12, 25, 10, tzinfo=IST),  # day after tomorrow is Sunday
    "sat": datetime(2026, 12, 26, 10, tzinfo=IST),  # tomorrow is Sunday
}
WRITE_EVENTS = ("REATTEMPT_SCHEDULED", "ADDRESS_UPDATED", "PAYMENT_LINK_SENT",
                "RTO_CONFIRMED", "CUSTOMER_OPTED_OUT")


class Clock:
    def __init__(self, at: datetime = NOWS["tue"]) -> None:
        self.at = at.astimezone(timezone.utc)

    def now(self) -> datetime:
        return self.at

    def sleep(self, seconds: float) -> None:
        self.at += timedelta(seconds=seconds)


class EvalTms(FakeTms):
    """FakeTms plus pincode lookup, the sandbox's 422s and, optionally, no
    idempotency at all (every accepted POST writes again)."""

    def __init__(self, clock, *, unserviceable=(), ignore_keys: bool = False,
                 reason: str = "CUSTOMER_NOT_REACHABLE", city: str = "Pune",
                 brand: str = "Wakefit", phone: str = "9000000001", ndrs: int = 1) -> None:
        super().__init__(ndrs=ndrs)
        self.clock = clock
        self.unserviceable = set(unserviceable)
        self.ignore_keys = ignore_keys
        self.hold = None  # callable(method, endpoint): lets a test slow or block a call
        self.lock = threading.RLock()
        for i, ndr in enumerate(self.ndrs):
            address = {"line1": "1 Test Street", "city": city, "pincode": "400010"}
            ndr.update(reason_code=reason, brand=brand, address=address,
                       customer={"name": "Test Person", "phone": phone})
            self.shipments[ndr["awb"]].update(brand=brand, address=dict(address))

    def events(self, awb: str = "AWB00000") -> list[tuple[str, str]]:
        return [(e["event"], e["detail"]) for e in self.shipments[awb]["timeline"]
                if e["event"] in WRITE_EVENTS]

    def handle(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        if self.hold:
            self.hold(request.method, "shipment" if request.method == "GET" else parts[-1])
        with self.lock:
            if parts[:2] == ["v1", "pincodes"]:
                self.calls.append(("GET", "pincode"))
                pin = parts[2]
                valid = bool(re.fullmatch(r"\d{6}", pin))
                return httpx.Response(200, json={
                    "pincode": pin, "valid": valid,
                    "serviceable": valid and pin not in self.unserviceable})
            return super().handle(request)

    def _write(self, request: httpx.Request, awb: str, action: str) -> httpx.Response:
        if self.ignore_keys:
            self.cache.clear()
        key = request.headers.get("idempotency-key")
        shipment = self.shipments.get(awb)
        if key not in self.cache and shipment and not shipment["opted_out"]:
            body = json.loads(request.content)
            if action == "reattempt":
                today = self.clock.now().astimezone(IST).date()
                day = datetime.strptime(body["date"], "%Y-%m-%d").date()
                if not 0 <= (day - today).days <= 3:
                    return _error(422, "BAD_DATE")
                if day.weekday() == 6:
                    return _error(422, "SUNDAY")
                if body["slot"] not in ("morning", "afternoon", "evening"):
                    return _error(422, "BAD_SLOT")
            if action == "address":
                if not re.fullmatch(r"\d{6}", body.get("pincode", "")):
                    return _error(422, "BAD_PINCODE")
                if body["pincode"] in self.unserviceable:
                    return _error(422, "NOT_SERVICEABLE")
        return super()._write(request, awb, action)


class CountingLlm:
    """How often a turn reached the model layer. With no key it returns None."""

    def __init__(self, inner) -> None:
        self.inner, self.calls = inner, 0

    def classify(self, text, ctx, *, deadline):
        self.calls += 1
        return self.inner.classify(text, ctx, deadline=deadline)


class Rig:
    """One app, one database, one fake TMS, driven through the eval hooks."""

    def __init__(self, clock: Clock | None = None, tms: EvalTms | None = None,
                 db: Path | str | None = None, **tms_args) -> None:
        self.clock = clock or (tms.clock if tms else Clock())
        self.tms = tms or EvalTms(self.clock, **tms_args)
        if db is None:
            handle, name = tempfile.mkstemp(suffix=".db", dir=TMP)
            os.close(handle)
            db = Path(name)
        self.db = Path(db)
        settings = load_settings(forced_environ(DATABASE_URL=f"sqlite:///{self.db.as_posix()}"),
                                 env_file=None)
        self.app = create_app(settings, self.clock)
        self.c = self.app.state.container
        assert not self.c.missing, self.c.missing
        self.c.tms._http = httpx.Client(base_url="http://tms.test", transport=self.tms.transport())
        self.c.tms._sleep = self.clock.sleep
        self.c.writeback._sleep = self.clock.sleep
        self.llm = CountingLlm(self.c.agent.llm)
        self.c.agent.llm = self.llm
        self.http = TestClient(self.app)
        self.id = None

    def start(self, awb: str = "AWB00000"):
        response = self.http.post("/api/eval/conversations",
                                  json={"awb": awb, "tms_api_key": KEY})
        assert response.status_code == 200, response.status_code
        self.id = response.json()["conversation_id"]
        return response.json()

    def say(self, text: str) -> list[str]:
        response = self.http.post(f"/api/eval/conversations/{self.id}/messages",
                                  json={"text": text})
        assert response.status_code == 200, response.status_code
        return [m["text"] for m in response.json()["messages"]]

    def tick(self):
        return self.c.ingest.tick(deadline=self.c.deadline(120))

    @property
    def conv(self):
        return self.c.store.conversations.get(self.id)

    def sent(self) -> list:
        return [m for m in self.c.store.conversations.messages(self.id)
                if m.sender.value != "customer"]

    def reminders(self) -> int:
        return sum((m.template_id or "").startswith("reminder") for m in self.sent())

    def close(self) -> None:
        self.c.store.close()
        if str(self.db) == ":memory:":
            return
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(self.db) + suffix).unlink(missing_ok=True)
            except PermissionError:  # another rig still has it open
                pass
