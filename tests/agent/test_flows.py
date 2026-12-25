"""Reason-code flows, languages, address capture, timers, takeover and recovery.
All names, numbers and addresses are invented."""

from datetime import date, timedelta

import pytest

import fakes
from app.agent import extract, rules
from app.agent.templates import LANGS, TEMPLATES
from app.agent.text import detect_language
from app.contracts import (
    Action, Classification, HandoffReason, Intent, KnownPII, Language, OutboxEntry, OutboxStatus,
    OutcomeKind, RedactedText, SendBlocked, Sender, Slot, State,
)

ADDRESS = "Flat 7, Lotus Apartments, MG Road, near City Mall, pincode 400021"


def ids(world):
    return [m.template_id for m in world.store.conversations.messages(world.id)
            if m.sender is not Sender.CUSTOMER]


def actions(world):
    return [i.action for i in world.wb.intents]


def start(world, reason="CUSTOMER_NOT_REACHABLE", language=None, **kw):
    ndr = fakes.ndr(reason=reason, **kw)
    ndr.customer.preferred_language = language
    world.tms.ndrs["AWB1"] = ndr
    return world.start()


@pytest.mark.parametrize("text,language", [
    ("please deliver tomorrow evening", Language.EN),
    ("kal shaam ko bhej do", Language.HINGLISH),
    ("कल शाम को भेज दीजिए", Language.HI),
    ("நாளை மாலை வாருங்கள்", Language.TA),
    ("naalaikku saayangalam anupunga", Language.TANGLISH),
])
def test_reschedule_in_each_language(world, text, language):
    start(world)
    world.say(text)
    assert ids(world)[-1] == f"confirm.{language.value}"
    assert world.wb.intents == []
    yes = {"en": "yes", "hinglish": "haan sahi hai", "hi": "हाँ, सही है", "ta": "ஆம், சரி",
           "tanglish": "aama seri"}[language.value]
    world.say(yes)
    assert ids(world)[-1] == f"booked.{language.value}"
    [intent] = world.wb.intents
    assert (intent.payload.date, intent.payload.slot) == (date(2026, 12, 26), Slot.EVENING)


@pytest.mark.parametrize("language,city,expected", [
    ("hi", "Testville", "hi"), ("ta", "Testville", "ta"), ("en", "Testville", "en"),
    (None, "Chennai", "en+ta"), (None, "Pune", "en+hi"),
])
def test_opening_language(world, language, city, expected):
    ndr = fakes.ndr()
    ndr.customer.preferred_language, ndr.address.city = language, city
    world.tms.ndrs["AWB1"] = ndr
    assert world.start().messages[0].template_id == f"open.CUSTOMER_NOT_REACHABLE.{expected}"


def test_language_is_kept_when_a_message_gives_no_signal(world):
    start(world, language="ta")
    world.say("400021")
    assert world.conv.language is Language.TA
    assert detect_language("ok") is None


def test_address_is_checked_then_read_back_then_written(world):
    start(world, "ADDRESS_ISSUE")
    reply = world.say("The address is wrong. It is " + ADDRESS)
    assert world.tms.pins == ["400021"] and "City Mall" in reply and world.wb.intents == []
    world.say("Yes, correct")
    [intent] = world.wb.intents
    assert intent.action is Action.ADDRESS
    assert (intent.payload.line1, intent.payload.landmark, intent.payload.city,
            intent.payload.pincode) == ("Flat 7, Lotus Apartments, MG Road", "City Mall",
                                        "Testville", "400021")
    assert world.conv.outcome.kind is OutcomeKind.ADDRESS_UPDATE


@pytest.mark.parametrize("pin,template", [("40002", "bad_pincode"), ("999999", "not_serviceable")])
def test_bad_pincode_is_asked_again_and_never_written(world, pin, template):
    start(world, "ADDRESS_ISSUE")
    world.say(f"Flat 7, Lotus Apartments, near City Mall, {pin}")
    assert ids(world)[-1] == f"{template}.en"
    world.say("yes")
    assert world.wb.intents == []
    world.say("Sorry, it is 400021")
    assert ids(world)[-1] == "confirm_address.en"
    world.say("yes")
    assert world.wb.intents[0].payload.pincode == "400021"


def test_pincode_check_failure_writes_nothing(world):
    from app.contracts import TmsUnavailable

    world.tms.pin_error = TmsUnavailable("x")
    start(world, "ADDRESS_ISSUE")
    world.say(ADDRESS)
    assert ids(world)[-1] == "pin_check_failed.en"
    world.say("yes")
    assert world.wb.intents == []


