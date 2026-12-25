"""NdrIngest against the fake TMS, with a stand-in for the agent."""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from app.agent.service import Agent
from app.channels.web import WebChannel
from app.config import Settings
from app.contracts import (
    Channel,
    Conversation,
    OutboundMessage,
    OutboxStatus,
    Priority,
    State,
    TurnResult,
)
from app.ingest.service import BACKGROUND_PER_MINUTE, NdrIngest
from app.safety.guard import PromiseGuard
from app.safety.redact import DefaultRedactor
from tests.tms.conftest import World
from tests.tms.fake_tms import KEY, Crash, FakeTms


class FakeAgent:
    """Makes the two TMS calls the real one makes and stores a conversation."""

    def __init__(self, world) -> None:
        self.world = world
        self.started: list[str] = []
        self.timers: list[str] = []
        self.resolved: list = []
        self.fail_start: set[str] = set()
        self.fail_timer: set[str] = set()
        self.fail_resolved = 0

    def start_conversation(self, tenant_id, awb, *, channel, deadline):
        if awb in self.fail_start:
            raise RuntimeError("boom")
        client = self.world.factory.for_tenant(tenant_id)
        ndr = client.find_ndr(awb, deadline=deadline)
        conv = make_conversation(self.world, ndr.ndr_id, ndr.awb, channel=channel)
        client.get_shipment(awb, deadline=deadline)
        conv = self.world.store.conversations.get(conv.id)
        if conv.state is State.NEW:
            conv.state = State.AWAITING_REPLY
            self.world.store.conversations.save(conv)
            self.started.append(awb)
        return TurnResult(conversation_id=conv.id, state=conv.state,
                          messages=[OutboundMessage(text="hi", template_id="open")])

    def on_timer(self, conversation_id, *, deadline):
        if conversation_id in self.fail_timer:
            raise RuntimeError("boom")
        self.timers.append(conversation_id)
        conv = self.world.store.conversations.get(conversation_id)
        conv.due_at = None
        self.world.store.conversations.save(conv)

    def on_write_resolved(self, entry):
        if self.fail_resolved:
            self.fail_resolved -= 1
            raise RuntimeError("boom")
        self.resolved.append((entry.id, entry.status))
        conv = self.world.store.conversations.get(entry.conversation_id or "")
        if conv and conv.state is State.PENDING_TMS:
            conv.state = State.RESOLVED
            self.world.store.conversations.save(conv)


def make_conversation(world, ndr_id, awb, *, channel=Channel.WEB, **fields):
    now = world.clock.now()
    return world.store.conversations.create(Conversation(
        id=fields.pop("id", uuid.uuid4().hex), tenant_id=world.tenant, ndr_id=ndr_id, awb=awb,
        brand="Acme", reason_code="CUSTOMER_NOT_REACHABLE", channel=channel,
        created_at=now, updated_at=now, **fields))


class IngestWorld(World):
    def __init__(self, path, fake=None, **settings):
        self.overrides = settings
        super().__init__(path, fake)

    def boot(self):
        super().boot()
        options = {"tms_api_key": SecretStr(KEY), **self.overrides}
        self.settings = Settings(**options)
        self.agent = FakeAgent(self)
        self.ingest = NdrIngest(self.store, self.factory, self.writeback, self.agent,
                                self.clock, self.settings)

    def tick(self, seconds=25):
        return self.ingest.tick(deadline=self.deadline(seconds))

    def known(self):
        return len(self.store.ndrs.uncontacted(self.tenant, 5000))


@pytest.fixture
def make(tmp_path):
    worlds = []

    def build(ndrs=3, *, fake=None, **settings):
        world = IngestWorld(tmp_path / f"{len(worlds)}.db", fake or FakeTms(ndrs), **settings)
        worlds.append(world)
        return world

    yield build
    for world in worlds:
        for store in world.stores:
            store.close()


def add_ndr(fake, n):
    awb = f"AWB{n:05d}"
    fake.shipments[awb] = dict(fake.shipments["AWB00000"], awb=awb, timeline=[])
    fake.ndrs.append(dict(fake.ndrs[0], awb=awb, ndr_id=f"NDR{n:05d}"))


# -- writes -------------------------------------------------------------------
def pending_conversation(world):
    return make_conversation(world, "NDR00000", "AWB00000", id="c1", state=State.PENDING_TMS)


@pytest.mark.parametrize("honours_key", [True, False])
def test_lost_response_then_restart_is_one_reattempt_and_the_agent_hears(make, honours_key):
    world = make(auto_contact=False)
    if not honours_key:  # even a TMS that ignores Idempotency-Key gets one write
        class NoCache(dict):
            def __setitem__(self, *_):
                pass
        world.fake.cache = NoCache()
    pending_conversation(world)
    world.fake.faults["reattempt"] = ["crash_after"]
    with pytest.raises(Crash):
        world.submit()
    world.boot()
    world.clock.sleep(121)
    report = world.tick()
    assert report.writes_resolved == 1 and report.errors == 0
    assert [s for _, s in world.agent.resolved] == [OutboxStatus.CONFIRMED]
    world.clock.sleep(61)
    assert world.tick().writes_resolved == 0
    assert world.submit().status is OutboxStatus.CONFIRMED
    assert world.fake.scheduled() == 1 and len(world.fake.posts) == 1


