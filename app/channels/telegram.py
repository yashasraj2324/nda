"""Telegram as a second customer channel. Transport only: every customer message
goes to AgentService, the same path as the web chat and the eval hooks, and every
reply leaves through WebChannel.send.

Updates arrive by webhook (deployments) or by long polling (local runs only):

    python -m app.channels.telegram                    # beside a local uvicorn
    python -m app.channels.telegram --delete-webhook   # if this bot still has one

TELEGRAM_POLLING=1 is the same consent to delete the webhook as --delete-webhook.

Telegram refuses getUpdates while a webhook is set, so use a separate bot for
local work: deleting the webhook of the deployed bot stops its incoming messages.

The bot token is part of every Bot API URL. Nothing here logs a URL, exception
text, the token, a chat id or message text.
"""

from __future__ import annotations

import hmac
import json
import logging
import sys
import time
from datetime import timedelta
from typing import Any

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import SecretStr

from app.agent import rules
from app.agent.templates import render
from app.channels.web import MAX_PER_MINUTE
from app.contracts import Language, Sender

log = logging.getLogger("app.channels")

API_HOST = "api.telegram.org"
WEBHOOK_PATH = "/api/telegram/webhook"
SECRET_HEADER = "X-Telegram-Bot-Api-Secret-Token"
_MAX_BODY = 64 * 1024
_POLL_S = 30


def _drop_bot_urls(record: logging.LogRecord) -> bool:
    """httpx logs request URLs at INFO, and ours contain the token."""
    return API_HOST not in record.getMessage()


logging.getLogger("httpx").addFilter(_drop_bot_urls)


def _plain(value: str | SecretStr) -> str:
    return value.get_secret_value() if isinstance(value, SecretStr) else str(value)


class HttpTelegramSender:
    def __init__(self, token: str | SecretStr, *, client: httpx.Client | None = None) -> None:
        self._token = SecretStr(_plain(token))
        self._client = client or httpx.Client(timeout=5.0)

    def _call(self, method: str, payload: dict[str, Any],
              timeout: float | None = None) -> Any:
        """The `result` of a successful call, else None. Never raises."""
        try:
            response = self._client.post(
                f"https://{API_HOST}/bot{self._token.get_secret_value()}/{method}",
                json=payload, **({} if timeout is None else {"timeout": timeout}))
            body = response.json()
            if response.status_code == 200 and body.get("ok") is True:
                return body.get("result", True)
            log.warning("telegram call refused", extra={"method": method,
                                                        "status": response.status_code})
        except Exception as exc:  # the message would hold the URL: type only
            log.warning("telegram call failed", extra={"method": method,
                                                       "error_type": type(exc).__name__})
        return None

    def deliver(self, chat_id: int, text: str) -> bool:
        return self._call("sendMessage", {
            "chat_id": chat_id, "text": text,  # no parse_mode: plain text
            "link_preview_options": {"is_disabled": True}}) is not None

    def set_webhook(self, url: str, secret: str | SecretStr) -> bool:
        """`url` is the full public URL ending in WEBHOOK_PATH."""
        return self._call("setWebhook", {"url": url, "secret_token": _plain(secret),
                                         "allowed_updates": ["message"]}) is not None

    def delete_webhook(self) -> bool:
        return self._call("deleteWebhook", {}) is not None

    def webhook_url(self) -> str | None:
        """"" if none is set, None if Telegram could not be asked."""
        info = self._call("getWebhookInfo", {})
        return info.get("url", "") if isinstance(info, dict) else None

    def get_updates(self, offset: int | None) -> list[Any] | None:
        payload: dict[str, Any] = {"timeout": _POLL_S, "allowed_updates": ["message"]}
        if offset is not None:
            payload["offset"] = offset
        result = self._call("getUpdates", payload, timeout=_POLL_S + 10)
        return result if isinstance(result, list) else None


# -- incoming ------------------------------------------------------------------
def _incoming(update: Any) -> tuple[int, int, str] | None:
    """(update_id, chat_id, text) for a text message in a private chat, else None.
    A group would show one customer's shipment to others."""
    if not isinstance(update, dict) or type(update.get("update_id")) is not int:
        return None
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    chat, text = message.get("chat"), message.get("text")
    if not isinstance(chat, dict) or chat.get("type") != "private":
        return None
    if type(chat.get("id")) is not int or not isinstance(text, str) or not text.strip():
        return None
    return update["update_id"], chat["id"], text


