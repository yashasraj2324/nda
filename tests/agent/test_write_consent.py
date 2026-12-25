"""What may confirm a write, what consents to an opt-out, and when a reminder goes."""

from datetime import timedelta

import pytest

from app.agent import rules
from app.agent.templates import EN
from app.contracts import (
    Action, ClassifyContext, Intent, OutboundMessage, State, VersionConflict,
)

from . import fakes


def last(world):
    return world.store.conversations.messages(world.id)[-1].template_id


def timer(world, minutes=600):
    world.clock.at += timedelta(minutes=minutes)
    return world.agent.on_timer(world.id, deadline=fakes.deadline(world.clock)).messages


def actions(world):
    return [i.action for i in world.wb.intents]


@pytest.mark.parametrize("text", [
    "yes deliver it", "ok send it", "yes please deliver now", "haan bhej do", "हां भेज दो",
    "ஆமா அனுப்புங்க", "seri anuppunga", "yes send", "ok but deliver", "haan delivery karo",
    "vendam", "no, cancel it", "don't cancel", "ok what about my parcel"])
def test_nothing_about_delivering_confirms_a_return(world, text):
    world.start()
    world.say("cancel the order")
    assert last(world).startswith("confirm_rto.")
    world.say(text)
    assert Action.RTO not in actions(world)


@pytest.mark.parametrize("text", [
    "yes", "haan", "हाँ", "ஆமா", "seri", "yes please", "ok go ahead", "yes cancel it", "cancel it",
    "haan cancel kar do", "i want to return it", "haan kar do", "हां कैंसल कर दो", "\U0001F44D"])
def test_bare_yes_or_cancel_phrase_confirms_a_return(world, text):
    world.start()
    world.say("cancel the order")
    world.say(text)
    assert actions(world) == [Action.RTO]


@pytest.mark.parametrize("text", ["yes deliver it", "haan bhej do", "ஆமா அனுப்புங்க"])
def test_send_words_still_confirm_a_reattempt(world, text):
    world.start()
    world.say("tomorrow evening")
    world.say(text)
    assert actions(world) == [Action.REATTEMPT]


@pytest.mark.parametrize("text", [
    "I don't want to pay by link", "இனிமேல் எனக்கு எதுவும் அனுப்ப வேண்டாம்", "link nahi chahiye",
    "I don't want a call", "பண்ண வேண்டாம்"])
def test_refusing_something_else_is_not_refusing_the_parcel(text):
    found = rules.RulesClassifier().classify(text, ClassifyContext(
        state=State.AWAITING_REPLY, reason_code="COD_NOT_READY", pending_action=None))
    assert found.intent is not Intent.CANCEL_OR_NOT_ORDERED


@pytest.mark.parametrize("answer", [
    "haan lekin delivery karo", "ok deliver it", "ok what about my parcel", "ok thanks",
    "haan bhej do", "yes send it", "\u0939\u093e\u0902 \u092d\u0947\u091c \u0926\u094b"])
def test_only_bare_consent_opts_out(world, answer):
    world.start()
    world.say("can you stop this")
    world.say(answer)
    assert not world.store.opt_outs.is_opted_out("t_1", fakes.PHONE)


@pytest.mark.parametrize("text", [
    "lose my number", "cease all communication", "मेरा नंबर हटा दीजिए",
    "en number ah remove pannunga", "delete my number"])
def test_number_removal_opts_out(text):
    assert rules.is_opt_out(text)


@pytest.mark.parametrize("text", ["qwerty zzz", "hmm", "who is this?", "kindly forget I exist"])
def test_any_reply_means_no_reminder(world, text):
    world.start()
    world.say(text)
    assert timer(world, 121) == [] and timer(world) == []
    assert world.conv.state is State.HANDED_TO_OPS and not world.conv.reminder_sent


def test_silence_still_gets_one_reminder(world):
    world.start()
    assert [m.template_id for m in timer(world, 121)] == ["reminder.en"]


def test_a_conflicting_save_still_gets_a_reply(world, monkeypatch):
    world.start()
    world.say("tomorrow evening")
    real = world.agent._message_turn

    def conflicted(*args):
        monkeypatch.setattr(world.agent, "_message_turn", real)
        raise VersionConflict(world.id)

    monkeypatch.setattr(world.agent, "_message_turn", conflicted)
    result = world.agent.handle_message(world.id, "yes", deadline=fakes.deadline(world.clock))
    assert result.messages and actions(world) == []


