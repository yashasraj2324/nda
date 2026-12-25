"""Repository tests: SQLite always, Postgres too when TEST_DATABASE_URL is set.
Use a throwaway database: its tables are dropped."""

import os
import re
import threading
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import SecretStr

from app import contracts as c
from app.db import SCHEMA, open_store

NOW = datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)
KEY = "sandbox-key-for-tests-only"
SECONDS = timedelta(seconds=1)
TABLES = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", " ".join(SCHEMA))
PG = os.environ.get("TEST_DATABASE_URL")


@pytest.fixture(params=["sqlite", "postgres"])
def url(request, tmp_path):
    if request.param == "sqlite":
        return f"sqlite:///{(tmp_path / 'store.db').as_posix()}"
    if not PG:
        pytest.skip("TEST_DATABASE_URL not set: Postgres not verified")
    import psycopg

    with psycopg.connect(PG, autocommit=True) as conn:
        for table in TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {table}")
    return PG


@pytest.fixture
def store(url):
    opened = open_store(url, "test-secret")
    yield opened
    opened.close()


def ndr(ndr_id="NDR1", awb="AWB1", attempt=1, at=NOW):
    return c.NdrEvent(ndr_id=ndr_id, awb=awb, brand="B", reason_code="ADDRESS_ISSUE",
                      attempt_no=attempt, attempted_at=at, payment_mode="COD",
                      customer=c.Customer(name="Test", phone="+91 90000 00001"),
                      address=c.Address(line1="1 Test Road", pincode="000000"))


def conversation(**kw):
    base = dict(id=uuid.uuid4().hex, tenant_id="t1", ndr_id="NDR1", awb="AWB1", brand="B",
                reason_code="ADDRESS_ISSUE", channel=c.Channel.EVAL, created_at=NOW, updated_at=NOW)
    return c.Conversation(**{**base, **kw})


def entry(payload=None, ndr_id="NDR1", action=c.Action.REATTEMPT):
    payload = {"date": "2026-12-25", "slot": "morning"} if payload is None else payload
    intent = c.WriteIntent(tenant_id="t1", ndr_id=ndr_id, awb="AWB1", action=action, payload=payload)
    return c.OutboxEntry(id=uuid.uuid4().hex, tenant_id="t1", ndr_id=ndr_id, awb="AWB1",
                         action=action, idempotency_key=c.idempotency_key(intent),
                         body=c.request_body(intent), conversation_id=None,
                         next_attempt_at=NOW, created_at=NOW, updated_at=NOW)


def test_implements_every_repo_method(store):
    for name, annotation in c.Store.__annotations__.items():
        protocol = getattr(c, annotation) if isinstance(annotation, str) else annotation
        methods = [m for m in vars(protocol) if not m.startswith("_")]
        assert methods
        for method in methods:
            assert callable(getattr(getattr(store, name), method, None)), f"{name}.{method}"


@pytest.mark.parametrize("table,model,extra", [
    ("conversations", c.Conversation, set()),
    ("messages", c.Message, {"seq"}),
    ("outbox", c.OutboxEntry, set()),
    ("timeline", c.TimelineEvent, {"seq"}),
])
def test_columns_match_contracts(store, url, table, model, extra):
    if url.startswith("sqlite"):
        columns = {r["name"] for r in store._db.all(f"PRAGMA table_info({table})")}
    else:
        columns = {r["column_name"] for r in store._db.all(
            "SELECT column_name FROM information_schema.columns WHERE table_name = ?", (table,))}
    assert columns == set(model.model_fields) | extra