def test_a_missed_resolution_is_offered_again(make):
    world = make(auto_contact=False)
    pending_conversation(world)
    world.fake.faults["reattempt"] = ["drop_before"]
    world.submit(seconds=0.5)
    world.clock.sleep(10)
    world.agent.fail_resolved = 2  # from the drain and from the same tick's sweep
    assert world.tick().errors == 2
    assert world.agent.resolved == []
    world.boot()
    world.clock.sleep(61)
    assert world.tick().writes_resolved == 1
    assert world.store.conversations.get("c1").state is State.RESOLVED
    assert world.fake.scheduled() == 1


# -- lock, isolation, timers ---------------------------------------------------
def test_ticks_do_not_overlap(make):
    world = make()
    assert world.store.locks.acquire("tick", "other", now=world.clock.now(), ttl_s=90)
    assert world.tick().skipped and world.fake.calls == []
    world.clock.sleep(91)
    assert not world.tick().skipped


def test_one_failure_does_not_stop_the_rest(make, monkeypatch):
    world = make()
    for n in (1, 2):
        make_conversation(world, f"X{n}", f"X{n}", id=f"x{n}", state=State.AWAITING_REPLY,
                          due_at=world.clock.now() - timedelta(minutes=3 - n))
    world.agent.fail_timer = {"x1"}

    def broken(**_):
        raise RuntimeError("boom")

    monkeypatch.setattr(world.writeback, "drain", broken)
    report = world.tick()
    assert world.agent.timers == ["x2"]
    assert report.errors == 2 and report.ndrs_new == 3


def test_every_due_timer_reaches_the_agent_outside_the_send_window(make):
    world = make()
    world.clock.sleep(11 * 3600)  # 22:30 IST
    past = world.clock.now() - timedelta(minutes=1)
    states = [State.AWAITING_REPLY, State.WRITING, State.PENDING_TMS, State.OPTED_OUT]
    for n, state in enumerate(states):
        make_conversation(world, f"X{n}", f"X{n}", id=state.value, state=state, due_at=past)
    report = world.tick()
    assert sorted(world.agent.timers) == sorted(s.value for s in states)
    assert report.contacted == 0 and world.agent.started == [] and report.ndrs_new == 3


def test_at_night_the_real_agent_holds_the_reminder_until_morning(make):
    world = make(1)
    agent = Agent(world.store, world.factory, world.writeback,
                  WebChannel(world.store, PromiseGuard(), world.clock), DefaultRedactor(),
                  SimpleNamespace(classify=lambda *a, **k: None), world.clock,
                  settings=world.settings)
    ingest = NdrIngest(world.store, world.factory, world.writeback, agent, world.clock,
                       world.settings)

    def tick():
        return ingest.tick(deadline=world.deadline(25))

    def sent():
        [conv] = world.store.conversations.search(world.tenant)
        return len(world.store.conversations.messages(conv.id))

    assert tick().contacted == 1
    world.clock.sleep(11 * 3600)  # 22:30 IST, reminder overdue
    assert tick().errors == 0 and sent() == 1
    world.clock.sleep(11 * 3600)  # 09:30 IST
    assert tick().errors == 0 and sent() == 2


# -- polling -------------------------------------------------------------------
def test_2000_ndrs_are_ingested_without_starving_live_calls(make):
    world = make(2000, auto_contact=False)
    for minute in range(10):
        before = world.fake.count("list")
        assert world.tick().errors == 0
        assert world.fake.count("list") - before <= BACKGROUND_PER_MINUTE
        start = world.clock.now()
        for _ in range(8):  # a live conversation does not wait
            world.client.get_shipment("AWB00000", priority=Priority.LIVE)
        assert world.clock.now() == start
        if minute == 1:
            world.boot()  # a restart resumes from the cursor
        world.clock.sleep(61)
    assert world.known() == 2000
    events = [e for e in world.store.timeline.recent(world.tenant, 5000)
              if e.kind.value == "ndr_received"]
    assert len(events) == len({e.ndr_id for e in events}) == 2000


def test_ticks_every_few_seconds_share_one_minute_budget(make):
    world = make(2000, auto_contact=False)
    for _ in range(6):
        world.tick()
        world.clock.sleep(5)
    assert world.fake.count("list") == BACKGROUND_PER_MINUTE


def test_a_new_ndr_at_the_end_is_found_on_the_next_tick(make):
    world = make(1000, auto_contact=False)
    for _ in range(3):
        world.tick()
        world.clock.sleep(61)
    assert world.known() == 1000
    add_ndr(world.fake, 5000)  # no webhook arrives
    assert world.tick().ndrs_new == 1