def _neutral(sender: Any, chat_id: int) -> None:
    """The only thing ever sent outside a conversation."""
    sender.deliver(chat_id, "\n\n".join(
        render("telegram_unlinked", language).text for language in (Language.EN, Language.HI)))


def _flooding(container: Any, conversation_id: str, text: str) -> bool:
    """The web chat's limit. An opt-out always gets through."""
    since = container.clock.now() - timedelta(minutes=1)
    recent = sum(1 for m in container.store.conversations.messages(conversation_id)
                 if m.sender is Sender.CUSTOMER and m.at > since)
    return recent >= MAX_PER_MINUTE and not rules.is_opt_out(text)


def handle_update(container: Any, sender: Any, update: Any) -> None:
    """One Telegram update, from the webhook or the poller. At most once, never
    raises: a failed turn is not redelivered."""
    try:
        found = _incoming(update)
        if found is None:
            return
        update_id, chat_id, text = found
        store = container.store
        if not store.telegram.claim_update(update_id, now=container.clock.now()):
            return
        command, *args = text.split()
        if command == "/start":
            linked = bool(args) and container.agent.connect_telegram(
                args[0], chat_id, deadline=container.deadline()) is not None
            # A linked chat gets nothing outside the ChannelAdapter.
            if not linked and store.telegram.conversation_for(chat_id) is None:
                _neutral(sender, chat_id)
            return
        conversation_id = store.telegram.conversation_for(chat_id)
        if conversation_id is None:
            stale = (store.telegram.stale_conversation_for(chat_id)
                     if rules.is_opt_out(text) else None)
            if stale is None:
                _neutral(sender, chat_id)
            else:  # nothing more goes to this chat
                container.agent.stop_from_replaced_chat(stale, deadline=container.deadline())
        elif not _flooding(container, conversation_id, text):
            container.agent.handle_message(conversation_id, text, deadline=container.deadline(),
                                           client_msg_id=f"tg-{update_id}")
    except Exception as exc:
        log.error("telegram turn failed", extra={"error_type": type(exc).__name__})


router = APIRouter()


@router.post(WEBHOOK_PATH)
async def webhook(request: Request) -> dict:
    container = request.app.state.container
    secret = getattr(request.app.state.settings, "telegram_webhook_secret", None)
    sender = getattr(container.channel, "telegram", None)
    if not secret or sender is None:
        raise HTTPException(404)
    given = request.headers.get(SECRET_HEADER, "")
    if not hmac.compare_digest(given.encode(), _plain(secret).encode()):
        raise HTTPException(403)
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_BODY:
            return {"ok": True}
    try:
        update = json.loads(bytes(body))
    except (ValueError, RecursionError):
        return {"ok": True}
    await run_in_threadpool(handle_update, container, sender, update)
    return {"ok": True}


# -- long polling, local runs only ---------------------------------------------
def poll(container: Any, sender: Any) -> None:
    offset, delay = None, 1.0
    while True:
        updates = sender.get_updates(offset)
        if updates is None:
            time.sleep(delay)
            delay = min(delay * 2, 30.0)
            continue
        delay = 1.0
        for update in updates:
            handle_update(container, sender, update)
            if isinstance(update, dict) and type(update.get("update_id")) is int:
                offset = update["update_id"] + 1


def main(argv: list[str], app: Any = None) -> int:
    if app is None:
        from app.main import app  # builds the same container the web server uses
    settings, sender = app.state.settings, getattr(app.state.container.channel, "telegram", None)
    if settings.deployed:
        print("Long polling is for local runs only; a deployment uses the webhook.")
        return 2
    if sender is None:
        print("Telegram is off: set TELEGRAM_BOT_TOKEN, TELEGRAM_BOT_USERNAME and "
              "TELEGRAM_WEBHOOK_SECRET.")
        return 2
    consent = "--delete-webhook" in argv or getattr(settings, "telegram_polling", False)
    if consent and not sender.delete_webhook():
        print("Could not delete the webhook.")
        return 1
    url = sender.webhook_url()
    if url is None:
        print("Could not reach Telegram. Check the bot token and the network.")
        return 1
    if url:
        print("This bot has a webhook, so getUpdates would be refused. Use a separate local "
              "bot, or rerun with --delete-webhook (stops delivery to that webhook).")
        return 2
    print("Polling Telegram. Press Ctrl+C to stop.")
    try:
        poll(app.state.container, sender)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
