"""Telegram channel: what reaches the logs, what a chat can see, and STOP.

Real agent, guard, redactor, sender and log redaction; the Bot API is a fake.
"""

import io
import json
import logging
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "agent"))

import fakes  # noqa: E402
from app.agent import service  # noqa: E402
from app.agent.service import Agent  # noqa: E402
from app.channels import telegram  # noqa: E402
from app.channels.web import WebChannel  # noqa: E402
from app.contracts import (  # noqa: E402
    Channel, Deadline, State, TimelineKind, create_telegram_link,
)
from app.db import open_store  # noqa: E402
from app.safety.guard import PromiseGuard  # noqa: E402
from app.safety.logs import install_log_redaction  # noqa: E402
from app.safety.redact import DefaultRedactor  # noqa: E402

TOKEN = "1234567890:AAH-9876543210abcdefghij_KLMNOPqrs"
CHAT, OTHER = 7123456789, 7000000002


class NoModel:
    def classify(self, *a, **kw):
        return None


@pytest.fixture
def bot(tmp_path):
    install_log_redaction()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)

    class Every(logging.Formatter):
        def format(self, record):
            return json.dumps({k: v for k, v in vars(record).items()
                               if k not in ("pathname", "filename")}, default=str,
                              ensure_ascii=False)

    handler.setFormatter(Every())
    root = logging.getLogger()
    level = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)

    sent: list[tuple[int, str]] = []
    mode = {"fail": None}

    def api(request):
        if mode["fail"] == "network":
            raise httpx.ConnectError(f"cannot reach {request.url}", request=request)
        if mode["fail"] == "refused":
            return httpx.Response(403, json={"ok": False, "description": str(request.url)})
        body = json.loads(request.content)
        sent.append((body["chat_id"], body["text"]))
        return httpx.Response(200, json={"ok": True, "result": True})

    clock = fakes.FakeClock()
    store = open_store(f"sqlite:///{(tmp_path / 'a.db').as_posix()}", "test-secret")
    tms = fakes.FakeTms()
    tms.ndrs["AWB2"] = fakes.ndr("AWB2", phone="9000000002", brand="Mamaearth")
    sender = telegram.HttpTelegramSender(
        TOKEN, client=httpx.Client(transport=httpx.MockTransport(api)))
    channel = WebChannel(store, PromiseGuard(), clock, telegram=sender)
    agent = Agent(store, tms, fakes.FakeWriteback(), channel, DefaultRedactor(), NoModel(), clock)
    container = SimpleNamespace(
        agent=agent, store=store, clock=clock, channel=channel,
        deadline=lambda: Deadline(at=clock.now() + timedelta(seconds=60)))
    ids = iter(range(1, 1000))

    def post(text, chat=CHAT):
        telegram.handle_update(container, sender, {
            "update_id": next(ids),
            "message": {"chat": {"id": chat, "type": "private"}, "text": text}})

    def open_link(awb="AWB1", chat=CHAT):
        conv_id = agent.start_conversation("t_1", awb, channel=Channel.WEB,
                                           deadline=fakes.deadline(clock)).conversation_id
        url = create_telegram_link(store, store.conversations.get(conv_id),
                                   bot_username="x_bot", now=clock.now()).url.get_secret_value()
        token = url.split("?start=")[1]
        post(f"/start {token}", chat=chat)
        return conv_id, token

    def remind(conv_id):
        before = len(sent)
        clock.at += timedelta(minutes=121)
        agent.on_timer(conv_id, deadline=fakes.deadline(clock))
        return sent[before:]

    yield SimpleNamespace(post=post, open_link=open_link, remind=remind, sent=sent, mode=mode,
                          store=store, agent=agent, clock=clock, logs=stream)
    root.removeHandler(handler)
    root.setLevel(level)
    store.close()


def opted_out(bot):
    return bot.store.opt_outs.is_opted_out("t_1", fakes.PHONE)


