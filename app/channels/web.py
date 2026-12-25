"""WebChannel, the single outbound path (opt-out and guard checks, then store), and
the customer chat page at /chat/{conversation_id}.

The unguessable conversation id is the only credential: there is no list, no
search, no way to start a conversation and no TMS key anywhere on this surface.
The page shows message text only, inserted with textContent.
"""

from __future__ import annotations

import logging
import secrets
import uuid
from datetime import timedelta

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.agent import rules
from app.contracts import (
    Channel, Clock, Conversation, Message, OutboundGuard, OutboundMessage, Sender, SendBlocked,
    State, Store, TelegramSender, TimelineEvent, TimelineKind,
)


log = logging.getLogger("app.channels")


class WebChannel:
    def __init__(self, store: Store, guard: OutboundGuard, clock: Clock,
                 telegram: TelegramSender | None = None) -> None:
        self.store, self.guard, self.clock = store, guard, clock
        self.telegram = telegram

    def send(self, conversation: Conversation, message: OutboundMessage, *,
             sender: Sender = Sender.AGENT,
             is_opt_out_confirmation: bool = False) -> Message:
        ndr = self.store.ndrs.get(conversation.tenant_id, conversation.ndr_id)
        if ndr is None:
            raise SendBlocked("cannot check opt-out: unknown NDR")
        if is_opt_out_confirmation:
            template = message.template_id
            if template is None or any(m.template_id == template for m in
                                       self.store.conversations.messages(conversation.id)):
                raise SendBlocked("opt-out already confirmed")
        elif (conversation.state is State.OPTED_OUT
              or self.store.opt_outs.is_opted_out(conversation.tenant_id, ndr.customer.phone)):
            raise SendBlocked("customer is opted out")
        if self.guard.violations(message.text):
            raise SendBlocked("text failed the outbound guard")

        now = self.clock.now()
        stored = Message(id=uuid.uuid4().hex, conversation_id=conversation.id, sender=sender,
                         text=message.text, template_id=message.template_id, at=now)
        self.store.conversations.add_message(stored)
        data = {"sender": sender.value, "template_id": message.template_id}
        linked = (conversation.channel is Channel.WEB
                  and self.store.telegram.chat_for(conversation.id) is not None)
        if linked or conversation.channel is Channel.TELEGRAM:
            data["delivered"] = self._deliver(conversation, message.text)
        self.store.timeline.append(TimelineEvent(
            id=f"{int(now.timestamp() * 1_000_000):017d}-{uuid.uuid4().hex[:8]}",
            tenant_id=conversation.tenant_id, awb=conversation.awb, ndr_id=conversation.ndr_id,
            conversation_id=conversation.id, kind=TimelineKind.MESSAGE_OUT,
            data=data, at=now))
        return stored

    def _deliver(self, conversation: Conversation, text: str) -> bool:
        """The message is already stored: a delivery failure never raises."""
        if self.telegram is None:
            return False
        try:
            chat_id = self.store.telegram.chat_for(conversation.id)
            return chat_id is not None and self.telegram.deliver(chat_id, text)
        except Exception as exc:
            log.warning("telegram delivery failed", extra={"awb": conversation.awb,
                                                          "error_type": type(exc).__name__})
            return False


# -- the chat page -------------------------------------------------------------
MAX_PER_MINUTE = 20  # per conversation: each message can cost TMS calls
_HEADERS = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
            "X-Robots-Tag": "noindex, nofollow", "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY"}

router = APIRouter(prefix="/chat")


def chat_path(conversation_id: str) -> str:
    return f"/chat/{conversation_id}"


class ChatBody(BaseModel):
    model_config = ConfigDict(hide_input_in_errors=True)

    text: str = Field(min_length=1, max_length=1000)
    client_msg_id: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")


def _conversation(request: Request, conversation_id: str) -> Conversation:
    conv = None
    if len(conversation_id) == 32 and all(c in "0123456789abcdef" for c in conversation_id):
        conv = request.app.state.container.store.conversations.get(conversation_id)
    if conv is None:
        raise HTTPException(404, "no such chat")
    return conv


def _history(request: Request, conversation_id: str) -> JSONResponse:
    messages = request.app.state.container.store.conversations.messages(conversation_id)
    return JSONResponse({"messages": [
        {"id": m.id, "from": "you" if m.sender is Sender.CUSTOMER else "us",
         "text": m.text, "at": m.at.isoformat()} for m in messages]}, headers=_HEADERS)


