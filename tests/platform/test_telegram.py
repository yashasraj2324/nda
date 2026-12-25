"""Telegram: storage, settings and log masking. The Telegram API is never called."""

import logging
import threading
from datetime import datetime, timedelta, timezone

import pytest

from app import contracts as c
from app.db import open_store

NOW = datetime(2026, 12, 25, 10, 0, tzinfo=timezone.utc)
HOUR = timedelta(hours=1)
CHAT, OTHER_CHAT = 7_123_456_789, 42
H1, H2, H3 = (c.telegram_token_hash(t) for t in ("one", "two", "three"))


@pytest.fixture
def url(tmp_path):
    return f"sqlite:///{(tmp_path / 't.db').as_posix()}"


@pytest.fixture
def repo(url):
    store = open_store(url, "test-secret")
    yield store.telegram
    store.close()


def link(repo, token_hash, conversation_id, now=NOW):
    repo.add_link(token_hash, conversation_id, expires_at=now + HOUR, now=now)


def test_redeem_is_single_use_and_expires(repo):
    link(repo, H1, "conv-a")
    assert repo.redeem(H2, CHAT, now=NOW) is None  # unknown
    assert repo.redeem(H1, CHAT, now=NOW + HOUR) is None  # expires_at is exclusive
    assert repo.chat_for("conv-a") is None and repo.conversation_for(CHAT) is None
    assert repo.redeem(H1, CHAT, now=NOW) == "conv-a"
    assert repo.redeem(H1, CHAT, now=NOW) is None
    assert repo.redeem(H1, OTHER_CHAT, now=NOW) is None
    assert (repo.chat_for("conv-a"), repo.conversation_for(CHAT)) == (CHAT, "conv-a")


def test_new_link_revokes_the_earlier_unused_one(repo):
    link(repo, H1, "conv-a")
    link(repo, H3, "conv-b")
    link(repo, H2, "conv-a")
    assert repo.redeem(H1, CHAT, now=NOW) is None
    assert repo.redeem(H2, CHAT, now=NOW) == "conv-a"
    assert repo.redeem(H3, OTHER_CHAT, now=NOW) == "conv-b"


def test_rebinding_keeps_one_chat_per_conversation(repo):
    link(repo, H1, "conv-a")
    repo.redeem(H1, CHAT, now=NOW)
    link(repo, H2, "conv-b")
    assert repo.redeem(H2, CHAT, now=NOW) == "conv-b"  # the chat moves
    assert repo.chat_for("conv-a") is None and repo.conversation_for(CHAT) == "conv-b"
    link(repo, H3, "conv-b")
    assert repo.redeem(H3, OTHER_CHAT, now=NOW) == "conv-b"  # the conversation moves
    assert repo.conversation_for(CHAT) is None and repo.chat_for("conv-b") == OTHER_CHAT


def test_a_chat_that_lost_its_conversation_is_remembered_but_never_sent_to(repo):
    link(repo, H1, "conv-a")
    repo.redeem(H1, CHAT, now=NOW)
    assert repo.stale_conversation_for(CHAT) is None  # still bound
    link(repo, H2, "conv-a")
    repo.redeem(H2, OTHER_CHAT, now=NOW)
    assert repo.stale_conversation_for(CHAT) == "conv-a"
    assert repo.conversation_for(CHAT) is None
    assert repo.chat_for("conv-a") == OTHER_CHAT  # outbound goes to the new chat only
    assert repo.stale_conversation_for(OTHER_CHAT) is None

    link(repo, H3, "conv-b")
    repo.redeem(H3, CHAT, now=NOW)  # a current binding hides the old one
    assert repo.stale_conversation_for(CHAT) is None
    h4 = c.telegram_token_hash("four")
    link(repo, h4, "conv-b")
    repo.redeem(h4, 7, now=NOW)  # losing again: the latest one counts
    assert repo.stale_conversation_for(CHAT) == "conv-b"


def test_relinking_the_same_chat_leaves_nothing_stale(repo):
    for token_hash in (H1, H2):
        link(repo, token_hash, "conv-a")
        assert repo.redeem(token_hash, CHAT, now=NOW) == "conv-a"
    assert repo.stale_conversation_for(CHAT) is None


def test_old_update_claims_are_pruned_after_seven_days(url):
    store = open_store(url, "test-secret")
    claim = store.telegram.claim_update
    assert claim(1, now=NOW)
    assert claim(2, now=NOW + timedelta(days=7))  # exactly 7 days old: kept
    assert not claim(1, now=NOW + timedelta(days=7))
    assert claim(3, now=NOW + timedelta(days=7, seconds=1))
    kept = {row["update_id"] for row in store._db.all("SELECT update_id FROM telegram_updates")}
    assert kept == {2, 3}
    store.close()


