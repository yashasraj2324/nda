"""OutboxWriteback against the fake TMS."""

from __future__ import annotations

import pytest

from app.contracts import Action, OutboxStatus, Slot, WriteIntent, idempotency_key
from app.writeback.service import LEASE_S, TIMEOUT_SETTLE_S, entry_id_for
from tests.tms.conftest import World
from tests.tms.fake_tms import Crash, FakeTms


def entry_of(world, intent=None):
    return world.store.outbox.get(entry_id_for(idempotency_key(intent or world.intent())))


def test_confirms_and_records(world):
    result = world.submit()
    assert result.status is OutboxStatus.CONFIRMED
    assert world.fake.scheduled() == 1
    assert [e for _, e in world.fake.calls] == ["shipment", "reattempt"]  # read before write
    assert world.kinds() == ["write_queued", "write_confirmed"]
    assert world.fake.posts[0][0] == idempotency_key(world.intent())
    assert b"ref:" in world.fake.posts[0][1]


def test_lost_response_then_retry_gives_one_reattempt(world):
    world.fake.faults["reattempt"] = ["drop_after"]
    assert world.submit().status is OutboxStatus.CONFIRMED  # inline retry reconciles by read
    assert world.submit().status is OutboxStatus.CONFIRMED  # and a caller's retry
    assert world.fake.scheduled() == 1
    assert len(world.fake.posts) == 1
    assert world.kinds() == ["write_queued", "write_unknown", "write_confirmed"]


def test_lost_response_then_restart_gives_one_reattempt(world):
    world.fake.faults["reattempt"] = ["crash_after"]  # applied, then the process dies
    with pytest.raises(Crash):
        world.submit()
    assert entry_of(world).status is OutboxStatus.SENDING

    world.boot()
    assert world.submit().status is OutboxStatus.UNKNOWN  # lease still held: nothing sent
    world.clock.sleep(LEASE_S + 1)
    [done] = world.drain()
    assert done.status is OutboxStatus.CONFIRMED
    assert world.submit().status is OutboxStatus.CONFIRMED
    assert world.fake.scheduled() == 1
    assert len(world.fake.posts) == 1


def test_restart_when_nothing_landed_resends_same_key_and_bytes(world):
    world.fake.faults["reattempt"] = ["drop_before"]
    first = world.submit(seconds=0.5)  # no time to retry inline
    assert first.status is OutboxStatus.UNKNOWN
    world.boot()
    world.clock.sleep(10)
    assert world.submit().status is OutboxStatus.CONFIRMED
    assert world.fake.scheduled() == 1
    assert world.fake.posts[0] == world.fake.posts[1]


@pytest.mark.parametrize("faults", [["500", "500", "500"], ["429"], ["drop_before", "500", "429"],
                                    ["500", "drop_after"]])
def test_faults_on_write_end_in_one_reattempt(world, faults):
    world.fake.faults["reattempt"] = list(faults)
    assert world.submit().status is OutboxStatus.CONFIRMED
    assert world.fake.scheduled() == 1
    assert len(set(world.fake.posts)) == 1  # one key, one body


def test_429_honours_retry_after(world):
    world.fake.faults["reattempt"] = ["429"]
    start = world.clock.now()
    assert world.submit().status is OutboxStatus.CONFIRMED
    assert (world.clock.now() - start).total_seconds() >= 3


def test_persistent_500_stays_unknown_then_drain_finishes(world):
    world.fake.faults["reattempt"] = ["500"] * 20
    result = world.submit(seconds=30)
    assert result.status is OutboxStatus.UNKNOWN and result.error_code == "HTTP_500"
    assert world.fake.scheduled() == 0
    world.fake.faults["reattempt"] = []
    world.clock.sleep(600)
    [done] = world.drain()
    assert done.status is OutboxStatus.CONFIRMED and world.fake.scheduled() == 1
    assert len(set(world.fake.posts)) == 1


def test_no_send_while_the_shipment_cannot_be_read(world):
    world.fake.faults["shipment"] = ["500"] * 100
    assert world.submit(seconds=20).status is OutboxStatus.UNKNOWN
    assert world.fake.posts == []
    assert entry_of(world).status is OutboxStatus.PENDING  # persisted, will be sent
    world.fake.faults["shipment"] = []
    world.clock.sleep(600)
    assert [e.status for e in world.drain()] == [OutboxStatus.CONFIRMED]
    assert world.fake.scheduled() == 1


@pytest.mark.parametrize("seed", range(20))
def test_random_faults_never_double_book(tmp_path, seed):
    world = World(tmp_path / "r.db", FakeTms(error_rate=0.45, seed=seed))
    try:
        status = world.submit().status
        for _ in range(12):
            if status is OutboxStatus.CONFIRMED:
                break
            world.clock.sleep(600)
            world.boot()
            world.drain()
            status = world.submit().status
        assert status is OutboxStatus.CONFIRMED
        assert world.fake.scheduled() == 1
    finally:
        for store in world.stores:
            store.close()