def test_restart_keeps_data(url):
    first = open_store(url, "test-secret")
    tenant = first.tenants.register(SecretStr(KEY))
    first.ndrs.upsert(tenant, ndr())
    conv = first.conversations.create(conversation(
        tenant_id=tenant, state=c.State.AWAITING_CONFIRM, language=c.Language.TA,
        draft=c.Draft(action=c.Action.REATTEMPT, date=NOW.date(), slot=c.Slot.EVENING),
        outcome=c.Outcome(kind=c.OutcomeKind.REATTEMPT, decided_at=NOW),
        reminder_sent=True, due_at=NOW))
    message = c.Message(id="m1", conversation_id=conv.id, sender=c.Sender.CUSTOMER,
                        text="நாளை சரி", client_msg_id="x", at=NOW)
    first.conversations.add_message(message)
    queued = first.outbox.add(entry())
    event = c.TimelineEvent(id="e1", tenant_id=tenant, awb="AWB1", ndr_id="NDR1",
                            kind=c.TimelineKind.MESSAGE_IN, data={"n": 1}, at=NOW)
    first.timeline.append(event)
    first.opt_outs.add(tenant, "+91 90000 00001", awb="AWB1", at=NOW)
    first.cursors.set("poll", "3")
    first.close()

    second = open_store(url, "test-secret")
    assert second.tenants.api_key(tenant).get_secret_value() == KEY
    assert second.ndrs.get(tenant, "NDR1") == ndr()
    assert second.conversations.get(conv.id) == conv
    assert second.conversations.messages(conv.id) == [message]
    assert second.conversations.due(NOW, 10) == [conv.id]
    assert second.outbox.due(NOW, 10) == [queued]
    assert list(second.outbox.get(queued.id).body) == ["date", "slot", "note"]
    assert second.timeline.for_shipment(tenant, "AWB1") == [event]
    assert second.opt_outs.is_opted_out(tenant, "9000000001")
    assert second.cursors.get("poll") == "3"
    second.close()


def test_secrets_and_phones_are_not_stored_in_clear(store):
    tenant = store.tenants.register(SecretStr(KEY))
    assert store.tenants.register(SecretStr(KEY)) == tenant
    store.opt_outs.add(tenant, "+91 90000 00001", awb="AWB1", at=NOW)
    dump = str(store._db.all("SELECT * FROM tenants")) + str(store._db.all("SELECT * FROM opt_outs"))
    assert KEY not in dump and "9000000001" not in dump
    with pytest.raises(KeyError):
        store.tenants.api_key("t_missing")


def test_wrong_secret_cannot_read_keys(url):
    first = open_store(url, "one")
    tenant = first.tenants.register(SecretStr(KEY))
    first.close()
    second = open_store(url, "two")
    with pytest.raises(RuntimeError) as caught:
        second.tenants.api_key(tenant)
    assert KEY not in str(caught.value)
    second.close()


def test_opt_out_without_phone_is_not_silently_dropped(store):
    with pytest.raises(ValueError):
        store.opt_outs.add("t1", "", awb="AWB1", at=NOW)
    assert not store.opt_outs.is_opted_out("t1", "")


def test_ndr_upsert_and_uncontacted_order(store):
    assert store.ndrs.upsert("t1", ndr("A", "a", 1, NOW))
    assert not store.ndrs.upsert("t1", ndr("A", "a", 1, NOW))
    store.ndrs.upsert("t1", ndr("B", "b", 2, NOW - SECONDS))
    store.ndrs.upsert("t1", ndr("C", "c", 1, NOW + SECONDS))
    assert [n.ndr_id for n in store.ndrs.uncontacted("t1", 10)] == ["B", "C", "A"]
    store.conversations.create(conversation(ndr_id="B"))
    assert [n.ndr_id for n in store.ndrs.uncontacted("t1", 10)] == ["C", "A"]
    assert store.ndrs.by_awb("t1", "c").ndr_id == "C"
    assert store.ndrs.by_awb("t2", "c") is None


def test_conversation_is_unique_per_ndr_and_versioned(store):
    first = store.conversations.create(conversation())
    assert store.conversations.create(conversation()).id == first.id
    saved = store.conversations.save(first.model_copy(update={
        "state": c.State.COLLECTING, "needs_ops": c.HandoffReason.TMS_UNKNOWN}))
    assert saved.version == first.version + 1
    with pytest.raises(c.VersionConflict):
        store.conversations.save(first)
    assert store.conversations.search("t1", state=c.State.COLLECTING, needs_ops=True) == [saved]
    assert store.conversations.search("t1", needs_ops=False) == []


