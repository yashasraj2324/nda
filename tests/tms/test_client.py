"""HttpTmsClient: rate limiter, retries, timeouts, pagination."""

from __future__ import annotations

import pytest

from app.contracts import RATE_CEILING, Priority, TmsError, TmsUnavailable
from tests.tms.conftest import World
from tests.tms.fake_tms import KEY, FakeTms


def elapsed(world, start):
    return (world.clock.now() - start).total_seconds()


def test_reads_retry_500_and_429(world):
    world.fake.faults["shipment"] = ["500", "429", "500"]
    start = world.clock.now()
    assert world.client.get_shipment("AWB00000").status == "NDR"
    assert world.fake.count("shipment") == 4 and elapsed(world, start) >= 3


def test_reads_give_up(world):
    world.fake.faults["shipment"] = ["500"] * 50
    with pytest.raises(TmsUnavailable):
        world.client.get_shipment("AWB00000", deadline=world.deadline())
    assert world.fake.count("shipment") == 6


def test_4xx_is_not_retried_and_hides_the_key(world):
    with pytest.raises(TmsError) as error:
        world.client.get_shipment("NOPE")
    assert error.value.code == "NOT_FOUND" and world.fake.count("shipment") == 1
    assert KEY not in repr(error.value) + repr(world.client)


def test_find_ndr(world):
    assert world.client.find_ndr("AWB00001").ndr_id == "NDR00001"
    assert world.client.find_ndr("NOPE") is None
    assert world.fake.count("list") == 2


def test_polling_2000_events_never_starves_live_calls(tmp_path):
    world = World(tmp_path / "p.db", FakeTms(ndrs=2000))
    try:
        start = world.clock.now()
        seen, pages = set(), 0
        for page in world.client.iter_ndr_pages(deadline=world.deadline(600)):
            seen.update(n.ndr_id for n in page.data)
            pages += 1
            if pages == RATE_CEILING[Priority.POLL]:
                # Polling has used its whole share; a conversation does not wait.
                before = world.clock.now()
                world.client.find_ndr("AWB00001")
                assert elapsed(world, before) == 0
        assert (pages, len(seen)) == (40, 2000)
        assert elapsed(world, start) >= 120  # 15 calls a minute
    finally:
        world.store.close()


def test_no_slot_before_the_deadline_sends_nothing(world):
    for _ in range(RATE_CEILING[Priority.LIVE]):
        world.client.get_shipment("AWB00000")
    calls = len(world.fake.calls)
    with pytest.raises(TmsUnavailable):
        world.client.get_shipment("AWB00000", deadline=world.deadline(5))
    assert len(world.fake.calls) == calls
    world.client.get_shipment("AWB00000", priority=Priority.WRITE, deadline=world.deadline(5))