def test_one_reattempt_per_ndr(world):
    assert world.submit().status is OutboxStatus.CONFIRMED
    changed = world.submit(world.intent(slot=Slot.EVENING))
    assert changed.error_code == "DIFFERENT_INTENT_EXISTS" and changed.entry_id is None
    assert world.fake.scheduled() == 1


def test_different_intent_while_first_is_unknown(world):
    world.fake.faults["reattempt"] = ["drop_before"]
    world.submit(seconds=0.5)
    changed = world.submit(world.intent(slot=Slot.EVENING))
    assert changed.error_code == "DIFFERENT_INTENT_EXISTS"
    assert len(world.fake.posts) == 1


@pytest.mark.parametrize("patch,code", [
    ({"status": "RTO_CONFIRMED"}, "ALREADY_RTO"),
    ({"status": "REATTEMPT_SCHEDULED"}, "ALREADY_SCHEDULED"),
    ({"opted_out": True}, "OPTED_OUT"),
])
def test_preflight_refuses(world, patch, code):
    world.fake.shipments["AWB00000"].update(patch)
    result = world.submit()
    assert (result.status, result.error_code, result.entry_id) == (OutboxStatus.REJECTED, code, None)
    assert world.fake.posts == [] and world.kinds() == ["write_rejected"]


def test_4xx_is_rejected_and_not_repeated(world):
    world.fake.shipments["AWB00000"]["opted_out"] = True
    world.fake.faults["shipment"] = ["500"] * 100  # preflight blind, so the entry exists
    world.submit(seconds=12)
    world.fake.faults["shipment"] = []
    world.clock.sleep(600)
    [done] = world.drain()
    assert done.status is OutboxStatus.CANCELLED and done.last_error_code == "OPTED_OUT"
    assert world.fake.posts == []


def test_due_entry_is_not_resent_over_an_rto(world):
    world.fake.faults["reattempt"] = ["drop_before"]
    world.submit(seconds=0.5)
    world.fake.shipments["AWB00000"]["status"] = "RTO_CONFIRMED"
    world.clock.sleep(600)
    [done] = world.drain()
    assert done.status is OutboxStatus.REJECTED and done.last_error_code == "ALREADY_RTO"
    assert len(world.fake.posts) == 1


@pytest.mark.parametrize("action,payload", [
    (Action.ADDRESS, {"line1": "2 New Road", "landmark": "Near park", "city": "Pune",
                      "pincode": "400011"}),
    (Action.PAYMENT_MODE, {}),
    (Action.RTO, {"reason": "customer_not_ordered"}),
    (Action.OPT_OUT, {}),
])
def test_other_actions_reconcile_a_lost_response(world, action, payload):
    intent = WriteIntent(tenant_id=world.tenant, ndr_id="NDR00000", awb="AWB00000",
                         action=action, payload=payload)
    world.fake.faults[action.value] = ["drop_after"]
    assert world.submit(intent).status is OutboxStatus.CONFIRMED
    assert len(world.fake.posts) == 1


def test_timeline_and_result_hold_no_address(world):
    world.submit()
    stored = str(world.store.timeline.for_shipment(world.tenant, "AWB00000"))
    stored += str(entry_of(world).result)
    assert "Test Street" not in stored and "400010" not in stored


def test_opt_out_waits_for_an_unsettled_write(world):
    world.fake.faults["reattempt"] = ["drop_before"]
    world.submit(seconds=0.5)  # confirmed by the customer, outcome unknown
    opt_out = WriteIntent(tenant_id=world.tenant, ndr_id="NDR00000", awb="AWB00000",
                          action=Action.OPT_OUT, payload={})
    assert world.submit(opt_out, seconds=0.5).status is OutboxStatus.UNKNOWN
    assert len(world.fake.posts) == 1  # the opt-out was held back
    world.clock.sleep(600)
    world.drain()
    world.clock.sleep(600)
    world.drain()
    assert world.fake.scheduled() == 1 and world.fake.shipments["AWB00000"]["opted_out"]


def test_an_expired_lease_does_not_resend_while_the_post_is_running(world):
    world.fake.cache = type("NoCache", (dict,), {"__setitem__": lambda *_: None})()
    handle, during = world.fake.handle, []

    def slow(request):
        if request.method == "POST" and not during:
            during.append("running")
            world.clock.sleep(LEASE_S * 5)  # far past the lease, the POST still open
            during.append(world.drain())
            during.append(world.submit().status)
        return handle(request)

    world.fake.handle = slow
    world.boot()
    assert world.submit().status is OutboxStatus.CONFIRMED
    assert during == ["running", [], OutboxStatus.UNKNOWN]
    assert world.fake.scheduled() == 1 and len(world.fake.posts) == 1
    # The caller told "unknown" still hears the outcome, once.
    assert [e.status for e in world.drain()] == [OutboxStatus.CONFIRMED]
    assert world.drain() == []


def test_a_timed_out_write_is_not_retried_at_once(world):
    world.fake.faults["reattempt"] = ["drop_after"]
    start = world.clock.now()
    assert world.submit().status is OutboxStatus.CONFIRMED
    assert (world.clock.now() - start).total_seconds() >= TIMEOUT_SETTLE_S