def test_duplicate_customer_message(store):
    def message(i, client_id):
        return c.Message(id=i, conversation_id="c1", sender=c.Sender.CUSTOMER, text="yes",
                         client_msg_id=client_id, at=NOW)

    assert store.conversations.add_message(message("z", "k"))
    assert not store.conversations.add_message(message("y", "k"))
    assert store.conversations.add_message(message("b", None))
    assert store.conversations.add_message(message("a", None))
    assert [m.id for m in store.conversations.messages("c1")] == ["z", "b", "a"]


def test_outbox_one_write_per_ndr_action(store):
    first = store.outbox.add(entry())
    assert store.outbox.add(entry()).id == first.id
    other_date = entry({"date": "2026-12-26", "slot": "morning"})
    assert store.outbox.add(other_date).id == first.id  # one re-attempt per NDR
    first.status = c.OutboxStatus.REJECTED
    store.outbox.update(first)
    assert store.outbox.add(entry()).id == first.id  # same key: the rejected row
    assert store.outbox.add(other_date).id == other_date.id


def test_outbox_lease_and_due(store):
    e = store.outbox.add(entry())
    opt_out = store.outbox.add(entry({}, "NDR0", c.Action.OPT_OUT))
    assert [x.id for x in store.outbox.due(NOW, 10)] == [e.id, opt_out.id]  # opt-out last
    leased = store.outbox.lease(e.id, now=NOW, until=NOW + 30 * SECONDS)
    assert leased.status is c.OutboxStatus.SENDING
    assert store.outbox.lease(e.id, now=NOW, until=NOW + 30 * SECONDS) is None
    again = store.outbox.lease(e.id, now=NOW + 31 * SECONDS, until=NOW + 60 * SECONDS)
    assert again.idempotency_key == e.idempotency_key and again.body == e.body
    again.status, again.next_attempt_at = c.OutboxStatus.UNKNOWN, NOW + 90 * SECONDS
    again.idempotency_key = "changed"
    store.outbox.update(again)
    assert store.outbox.get(e.id).idempotency_key == e.idempotency_key  # immutable
    assert store.outbox.lease(e.id, now=NOW + 80 * SECONDS, until=NOW + 99 * SECONDS) is None
    assert store.outbox.lease(e.id, now=NOW + 90 * SECONDS, until=NOW + 99 * SECONDS)


def test_locks(store):
    assert store.locks.acquire("tick", "a", now=NOW, ttl_s=90)
    assert not store.locks.acquire("tick", "b", now=NOW, ttl_s=90)
    store.locks.release("tick", "b")
    assert not store.locks.acquire("tick", "b", now=NOW, ttl_s=90)
    assert store.locks.acquire("tick", "b", now=NOW + 90 * SECONDS, ttl_s=90)


def test_rate_limit_window_and_block(store):
    assert store.rate.try_acquire("t1", now=NOW, ceiling=2) == 0
    assert store.rate.try_acquire("t1", now=NOW + 10 * SECONDS, ceiling=2) == 0
    assert store.rate.try_acquire("t1", now=NOW + 20 * SECONDS, ceiling=2) == 40
    assert store.rate.try_acquire("t1", now=NOW + 60 * SECONDS, ceiling=2) == 0
    store.rate.block("t1", NOW + 200 * SECONDS)
    store.rate.block("t1", NOW + 100 * SECONDS)  # never shortens
    assert store.rate.try_acquire("t1", now=NOW + 150 * SECONDS, ceiling=2) == 50
    store.rate.block("t2", NOW + 5 * SECONDS)
    assert store.rate.try_acquire("t2", now=NOW, ceiling=2) == 5


def test_rate_limit_is_atomic_across_connections(url):
    stores = [open_store(url, "test-secret") for _ in range(4)]
    granted = []

    def run(s):
        for _ in range(10):
            if s.rate.try_acquire("t1", now=NOW, ceiling=15) == 0:
                granted.append(1)

    threads = [threading.Thread(target=run, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(granted) == 15
    for s in stores:
        s.close()


def test_naive_times_are_refused(store):
    with pytest.raises(ValueError):
        store.locks.acquire("x", "a", now=datetime(2026, 1, 1), ttl_s=1)
