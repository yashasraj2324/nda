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