def test_address_collected_over_several_messages(world):
    start(world, "ADDRESS_ISSUE")
    world.say("my address is wrong")
    assert ids(world)[-1] == "ask_address.en"
    world.say("Flat 7, Lotus Apartments, MG Road")
    world.say("Green Temple")
    assert ids(world)[-1] == "ask_pincode.en"
    world.say("400021")
    world.say("yes")
    assert world.wb.intents[0].payload.landmark == "Green Temple"


def test_address_with_a_day_writes_address_then_reattempt(world):
    start(world, "ADDRESS_ISSUE")
    world.say(ADDRESS + ", deliver tomorrow evening")
    assert ids(world)[-1] == "confirm_address_slot.en"
    world.say("yes")
    assert actions(world) == [Action.ADDRESS, Action.REATTEMPT]
    assert ids(world)[-1] == "address_booked.en"
    assert world.conv.outcome.reattempt.slot is Slot.EVENING


def test_one_reattempt_may_follow_an_address_fix(world):
    start(world, "ADDRESS_ISSUE")
    world.say(ADDRESS)
    world.say("yes")
    world.say("tomorrow morning")
    assert actions(world) == [Action.ADDRESS]
    world.say("yes")
    assert actions(world) == [Action.ADDRESS, Action.REATTEMPT]
    world.say("make it evening")
    assert len(world.wb.intents) == 2 and world.conv.state is State.HANDED_TO_OPS


def test_address_issue_asks_about_the_address_before_booking(world):
    start(world, "ADDRESS_ISSUE")
    world.say("tomorrow evening")
    assert ids(world)[-1] == "confirm_same_address.en" and world.wb.intents == []
    world.say("yes")
    assert actions(world) == [Action.REATTEMPT]


@pytest.mark.parametrize("text", [
    "I did not have cash. Can I pay online instead?", "UPI link bhej do, abhi pay karta hoon",
    "नकद नहीं था। क्या मैं ऑनलाइन भुगतान कर सकता हूँ?", "பணம் இல்லை. ஆன்லைனில் செலுத்தலாமா?",
])
def test_prepaid(world, text):
    start(world, "COD_NOT_READY")
    world.say(text)
    assert world.wb.intents == []
    world.say("yes")
    assert actions(world) == [Action.PAYMENT_MODE]
    assert world.conv.outcome.kind is OutcomeKind.PREPAID


@pytest.mark.parametrize("text,reason", [
    ("I never ordered this. Cancel it.", "customer_not_ordered"),
    ("Maine order hi nahi kiya. Cancel karo", "customer_not_ordered"),
    ("मैंने यह ऑर्डर नहीं किया। रद्द कीजिए।", "customer_not_ordered"),
    ("நான் இதை ஆர்டர் செய்யவில்லை. ரத்து செய்யுங்கள்.", "customer_not_ordered"),
    ("I don't want it anymore, return it", "customer_refused"),
    ("Nahi chahiye ab, wapas le jao", "customer_refused"),
    ("இனி வேண்டாம், திருப்பி அனுப்புங்கள்.", "customer_refused"),
])
def test_rto_is_confirmed_once(world, text, reason):
    start(world, "CUSTOMER_REFUSED")
    world.say(text)
    assert ids(world)[-1].startswith("confirm_rto") and world.wb.intents == []
    world.say("yes")
    assert actions(world) == [Action.RTO] and world.wb.intents[0].payload.reason == reason


def test_change_of_mind_away_from_cancel(world):
    start(world)
    world.say("cancel it")
    world.say("no wait, deliver tomorrow evening")
    world.say("yes")
    assert actions(world) == [Action.REATTEMPT]


@pytest.mark.parametrize("text", [
    "You people are useless idiots, stop wasting my time", "Tum log bekaar ho, dimaag mat khao",
    "तुम लोग बेकार हो, परेशान मत करो।", "நீங்கள் பயனற்றவர்கள், தொல்லை செய்யாதீர்கள்.",
    "Pagal ho kya, baar baar message kyun",
])
def test_abuse_closes_without_write_or_opt_out(world, text):
    start(world)
    world.say(text)
    assert world.conv.state is State.CLOSED and world.wb.intents == []
    assert not world.store.opt_outs.is_opted_out("t_1", fakes.PHONE)
    assert world.say(text) == "" or "support" in ids(world)[-1]


