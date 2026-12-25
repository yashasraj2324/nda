"""The console through the real app (auth middleware, SQLite store), with a fake
agent and writeback."""

import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.contracts import (
    IST, Channel, Conversation, Event, HandoffReason, InvalidTransition, Message, NdrEvent,
    OutboundMessage, OutboxStatus, PincodeInfo, SendBlocked, Sender, State, TimelineEvent,
    TimelineKind, TurnResult, WritebackResult, next_state, telegram_token_hash,
)

AUTH = ("ops", "pa55-word")
TENANT_KEY = "console-test-key-123456"
PHONE = "9876543210"
NOW = datetime(2026, 12, 24, 10, 0, tzinfo=IST).astimezone(timezone.utc)  # a Thursday


class Clock:
    def now(self):
        return NOW


class FakeAgent:
    def __init__(self, store):
        self.store, self.sent, self.raises = store, [], None

    def _move(self, conversation_id, event):
        if self.raises:
            raise self.raises
        conv = self.store.conversations.get(conversation_id)
        conv.state = next_state(conv.state, event)
        self.store.conversations.save(conv)

    def take_over(self, conversation_id):
        self._move(conversation_id, Event.TAKEOVER)

    def release(self, conversation_id):
        self._move(conversation_id, Event.RELEASE)

    def operator_message(self, conversation_id, text):
        if self.raises:
            raise self.raises
        self.sent.append(text)
        return TurnResult(conversation_id=conversation_id, state=State.HUMAN,
                          messages=[OutboundMessage(text=text, template_id=None)])


class FakeWriteback:
    def __init__(self):
        self.intents, self.status, self.code, self.raises = [], OutboxStatus.CONFIRMED, None, None

    def submit(self, intent, *, deadline):
        self.intents.append(intent)
        if self.raises:
            raise self.raises
        return WritebackResult(status=self.status, entry_id="e1", error_code=self.code)


class FakeTms:
    serviceable = True

    def for_tenant(self, tenant_id):
        return self

    def check_pincode(self, pincode, **kw):
        return PincodeInfo(pincode=pincode, valid=True, serviceable=self.serviceable)


