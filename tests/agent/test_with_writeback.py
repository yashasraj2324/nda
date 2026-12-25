"""The agent with the real outbox writeback and outbound guard; only the TMS is fake."""

import pytest

import fakes
from app.agent.templates import LANGS, TEMPLATES
from app.contracts import Shipment, State, TmsTimelineEntry, TmsUnavailable
from app.safety.guard import PromiseGuard
from app.writeback.service import OutboxWriteback


class Tms(fakes.FakeTms):
    """send_write applies the write; `lose` drops that many responses afterwards."""

    def __init__(self):
        super().__init__()
        self.sends, self.timeline, self.next_attempt, self.lose, self.down = [], [], None, 0, False

    def get_shipment(self, awb, **kw):
        if self.down and self.sends:
            raise TmsUnavailable("500")
        return Shipment(awb=awb, status=self.status, payment_mode="COD",
                        address=self.ndrs[awb].address, next_attempt=self.next_attempt,
                        opted_out=self.opted_out, timeline=self.timeline)

    def send_write(self, *, awb, action, body, key, deadline=None):
        self.sends.append(key)
        if self.status != "REATTEMPT_SCHEDULED":
            self.status = "REATTEMPT_SCHEDULED"
            self.next_attempt = {"date": body["date"], "slot": body["slot"]}
            self.timeline = [TmsTimelineEntry(
                at="2026-12-25T00:00:00Z", event="REATTEMPT_SCHEDULED",
                detail=f"{body['date']} {body['slot']}: {body['note']}")]
        if self.lose:
            self.lose -= 1
            raise TmsUnavailable("lost")
        return self.get_shipment(awb)


@pytest.fixture
def real(world):
    world.tms = world.agent.tms = Tms()
    world.agent.writeback = OutboxWriteback(world.store, world.tms, world.clock,
                                            sleep=lambda s: None)
    world.channel.guard = PromiseGuard()
    return world


def confirm(world):
    world.start()
    world.say("tomorrow evening")
    return world.say("yes")


def test_confirmed_write(real):
    assert confirm(real).startswith("Done")
    assert len(real.tms.sends) == 1 and real.conv.state is State.RESOLVED


def test_lost_response_is_reconciled_without_a_second_booking(real):
    real.tms.lose = 1
    real.clock.now = lambda base=real.clock.now(): base
    reply = confirm(real)
    assert len(set(real.tms.sends)) == 1 and len(real.tms.timeline) == 1
    assert reply.startswith("Done") or ("being processed" in reply and "Done" not in reply)


def test_unreadable_after_lost_response_never_claims_done(real):
    real.tms.lose, real.tms.down = 99, True
    reply = confirm(real)
    assert "being processed" in reply and "Done" not in reply
    assert real.conv.state is State.PENDING_TMS


@pytest.mark.parametrize("field,value,state", [
    ("status", "RTO_CONFIRMED", State.HANDED_TO_OPS),
    ("opted_out", True, State.OPTED_OUT),
])
def test_preflight_refusal(real, field, value, state):
    real.start()
    real.say("tomorrow evening")
    setattr(real.tms, field, value)
    assert "Done" not in real.say("yes")
    assert real.tms.sends == [] and real.conv.state is state


@pytest.mark.parametrize("language", LANGS)
def test_every_template_passes_the_guard(language):
    values = {key: "x" for key in ("brand", "day", "slot", "slots", "days", "line1", "landmark",
                                   "pincode", "contact")}
    values["link"] = "https://pay.dellivery.example/AWB1"
    for template_id, text in TEMPLATES[language].items():
        assert PromiseGuard().violations(text.format(greeting="Hi,", **values)) == [], template_id
