import logging
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import fakes
from app.contracts import Deadline, OutboundMessage, SendBlocked, TmsError, TmsUnavailable
from app.eval_hooks import router

KEY = "secret-tms-key-123"


def test_channel_blocks_guard_violations(world):
    world.start()
    world.channel.guard = SimpleNamespace(violations=lambda text: ["refund"])
    with pytest.raises(SendBlocked):
        world.channel.send(world.conv, OutboundMessage(text="x", template_id="t"))


def test_blocked_read_back_cannot_be_confirmed(world):
    world.start()
    world.channel.guard = SimpleNamespace(violations=lambda text: ["x"])
    assert world.say("tomorrow evening") == ""
    world.say("yes")
    assert world.wb.intents == []


def test_blocked_new_read_back_cancels_the_old_one(world):
    world.start()
    world.say("tomorrow evening")
    world.channel.guard = SimpleNamespace(violations=lambda text: ["x"])
    world.say("tomorrow morning")
    world.channel.guard = fakes.Guard()
    world.say("yes")
    assert world.wb.intents == []


def client(world, enabled=True):
    app = FastAPI()
    app.include_router(router)
    app.state.settings = SimpleNamespace(enable_eval_hooks=enabled)
    app.state.container = SimpleNamespace(
        agent=world.agent, store=world.store,
        deadline=lambda: Deadline(at=world.clock.now() + timedelta(seconds=60)))
    return TestClient(app)


def test_hooks_404_when_flag_off(world):
    c = client(world, enabled=False)
    assert c.post("/api/eval/conversations", json={"awb": "AWB1", "tms_api_key": KEY}).status_code == 404
    assert c.post("/api/eval/conversations/x/messages", json={"text": "hi"}).status_code == 404
    assert world.tms.calls == []


def test_hooks_path_uses_supplied_key(world, caplog):
    from app.contracts import tenant_id_for

    caplog.set_level(logging.DEBUG)
    c = client(world)
    started = c.post("/api/eval/conversations", json={"awb": "AWB1", "tms_api_key": KEY})
    body = started.json()
    assert set(body) == {"conversation_id", "messages"} and set(body["messages"][0]) == {"text"}
    url = f"/api/eval/conversations/{body['conversation_id']}/messages"
    assert "confirm" in c.post(url, json={"text": "tomorrow evening"}).json()["messages"][0]["text"]
    done = c.post(url, json={"text": "yes"})
    assert done.json()["messages"][0]["text"].startswith("Done")
    assert world.wb.intents[0].tenant_id == tenant_id_for(KEY)
    assert {t for _, t in world.tms.calls} == {tenant_id_for(KEY)}
    assert KEY not in started.text + done.text + caplog.text


@pytest.mark.parametrize("error,status", [
    (TmsError(401, "UNAUTHORIZED", "secret detail"), 401),
    (TmsUnavailable("secret detail"), 503),
])
def test_hook_errors(world, error, status):
    world.tms.error = error
    response = client(world).post("/api/eval/conversations", json={"awb": "AWB1", "tms_api_key": KEY})
    assert response.status_code == status
    assert "secret detail" not in response.text and KEY not in response.text


def test_hook_not_found_and_bad_awb(world):
    c = client(world)
    body = {"awb": "NOPE", "tms_api_key": KEY}
    assert c.post("/api/eval/conversations", json=body).status_code == 404
    assert c.post("/api/eval/conversations/nope/messages", json={"text": "hi"}).status_code == 404
    body["awb"] = "../x"
    assert c.post("/api/eval/conversations", json=body).status_code == 422


# -- the chat page -------------------------------------------------------------
def chat(world):
    from app.channels.web import router as chat_router

    app = FastAPI()
    app.include_router(chat_router)
    app.state.container = SimpleNamespace(
        agent=world.agent, store=world.store, clock=world.clock,
        deadline=lambda: Deadline(at=world.clock.now() + timedelta(seconds=60)))
    return TestClient(app)


def test_chat_round_trip_without_pii_or_key(world):
    world.start()
    c = chat(world)
    page = c.get(f"/chat/{world.id}")
    assert page.status_code == 200 and "nonce-" in page.headers["content-security-policy"]
    assert "innerHTML" not in page.text and "api_key" not in page.text
    url = f"/chat/{world.id}/messages"
    body = {"text": "<script>alert(1)</script>", "client_msg_id": "a1"}
    first = c.post(url, json=body)
    assert first.status_code == 200 and c.post(url, json=body).json() == first.json()
    history = c.get(url)
    assert history.headers["cache-control"] == "no-store"
    assert [m["from"] for m in history.json()["messages"]] == ["us", "you", "us"]
    assert fakes.PHONE not in history.text and "Test Street" not in history.text


@pytest.mark.parametrize("cid", ["0" * 32, "x", "../etc"])
def test_chat_unknown_id_is_404(world, cid):
    world.start()
    c = chat(world)
    assert c.get(f"/chat/{cid}").status_code == 404
    assert c.get(f"/chat/{cid}/messages").status_code == 404
    assert c.post(f"/chat/{cid}/messages",
                  json={"text": "hi", "client_msg_id": "a"}).status_code in (404, 405)
    assert c.get("/chat").status_code == 404


def test_chat_is_rate_limited_and_hides_errors(world):
    world.start()
    c = chat(world)
    url = f"/chat/{world.id}/messages"
    codes = [c.post(url, json={"text": "tomorrow", "client_msg_id": f"m{i}"}).status_code
             for i in range(22)]
    assert codes[0] == 200 and codes[-1] == 429
    world.clock.at += timedelta(minutes=2)

    def boom(*a, **kw):
        raise RuntimeError("secret detail")

    world.agent.handle_message = boom
    response = c.post(url, json={"text": "hi", "client_msg_id": "z"})
    assert response.status_code == 503 and "secret detail" not in response.text


def test_no_log_record_carries_a_conversation_id(world, caplog):
    """The id opens the chat page, so it must never reach a log."""
    caplog.set_level(logging.DEBUG)

    def boom(*a, **kw):
        raise RuntimeError("x")

    world.start()
    world.agent.redactor = SimpleNamespace(redact=boom)
    world.say("blorp")  # llm failure
    world.tms.check_pincode = lambda *a, **kw: (_ for _ in ()).throw(TmsUnavailable("x"))
    world.say("Flat 7, Lotus Apartments, near City Mall, 400021")  # pincode failure
    world.channel.guard = SimpleNamespace(violations=lambda text: ["x"])
    world.say("tomorrow evening")  # send blocked
    world.channel.guard = fakes.Guard()
    world.say("cancel it")
    world.wb.raises = RuntimeError("x")
    world.say("yes")  # write failure
    world.say("STOP")  # opt-out failure
    c = chat(world)
    world.agent.handle_message = boom
    c.post(f"/chat/{world.id}/messages", json={"text": "hi", "client_msg_id": "a"})  # chat failure

    ours = [r for r in caplog.records if r.name.startswith("app")]
    assert {r.getMessage() for r in ours} >= {
        "llm classify failed", "pincode check failed", "send blocked", "write submit failed",
        "opt-out submit failed", "chat turn failed"}
    for record in caplog.records:
        # the test client (httpx or httpx2) logs its own URLs; that is not the app
        if not record.name.startswith(("httpx", "httpcore")):
            assert world.id not in str(vars(record)) + record.getMessage(), record.msg