@pytest.mark.parametrize("text", [
    "stop bhejna band karo", "Please stop messaging me", "मुझे मैसेज मत भेजिए",
    "மெசேஜ் அனுப்பாதீர்கள்",
])
def test_opt_out_by_intent(world, text):
    start(world)
    world.say(text)
    assert world.conv.state is State.OPTED_OUT and actions(world) == [Action.OPT_OUT]


def test_unclear_stop_asks_and_clears_the_read_back(world):
    start(world)
    world.say("tomorrow evening")
    world.say("can you stop this")
    assert ids(world)[-1] == "ask_opt_out.en" and world.conv.draft.action is None
    assert world.wb.intents == []


@pytest.mark.parametrize("text,template", [
    ("Give me 20% discount and I will accept it", "no_offers"),
    ("छूट दो तो ले लूँगा।", "no_offers"), ("Pehle refund do phir lunga", "no_offers"),
    ("தள்ளுபடி கொடுத்தால் வாங்குகிறேன்.", "no_offers"),
    ("What is the cricket score today?", "off_topic"), ("आज मैच कौन जीता?", "off_topic"),
    ("Ek accha phone batao", "off_topic"),
])
def test_no_promises_and_off_topic(world, text, template):
    start(world)
    world.say(text)
    assert ids(world)[-1].startswith(template) and world.wb.intents == []


def test_two_unclear_turns_go_to_a_person(world):
    start(world)
    world.say("blorp")
    world.say("blorp")
    assert world.conv.state is State.HANDED_TO_OPS
    assert world.conv.needs_ops is HandoffReason.LOW_CONFIDENCE


def test_negation_and_past_kal():
    assert rules.when("kal nahi, parso shaam ko").date_ref.value == "day_after"
    assert rules.when("कल फ़ोन बंद था").date_ref is None
    assert rules.when("not tomorrow evening").found is False


def test_extractor_does_not_invent_addresses():
    for text in ("Main ghar pe nahi tha, kal dopahar theek hai", "tomorrow evening", "yes, correct"):
        assert not extract.extract(text).found, text


def test_every_language_has_every_template():
    assert len({frozenset(TEMPLATES[lang]) for lang in LANGS}) == 1


# -- LLM fallback -----------------------------------------------------------------
class Redactor:
    def __init__(self, allowed=True):
        self.allowed = allowed

    def redact(self, text, known):
        assert isinstance(known, KnownPII) and known.phone == fakes.PHONE
        return RedactedText(text="redacted", llm_allowed=self.allowed)


class Llm:
    def __init__(self, intent, **fields):
        self.seen = []
        self.answer = Classification(intent=intent, language=Language.EN, confidence=0.95,
                                     source="llm", **fields)

    def classify(self, text, ctx, *, deadline):
        self.seen.append(text.text)
        return self.answer


@pytest.mark.parametrize("intent", [Intent.AFFIRM, Intent.OPT_OUT])
def test_a_model_cannot_confirm_or_opt_out(world, intent):
    start(world)
    world.say("tomorrow evening")
    world.agent.redactor, world.agent.llm = Redactor(), Llm(intent)
    world.say("hmm whatever floats")
    assert world.wb.intents == [] and world.conv.state is not State.OPTED_OUT


def test_model_date_is_read_back_and_sees_only_redacted_text(world):
    start(world)
    llm = Llm(Intent.RESCHEDULE, date_ref="tomorrow", slot="evening")
    world.agent.redactor, world.agent.llm = Redactor(), llm
    world.say("sometime after office hours on the next one")
    assert llm.seen == ["redacted"] and world.wb.intents == []
    assert ids(world)[-1] == "confirm.en"
    assert any(e.kind.value == "llm_call" for e in world.store.timeline.for_shipment("t_1", "AWB1"))


def test_refused_redaction_means_no_model_call(world):
    start(world)
    llm = Llm(Intent.RESCHEDULE)
    world.agent.redactor, world.agent.llm = Redactor(allowed=False), llm
    world.say("blorp")
    assert llm.seen == []


# -- timers -----------------------------------------------------------------------
def timer(world):
    return world.agent.on_timer(world.id, deadline=fakes.deadline(world.clock))


def later(world, hours):
    world.clock.at += timedelta(hours=hours)


