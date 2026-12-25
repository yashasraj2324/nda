"""The tick and webhook endpoints: secrets and defensive parsing."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.config import Settings
from app.contracts import TickReport
from app.ingest.router import router


class Ingest:
    def __init__(self):
        self.ticks, self.payloads = 0, []

    def tick(self, *, deadline):
        self.ticks += 1
        return TickReport(ndrs_new=2)

    def on_webhook(self, payload, *, deadline):
        self.payloads.append(payload)


def client_for(**settings):
    app, ingest = FastAPI(), Ingest()
    app.state.container = SimpleNamespace(
        settings=Settings(**settings), ingest=ingest, deadline=lambda seconds: None)
    app.include_router(router)
    return TestClient(app), ingest


@pytest.mark.parametrize("method", ["get", "post"])
def test_tick_needs_the_cron_secret(method):
    client, ingest = client_for(cron_secret=SecretStr("cron-secret"))
    call = getattr(client, method)
    assert call("/api/internal/tick").status_code == 401
    assert call("/api/internal/tick", headers={"Authorization": "Bearer no"}).status_code == 401
    assert ingest.ticks == 0
    ok = call("/api/internal/tick", headers={"Authorization": "Bearer cron-secret"})
    assert ok.json()["ndrs_new"] == 2 and ingest.ticks == 1


def test_tick_and_webhook_are_off_without_secrets():
    client, ingest = client_for()
    assert client.get("/api/internal/tick",
                      headers={"Authorization": "Bearer "}).status_code == 503
    assert client.post("/api/tms/webhook/x", json={}).status_code == 404
    assert ingest.ticks == 0 and ingest.payloads == []


def test_webhook():
    client, ingest = client_for(webhook_secret=SecretStr("hook-secret"))
    assert client.post("/api/tms/webhook/wrong", json={"awb": "A"}).status_code == 404
    url = "/api/tms/webhook/hook-secret"
    for body in (b"not json", b'"text"', b"", b"[" * 50000):
        assert client.post(url, content=body).status_code == 200
    assert ingest.payloads == []
    assert client.post(url, content=b"x" * 70000).status_code == 413
    client.post(url, json={"awb": "AWB00001"})
    client.post(url, json=[{"awb": "AWB00002"}])
    assert ingest.payloads == [{"awb": "AWB00001"}, {"items": [{"awb": "AWB00002"}]}]