@pytest.fixture(scope="module")
def main(tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        db = tmp_path_factory.mktemp("import") / "a.db"
        mp.setenv("DATABASE_URL", f"sqlite:///{db.as_posix()}")
        mp.setenv("APP_SECRET_KEY", "test-secret")
        import app.main

        yield app.main


class Env:
    def __init__(self, main, tmp_path, **extra):
        from app.config import load_settings

        settings = load_settings(
            {"DATABASE_URL": f"sqlite:///{(tmp_path / 'c.db').as_posix()}",
             "APP_SECRET_KEY": "s3cret-value", "CONSOLE_PASSWORD": AUTH[1],
             "TMS_API_KEY": TENANT_KEY, **extra}, env_file=None)
        self.app = main.create_app(settings, Clock())
        self.c = self.app.state.container
        self.real_agent = self.c.agent
        self.c.agent = self.agent = FakeAgent(self.c.store)
        self.c.writeback = self.writeback = FakeWriteback()
        self.c.tms = self.tms = FakeTms()
        self.tenant = self.c.default_tenant_id
        self.client = TestClient(self.app)
        self.client.auth = AUTH

    def add(self, awb, *, tenant=None, state=State.AWAITING_REPLY, brand="Wakefit",
            reason="CUSTOMER_NOT_REACHABLE", needs_ops=None, contacted=True, replied=False,
            phone=PHONE, name="Asha Rao", language="en"):
        tenant = tenant or self.tenant
        ndr = NdrEvent(ndr_id="NDR-" + awb, awb=awb, brand=brand, reason_code=reason,
                       attempted_at=NOW - timedelta(hours=2), payment_mode="COD",
                       customer={"name": name, "phone": phone},
                       address={"line1": "1 Test Street", "city": "Testville", "pincode": "400001"})
        self.c.store.ndrs.upsert(tenant, ndr)
        return self.c.store.conversations.create(Conversation(
            id=uuid.uuid4().hex, tenant_id=tenant, ndr_id=ndr.ndr_id, awb=awb, brand=brand,
            reason_code=reason, channel=Channel.WEB, state=state, needs_ops=needs_ops,
            language=language, contacted_at=NOW - timedelta(hours=1) if contacted else None,
            replied_at=NOW if replied else None, created_at=NOW, updated_at=NOW))

    def event(self, conv, kind, data, at=NOW):
        self.c.store.timeline.append(TimelineEvent(
            id=uuid.uuid4().hex, tenant_id=conv.tenant_id, awb=conv.awb, ndr_id=conv.ndr_id,
            conversation_id=conv.id, kind=kind, data=data, at=at))

    def say(self, conv, text, sender=Sender.CUSTOMER):
        self.c.store.conversations.add_message(Message(
            id=uuid.uuid4().hex, conversation_id=conv.id, sender=sender, text=text, at=NOW))

    def post(self, conv, route, /, **data):
        return self.client.post(f"/console/c/{conv.id}/{route}", data=data,
                                follow_redirects=False)

    def get(self, path="/console", **params):
        response = self.client.get(path, params=params)
        assert response.status_code == 200
        return response.text


@pytest.fixture
def env(main, tmp_path):
    return Env(main, tmp_path)


def rows(html):
    """The awbs listed."""
    import re

    return set(re.findall(r'href="/console/c/[0-9a-f]+">([^<]+)</a>', html))


# -- access -------------------------------------------------------------------
def test_unauthenticated_requests_are_refused(env):
    conv = env.add("AWB1")
    env.client.auth = None
    for path in ("/console", "/console/metrics", "/console/app.js", f"/console/c/{conv.id}"):
        response = env.client.get(path)
        assert response.status_code == 401
        assert "Asha" not in response.text
    for action in ("takeover", "release", "message", "outcome"):
        assert env.post(conv, action, text="hi").status_code == 401
    assert env.client.get("/console", auth=("ops", "wrong")).status_code == 401
    assert env.c.store.conversations.get(conv.id).state is State.AWAITING_REPLY


def test_cross_origin_post_is_refused(env):
    conv = env.add("AWB1")
    response = env.client.post(f"/console/c/{conv.id}/takeover",
                               headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    assert env.c.store.conversations.get(conv.id).state is State.AWAITING_REPLY


def test_unknown_conversation(env):
    assert env.client.get("/console/c/nope").status_code == 404
    assert env.client.post("/console/c/nope/takeover").status_code == 404


def browser_origin(page):
    """The Origin header a browser sends on a same-origin form POST from this page:
    under `Referrer-Policy: no-referrer` it is the literal "null" (Fetch standard)."""
    policy = page.headers.get("referrer-policy", "")
    return "null" if policy == "no-referrer" else "http://testserver"


def test_form_posts_work_with_a_browser_origin_header(env):
    conv = env.add("A1")
    for route, data in (("takeover", {}), ("message", {"text": "hello"}),
                        ("outcome", {"action": "payment-mode"}), ("release", {})):
        page = env.client.get(f"/console/c/{conv.id}")
        assert page.headers["referrer-policy"] == "same-origin"
        response = env.client.post(f"/console/c/{conv.id}/{route}", data=data,
                                   headers={"Origin": browser_origin(page)},
                                   follow_redirects=False)
        assert response.status_code == 303, route
    assert env.client.post(f"/console/c/{conv.id}/takeover",
                           headers={"Origin": "null"}).status_code == 403


# -- escaping and PII ---------------------------------------------------------
def test_customer_text_is_escaped_and_phone_numbers_masked(env):
    evil = "<script>alert(1)</script>"
    conv = env.add("AWB1", brand='"><img src=x onerror=alert(2)>', name=evil)
    env.say(conv, evil + " call me on +91 98765-43210 or 9123456789")
    env.event(conv, TimelineKind.STATE_CHANGED, {"from": evil, "to": "x"})
    for path in ("/console", f"/console/c/{conv.id}"):
        response = env.client.get(path)
        html = response.text
        assert "<script>alert" not in html and "<img src=x" not in html
        assert PHONE not in html and "98765-43210" not in html and "9123456789" not in html
        assert response.headers["cache-control"] == "no-store"
        assert "default-src 'none'" in response.headers["content-security-policy"]
    html = env.get(f"/console/c/{conv.id}")
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert "number ending 6789" in html and "ending 3210" in html
    env.say(conv, "</textarea><script>x()</script>")
    env.agent.take_over(conv.id)
    env.agent.raises = SendBlocked()
    response = env.post(conv, "message", text="</textarea><script>y()</script>")
    assert response.status_code == 409 and "<script>y()" not in response.text


def test_tenant_key_is_never_shown(env):
    conv = env.add("AWB1")
    for path in ("/console", "/console/metrics", f"/console/c/{conv.id}"):
        assert TENANT_KEY not in env.get(path)


# -- list ---------------------------------------------------------------------
def test_filters(env):
    env.add("A1", brand="Wakefit", reason="ADDRESS_ISSUE", language="hi")
    env.add("A2", brand="Mamaearth", state=State.HANDED_TO_OPS, needs_ops=HandoffReason.NO_REPLY)
    env.add("A3", state=State.PENDING_TMS, needs_ops=HandoffReason.TMS_UNKNOWN)
    env.add("A4", state=State.OPTED_OUT)
    assert rows(env.get()) == {"A1", "A2", "A3", "A4"}
    assert rows(env.get(brand="Mamaearth")) == {"A2"}
    assert rows(env.get(reason="ADDRESS_ISSUE")) == {"A1"}
    assert rows(env.get(language="hi")) == {"A1"}
    assert rows(env.get(state="pending_tms")) == {"A3"}
    assert rows(env.get(attention="any")) == {"A2", "A3"}
    assert rows(env.get(attention="no_reply")) == {"A2"}
    assert rows(env.get(attention="unknown_write")) == {"A3"}
    assert rows(env.get(attention="opted_out")) == {"A4"}
    assert rows(env.get(brand="Wakefit", attention="any")) == {"A3"}
    html = env.get()
    for text in ("Need attention: 2", "Unconfirmed TMS writes: 1", "No-reply handoffs: 1",
                 "Opted out: 1"):
        assert text in html


def test_unconfirmed_write_is_surfaced_without_a_flag(env):
    conv = env.add("A1", state=State.RESOLVED)
    env.event(conv, TimelineKind.WRITE_UNKNOWN, {"action": "reattempt"})
    assert rows(env.get(attention="unknown_write")) == {"A1"}
    assert "NOT confirmed" in env.get(f"/console/c/{conv.id}")


def test_other_tenants_are_reachable(env):
    other = env.c.store.tenants.register(__import__("pydantic").SecretStr("eval-key-999999"))
    env.add("MINE")
    env.add("EVAL", tenant=other)
    assert rows(env.get()) == {"MINE"}
    assert other in env.get()
    assert rows(env.get(tenant=other)) == {"EVAL"}
    assert rows(env.get(tenant="'; DROP")) == {"MINE"}


def test_pagination(env):
    for n in range(55):
        env.add(f"P{n:03d}")
    assert len(rows(env.get())) == 50
    assert len(rows(env.get(page=2))) == 5


# -- takeover -----------------------------------------------------------------
def test_takeover_send_and_release(env):
    conv = env.add("A1")
    assert "Take over" in env.get(f"/console/c/{conv.id}")
    assert env.post(conv, "message", text="hello").status_code == 409  # not taken over
    assert env.post(conv, "takeover").status_code == 303
    assert "Hand back" in env.get(f"/console/c/{conv.id}")
    assert env.post(conv, "message", text="  hello  ").status_code == 303
    assert env.agent.sent == ["hello"]
    assert env.post(conv, "message", text="   ").status_code == 400
    assert env.post(conv, "message", text="x" * 1001).status_code == 400
    assert env.post(conv, "release").status_code == 303
    assert env.c.store.conversations.get(conv.id).state is State.HANDED_TO_OPS


@pytest.mark.parametrize("error,status", [
    (InvalidTransition("x"), 409), (NotImplementedError(), 503), (LookupError(), 404),
    (RuntimeError("9876543210 secret text"), 500),
])
def test_takeover_errors(env, caplog, error, status):
    conv = env.add("A1")
    env.agent.raises = error
    with caplog.at_level(logging.ERROR, logger="app.console"):
        response = env.post(conv, "takeover")
    assert response.status_code == status
    assert "secret text" not in response.text and "secret text" not in caplog.text


def test_opted_out_customer_cannot_be_messaged(env):
    gone = env.add("A1", state=State.OPTED_OUT)
    html = env.get(f"/console/c/{gone.id}")
    assert "Nothing can be sent" in html and "<textarea" not in html and "Take over" not in html
    # opted out on another shipment while an operator holds this one
    held = env.add("A2", state=State.HUMAN)
    env.c.store.opt_outs.add(env.tenant, PHONE, awb="A1", at=NOW)
    assert "<textarea" not in env.get(f"/console/c/{held.id}")
    assert env.post(held, "message", text="hello").status_code == 409
    assert env.post(held, "outcome", action="rto", rto_reason="customer_refused").status_code == 409
    assert env.agent.sent == [] and env.writeback.intents == []


def test_blocked_send_keeps_the_text(env):
    conv = env.add("A1", state=State.HUMAN)
    env.agent.raises = SendBlocked()
    response = env.post(conv, "message", text="you get a discount")
    assert response.status_code == 409
    assert "Not sent" in response.text and "you get a discount" in response.text


# -- chat link ----------------------------------------------------------------
def test_chat_link_is_shown_and_its_id_stays_out_of_logs(env, caplog):
    conv = env.add("A1")
    env.agent.raises = RuntimeError("boom")
    with caplog.at_level(logging.DEBUG, logger="app"):
        html = env.get(f"/console/c/{conv.id}")
        assert env.post(conv, "takeover").status_code == 500
    assert (f'<a href="/chat/{conv.id}" target="_blank" rel="noopener noreferrer">'
            in html)
    assert env.client.get(f"/chat/{conv.id}").status_code == 200
    ours = [r for r in caplog.records if r.name in ("app", "app.console")]
    assert ours and all(conv.id not in str(vars(r)) for r in ours)


# -- the real agent -----------------------------------------------------------
def test_real_agent_takeover_message_and_release(env):
    env.c.agent = env.real_agent
    conv = env.add("A1")
    state = lambda: env.c.store.conversations.get(conv.id).state
    assert env.post(conv, "takeover").status_code == 303
    assert state() is State.HUMAN
    assert env.post(conv, "message", text="This is the delivery desk").status_code == 303
    sent = env.c.store.conversations.messages(conv.id)
    assert [(m.sender, m.text) for m in sent] == [(Sender.OPERATOR, "This is the delivery desk")]
    chat = env.client.get(f"/chat/{conv.id}/messages").json()["messages"]
    assert [m["text"] for m in chat] == ["This is the delivery desk"]
    blocked = env.post(conv, "message", text="We will give you a full refund")
    assert blocked.status_code == 409 and "Not sent" in blocked.text
    assert len(env.c.store.conversations.messages(conv.id)) == 1
    # the agent stays silent while a person holds the conversation
    env.client.post(f"/chat/{conv.id}/messages", json={"text": "tomorrow", "client_msg_id": "m1"})
    assert [m.sender for m in env.c.store.conversations.messages(conv.id)] == [
        Sender.OPERATOR, Sender.CUSTOMER]
    assert env.post(conv, "release").status_code == 303
    assert state() is State.HANDED_TO_OPS
    assert "operator action" in env.get(f"/console/c/{conv.id}")


def test_real_agent_refuses_an_opted_out_customer(env):
    env.c.agent = env.real_agent
    conv = env.add("A1", state=State.HUMAN)
    env.c.store.opt_outs.add(env.tenant, PHONE, awb="A1", at=NOW)
    assert env.post(conv, "message", text="hello").status_code == 409
    assert env.c.store.conversations.messages(conv.id) == []


# -- telegram -----------------------------------------------------------------
def telegram_on(env, username="@dellivery_bot"):
    from pydantic import SecretStr

    for name, value in (("telegram_bot_token", SecretStr("1:token")),
                        ("telegram_webhook_secret", SecretStr("s3cret")),
                        ("telegram_bot_username", username)):
        object.__setattr__(env.c.settings, name, value)


def test_channel_is_shown_and_filtered(env):
    env.add("A1")
    conv = env.add("A2")
    conv = env.c.store.conversations.get(conv.id)
    conv.channel = Channel.TELEGRAM
    env.c.store.conversations.save(conv)
    assert rows(env.get(channel="telegram")) == {"A2"}
    assert rows(env.get(channel="web")) == {"A1"}
    assert "<b>Channel:</b> telegram" in env.get(f"/console/c/{conv.id}")


def test_telegram_link_is_shown_once_and_never_logged(env, caplog):
    telegram_on(env)
    conv = env.add("A1")
    page = env.get(f"/console/c/{conv.id}")
    assert "telegram-link" in page and "t.me" not in page
    assert env.client.get(f"/console/c/{conv.id}/telegram-link").status_code == 405
    with caplog.at_level(logging.DEBUG):
        response = env.post(conv, "telegram-link")
    assert response.status_code == 200
    url = re.search(r'value="(https://t\.me/dellivery_bot\?start=[\w-]+)"', response.text)[1]
    token = url.split("=", 1)[1]
    assert f'data-refresh="/console/c/{conv.id}"' in response.text
    assert token not in caplog.text and all(token not in str(vars(r)) for r in caplog.records)
    assert token not in env.get(f"/console/c/{conv.id}")  # gone, timeline included
    # the real store holds a hash that the link's token redeems
    assert env.c.store.telegram.redeem(telegram_token_hash(token), 42, now=NOW) == conv.id
    env.client.auth = None
    assert env.post(conv, "telegram-link").status_code == 401


def test_telegram_link_refused(env):
    conv = env.add("A1")
    assert "telegram-link" not in env.get(f"/console/c/{conv.id}")
    assert env.post(conv, "telegram-link").status_code == 409  # not configured
    telegram_on(env, username="")
    assert "telegram-link" not in env.get(f"/console/c/{conv.id}")
    assert env.post(conv, "telegram-link").status_code == 409
    telegram_on(env)
    gone = env.add("A2", state=State.OPTED_OUT)
    assert "telegram-link" not in env.get(f"/console/c/{gone.id}")
    response = env.post(gone, "telegram-link")
    assert response.status_code == 409 and "t.me" not in response.text


# -- desk outcomes ------------------------------------------------------------
def test_outcome_goes_through_the_writeback(env):
    conv = env.add("A1", state=State.HUMAN)
    response = env.post(conv, "outcome", action="reattempt", when="2026-12-25 morning")
    assert response.headers["location"].endswith("notice=confirmed")
    intent = env.writeback.intents[0]
    assert (intent.action.value, intent.awb, intent.tenant_id) == ("reattempt", "A1", env.tenant)
    assert env.post(conv, "outcome", action="address", line1="2 New Road", landmark="Temple",
                    city="Pune", pincode="411001").status_code == 303
    assert env.post(conv, "outcome", action="payment-mode").status_code == 303
    assert env.post(conv, "outcome", action="rto", rto_reason="customer_refused").status_code == 303
    assert [i.action.value for i in env.writeback.intents] == [
        "reattempt", "address", "payment-mode", "rto"]


@pytest.mark.parametrize("form", [
    {"action": "reattempt", "when": "2026-12-27 morning"},  # Sunday
    {"action": "reattempt", "when": "2026-12-30 morning"},  # too far
    {"action": "reattempt", "when": "garbage"},
    {"action": "address", "line1": "x", "landmark": "", "city": "c", "pincode": "411001"},
    {"action": "address", "line1": "x", "landmark": "y", "city": "c", "pincode": "12"},
    {"action": "rto", "rto_reason": "free text"},
    {"action": "opt-out"},
])
def test_bad_outcomes_write_nothing(env, form):
    conv = env.add("A1", state=State.HUMAN)
    assert env.post(conv, "outcome", **form).status_code == 400
    assert env.writeback.intents == []


def test_unserviceable_pincode_writes_nothing(env):
    conv = env.add("A1", state=State.HUMAN)
    env.tms.serviceable = False
    assert env.post(conv, "outcome", action="address", line1="x", landmark="y", city="c",
                    pincode="999999").status_code == 400
    assert env.writeback.intents == []


def test_outcome_needs_takeover(env):
    conv = env.add("A1")
    assert env.post(conv, "outcome", action="payment-mode").status_code == 409
    assert env.writeback.intents == []


def test_unknown_and_refused_writes_are_not_reported_as_done(env):
    conv = env.add("A1", state=State.HUMAN)
    env.writeback.status = OutboxStatus.UNKNOWN
    response = env.post(conv, "outcome", action="payment-mode")
    assert response.headers["location"].endswith("notice=unconfirmed")
    assert "NOT confirmed by the TMS" in env.get(f"/console/c/{conv.id}", notice="unconfirmed")
    env.writeback.status, env.writeback.code = OutboxStatus.REJECTED, "ALREADY_SCHEDULED"
    response = env.post(conv, "outcome", action="payment-mode")
    assert response.status_code == 409 and "already scheduled" in response.text
    env.writeback.raises = RuntimeError("boom")
    assert env.post(conv, "outcome", action="payment-mode").status_code == 502


# -- metrics ------------------------------------------------------------------
def confirmed(env, conv, action, hours_ago):
    env.event(conv, TimelineKind.WRITE_CONFIRMED, {"action": action, "entry_id": uuid.uuid4().hex},
              at=NOW - timedelta(hours=hours_ago))


def test_metrics_match_a_hand_count(env):
    from app.console.data import metrics

    # 5 ingested, 4 contacted, 3 replied. A1 re-attempt (1 h after the NDR), A2 RTO (2 h),
    # A3 address then RTO (resolved, not rescued; first outcome at 2 h). A4 nothing.
    a1 = env.add("A1", replied=True)
    a2 = env.add("A2", replied=True)
    a3 = env.add("A3", replied=True)
    env.add("A4")
    env.c.store.ndrs.upsert(env.tenant, env.c.store.ndrs.get(env.tenant, "NDR-A1").model_copy(
        update={"ndr_id": "NDR-A5", "awb": "A5"}))
    confirmed(env, a1, "reattempt", 1)
    confirmed(env, a2, "rto", 0)
    confirmed(env, a3, "address", 0)
    confirmed(env, a3, "rto", 0)
    values = {name: value for name, value, _ in metrics(env.c.store, env.tenant)["rows"]}
    assert values["Contacted"] == "80.0% (4 of 5)"
    assert values["Replied"] == "75.0% (3 of 4)"
    assert values["Resolved"] == "75.0% (3 of 4)"
    assert values["Rescued (scheduled) %"] == "25.0% (1 of 4)"
    assert values["Rescued (delivered) %"] == "not measured"
    assert values["Median time to resolve"] == "2 h 0 min"
    assert values["Still unresolved"] == "40.0% (2 of 5)"
    assert values["Median time to first contact"] == "1 h 0 min"
    assert values["LLM cost per rescue"] == "n/a: no LLM calls recorded"
    html = env.get("/console/metrics")
    assert "Scheduled is not delivered" in html and "median(first TMS-confirmed" in html


def test_llm_cost_per_rescue(env, monkeypatch):
    from app.console.data import metrics

    conv = env.add("A1")
    confirmed(env, conv, "reattempt", 1)
    env.event(conv, TimelineKind.LLM_CALL, {"tokens_in": 1000, "tokens_out": 500})
    monkeypatch.delenv("LLM_INR_PER_1M_INPUT_TOKENS", raising=False)
    cost = lambda: metrics(env.c.store, env.tenant)["rows"][-1][1]
    assert cost() == "price not configured; 1500 tokens per rescue"
    monkeypatch.setenv("LLM_INR_PER_1M_INPUT_TOKENS", "10")
    monkeypatch.setenv("LLM_INR_PER_1M_OUTPUT_TOKENS", "20")
    assert cost() == "Rs 0.0200"


def test_empty_database(env):
    assert "Nothing matches" in env.get()
    assert "n/a" in env.get("/console/metrics")