def test_failed_redeem_leaves_the_link_usable(url, monkeypatch):
    store = open_store(url, "test-secret")
    link(store.telegram, H1, "conv-a")
    with monkeypatch.context() as mp:
        def crash(*args, **kwargs):
            raise RuntimeError("crash before the chat is bound")

        mp.setattr(store._db, "insert", crash)
        with pytest.raises(RuntimeError):
            store.telegram.redeem(H1, CHAT, now=NOW)
    assert store.telegram.redeem(H1, CHAT, now=NOW) == "conv-a"
    store.close()


def test_concurrent_redeem_has_one_winner(url):
    stores = [open_store(url, "test-secret") for _ in range(8)]  # separate connections
    link(stores[0].telegram, H1, "conv-a")
    barrier, results = threading.Barrier(len(stores)), []

    def redeem(store, chat_id):
        barrier.wait()
        results.append(store.telegram.redeem(H1, chat_id, now=NOW))

    threads = [threading.Thread(target=redeem, args=(s, 100 + i)) for i, s in enumerate(stores)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert results.count("conv-a") == 1
    assert len(results) == 8 and results.count(None) == 7
    for store in stores:
        store.close()


def test_update_claim_and_binding_survive_restart(url):
    first = open_store(url, "test-secret")
    link(first.telegram, H1, "conv-a")
    first.telegram.redeem(H1, CHAT, now=NOW)
    assert first.telegram.claim_update(9_000_000_001, now=NOW) is True
    assert first.telegram.claim_update(9_000_000_001, now=NOW) is False
    first.close()
    second = open_store(url, "test-secret")
    assert second.telegram.claim_update(9_000_000_001, now=NOW) is False
    assert second.telegram.claim_update(9_000_000_002, now=NOW) is True
    assert second.telegram.chat_for("conv-a") == CHAT
    second.close()


def test_the_token_itself_is_never_stored(url, tmp_path):
    store = open_store(url, "test-secret")
    conversation = c.Conversation(
        id="a" * 32, tenant_id="t1", ndr_id="N1", awb="AWB1", brand="B",
        reason_code="ADDRESS_ISSUE", channel=c.Channel.WEB, created_at=NOW, updated_at=NOW)
    store.ndrs.upsert("t1", c.NdrEvent(
        ndr_id="N1", awb="AWB1", brand="B", reason_code="ADDRESS_ISSUE", attempt_no=1,
        attempted_at=NOW, payment_mode="COD",
        customer=c.Customer(name="Test", phone="+91 90000 00001"),
        address=c.Address(line1="1 Test Road", pincode="000000")))
    made = c.create_telegram_link(store, conversation, bot_username="@x_bot", now=NOW)
    token = made.url.get_secret_value().partition("?start=")[2]
    store.close()
    on_disk = b"".join(p.read_bytes() for p in tmp_path.glob("t.db*"))
    assert token and token.encode() not in on_disk
    assert c.telegram_token_hash(token).encode() in on_disk


# -- settings and logs --------------------------------------------------------
# Shaped like real values, including digit runs that the PII redactor masks.
TOKEN = "1234567890:AAH-9876543210abcdefghij_KLMNOPqrs"
SECRET = "hook_9876543210_secret-value"
ON = {"TELEGRAM_BOT_TOKEN": TOKEN, "TELEGRAM_BOT_USERNAME": "x_bot",
      "TELEGRAM_WEBHOOK_SECRET": SECRET}


@pytest.fixture(scope="module")
def main(tmp_path_factory):
    with pytest.MonkeyPatch.context() as mp:
        db = tmp_path_factory.mktemp("import") / "a.db"
        mp.setenv("DATABASE_URL", f"sqlite:///{db.as_posix()}")
        mp.setenv("APP_SECRET_KEY", "test-secret")
        import app.main

        yield app.main


def settings(tmp_path, **env):
    from app.config import load_settings

    base = {"DATABASE_URL": f"sqlite:///{(tmp_path / 'b.db').as_posix()}",
            "APP_SECRET_KEY": "s3cret-value"}
    return load_settings({**base, **env}, env_file=None)


def test_telegram_is_optional_and_needs_all_three(tmp_path):
    off = settings(tmp_path)
    assert not off.telegram_enabled and not off.telegram_polling
    assert settings(tmp_path, **ON).telegram_enabled
    for name in ON:
        assert not settings(tmp_path, **{**ON, name: ""}).telegram_enabled, name
    shown = repr(settings(tmp_path, **ON))
    assert TOKEN not in shown and SECRET not in shown


def test_token_and_secret_never_reach_the_logs(main, tmp_path, capsys):
    main.create_app(settings(tmp_path, **ON))
    capsys.readouterr()
    log = logging.getLogger("app.test")
    url = f"https://api.telegram.org/bot{TOKEN}/sendMessage"
    other = "https://api.telegram.org/bot5550001111:ZZunknownTokenZZunknownTokenZZ123/getMe"
    log.error("POST %s failed", url)
    log.error(f"bare {TOKEN} and {SECRET}")
    log.error("not ours %s", other)
    log.error("extra", extra={"url": url, "note": TOKEN, "hook": SECRET, "other": other})
    log.error("link https://t.me/x_bot?start=Abc123_tokenTokenToken")
    try:
        raise ValueError(url)
    except ValueError:
        log.exception("boom")
    out = capsys.readouterr().out
    assert out.count("\n") == 6
    for leaked in ("AAH-", "abcdefghij", "KLMNOP", "secret-value", "hook_", "ZZunknown",
                   "Abc123_token"):
        assert leaked not in out, leaked


# -- wiring (the sender's one network function is replaced) --------------------
WEBHOOK = "/api/telegram/webhook"


@pytest.fixture
def calls(monkeypatch):
    from app.channels.telegram import HttpTelegramSender

    made = []

    def fake(self, method, payload, timeout=None):
        made.append((method, payload))
        return True

    monkeypatch.setattr(HttpTelegramSender, "_call", fake)
    return made


def run_startup(app):
    """Start and stop the app, and wait for the registration thread."""
    from fastapi.testclient import TestClient

    with TestClient(app):
        for thread in threading.enumerate():
            if thread.name == "telegram-webhook":
                thread.join(timeout=10)


def deployed(main, tmp_path, **env):
    config = settings(tmp_path, **{**ON, "PUBLIC_BASE_URL": "https://ndr.example/", **env})
    app = main.create_app(config)
    config.deployed = True  # after building: a real deployment reads this from the image
    return app


def test_off_means_no_sender_no_route_no_calls(main, tmp_path, calls):
    from fastapi.testclient import TestClient

    app = deployed(main, tmp_path, TELEGRAM_BOT_TOKEN="")
    assert app.state.container.telegram is None and app.state.container.channel.telegram is None
    assert TestClient(app).post(WEBHOOK, json={}).status_code == 404
    run_startup(app)
    assert calls == []


def test_on_wires_sender_route_and_username(main, tmp_path, calls):
    from fastapi.testclient import TestClient

    app = main.create_app(settings(tmp_path, **ON))
    container = app.state.container
    assert container.telegram is not None and container.channel.telegram is container.telegram
    assert container.settings.telegram_bot_username == "x_bot"
    assert "telegram_router" not in container.missing
    client = TestClient(app)
    assert client.post(WEBHOOK, json={}).status_code == 403
    header = {"X-Telegram-Bot-Api-Secret-Token": SECRET}
    assert client.post(WEBHOOK, json={}, headers=header).status_code == 200


def test_local_startup_leaves_the_bot_alone(main, tmp_path, calls):
    """No webhook registered, and no polling, which would delete the deployed one."""
    run_startup(main.create_app(settings(
        tmp_path, **ON, PUBLIC_BASE_URL="https://ndr.example", TELEGRAM_POLLING="1")))
    assert calls == []


def test_deployment_registers_the_webhook_only(main, tmp_path, calls):
    run_startup(deployed(main, tmp_path, TELEGRAM_POLLING="1"))
    assert [method for method, _ in calls] == ["setWebhook"]
    assert calls[0][1]["url"] == "https://ndr.example" + WEBHOOK
    assert calls[0][1]["secret_token"] == SECRET


def test_deployment_without_public_url_registers_nothing(main, tmp_path, calls):
    run_startup(deployed(main, tmp_path, PUBLIC_BASE_URL=""))
    assert calls == []


@pytest.mark.parametrize("outcome", ["raises", "refused"])
def test_failed_registration_does_not_stop_startup(main, tmp_path, capsys, outcome):
    from fastapi.testclient import TestClient

    app = deployed(main, tmp_path)

    def set_webhook(url, secret):
        if outcome == "raises":
            raise RuntimeError(f"https://api.telegram.org/bot{TOKEN}/setWebhook")
        return False

    app.state.container.telegram.set_webhook = set_webhook
    capsys.readouterr()
    run_startup(app)
    assert TestClient(app).get("/healthz").status_code == 200
    out = capsys.readouterr().out
    assert "telegram webhook not registered" in out and "AAH-" not in out
