"""Telegram channel against a fake Bot API. No real Telegram calls."""

import json
import logging
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import fakes
from app.channels import telegram
from app.contracts import (
    Channel, Deadline, OutboundMessage, SendBlocked, State, TimelineKind, create_telegram_link,
    telegram_token_hash,
)

TOKEN = "123456:SECRET-bot-token"
SECRET = "hook-secret"
CHAT = 555000111


class FakeApi:
    def __init__(self):
        self.calls, self.fail, self.webhook = [], None, ""

    def __call__(self, request):
        assert request.url.path.startswith(f"/bot{TOKEN}/")
        method = request.url.path.rsplit("/", 1)[1]
        self.calls.append((method, json.loads(request.content)))
        if self.fail == "network":
            raise httpx.ConnectError(f"cannot reach {request.url}", request=request)
        if self.fail == "refused":
            return httpx.Response(403, json={"ok": False, "description": "blocked"})
        result = {"url": self.webhook} if method == "getWebhookInfo" else True
        return httpx.Response(200, json={"ok": True, "result": result})

    @property
    def sent(self):
        return [(p["chat_id"], p["text"]) for m, p in self.calls if m == "sendMessage"]


@pytest.fixture
def tg(world):
    api = FakeApi()
    sender = telegram.HttpTelegramSender(
        TOKEN, client=httpx.Client(transport=httpx.MockTransport(api)))
    world.channel.telegram = sender
    container = SimpleNamespace(
        agent=world.agent, store=world.store, clock=world.clock, channel=world.channel,
        deadline=lambda: Deadline(at=world.clock.now() + timedelta(seconds=60)))
    app = FastAPI()
    app.include_router(telegram.router)
    app.state.container = container
    app.state.settings = SimpleNamespace(telegram_webhook_secret=SECRET, deployed=False)
    http = TestClient(app)
    counter = iter(range(1, 1000))

    def post(text, *, chat=CHAT, kind="private", secret=SECRET, update_id=None):
        update = {"update_id": next(counter) if update_id is None else update_id,
                  "message": {"chat": {"id": chat, "type": kind}, "text": text}}
        return http.post(telegram.WEBHOOK_PATH, json=update,
                         headers={telegram.SECRET_HEADER: secret})

    def web_start(awb="AWB1"):
        result = world.agent.start_conversation("t_1", awb, channel=Channel.WEB,
                                                deadline=fakes.deadline(world.clock))
        world.id = result.conversation_id

    def token():
        link = create_telegram_link(world.store, world.conv, bot_username="@test_bot",
                                    now=world.clock.now())
        return link.url.get_secret_value().split("?start=")[1]

    def link(**kw):
        web_start()
        return post(f"/start {token()}", **kw)

    return SimpleNamespace(world=world, api=api, sender=sender, app=app, http=http, post=post,
                           web_start=web_start, token=token, link=link)


def customer_texts(world):
    return [m.text for m in world.store.conversations.messages(world.id)
            if m.sender.value == "customer"]


def test_link_then_full_flow_is_the_same_path(tg):
    tg.link()
    w = tg.world
    assert w.conv.channel is Channel.TELEGRAM and w.conv.state is State.AWAITING_REPLY
    assert len(tg.api.sent) == 1 and "delivery assistant" in tg.api.sent[0][1]
    assert customer_texts(w) == []  # the token is never stored
    tg.post("tomorrow evening")
    tg.post("yes")
    assert tg.api.sent[-1][1].startswith("Done") and {c for c, _ in tg.api.sent} == {CHAT}
    assert w.wb.intents[0].conversation_id == w.id and w.conv.state is State.RESOLVED


def test_secret_header_is_required(tg):
    tg.web_start()
    token = tg.token()
    for wrong in ("", "hook-secreT", "x"):
        assert tg.post(f"/start {token}", secret=wrong).status_code == 403
    assert tg.http.post(telegram.WEBHOOK_PATH, json={}).status_code == 403
    assert tg.api.calls == [] and tg.world.conv.channel is Channel.WEB
    tg.app.state.settings.telegram_webhook_secret = None
    assert tg.post("hi").status_code == 404


def test_duplicate_update_is_processed_once(tg):
    tg.link()
    tg.post("tomorrow evening", update_id=50)
    tg.post("tomorrow evening", update_id=50)
    assert customer_texts(tg.world) == ["tomorrow evening"] and len(tg.api.sent) == 2