def test_polling_survives_random_500_and_429(make):
    world = make(fake=FakeTms(300, error_rate=0.3, seed=3), auto_contact=False)
    for _ in range(20):
        world.tick()
        world.clock.sleep(61)
    assert world.known() == 300


def test_no_api_key_polls_nothing(make):
    world = make(tms_api_key=None)
    assert world.tick().ndrs_new == 0 and world.fake.calls == []


# -- contacting ----------------------------------------------------------------
def test_contacts_a_batch_per_tick_once_each(make):
    world = make(12, contact_batch=5)
    counts = []
    for _ in range(4):
        counts.append(world.tick().contacted)
        world.clock.sleep(61)
    assert counts == [5, 5, 2, 0]
    assert sorted(world.agent.started) == sorted(n["awb"] for n in world.fake.ndrs)
    assert all(c.channel is Channel.WEB for c in world.store.conversations.search(world.tenant))


def test_contacting_and_polling_share_the_budget(make):
    world = make(2000, contact_batch=50)
    for _ in range(4):
        before = len(world.fake.calls)
        world.tick()
        assert len(world.fake.calls) - before <= BACKGROUND_PER_MINUTE
        world.clock.sleep(61)
    assert world.agent.started


def test_opted_out_and_failing_ndrs_do_not_block_others(make):
    world = make(4, contact_batch=1)
    for i, ndr in enumerate(world.fake.ndrs):
        ndr["customer"] = {"name": "Test", "phone": f"90000000{i:02d}"}
    world.store.opt_outs.add(world.tenant, "9000000000", awb="AWB00000", at=world.clock.now())
    world.agent.fail_start = {"AWB00001"}
    for _ in range(3):
        world.tick()
        world.clock.sleep(20)
    assert world.agent.started == ["AWB00002", "AWB00003"]


def test_a_conversation_left_unopened_is_retried(make):
    world = make(1)
    world.fake.faults["shipment"] = ["500"] * 6  # after the record was created
    assert world.tick().errors == 1
    assert [c.state for c in world.store.conversations.search(world.tenant)] == [State.NEW]
    world.boot()
    world.clock.sleep(120)
    assert world.tick().contacted == 1
    assert len(world.store.conversations.search(world.tenant)) == 1


@pytest.mark.parametrize("channel,retried", [
    (Channel.WEB, True), (Channel.TELEGRAM, True), (Channel.EVAL, False)])
def test_which_unopened_conversations_get_their_opening(make, channel, retried):
    world = make(1)
    world.tick()  # learns the NDR; contacted here
    add_ndr(world.fake, 1)
    world.store.ndrs.upsert(world.tenant, world.client.find_ndr("AWB00001"))
    make_conversation(world, "NDR00001", "AWB00001", channel=channel)
    world.clock.sleep(61)
    world.tick()
    assert ("AWB00001" in world.agent.started) is retried


@pytest.mark.parametrize("settings", [{"auto_contact": False}, {"contact_batch": 0}])
def test_contacting_can_be_turned_off(make, settings):
    world = make(**settings)
    assert world.tick().contacted == 0 and world.agent.started == []


# -- webhook -------------------------------------------------------------------
@pytest.mark.parametrize("payload", [
    {"awb": "AWB00001"},
    {"event": "ndr.created", "data": {"AWB": "AWB00001", "ndr_id": "NDR00001"}},
    {"event": "ndr.created", "items": [{"awb_number": "AWB00001"}]},
])
def test_webhook_reads_the_ndr_once(make, payload):
    world = make()
    world.ingest.on_webhook(payload, deadline=world.deadline())
    assert world.store.ndrs.by_awb(world.tenant, "AWB00001").ndr_id == "NDR00001"
    world.ingest.on_webhook(payload, deadline=world.deadline())
    assert world.kinds("AWB00001") == ["ndr_received"]
    assert world.fake.count("list") <= 2


@pytest.mark.parametrize("payload", [
    {}, {"awb": 5}, {"awb": "../../etc"}, {"x": {"y": []}}, {"awb": "NOPE1234"}])
def test_webhook_ignores_junk(make, payload):
    world = make()
    world.ingest.on_webhook(payload, deadline=world.deadline())
    assert world.known() == 0


def test_webhook_when_the_tms_is_down_is_covered_by_polling(make):
    world = make()
    world.fake.faults["list"] = ["500"] * 6
    world.ingest.on_webhook({"awb": "AWB00001"}, deadline=world.deadline())
    assert world.known() == 0
    world.clock.sleep(61)
    assert world.tick().ndrs_new == 3


def test_webhook_registered_only_with_a_public_url(make):
    world = make(webhook_secret=SecretStr("hook-secret"))
    world.tick()
    assert world.fake.webhooks == []
    world = make(webhook_secret=SecretStr("hook-secret"), public_base_url="https://app.test/")
    for _ in range(2):
        world.tick()
        world.clock.sleep(61)
    assert world.fake.webhooks == ["https://app.test/api/tms/webhook/hook-secret"]
    assert world.store.cursors.get(f"webhook:{world.tenant}").count("hook-secret") == 0