@pytest.mark.parametrize("text", [
    "ok i want the parcel", "yes i want it", "ok i want my product", "yes i want the order",
    "haan de do", "haan de dijiye", "हां दे दो", "हाँ दे दीजिए", "ஆமா கொடுங்க", "சரி குடுங்க",
    "seri kudunga", "ok parcel", "yes my order", "haan wapas de do", "yes return it to me",
    "i want to keep it, cancel nothing", "yes I don't want it", "do",
    "cancel the return", "return cancel karo", "wapas bhej do cancel karo",
    "cancel pannatheenga", "i want my order cancel the return", "yes \u0cac\u0cc7\u0ca1",
    "ok \u043d\u0435\u0442", "is that right", "yes?", "yes \U0001F620", "cancel it \U0001F44E",
    "yes cancel it tomorrow"])
def test_wanting_the_parcel_never_returns_it(world, text):
    world.start()
    world.say("cancel the order")
    assert last(world).startswith("confirm_rto.")
    world.say(text)
    assert Action.RTO not in actions(world)


@pytest.mark.parametrize("text", sorted(rules._RTO_BARE + rules._RTO_FULL))
def test_every_listed_phrase_confirms(text):
    assert rules.confirms(text, Action.RTO)
    assert rules.confirms(f"{text.upper()}!", Action.RTO)
    assert not rules.confirms(f"{text}?", Action.RTO)


@pytest.mark.parametrize("text", ["yes cancel it", "haan cancel kar do please", "Yes, cancel it.",
                                  "ஆமா கேன்சல் பண்ணுங்க", "हां कैंसल कर दो", "yes please"])
def test_listed_phrase_with_a_yes_or_politeness_confirms(text):
    assert rules.confirms(text, Action.RTO)


# -- a read-back survives only a reply that puts the question again -------------
PENDING = ["cancel the order", "tomorrow evening", "can I pay online by UPI"]
REPLIES = [
    "who won the cricket match", "give me a discount", "can you stop this", "hmm qwerty",
    "what?", "talk to a human", "you useless idiots", "my address is wrong",
    "Flat 4, Palm Residency, near City Mall", "pincode 12345", "morning", "sunday",
    "no", "cancel the order", "can I pay online", "hello \U0001F620", "x" * 2100]


def live(world):
    conv = world.conv
    return conv.state is State.AWAITING_CONFIRM


@pytest.mark.parametrize("first", PENDING)
@pytest.mark.parametrize("reply", REPLIES, ids=[str(i) for i in range(len(REPLIES))])
def test_every_reply_path_restates_the_question_or_drops_it(world, first, reply):
    world.start()
    world.say(first)
    assert live(world)
    before = len(world.store.conversations.messages(world.id))
    world.say(reply)
    said = [m.template_id for m in world.store.conversations.messages(world.id)[before + 1:]]
    if live(world):
        assert any(t.startswith("confirm") for t in said), said
    elif not actions(world):
        world.say("ok")
        assert set(actions(world)) <= {Action.OPT_OUT}  # "ok" to "stop?"


@pytest.mark.parametrize("template", sorted(set(EN) - {t for t in EN if t.startswith("confirm")}))
def test_no_other_template_keeps_a_read_back_alive(world, monkeypatch, template):
    """Whatever branch is added later, saying anything else drops the question."""
    world.start()
    world.say("cancel the order")
    monkeypatch.setattr(world.agent, "_open_turn", lambda turn, *a: turn.sent.append(
        OutboundMessage(text="x", template_id=f"{template}.en")))
    world.say("hmm qwerty")
    assert not live(world) and world.conv.draft.action is None


def test_off_topic_then_ok_returns_nothing(world):
    world.start()
    world.say("cancel my order")
    world.say("who won the cricket match")
    world.say("ok")
    assert actions(world) == []


@pytest.mark.parametrize("text", ["\u0cac\u0cc7\u0ca1 \U0001F44D", "\u043d\u0435\u0442 \U0001F44D",
                                  "yes \u0cac\u0cc7\u0ca1", "nope \U0001F44D"])
def test_thumbs_up_beside_letters_confirms_nothing(text):
    for action in (Action.RTO, Action.REATTEMPT, Action.ADDRESS, Action.PAYMENT_MODE):
        assert not rules.confirms(text, action)


@pytest.mark.parametrize("text", ["thiruppi anuppunga", "wapas bhej do",
                                  "\u0935\u093e\u092a\u0938 \u092d\u0947\u091c \u0926\u094b"])
def test_send_back_wording_that_may_mean_resend_asks_again(text):
    assert not rules.confirms(text, Action.RTO)


def test_a_truncated_message_cannot_confirm(world):
    world.start()
    world.say("cancel the order")
    world.say("yes" + " " * 2000 + "no, do not")
    assert actions(world) == []
