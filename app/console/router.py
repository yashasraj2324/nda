"""The ops console under /console. Authentication and the cross-origin check are
app/main.py's middleware. State changes go through the AgentService; TMS writes go
through the Writeback outbox. Logs hold AWBs and exception type names only: a conversation id opens the customer chat.
"""

from __future__ import annotations

import logging
import uuid
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from jinja2 import Environment, FileSystemLoader
from pydantic import ValidationError

from app.agent import dates
from app.channels.web import chat_path
from app.console import data
from app.contracts import (
    IST, Action, AddressPayload, Channel, Conversation, Deadline, InvalidTransition, Language,
    LinkUnavailable,
    OutboxStatus, PaymentModePayload, ReasonCode, ReattemptPayload, RtoPayload, SendBlocked,
    Slot, State, TimelineEvent, TimelineKind, TmsError, TmsUnavailable, VersionConflict,
    WriteIntent, create_telegram_link,
)

log = logging.getLogger("app.console")

router = APIRouter(prefix="/console")

PAGE_SIZE = 50
MAX_MESSAGE = 1000
_OPERATOR_DEADLINE_S = 30
RTO_REASONS = ("customer_refused", "customer_not_ordered")
NOTICES = {
    "taken": "You have the conversation. The agent will not reply or write.",
    "released": "Handed back. It is in the desk queue.",
    "sent": "Message sent.",
    "undelivered": "Saved to the conversation but NOT delivered to Telegram.",
    "confirmed": "Confirmed by the TMS. A scheduled re-attempt is not a delivery.",
    "unconfirmed": "NOT confirmed by the TMS yet. It stays in the outbox and is retried with the "
                   "same key. Do not tell the customer it is done.",
}
_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
                               "connect-src 'self'; form-action 'self'; base-uri 'none'; "
                               "frame-ancestors 'none'",
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
}

_env = Environment(loader=FileSystemLoader(Path(__file__).parent / "templates"), autoescape=True)
_env.filters["ist"] = lambda at: at.astimezone(IST).strftime("%d %b %H:%M:%S") if at else ""
_env.filters["label"] = lambda value: str(value or "").replace("_", " ").replace("-", " ").lower()
_env.filters["mask"] = data.mask_phones


def _render(template: str, status: int = 200, **context: Any) -> HTMLResponse:
    return HTMLResponse(_env.get_template(template).render(**context), status, headers=_HEADERS)


def _container(request: Request) -> Any:
    return request.app.state.container


def _tenant(request: Request, requested: str | None) -> tuple[str | None, list[str]]:
    container = _container(request)
    tenants = data.tenant_ids(container.store, container.default_tenant_id)
    if requested and data.TENANT_RE.fullmatch(requested):
        return requested, tenants if requested in tenants else [*tenants, requested]
    return (tenants[0] if tenants else None), tenants


def _deadline(container: Any) -> Deadline:
    return Deadline(at=container.clock.now() + timedelta(seconds=_OPERATOR_DEADLINE_S))


def _telegram_bot(container: Any) -> str:
    """The bot username, or "" when Telegram is off (any of its settings unset)."""
    settings = container.settings
    if not getattr(settings, "telegram_enabled", False):
        return ""
    return settings.telegram_bot_username.removeprefix("@")


