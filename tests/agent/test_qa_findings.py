"""A yes with extra words, wider phrasing, address shapes, and the conversation lease."""

import time
from datetime import timedelta

import pytest

from app.agent import extract, rules
from app.agent import service
from app.contracts import Action, DateRef, State

from . import fakes


@pytest.mark.parametrize("text", [
    "yes send me the link", "sure, send the link", "haan link bhejo", "haanji link bhej dijiye",
    "send me the link", "हाँ लिंक भेज दीजिए", "ஆமா லிங்க் அனுப்புங்க", "seri link anuppunga"])
def test_yes_with_more_words_confirms(text):
    assert rules.confirms(text, Action.PAYMENT_MODE)


@pytest.mark.parametrize("text", [
    "no link", "don't send the link", "link mat bhejo", "maybe send the link later",
    "yes but not now", "haan lekin baad mein", "send the link?", "yes if it is free",
    "लिंक मत भेजो", "லிங்க் அனுப்பாதீங்க", "link"])
def test_hedged_or_negative_replies_do_not_confirm(text):
    assert not rules.confirms(text, Action.PAYMENT_MODE)


def test_link_words_do_not_confirm_a_return():
    assert not rules.confirms("send me the link", Action.RTO)


@pytest.mark.parametrize("text", [
    "stop calling and messaging me", "please quit calling or texting", "मुझे संदेश न भेजें",
    "अब मैसेज न करें", "அனுப்பாதீங்க", "இனி எனக்கு அனுப்பாதீர்கள்"])
def test_more_opt_outs(text):
    assert rules.is_opt_out(text)


@pytest.mark.parametrize("text", [
    "maine yeh wala saman order kabhi nahi kiya", "maine ye cheez bilkul nahi mangaya",
    "मैंने यह सामान कभी ऑर्डर नहीं किया", "ஆர்டர் நான் இதை எப்போதும் செய்யவில்லை"])
def test_never_ordered_with_words_between(text):
    assert rules.not_ordered(text)


@pytest.mark.parametrize("text", ["order nahi mila", "order deliver nahi kiya gaya",
                                  "ऑर्डर डिलीवर नहीं किया गया"])
def test_a_missing_delivery_is_not_never_ordered(text):
    assert not rules.not_ordered(text)


def test_date_and_yes_spellings():
    assert rules.when("day after tommorow").date_ref is DateRef.DAY_AFTER
    assert rules.when("kl shaam").date_ref is DateRef.TOMORROW
    assert rules.when("shukrwar").date_ref is DateRef.WEEKDAY
    assert rules.starts_with_yes("haanji")


def test_change_address_request_keeps_the_address():
    parts = extract.extract("please change address to Flat 9, Rose Block, near Town Hall, 560001")
    assert parts.line1 and "Flat 9" in parts.line1 and parts.pincode == "560001"


def test_street_without_a_locality_word_and_tamil_marker():
    parts = extract.extract("14 Kamaraj Thottam, near Town Hall, 600001")
    assert parts.line1 == "14 Kamaraj Thottam" and parts.landmark == "Town Hall"
    assert extract.extract("கோவில் பக்கத்துல").landmark == "கோவில்"


def test_a_live_turn_keeps_its_lease_and_a_dead_one_lapses(world, monkeypatch):
    monkeypatch.setattr(service, "_LOCK_BEAT_S", 0.02)
    world.start()
    name = f"conv:{world.id}"
    locks = world.store.locks
    with world.agent._locked(world.id):
        for _ in range(4):  # 20 s in all, twice the lease
            world.clock.at += timedelta(seconds=5)
            time.sleep(0.5)
        assert not locks.acquire(name, "other", now=world.clock.now(), ttl_s=10)
    assert locks.acquire(name, "dead", now=world.clock.now(), ttl_s=10)
    world.clock.at += timedelta(seconds=11)
    with world.agent._locked(world.id):
        pass
    assert world.conv.state is State.AWAITING_REPLY


@pytest.mark.parametrize("text", ["ஆர்டர் நான் போடவே இல்லை", "அந்த ஆர்டர் நான் பண்ணவே இல்ல"])
def test_tamil_emphatic_never_ordered(text):
    assert rules.not_ordered(text)


@pytest.mark.parametrize("text", ["mornng", "mornin", "evenin", "evning"])
def test_slot_typos(text):
    assert rules.when(f"tomorrow {text}").slot is not None


@pytest.mark.parametrize("text", ["yes \U0001F44E", "haan link bhejo \U0001F645"])
def test_a_refusing_emoji_does_not_confirm(text):
    assert not rules.confirms(text, Action.PAYMENT_MODE)
    assert not rules.confirms(text, Action.REATTEMPT)
