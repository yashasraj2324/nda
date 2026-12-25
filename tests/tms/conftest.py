from __future__ import annotations

import random
from datetime import timedelta

import pytest
from pydantic import SecretStr

from app.contracts import (
    Action,
    Deadline,
    ReattemptPayload,
    Slot,
    WriteIntent,
)
from app.db import open_store
from app.tms.client import HttpTmsClientFactory
from app.writeback.service import OutboxWriteback
from tests.tms.fake_tms import KEY, Clock, FakeTms


class World:
    """One database file and one fake TMS; `boot()` is a fresh process on them."""

    def __init__(self, path, fake: FakeTms | None = None) -> None:
        self.url = f"sqlite:///{path}"
        self.fake = fake or FakeTms()
        self.clock = Clock()
        self.stores = []
        self.boot()

    def boot(self) -> None:
        self.store = open_store(self.url, "test-secret")
        self.stores.append(self.store)
        self.tenant = self.store.tenants.register(SecretStr(KEY))
        self.factory = HttpTmsClientFactory(
            "http://tms.test", self.store, self.clock, transport=self.fake.transport(),
            sleep=self.clock.sleep, rng=random.Random(1))
        self.writeback = OutboxWriteback(self.store, self.factory, self.clock,
                                         rng=random.Random(2))

    @property
    def client(self):
        return self.factory.for_tenant(self.tenant)

    def deadline(self, seconds: float = 120) -> Deadline:
        return Deadline(at=self.clock.now() + timedelta(seconds=seconds))

    def intent(self, awb: str = "AWB00000", day: str = "2026-12-26",
               slot: Slot = Slot.MORNING) -> WriteIntent:
        return WriteIntent(
            tenant_id=self.tenant, ndr_id=awb.replace("AWB", "NDR"), awb=awb,
            action=Action.REATTEMPT, payload=ReattemptPayload(date=day, slot=slot),
            conversation_id="c1")

    def submit(self, intent: WriteIntent | None = None, seconds: float = 120):
        return self.writeback.submit(intent or self.intent(), deadline=self.deadline(seconds))

    def drain(self):
        return self.writeback.drain(deadline=self.deadline())

    def kinds(self, awb: str = "AWB00000") -> list[str]:
        return [e.kind.value for e in self.store.timeline.for_shipment(self.tenant, awb)]


@pytest.fixture
def world(tmp_path):
    w = World(tmp_path / "t.db")
    yield w
    for store in w.stores:
        store.close()