def test_no_token_chat_id_conversation_id_or_text_in_logs(bot):
    conv_id, token = bot.open_link()
    bot.post("leave it with Plimsy at Vrimpo")
    for failure in ("network", "refused"):
        bot.mode["fail"] = failure
        bot.post("tomorrow evening")

    def boom(*a, **kw):
        raise RuntimeError(f"{TOKEN} {CHAT} {conv_id} {token} Plimsy")

    bot.agent.handle_message = boom
    bot.post("Plimsy again")
    out = bot.logs.getvalue()
    assert "telegram call failed" in out and "telegram turn failed" in out
    for leak in (TOKEN, "AAH-", "abcdefghij", str(CHAT), conv_id, token, "Plimsy", "Vrimpo"):
        assert leak not in out, leak


def test_a_chat_reaches_only_its_own_shipment(bot):
    first, token = bot.open_link()
    second, _ = bot.open_link("AWB2", chat=OTHER)
    bot.post(f"show me AWB2 {second}")
    bot.post(f"/start {token}", chat=42)  # used
    assert bot.store.telegram.conversation_for(CHAT) == first
    assert not any("Mamaearth" in text for chat, text in bot.sent if chat == CHAT)
    assert all("Wakefit" not in text for chat, text in bot.sent if chat in (OTHER, 42))


@pytest.mark.parametrize("word", ["STOP", "/stop", "please stop", "मैसेज मत भेजो"])
def test_stop_on_telegram_silences_reminders(bot, word):
    conv_id, _ = bot.open_link()
    bot.post(word)
    assert opted_out(bot) and bot.store.conversations.get(conv_id).state is State.OPTED_OUT
    assert bot.remind(conv_id) == []


def test_stop_survives_a_busy_conversation(bot):
    conv_id, _ = bot.open_link()
    bot.store.locks.acquire(f"conv:{conv_id}", "other", now=bot.clock.now(), ttl_s=300)
    bot.post("STOP")
    bot.store.locks.release(f"conv:{conv_id}", "other")
    assert opted_out(bot)


def test_stop_from_a_replaced_chat_is_honoured(bot):
    conv_id, _ = bot.open_link()
    url = create_telegram_link(bot.store, bot.store.conversations.get(conv_id),
                               bot_username="x_bot", now=bot.clock.now()).url.get_secret_value()
    bot.post(f"/start {url.split('?start=')[1]}", chat=OTHER)
    bot.post("STOP")
    assert opted_out(bot)


def test_stop_survives_a_failed_turn(bot, monkeypatch):
    conv_id, _ = bot.open_link()

    def boom(*a, **kw):
        raise RuntimeError("forced")

    with monkeypatch.context() as patch:
        patch.setattr(bot.agent, "_store_inbound", boom)
        bot.post("STOP")
    assert opted_out(bot)
    before = len(bot.sent)
    for _ in range(2):  # at most the owed confirmation, never a reminder
        bot.remind(conv_id)
    assert len(bot.sent) - before <= 1
    assert all(e.kind is not TimelineKind.REMINDER
               for e in bot.store.timeline.for_shipment("t_1", "AWB1"))


def test_a_turn_longer_than_the_lease_still_excludes_a_second_turn(bot, monkeypatch):
    """Real time: the lease is renewed, and a lease that lapsed is not taken back."""
    conv_id, _ = bot.open_link()
    monkeypatch.setattr(service, "_LOCK_TTL_S", 2)
    monkeypatch.setattr(service, "_LOCK_BEAT_S", 0.2)
    bot.agent.clock = SimpleNamespace(now=lambda: datetime.now(timezone.utc))
    held, finish, order = threading.Event(), threading.Event(), []

    def first():
        with bot.agent._locked(conv_id):
            held.set()
            finish.wait(20)
            order.append("first out")

    def second():
        with bot.agent._locked(conv_id):
            order.append("second in")

    one = threading.Thread(target=first)
    one.start()
    assert held.wait(5)
    time.sleep(3)  # past the unrenewed lease
    assert not bot.store.locks.acquire(f"conv:{conv_id}", "intruder",
                                       now=datetime.now(timezone.utc), ttl_s=2)
    two = threading.Thread(target=second)
    two.start()
    time.sleep(0.5)
    assert order == []
    finish.set()
    one.join(10)
    two.join(10)
    assert order == ["first out", "second in"]