@pytest.mark.parametrize("update", [
    [], "x", {}, {"update_id": "1"}, {"update_id": 9},
    {"update_id": 9, "edited_message": {"chat": {"id": CHAT, "type": "private"}, "text": "yes"}},
    {"update_id": 9, "message": {"chat": {"id": CHAT, "type": "private"}, "photo": []}},
    {"update_id": 9, "message": {"chat": {"id": CHAT, "type": "group"}, "text": "yes"}},
    {"update_id": 9, "message": {"chat": {"id": "1", "type": "private"}, "text": "yes"}},
    {"update_id": 9, "message": {"chat": {"id": CHAT, "type": "private"}, "text": "   "}},
])
def test_unusable_updates_are_ignored(tg, update):
    tg.link()
    before = len(tg.api.calls)
    response = tg.http.post(telegram.WEBHOOK_PATH, json=update,
                            headers={telegram.SECRET_HEADER: SECRET})
    assert response.status_code == 200 and len(tg.api.calls) == before
    assert customer_texts(tg.world) == []


def test_bad_body_is_200(tg):
    for content in (b"{", b"[" * 100_000):
        assert tg.http.post(telegram.WEBHOOK_PATH, content=content,
                            headers={telegram.SECRET_HEADER: SECRET}).status_code == 200


def assert_neutral(tg, chat):
    got = [text for c, text in tg.api.sent if c == chat]
    assert got and all("not linked" in t for t in got)
    for text in got:
        assert not any(v in text for v in ("Wakefit", "AWB1", fakes.PHONE, "Test"))


def test_unlinked_unknown_used_and_expired_get_a_neutral_reply(tg):
    tg.web_start()
    tg.post("tomorrow evening", chat=1)
    tg.post("/start", chat=2)
    tg.post("/start nope", chat=3)
    expired = tg.token()
    tg.world.clock.at += timedelta(hours=25)
    tg.post(f"/start {expired}", chat=4)
    for chat in (1, 2, 3, 4):
        assert_neutral(tg, chat)
    assert tg.world.conv.channel is Channel.WEB and customer_texts(tg.world) == []
    fresh = tg.token()
    tg.post(f"/start {fresh}", chat=CHAT)
    tg.post(f"/start {fresh}", chat=5)  # already used
    assert_neutral(tg, 5)
    assert tg.world.store.telegram.chat_for(tg.world.id) == CHAT


def test_bad_start_from_a_linked_chat_says_nothing(tg):
    tg.link()
    before = len(tg.api.calls)
    tg.post("/start nope")
    tg.post("/start")
    assert len(tg.api.calls) == before


def test_a_chat_only_sees_its_own_shipment(tg):
    w = tg.world
    w.tms.ndrs["AWB2"] = fakes.ndr("AWB2", phone="9000000002", brand="Mamaearth")
    tg.link()
    first = w.id
    tg.web_start("AWB2")
    second = w.id
    tg.post(f"/start {tg.token()}", chat=2)
    tg.post("show me AWB2 " + second, chat=CHAT)
    assert w.store.telegram.conversation_for(CHAT) == first
    assert not any("Mamaearth" in t for c, t in tg.api.sent if c == CHAT)
    w.id = second
    assert customer_texts(w) == []


@pytest.mark.parametrize("word", ["STOP", "/stop"])
def test_stop_opts_the_customer_out_on_every_channel(tg, word):
    w = tg.world
    w.tms.ndrs["AWB2"] = fakes.ndr("AWB2")  # same phone, another order
    tg.web_start("AWB2")
    other = w.conv
    tg.link()
    tg.post(word)
    assert w.conv.state is State.OPTED_OUT and len(tg.api.sent) == 2
    assert w.store.opt_outs.is_opted_out("t_1", fakes.PHONE)
    tg.post("tomorrow evening")
    tg.post(word)
    tg.post("/start nope")
    assert len(tg.api.sent) == 2
    for conv in (w.conv, other):
        with pytest.raises(SendBlocked):
            w.channel.send(conv, OutboundMessage(text="x", template_id="t"))


def test_start_on_an_opted_out_conversation_sends_nothing(tg):
    tg.web_start()
    token = tg.token()
    tg.world.say("STOP")
    tg.post(f"/start {token}")
    assert tg.api.calls == []


def test_reminder_and_operator_reply_use_the_telegram_chat(tg):
    w = tg.world
    tg.link()
    w.clock.at += timedelta(minutes=121)
    w.agent.on_timer(w.id, deadline=fakes.deadline(w.clock))
    assert "reminder" in tg.api.sent[-1][1].lower()
    w.agent.operator_message(w.id, "Our rider will call.")
    assert tg.api.sent[-1] == (CHAT, "Our rider will call.")
    tg.web_start()  # idempotent: still the same, telegram conversation
    before = len(tg.api.calls)
    tg.post(f"/start {tg.token()}", chat=9)  # HUMAN: moves the chat, sends nothing
    assert len(tg.api.calls) == before and w.store.telegram.chat_for(w.id) == 9


def test_web_conversations_do_not_use_telegram(tg):
    tg.web_start()
    tg.world.say("tomorrow evening")
    assert tg.api.calls == []


