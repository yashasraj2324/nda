"""Opt-out by intent, the question when unsure, and STOP while a turn cannot run."""

from datetime import timedelta

import pytest

from app.agent import rules
from app.contracts import ClassifyContext, Intent, State

from . import fakes


def intent(text):
    return rules.RulesClassifier().classify(text, ClassifyContext(
        state=State.AWAITING_REPLY, reason_code="CUSTOMER_NOT_REACHABLE",
        pending_action=None)).intent


@pytest.mark.parametrize("text", [
    "remove me", "remove me from this list", "unsubscrib me", "UNSUBSCIRBE", "don't send reminders",
    "i dont want these messages", "I do not want any more updates", "stopp", "sotp", "Sotp please",
    "quit texting", "stop texting me", "no more messages", "dont contact me", "don't disturb me",
    "msg venam", "message vendaam", "thollai pannadheenga", "band karo ye messages",
    "ye messages band karo", "msg mat bhejo", "mujhe message nahi chahiye",
    "मुझे मैसेज नहीं चाहिए", "मैसेज करना बंद करो", "बंद करो ये मैसेज", "संपर्क मत करें",
    "डिस्टर्ब मत करो", "अनसब्सक्राइब", "மெசேஜ் வேண்டாம்", "இனி செய்திகள் வேண்டாம்",
    "என்னை தொடர்பு கொள்ளாதீர்கள்", "டிஸ்டர்ப் பண்ணாதீங்க", "அன்சப்ஸ்கிரைப்", "/stop",
    "/stop@SomeBot", "/STOP@SomeBot now"])
def test_indirect_opt_outs(text):
    assert intent(text) is Intent.OPT_OUT


@pytest.mark.parametrize("text", [
    "stop wasting my time", "don't message the neighbour, call me", "call mat karo, message karo",
    "don't call me, message me", "don't stop messaging me", "please stop by tomorrow evening",
    "you useless people, thollai pannadheenga", "cancel the order and send me a message",
    "block C, second floor, near the temple", "aaj mat bhejo, kal bhejo"])
def test_not_opt_outs(world, text):
    assert intent(text) is not Intent.OPT_OUT
    world.start()
    world.say(text)
    assert not world.store.opt_outs.is_opted_out("t_1", fakes.PHONE)


@pytest.mark.parametrize("text", ["i don't want these messages", "msg venam", "மெசேஜ் வேண்டாம்",
                                  "இனி மெசேஜ் எதுவும் வேண்டாம்", "ye msg nahi chahiye"])
def test_refusing_messages_is_never_refusing_the_parcel(text):
    assert intent(text) is not Intent.CANCEL_OR_NOT_ORDERED


def last(world):
    return world.store.conversations.messages(world.id)[-1].template_id


def remind(world, minutes):
    world.clock.at += timedelta(minutes=minutes)
    return world.agent.on_timer(world.id, deadline=fakes.deadline(world.clock)).messages


@pytest.mark.parametrize("text", [
    "mat bhej", "ruk jao", "रुक जाओ", "block", "please block", "\U0001F6D1", "\u270b\u270b",
    "bas karo", "போதும்", "don't message, call me", "இந்த message எனக்கு வேண்டாம்"])
def test_unsure_asks_and_sends_no_reminder(world, text):
    world.start()
    world.say(text)
    if "call me" in text:  # asking for a person is its own route: no reminder either
        assert remind(world, 600) == []
        return
    assert last(world).startswith("ask_opt_out.")
    assert remind(world, 121) == [] and remind(world, 600) == []
    assert world.conv.state is State.HANDED_TO_OPS and not world.conv.reminder_sent


@pytest.mark.parametrize("text", [
    "waive the delivery charge", "thoda rate kam kar do", "deliver only if free",
    "can you send it for free", "डिलीवरी चार्ज माफ करो", "थोड़ा रेट कम करो",
    "डिलीवरी फ्री में करो", "டெலிவரி கட்டணம் குறைக்கவும்", "இலவசமா அனுப்புங்க",
    "delivery charge kammi pannunga"])
def test_money_off_requests_get_no_offers(world, text):
    world.start()
    world.say(text)
    assert last(world).startswith("no_offers.")


@pytest.mark.parametrize("text", ["I am free tomorrow evening", "நான் நாளை ஃப்ரீ"])
def test_being_free_is_not_an_offer(text):
    assert intent(text) is not Intent.REFUND_OR_DISCOUNT


def opted_out(world):
    return world.store.opt_outs.is_opted_out("t_1", fakes.PHONE)


def confirmations(world):
    return [m for m in world.store.conversations.messages(world.id)
            if (m.template_id or "").startswith("opt_out.")]


def busy(world, monkeypatch):
    monkeypatch.setattr("app.agent.service.time.sleep", lambda _: None)
    name = f"conv:{world.id}"
    assert world.store.locks.acquire(name, "other", now=world.clock.now(), ttl_s=300)
    return name


def test_stop_while_busy_is_recorded_confirmed_and_written(world, monkeypatch):
    world.start()
    name = busy(world, monkeypatch)
    result = world.agent.handle_message(world.id, "STOP", deadline=fakes.deadline(world.clock),
                                        client_msg_id="s1")
    again = world.agent.handle_message(world.id, "STOP", deadline=fakes.deadline(world.clock),
                                       client_msg_id="s1")
    assert opted_out(world) and len(confirmations(world)) == 1 and not again.messages
    assert result.messages and "OPT_OUT" in {i.action.name for i in world.wb.intents}
    world.store.locks.release(name, "other")
    remind(world, 600)
    assert world.conv.state is State.OPTED_OUT and len(confirmations(world)) == 1


def test_retry_finishes_a_stop_whose_turn_failed(world, monkeypatch):
    world.start()
    real = world.agent._opt_out
    monkeypatch.setattr(world.agent, "_opt_out", lambda *a: (_ for _ in ()).throw(RuntimeError()))
    with pytest.raises(RuntimeError):
        world.agent.handle_message(world.id, "stop", deadline=fakes.deadline(world.clock),
                                   client_msg_id="s1")
    assert opted_out(world) and not confirmations(world)
    monkeypatch.setattr(world.agent, "_opt_out", real)
    world.agent.handle_message(world.id, "stop", deadline=fakes.deadline(world.clock),
                               client_msg_id="s1")
    assert world.conv.state is State.OPTED_OUT and len(confirmations(world)) == 1
    assert "OPT_OUT" in {i.action.name for i in world.wb.intents}


def test_timer_finishes_a_stop_whose_turn_failed(world, monkeypatch):
    world.start()
    monkeypatch.setattr(world.agent, "_opt_out", lambda *a: (_ for _ in ()).throw(RuntimeError()))
    with pytest.raises(RuntimeError):
        world.agent.handle_message(world.id, "stop", deadline=fakes.deadline(world.clock))
    monkeypatch.undo()
    assert not remind(world, 30)  # not due yet
    messages = remind(world, 600)
    assert [m.template_id for m in messages] == ["opt_out.en"]
    assert world.conv.state is State.OPTED_OUT