@router.get("/{conversation_id}")
def page(conversation_id: str, request: Request) -> HTMLResponse:
    _conversation(request, conversation_id)
    nonce = secrets.token_urlsafe(16)
    policy = (f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
              "connect-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    return HTMLResponse(_PAGE.replace("__NONCE__", nonce),
                        headers={**_HEADERS, "Content-Security-Policy": policy})


@router.get("/{conversation_id}/messages")
def history(conversation_id: str, request: Request) -> JSONResponse:
    _conversation(request, conversation_id)
    return _history(request, conversation_id)


@router.post("/{conversation_id}/messages")
def post(conversation_id: str, body: ChatBody, request: Request) -> JSONResponse:
    container = request.app.state.container
    conv = _conversation(request, conversation_id)
    since = container.clock.now() - timedelta(minutes=1)
    recent = sum(1 for m in container.store.conversations.messages(conversation_id)
                 if m.sender is Sender.CUSTOMER and m.at > since)
    if recent >= MAX_PER_MINUTE and not rules.is_opt_out(body.text):  # STOP always gets in
        raise HTTPException(429, "too many messages, wait a minute")
    try:
        container.agent.handle_message(conversation_id, body.text, deadline=container.deadline(),
                                       client_msg_id=body.client_msg_id)
    except Exception as exc:  # fixed text: never an internal or TMS message
        log.error("chat turn failed", extra={"awb": conv.awb,
                                             "error_type": type(exc).__name__})
        raise HTTPException(503, "could not process that, please try again") from None
    return _history(request, conversation_id)


_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Delivery chat</title>
<style nonce="__NONCE__">
*{box-sizing:border-box}
body{margin:0;height:100dvh;display:flex;flex-direction:column;background:#efeae2;color:#111b21;font:16px/1.45 system-ui,sans-serif}
header{background:#075e54;color:#fff;padding:12px 16px;font-weight:600}
#log{flex:1;overflow-y:auto;padding:12px 16px;display:flex;flex-direction:column;gap:8px}
.m{max-width:85%;padding:8px 12px;border-radius:10px;white-space:pre-wrap;overflow-wrap:anywhere;background:#fff;align-self:flex-start}
.you{background:#d9fdd3;align-self:flex-end}
#note{padding:0 16px;color:#8a1c1c;font-size:14px;min-height:20px}
form{display:flex;gap:8px;padding:8px 16px 12px}
input{flex:1;min-width:0;padding:12px 14px;border:1px solid #c5ccd1;border-radius:22px;font:inherit;background:#fff;color:inherit}
button{border:0;border-radius:22px;padding:0 20px;background:#075e54;color:#fff;font:inherit;cursor:pointer}
button:disabled{opacity:.5}
</style></head><body>
<header>Delivery assistant</header>
<main id="log" aria-live="polite"></main>
<div id="note" role="status"></div>
<form id="f"><input id="t" maxlength="1000" autocomplete="off" placeholder="Type a message" aria-label="Message">
<button id="b">Send</button></form>
<script nonce="__NONCE__">
"use strict";
const url = location.pathname.replace(/\\/+$/, "") + "/messages";
const log = document.getElementById("log"), note = document.getElementById("note");
const input = document.getElementById("t"), button = document.getElementById("b");
const seen = new Set();
let pending = null;
function show(data) {
  for (const m of data.messages) {
    if (seen.has(m.id)) continue;
    seen.add(m.id);
    const div = document.createElement("div");
    div.className = m.from === "you" ? "m you" : "m";
    div.textContent = m.text;
    log.appendChild(div);
    log.scrollTop = log.scrollHeight;
  }
}
async function load() {
  try {
    const r = await fetch(url, {cache: "no-store"});
    if (r.ok) show(await r.json());
  } catch (e) {}
}
document.getElementById("f").addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = input.value.trim();
  if (!text || button.disabled) return;
  // A retry of the same text reuses its id, so it is processed once.
  if (!pending || pending.text !== text) {
    const bytes = crypto.getRandomValues(new Uint8Array(12));
    pending = {text: text, client_msg_id: Array.from(bytes, b => b.toString(16).padStart(2, "0")).join("")};
  }
  button.disabled = true;
  note.textContent = "";
  try {
    const r = await fetch(url, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(pending)});
    if (!r.ok) throw new Error();
    show(await r.json());
    pending = null;
    input.value = "";
  } catch (e) {
    note.textContent = "Not sent. Please press Send again.";
  }
  button.disabled = false;
  input.focus();
});
load();
setInterval(load, 4000);
</script></body></html>
"""