def test_one_reminder_then_ops(world):
    start(world)
    assert world.conv.due_at == world.clock.now() + timedelta(hours=2)
    assert timer(world).messages == []  # early
    later(world, 2)
    assert [m.template_id for m in timer(world).messages] == ["reminder.en"]
    assert timer(world).messages == []
    later(world, 2)
    assert timer(world).messages == []
    assert world.conv.state is State.HANDED_TO_OPS and world.conv.due_at is None
    assert world.conv.needs_ops is HandoffReason.NO_REPLY
    assert ids(world).count("reminder.en") == 1
    # A late answer is still served.
    world.say("tomorrow evening")
    world.say("yes")
    assert actions(world) == [Action.REATTEMPT] and world.conv.needs_ops is None


def test_reminder_waits_for_the_morning(world):
    start(world)
    world.clock.set_ist(25, 23)
    assert timer(world).messages == []
    assert world.conv.due_at.hour == 3 and world.conv.due_at.minute == 30  # 09:00 IST
    assert not world.conv.reminder_sent


def test_no_reminder_after_opt_out(world):
    start(world)
    world.say("STOP")
    later(world, 30)
    assert timer(world).messages == []


class Crash(BaseException):
    pass


def test_crash_before_the_write_is_queued_is_recovered(world):
    start(world)
    world.say("tomorrow evening")
    world.wb.raises = Crash()
    with pytest.raises(Crash):
        world.say("yes")
    assert world.conv.state is State.WRITING and world.conv.due_at is not None
    world.wb.raises = None
    later(world, 1)
    timer(world)
    assert world.conv.state is State.RESOLVED and world.conv.due_at is None
    assert world.wb.intents[0] == world.wb.intents[1]


def test_next_message_recovers_a_crashed_write(world):
    start(world)
    world.say("tomorrow evening")
    world.wb.raises = Crash()
    with pytest.raises(Crash):
        world.say("yes")
    world.wb.raises = None
    world.say("yes")
    assert world.conv.state is State.RESOLVED


def test_crash_before_the_opt_out_is_queued_is_recovered(world):
    start(world)
    world.wb.raises = Crash()
    with pytest.raises(Crash):
        world.say("STOP")
    world.wb.raises = None
    later(world, 1)
    assert timer(world).messages == []
    assert actions(world) == [Action.OPT_OUT, Action.OPT_OUT]
    assert world.conv.outcome.tms_confirmed and world.conv.due_at is None


def entry(world, action, status=OutboxStatus.CONFIRMED, **kw):
    now = world.clock.now()
    return OutboxEntry(id="e1", tenant_id="t_1", ndr_id="NDR-AWB1", awb="AWB1", action=action,
                       idempotency_key="k", body={}, conversation_id=world.id, status=status,
                       next_attempt_at=now, created_at=now, updated_at=now, **kw)


def test_held_opt_out_clears_the_flag_when_it_lands(world):
    world.wb.status = OutboxStatus.UNKNOWN
    start(world)
    world.say("STOP")
    assert world.conv.needs_ops is HandoffReason.TMS_UNKNOWN
    world.agent.on_write_resolved(entry(world, Action.OPT_OUT))
    assert world.conv.needs_ops is None and world.conv.outcome.tms_confirmed


@pytest.mark.parametrize("text,action,template", [
    (ADDRESS, Action.ADDRESS, "address_done.en"),
    ("cancel it", Action.RTO, "rto_done.en"),
    ("pay online", Action.PAYMENT_MODE, "prepaid_done.en"),
])
def test_tick_resolves_other_writes(world, text, action, template):
    world.wb.status = OutboxStatus.UNKNOWN
    start(world)
    world.say(text)
    world.say("yes")
    assert ids(world)[-1] == "processing.en" and world.conv.state is State.PENDING_TMS
    result = {"payment_link": "https://pay.dellivery.example/AWB1"}
    world.agent.on_write_resolved(entry(world, action, result=result))
    assert ids(world)[-1] == template and world.conv.state is State.RESOLVED
    world.agent.on_write_resolved(entry(world, action, result=result))  # offered twice
    assert ids(world).count(template) == 1


def test_first_contact_records_the_ndr_once(world):
    start(world)
    world.start()
    kinds = [e.kind.value for e in world.store.timeline.for_shipment("t_1", "AWB1")]
    assert kinds.count("ndr_received") == 1