# -- list ---------------------------------------------------------------------
@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
def conversation_list(request: Request, tenant: str = "", state: str = "", reason: str = "",
                      brand: str = "", language: str = "", attention: str = "",
                      channel: str = "", page: int = 1) -> Response:
    store = _container(request).store
    tenant_id, tenants = _tenant(request, tenant)
    convs = data.all_conversations(store, tenant_id) if tenant_id else []
    events: dict[str, list[TimelineEvent]] = {}
    for event in (store.timeline.recent(tenant_id, limit=1_000_000) if tenant_id else []):
        if event.conversation_id:
            events.setdefault(event.conversation_id, []).append(event)
    flags = {c.id: data.attention_for(c, data.writes_from(store, events.get(c.id, [])))
             for c in convs}
    counts = {
        "any": sum(1 for f in flags.values() if f),
        "unknown_write": sum(1 for f in flags.values() if "unknown_write" in f),
        "no_reply": sum(1 for f in flags.values() if "no_reply" in f),
        "opted_out": sum(1 for c in convs if c.state is State.OPTED_OUT),
    }

    def keep(c: Conversation) -> bool:
        if state and c.state.value != state:
            return False
        if reason and c.reason_code != reason:
            return False
        if brand and c.brand != brand:
            return False
        if language and c.language.value != language:
            return False
        if channel and c.channel.value != channel:
            return False
        if attention == "any":
            return bool(flags[c.id])
        if attention == "opted_out":
            return c.state is State.OPTED_OUT
        return not attention or attention in flags[c.id]

    rows = [c for c in convs if keep(c)]
    page = max(1, min(page, (len(rows) - 1) // PAGE_SIZE + 1))
    filters = {"tenant": tenant_id or "", "state": state, "reason": reason, "brand": brand,
               "language": language, "channel": channel, "attention": attention}
    return _render(
        "list.html", tenant=tenant_id, tenants=tenants, filters=filters,
        rows=rows[(page - 1) * PAGE_SIZE:page * PAGE_SIZE], total=len(rows), page=page,
        pages=max(1, (len(rows) - 1) // PAGE_SIZE + 1), flags=flags, counts=counts,
        attention_labels=data.ATTENTION,
        waiting=len(store.ndrs.uncontacted(tenant_id, 1_000_000)) if tenant_id else 0,
        states=[s.value for s in State],
        reasons=sorted({r.value for r in ReasonCode} | {c.reason_code for c in convs}),
        brands=sorted({c.brand for c in convs}), languages=[x.value for x in Language],
        channels=[x.value for x in Channel])


@router.get("/metrics", response_class=HTMLResponse)
def metrics_page(request: Request, tenant: str = "") -> Response:
    tenant_id, tenants = _tenant(request, tenant)
    result = data.metrics(_container(request).store, tenant_id) if tenant_id else None
    return _render("metrics.html", tenant=tenant_id, tenants=tenants, metrics=result)


@router.get("/app.js")
def script() -> Response:
    source = (Path(__file__).parent / "app.js").read_text(encoding="utf-8")
    return Response(source, media_type="text/javascript", headers=_HEADERS)


# -- one conversation ---------------------------------------------------------
def _is_opted_out(container: Any, conv: Conversation) -> bool:
    if conv.state is State.OPTED_OUT:
        return True
    ndr = container.store.ndrs.get(conv.tenant_id, conv.ndr_id)
    return bool(ndr and container.store.opt_outs.is_opted_out(conv.tenant_id, ndr.customer.phone))


def _view(request: Request, conv: Conversation, *, status: int = 200, error: str = "",
          notice: str = "", draft_text: str = "", telegram_url: str = "",
          telegram_expires: Any = None) -> Response:
    container = _container(request)
    store = container.store
    conv = store.conversations.get(conv.id) or conv  # a failed action may have changed it
    ndr = store.ndrs.get(conv.tenant_id, conv.ndr_id)
    timeline = store.timeline.for_shipment(conv.tenant_id, conv.awb)
    writes = data.writes_from(store, [e for e in timeline if e.ndr_id == conv.ndr_id])
    opted_out = _is_opted_out(container, conv)
    now = container.clock.now()
    slots = [(d, dates.open_slots(d, now)) for d in dates.open_days(now)]
    return _render(
        "conversation.html", status, conv=conv, ndr=ndr, tenant=conv.tenant_id,
        chat_url=chat_path(conv.id), telegram_url=telegram_url,
        telegram_expires=telegram_expires,
        can_link_telegram=bool(_telegram_bot(container)) and conv.channel is not Channel.EVAL
        and not opted_out,
        messages=store.conversations.messages(conv.id), timeline=timeline, writes=writes,
        flags=data.attention_for(conv, writes), attention_labels=data.ATTENTION,
        opted_out=opted_out, phone=data.mask_phone(ndr.customer.phone) if ndr else "",
        slot_choices=[f"{d.isoformat()} {s.value}" for d, open_ in slots for s in open_],
        rto_reasons=RTO_REASONS, error=error, notice=notice, draft_text=draft_text,
        max_message=MAX_MESSAGE)


def _not_found() -> Response:
    return _render("error.html", 404, message="No such conversation.", tenant=None)


def _find(request: Request, conversation_id: str) -> Conversation | None:
    return _container(request).store.conversations.get(conversation_id)


def _back(conv: Conversation, notice: str) -> Response:
    return RedirectResponse(f"/console/c/{conv.id}?notice={notice}", 303)


@router.get("/c/{conversation_id}", response_class=HTMLResponse)
def conversation(request: Request, conversation_id: str, notice: str = "") -> Response:
    conv = _find(request, conversation_id)
    if conv is None:
        return _not_found()
    return _view(request, conv, notice=NOTICES.get(notice, ""))


def _agent_call(request: Request, conv: Conversation, call: Callable[[], Any], *,
                draft_text: str = "") -> tuple[Any, Response | None]:
    """(result, None), or (None, the error page)."""
    try:
        return call(), None
    except InvalidTransition:
        status, message = 409, "That is not possible in the conversation's current state."
    except SendBlocked:
        status, message = 409, ("Not sent: the customer is opted out, or the text promises a "
                                "refund, discount or free delivery.")
    except VersionConflict:
        status, message = 409, "The conversation changed while you were acting. Check and retry."
    except LookupError:
        status, message = 404, "The agent does not know this conversation."
    except NotImplementedError:
        status, message = 503, "Human takeover is not available on this deployment yet."
    except Exception as exc:
        log.error("operator action failed", extra={"awb": conv.awb,
                                                   "error_type": type(exc).__name__})
        if type(exc).__name__ == "ConversationBusy":
            status, message = 409, "The conversation is busy. Try again."
        else:
            status, message = 500, "The action failed. Check the timeline before retrying."
    return None, _view(request, conv, status=status, error=message, draft_text=draft_text)


@router.post("/c/{conversation_id}/takeover")
def take_over(request: Request, conversation_id: str) -> Response:
    conv = _find(request, conversation_id)
    if conv is None:
        return _not_found()
    agent = _container(request).agent
    _, failed = _agent_call(request, conv, lambda: agent.take_over(conv.id))
    return failed or _back(conv, "taken")


@router.post("/c/{conversation_id}/release")
def release(request: Request, conversation_id: str) -> Response:
    conv = _find(request, conversation_id)
    if conv is None:
        return _not_found()
    agent = _container(request).agent
    _, failed = _agent_call(request, conv, lambda: agent.release(conv.id))
    return failed or _back(conv, "released")


@router.post("/c/{conversation_id}/message")
def operator_message(request: Request, conversation_id: str, text: str = Form("")) -> Response:
    conv = _find(request, conversation_id)
    if conv is None:
        return _not_found()
    container = _container(request)
    text = text.strip()

    def refuse(status: int, message: str) -> Response:
        return _view(request, conv, status=status, error=message, draft_text=text)

    if _is_opted_out(container, conv):
        return refuse(409, "Not sent: this customer opted out. Nothing may be sent to them.")
    if conv.state is not State.HUMAN:
        return refuse(409, "Take over the conversation before sending.")
    if not text or len(text) > MAX_MESSAGE:
        return refuse(400, f"Write between 1 and {MAX_MESSAGE} characters.")
    result, failed = _agent_call(
        request, conv, lambda: container.agent.operator_message(conv.id, text), draft_text=text)
    if failed:
        return failed
    if not result.messages:
        return refuse(409, "Not sent. The message was blocked.")
    sent = [e for e in container.store.timeline.for_shipment(conv.tenant_id, conv.awb)
            if e.kind is TimelineKind.MESSAGE_OUT and e.conversation_id == conv.id]
    return _back(conv, "undelivered" if sent and sent[-1].data.get("delivered") is False
                 else "sent")


@router.post("/c/{conversation_id}/telegram-link")
def telegram_link(request: Request, conversation_id: str) -> Response:
    """Renders the link in this response only: it is never stored, redirected or logged."""
    conv = _find(request, conversation_id)
    if conv is None:
        return _not_found()
    container = _container(request)
    bot = _telegram_bot(container)
    if not bot:
        return _view(request, conv, status=409, error="Telegram is not configured.")
    try:
        link = create_telegram_link(container.store, conv, bot_username=bot,
                                    now=container.clock.now())
    except LinkUnavailable:
        return _view(request, conv, status=409, error="No Telegram link for this conversation: "
                     "it is a test conversation, or the customer opted out or is unknown.")
    except Exception as exc:  # type only: the text could hold the token
        log.error("telegram link failed", extra={"awb": conv.awb,
                                                 "error_type": type(exc).__name__})
        return _view(request, conv, status=500, error="Could not create the link.")
    now = container.clock.now()
    container.store.timeline.append(TimelineEvent(
        id=f"{int(now.timestamp() * 1_000_000):017d}-{uuid.uuid4().hex[:8]}",
        tenant_id=conv.tenant_id, awb=conv.awb, ndr_id=conv.ndr_id, conversation_id=conv.id,
        kind=TimelineKind.OPERATOR, data={"operation": "telegram_link"}, at=now))
    return _view(request, conv, telegram_url=link.url.get_secret_value(),
                 telegram_expires=link.expires_at)


@router.post("/c/{conversation_id}/outcome")
def record_outcome(request: Request, conversation_id: str, action: str = Form(""),
                   when: str = Form(""), line1: str = Form(""), landmark: str = Form(""),
                   city: str = Form(""), pincode: str = Form(""),
                   rto_reason: str = Form("")) -> Response:
    """A desk outcome, written through the same outbox as the agent's."""
    conv = _find(request, conversation_id)
    if conv is None:
        return _not_found()
    container = _container(request)

    def refuse(status: int, message: str) -> Response:
        return _view(request, conv, status=status, error=message)

    if _is_opted_out(container, conv):
        return refuse(409, "Not written: this customer opted out.")
    if conv.state is not State.HUMAN:
        return refuse(409, "Take over the conversation before recording an outcome.")
    try:
        if action == Action.REATTEMPT.value:
            day_text, _, slot_text = when.partition(" ")
            day, slot = date.fromisoformat(day_text), Slot(slot_text)
            if slot not in dates.open_slots(day, container.clock.now()):
                return refuse(400, "Not written: allowed days are today to today+3, never "
                                   "Sunday, and the slot must not be over.")
            payload: Any = ReattemptPayload(date=day, slot=slot)
        elif action == Action.ADDRESS.value:
            payload = AddressPayload(line1=line1.strip(), landmark=landmark.strip(),
                                     city=city.strip(), pincode=pincode.strip())
            info = container.tms.for_tenant(conv.tenant_id).check_pincode(
                payload.pincode, deadline=_deadline(container))
            if not (info.valid and info.serviceable):
                return refuse(400, "Not written: that pincode is not serviceable.")
        elif action == Action.PAYMENT_MODE.value:
            payload = PaymentModePayload()
        elif action == Action.RTO.value and rto_reason in RTO_REASONS:
            payload = RtoPayload(reason=rto_reason)
        else:
            return refuse(400, "Choose an outcome.")
    except (ValueError, ValidationError):
        return refuse(400, "Not written: fill in every field with a valid value "
                           "(pincode is 6 digits).")
    except TmsError:
        return refuse(400, "Not written: the TMS rejected the pincode.")
    except TmsUnavailable:
        return refuse(503, "Not written: the pincode could not be checked. Try again.")
    except Exception as exc:
        log.error("outcome check failed", extra={"awb": conv.awb,
                                                 "error_type": type(exc).__name__})
        return refuse(500, "Not written: the check failed.")

    intent = WriteIntent(tenant_id=conv.tenant_id, ndr_id=conv.ndr_id, awb=conv.awb,
                         action=Action(action), payload=payload, conversation_id=conv.id)
    now = container.clock.now()
    container.store.timeline.append(TimelineEvent(
        id=f"{int(now.timestamp() * 1_000_000):017d}-{uuid.uuid4().hex[:8]}",
        tenant_id=conv.tenant_id, awb=conv.awb, ndr_id=conv.ndr_id, conversation_id=conv.id,
        kind=TimelineKind.OPERATOR, data={"operation": "record_outcome", "action": action},
        at=now))
    try:
        result = container.writeback.submit(intent, deadline=_deadline(container))
    except Exception as exc:  # outcome unknown; never claim either way
        log.error("desk write failed", extra={"awb": conv.awb,
                                              "error_type": type(exc).__name__})
        return refuse(502, "Outcome unknown. Check the writes below before doing anything else.")
    if result.status is OutboxStatus.CONFIRMED:
        return _back(conv, "confirmed")
    if result.status is OutboxStatus.UNKNOWN:
        return _back(conv, "unconfirmed")
    reasons = {
        "DIFFERENT_INTENT_EXISTS": "a different write of this type already exists for this NDR",
        "ALREADY_SCHEDULED": "a re-attempt is already scheduled",
        "ALREADY_RTO": "the shipment is already returning (RTO)",
        "OPTED_OUT": "the customer opted out",
    }
    return refuse(409, "The TMS write was refused: "
                  + reasons.get(result.error_code or "", "see the error code under writes") + ".")