@pytest.mark.parametrize("said,expected", [
    (["tomorrow evening"], "Please confirm: we try"),
    (["tomorrow"], "Which time works"),
    (["evening"], "Which day works"),
    (["cancel it"], "Do you want to cancel"),
    (["Flat 7, Lotus Apartments, near City Mall, 400021"], "Please confirm your address"),
    (["near City Mall"], "Please send your full address"),
    (["tomorrow evening", "yes"], "Your re-attempt is booked"),
    (["I want to talk to a person"], "Our team has your request"),
])
def test_linking_later_says_where_things_stand(tg, said, expected):
    tg.web_start()
    for text in said:
        tg.world.say(text)
    state = tg.world.conv.state
    tg.post(f"/start {tg.token()}")
    assert len(tg.api.sent) == 1 and expected in tg.api.sent[0][1], tg.api.sent
    assert tg.world.conv.state is state


@pytest.mark.parametrize("failure", ["network", "refused"])
def test_delivery_failure_never_raises(tg, failure):
    tg.link()
    tg.api.fail = failure
    assert tg.sender.deliver(CHAT, "x") is False
    assert tg.sender.set_webhook("https://x.example" + telegram.WEBHOOK_PATH, SECRET) is False
    assert tg.post("tomorrow evening").status_code == 200
    assert tg.world.conv.state is State.AWAITING_CONFIRM
    out = [e for e in tg.world.store.timeline.for_shipment("t_1", "AWB1")
           if e.kind is TimelineKind.MESSAGE_OUT]
    assert out[-1].data["delivered"] is False and out[-2].data["delivered"] is True


def test_failed_turn_is_200_and_not_redelivered(tg):
    tg.link()

    def boom(*a, **kw):
        raise RuntimeError("x")

    tg.world.agent.handle_message = boom
    assert tg.post("hi", update_id=70).status_code == 200
    assert not tg.world.store.telegram.claim_update(70, now=tg.world.clock.now())


def test_flood_is_limited_but_stop_gets_through(tg):
    tg.link()
    for _ in range(25):
        tg.post("tomorrow")
    assert len(customer_texts(tg.world)) == 20
    tg.post("STOP")
    assert tg.world.conv.state is State.OPTED_OUT


def test_set_webhook_payload(tg):
    assert tg.sender.set_webhook("https://x.example" + telegram.WEBHOOK_PATH, SECRET)
    method, payload = tg.api.calls[-1]
    assert method == "setWebhook" and payload["secret_token"] == SECRET


def test_logs_hold_no_token_chat_id_or_text(tg, caplog):
    caplog.set_level(logging.DEBUG)
    tg.link()
    token = telegram_token_hash("x")
    tg.post(f"/start {token}")
    tg.post("blorp private words", chat=7)
    tg.sender.deliver(CHAT, "private words")
    tg.api.fail = "network"
    tg.post("tomorrow evening")
    tg.api.fail = "refused"
    tg.sender.deliver(CHAT, "private words")

    def boom(*a, **kw):
        raise RuntimeError(f"{TOKEN} {CHAT}")

    tg.world.agent.handle_message = boom
    tg.post("private words")
    messages = {r.getMessage() for r in caplog.records}
    assert {"telegram call failed", "telegram call refused", "telegram turn failed"} <= messages
    for record in caplog.records:
        if record.name.startswith("app") or "telegram" in record.getMessage():
            dumped = str(vars(record)) + record.getMessage()
            for secret in (TOKEN, str(CHAT), "private words", tg.world.id, token, "Test Person"):
                assert secret not in dumped, record.msg
        assert TOKEN not in str(vars(record)) + record.getMessage(), record.name


@pytest.mark.parametrize("deployed,webhook,code", [(True, "", 2), (False, "https://x/y", 2)])
def test_polling_refuses_deployments_and_a_set_webhook(tg, deployed, webhook, code):
    tg.app.state.settings.deployed = deployed
    tg.api.webhook = webhook
    assert telegram.main([], app=tg.app) == code
    assert not any(m in ("getUpdates", "deleteWebhook") for m, _ in tg.api.calls)


@pytest.mark.parametrize("argv,flag", [(["--delete-webhook"], False), ([], True)])
def test_polling_deletes_the_webhook_only_with_consent(tg, argv, flag):
    tg.app.state.settings.telegram_polling = flag
    tg.sender.get_updates = lambda offset: (_ for _ in ()).throw(KeyboardInterrupt)
    assert telegram.main(argv, app=tg.app) == 0
    assert [m for m, _ in tg.api.calls] == ["deleteWebhook", "getWebhookInfo"]


def test_polling_handles_updates_and_advances_the_offset(tg):
    tg.link()
    batches = [[{"update_id": 500, "message": {"chat": {"id": CHAT, "type": "private"},
                                               "text": "tomorrow evening"}}]]
    offsets = []

    def get_updates(offset):
        offsets.append(offset)
        if not batches:
            raise KeyboardInterrupt
        return batches.pop()

    tg.sender.get_updates = get_updates
    assert telegram.main([], app=tg.app) == 0
    assert offsets == [None, 501] and tg.world.conv.state is State.AWAITING_CONFIRM