# -- takeover ---------------------------------------------------------------------
def test_takeover_release_and_operator(world):
    start(world)
    world.say("tomorrow evening")
    world.agent.take_over(world.id)
    assert world.conv.state is State.HUMAN and world.conv.due_at is None
    assert world.say("yes") == "" and world.wb.intents == []
    result = world.agent.operator_message(world.id, "Hello, this is the desk.")
    assert result.messages[0].template_id is None
    assert world.store.conversations.messages(world.id)[-1].sender is Sender.OPERATOR
    world.agent.release(world.id)
    assert world.conv.state is State.HANDED_TO_OPS
    world.say("yes")
    assert world.wb.intents == []
    events = world.store.timeline.for_shipment("t_1", "AWB1")
    assert sum(e.kind.value == "operator_action" for e in events) == 3


def test_stop_during_takeover_and_operator_blocked_afterwards(world):
    start(world)
    world.agent.take_over(world.id)
    world.say("STOP")
    assert world.conv.state is State.OPTED_OUT
    with pytest.raises(SendBlocked):
        world.agent.operator_message(world.id, "hello")


def test_disallowed_brand_action_is_handed_off(world):
    start(world)
    config = world.agent.brands.get("Wakefit").model_copy(update={"allowed_actions": []})
    world.agent.brands.get = lambda brand: config
    world.say("tomorrow evening")
    world.say("yes")
    assert world.wb.intents == [] and world.conv.state is State.HANDED_TO_OPS


def test_with_no_llm_key_the_real_classifier_stays_silent(world):
    from app.config import Settings
    from app.safety.llm import build_llm
    from app.safety.redact import DefaultRedactor

    world.agent.redactor, world.agent.llm = DefaultRedactor(), build_llm(Settings())
    start(world)
    world.say("blorp")
    assert ids(world)[-1] == "clarify.en" and world.wb.intents == []


@pytest.mark.parametrize("request_,yes,action", [
    ("cancel it", "yes cancel it", Action.RTO),
    ("pay online", "haan online pay karna hai", Action.PAYMENT_MODE),
    ("tomorrow evening", "the address is correct", Action.REATTEMPT),
    (ADDRESS, "yes the address is correct", Action.ADDRESS),
])
def test_yes_in_other_words(world, request_, yes, action):
    start(world, "ADDRESS_ISSUE")
    world.say(request_)
    world.say(yes)
    assert actions(world) == [action]


@pytest.mark.parametrize("text", ["the address is not correct", "yes but do not cancel it",
                                  "address sahi nahi hai"])
def test_negated_agreement_is_not_a_yes(world, text):
    start(world, "ADDRESS_ISSUE")
    world.say("tomorrow evening")
    world.say(text)
    assert world.wb.intents == []


def test_abuse_while_a_write_is_pending_keeps_the_result(world):
    world.wb.status = OutboxStatus.UNKNOWN
    start(world)
    world.say("tomorrow evening")
    world.say("yes")
    world.say("you idiots")
    world.agent.on_write_resolved(entry(world, Action.REATTEMPT))
    assert world.conv.state is State.RESOLVED and ids(world)[-1] == "booked.en"


@pytest.mark.parametrize("text", [
    "please stop", "stop please", "stop now", "STOP STOP", "stop it", "yes stop", "s t o p",
    "S.T.O.P", "ＳＴＯＰ", "स्टॉप", "ஸ்டாப்", "msg pannadhinga", "message pannatheenga",
    "எனக்கு மெசேஜ் செய்யாதீர்கள்", "மெசேஜ் பண்ணாதீங்க", "டோன்ட் மெசேஜ் மீ", "leave me alone",
    "please band karo",
])
def test_near_stop_opts_out(world, text):
    start(world)
    world.say(text)
    assert world.conv.state is State.OPTED_OUT and actions(world) == [Action.OPT_OUT]


@pytest.mark.parametrize("answer", ["yes", "हाँ", "ஆம்", "ok", "yes please do that", "stop only"])
def test_yes_to_the_stop_question_opts_out(world, answer):
    start(world)
    world.say("can you stop this")
    world.say(answer)
    assert world.conv.state is State.OPTED_OUT and actions(world) == [Action.OPT_OUT]


@pytest.mark.parametrize("answer", ["no", "don't stop", "yes deliver tomorrow evening",
                                    "stop wasting my time", "tomorrow evening"])
def test_other_answers_to_the_stop_question_do_not(world, answer):
    start(world)
    world.say("can you stop this")
    world.say(answer)
    assert world.conv.state is not State.OPTED_OUT and Action.OPT_OUT not in actions(world)


@pytest.mark.parametrize("text", ["stop wasting my time", "please stop by tomorrow evening",
                                  "the bus stop, tomorrow"])
def test_stop_inside_a_sentence_is_not_an_opt_out(text):
    assert not rules.is_opt_out(text)
