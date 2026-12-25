"""Public endpoints of the assembled app, and what it logs while refusing."""

import io
import logging

import pytest
from fastapi.testclient import TestClient

ENV = {"APP_SECRET_KEY": "test-secret", "CONSOLE_PASSWORD": "console-pass-1",
       "WEBHOOK_SECRET": "hook-secret-123456", "CRON_SECRET": "cron-secret-123456",
       "TICK_INTERVAL_S": "0", "ENABLE_EVAL_HOOKS": "0"}


@pytest.fixture
def client(monkeypatch, tmp_path):
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'a.db').as_posix()}")
    for name in ("TMS_API_KEY", "NVIDIA_API_KEY"):
        monkeypatch.setenv(name, "")
    from app.config import load_settings
    from app.main import create_app

    app = create_app(load_settings(env_file=None))
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(next(h.formatter for h in logging.getLogger().handlers
                              if type(h.formatter).__name__ == "JsonFormatter"))
    logging.getLogger().addHandler(handler)
    yield TestClient(app), stream
    logging.getLogger().removeHandler(handler)


def test_eval_hooks_off(client):
    http, _ = client
    body = {"awb": "X1", "tms_api_key": "tms-key-SECRET-9"}
    assert http.post("/api/eval/conversations", json=body).status_code == 404
    assert http.post("/api/eval/conversations/abc/messages", json={"text": "hi"}).status_code == 404


def test_console_tick_and_webhook_need_their_secrets(client):
    http, logs = client
    for path in ("/console", "/console/", "/console/metrics", "/console/c/abc"):
        assert http.get(path).status_code == 401
        assert http.get(path, auth=("ops", "wrong")).status_code == 401
    assert http.post("/console/c/abc/message", data={"text": "x"}).status_code == 401
    assert http.post("/api/internal/tick").status_code == 401
    assert http.post("/api/tms/webhook/wrong", json={}).status_code == 404
    assert http.post("/api/tms/webhook/hook-secret-123456", content=b"not json").status_code == 200
    out = logs.getvalue()
    assert '"request"' in out
    for secret in ENV["CONSOLE_PASSWORD"], ENV["WEBHOOK_SECRET"], ENV["CRON_SECRET"]:
        assert secret not in out
