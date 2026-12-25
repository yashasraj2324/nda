import json
import logging
import tomllib
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def main(tmp_path_factory):
    # Importing app.main builds the module-level app: point it at a temp database first.
    with pytest.MonkeyPatch.context() as mp:
        db = tmp_path_factory.mktemp("import") / "a.db"
        mp.setenv("DATABASE_URL", f"sqlite:///{db.as_posix()}")
        mp.setenv("APP_SECRET_KEY", "test-secret")
        import app.main

        yield app.main


def settings(tmp_path, **env):
    from app.config import load_settings

    base = {"DATABASE_URL": f"sqlite:///{(tmp_path / 'b.db').as_posix()}", "APP_SECRET_KEY": "s3cret-value"}
    return load_settings({**base, **env}, env_file=None)


def client(main, tmp_path, **env):
    return TestClient(main.create_app(settings(tmp_path, **env)))


def test_healthz(main, tmp_path):
    for path in ("/healthz", "/health"):
        response = client(main, tmp_path).get(path)
        assert response.status_code == 200
        assert response.json()["database"] == "ok"


def test_console_requires_password(main, tmp_path):
    assert client(main, tmp_path).get("/console").status_code == 503
    c = client(main, tmp_path, CONSOLE_PASSWORD="pa55-word")
    assert c.get("/console").status_code == 401
    assert c.get("/console/x", auth=("ops", "wrong")).status_code == 401
    assert c.get("/console/x", headers={"Authorization": "Basic !!!"}).status_code == 401
    assert c.get("/console/no-such-page", auth=("ops", "pa55-word")).status_code == 404
    cross = c.post("/console/x", auth=("ops", "pa55-word"), headers={"Origin": "https://evil.example"})
    assert cross.status_code == 403


def test_eval_hooks_off_by_default(main, tmp_path):
    assert client(main, tmp_path).post("/api/eval/conversations", json={}).status_code == 404


def test_default_tenant_registered(main, tmp_path):
    app = main.create_app(settings(tmp_path, TMS_API_KEY="abc-key-123456"))
    container = app.state.container
    assert container.store.tenants.api_key(container.default_tenant_id).get_secret_value() == "abc-key-123456"


def test_validation_errors_do_not_echo_input(main, tmp_path):
    from pydantic import BaseModel

    class Body(BaseModel):
        awb: str

    app = main.create_app(settings(tmp_path))

    @app.post("/echo")
    def echo(body: Body):
        return {}

    response = TestClient(app).post("/echo", json={"tms_api_key": "do-not-echo"})
    assert response.status_code == 422
    assert "do-not-echo" not in response.text


def test_unhandled_error_hides_message(main, tmp_path, capsys):
    app = main.create_app(settings(tmp_path))

    @app.get("/boom")
    def boom():
        raise ValueError("Ravi lives at 12 MG Road")

    response = TestClient(app).get("/boom")
    out = capsys.readouterr().out
    assert response.status_code == 500
    assert "MG Road" not in response.text + out
    assert '"exc_type": "ValueError"' in out


def test_logs_are_json_and_scrubbed(main):
    formatter = main.JsonFormatter(["s3cret-value"])
    record = logging.makeLogRecord({
        "msg": "call %s key %s", "args": ("+91 98765 43210", "s3cret-value"),
        "pin": 560001, "note": "pin 560 001, Bearer abcdefgh12345678",
        "path": "/api/tms/webhook/hook-secret", "duration_ms": 42,
    })
    line = formatter.format(record)
    for leaked in ("98765", "s3cret-value", "560001", "560 001", "abcdefgh", "hook-secret"):
        assert leaked not in line
    assert json.loads(line)["duration_ms"] == 42


def test_deployment_needs_secret_and_absolute_database_path():
    from app.config import ConfigError, load_settings

    good = {"FLY_APP_NAME": "x", "DATABASE_URL": "sqlite:////data/app.db", "APP_SECRET_KEY": "k"}
    assert load_settings(good, env_file=None).deployed
    for bad in ({"DATABASE_URL": ""}, {"DATABASE_URL": "sqlite:///./local.db"}, {"APP_SECRET_KEY": ""}):
        with pytest.raises(ConfigError):
            load_settings({**good, **bad}, env_file=None)


def test_env_file_is_overridden_by_environment(tmp_path):
    from app.config import load_settings

    env = tmp_path / ".env"
    env.write_text('NVIDIA_MODEL="from-file"\nTICK_BUDGET_S=11 # note\nCRON_SECRET=\n', encoding="utf-8")
    s = load_settings({"NVIDIA_MODEL": "from-env"}, env_file=env)
    assert (s.nvidia_model, s.tick_budget_s, s.cron_secret) == ("from-env", 11, None)
    assert (s.reminder_after_minutes, s.handoff_after_minutes) == (120, 120)


def test_missing_module_is_not_confused_with_broken_one(main, tmp_path, monkeypatch):
    assert main.load_optional("app.nothing_here.service", "X") is None
    (tmp_path / "broken_part.py").write_text("import not_a_real_dependency\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    with pytest.raises(ModuleNotFoundError):
        main.load_optional("broken_part", "X")


def test_dependency_lists_match():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    listed = [l for l in (ROOT / "requirements.txt").read_text().split() if l]
    assert sorted(project) == sorted(listed)


def test_secrets_and_data_are_ignored():
    for name in (".gitignore", ".dockerignore"):
        lines = (ROOT / name).read_text().split()
        assert "data/" in lines and ".env" in lines, name


def test_storage_marker_survives_restart(main, tmp_path):
    first = client(main, tmp_path).get("/healthz").json()["storage_created_at"]
    assert first and client(main, tmp_path).get("/healthz").json()["storage_created_at"] == first


def test_ticker_runs_and_survives_a_failing_tick(main, tmp_path):
    import threading

    from app.contracts import TickReport

    app = main.create_app(settings(tmp_path, TICK_INTERVAL_S="1"))
    ticker = app.state.ticker
    ran = threading.Semaphore(0)

    class FakeIngest:
        calls = 0

        def tick(self, *, deadline):
            self.calls += 1
            ran.release()
            if self.calls == 1:
                raise RuntimeError("boom")
            return TickReport()

    app.state.container.ingest = FakeIngest()
    ticker.status, ticker.interval = "idle", 0.01
    with TestClient(app):
        assert ran.acquire(timeout=5) and ran.acquire(timeout=5)
    assert not ticker._thread.is_alive()
    assert ticker.status == "ok"


def test_ticker_is_off_by_default(main, tmp_path):
    assert client(main, tmp_path).get("/healthz").json()["tick"]["status"] == "off"


def test_railway_config_keeps_one_instance_awake():
    deploy = json.loads((ROOT / "railway.json").read_text())["deploy"]
    assert deploy["numReplicas"] == 1 and deploy["sleepApplication"] is False
    assert deploy["healthcheckPath"] == "/healthz"
    assert "sqlite:////data/app.db" in (ROOT / "Dockerfile").read_text()
