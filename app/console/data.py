"""Read side of the console: tenants, writes, attention flags and metrics.

Metric definitions follow docs/discovery.md. A "confirmed" outcome is a
WRITE_CONFIRMED event in the timeline, so desk writes count like agent writes.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from statistics import median
from typing import Any, Iterable

from app.contracts import (
    Action, Conversation, HandoffReason, OutboxStatus, State, Store, TimelineEvent, TimelineKind,
)

TENANT_RE = re.compile(r"t_[0-9a-f]{20}")
_ALL = 1_000_000
_PHONE = re.compile(r"(?<!\d)\+?\d(?:[\s().-]{0,2}\d){9,}(?!\d)")

_WRITE_KINDS = (TimelineKind.WRITE_QUEUED, TimelineKind.WRITE_CONFIRMED,
                TimelineKind.WRITE_UNKNOWN, TimelineKind.WRITE_REJECTED)
_OPEN_WRITE = (OutboxStatus.PENDING, OutboxStatus.SENDING, OutboxStatus.UNKNOWN)
_RESCUE = {Action.REATTEMPT.value, Action.ADDRESS.value, Action.PAYMENT_MODE.value}

ATTENTION = {
    "unknown_write": "TMS write not confirmed",
    "no_reply": "No reply: handed to desk",
    "change_after_confirm": "Customer changed their mind",
    "tms_rejected": "TMS rejected the write",
    "tms_state_conflict": "TMS state conflict",
    "low_confidence": "Agent could not understand",
    "customer_asked": "Customer needs a person",
    "handed_to_ops": "Waiting for the desk",
}


def mask_phones(text: str) -> str:
    def mask(match: re.Match[str]) -> str:
        digits = [c for c in match.group() if c.isdigit()]
        return "[number ending " + "".join(digits[-4:]) + "]"

    return _PHONE.sub(mask, text or "")


def mask_phone(phone: str) -> str:
    digits = [c for c in phone or "" if c.isdigit()]
    return "ending " + "".join(digits[-4:]) if len(digits) >= 8 else "not shown"


# -- tenants ------------------------------------------------------------------
def tenant_ids(store: Store, default: str | None) -> list[str]:
    """Every tenant with data. Ids only: hashes, never keys.

    contracts.TenantRepo cannot list tenants, so without `list_ids` this reads the
    two tables directly (app/db.py SqlStore)."""
    found: list[str] = []
    lister = getattr(store.tenants, "list_ids", None)
    if lister is not None:
        found = list(lister())
    else:
        db = getattr(store, "_db", None)
        if db is not None:
            found = [r["tenant_id"] for r in db.all(
                "SELECT tenant_id FROM tenants UNION SELECT DISTINCT tenant_id FROM conversations "
                "ORDER BY tenant_id")]
    if default:
        found = [default] + [t for t in found if t != default]
    return found


def all_conversations(store: Store, tenant_id: str) -> list[Conversation]:
    rows: list[Conversation] = []
    while True:
        page = store.conversations.search(tenant_id, limit=500, offset=len(rows))
        rows.extend(page)
        if len(page) < 500:
            return rows


# -- writes and attention -----------------------------------------------------
@dataclass
class Write:
    action: str
    status: str
    error_code: str | None
    date: str | None
    slot: str | None
    ndr_id: str
    conversation_id: str | None
    at: Any


def writes_from(store: Store, events: Iterable[TimelineEvent]) -> list[Write]:
    """One row per outbox entry (or per refused attempt), from events in time order."""
    entries: dict[str, list[TimelineEvent]] = {}
    for event in sorted(events, key=lambda e: (e.at, e.id)):
        if event.kind in _WRITE_KINDS:
            entries.setdefault(event.data.get("entry_id") or event.id, []).append(event)
    writes = []
    for key, history in entries.items():
        last = history[-1]
        confirmed = next((e for e in history if e.kind is TimelineKind.WRITE_CONFIRMED), None)
        code = last.data.get("error_code")
        if confirmed:
            status, code, at = OutboxStatus.CONFIRMED.value, None, confirmed.at
        else:
            at = last.at
            entry = store.outbox.get(key) if last.data.get("entry_id") else None
            if entry is not None:
                status, code = entry.status.value, entry.last_error_code
            elif last.kind is TimelineKind.WRITE_REJECTED:
                status = OutboxStatus.REJECTED.value
            else:
                status = OutboxStatus.UNKNOWN.value
        first = history[0]
        writes.append(Write(
            action=str(first.data.get("action", "?")), status=status, error_code=code,
            date=first.data.get("date"), slot=first.data.get("slot"), ndr_id=first.ndr_id,
            conversation_id=first.conversation_id, at=at))
    return writes


def attention_for(conv: Conversation, writes: list[Write]) -> list[str]:
    """Why a person should look. Keys of ATTENTION."""
    flags: list[str] = []
    if (conv.state is State.PENDING_TMS or conv.needs_ops is HandoffReason.TMS_UNKNOWN
            or any(w.status in {s.value for s in _OPEN_WRITE} for w in writes)):
        flags.append("unknown_write")
    if conv.needs_ops is not None and conv.needs_ops is not HandoffReason.TMS_UNKNOWN:
        flags.append(conv.needs_ops.value)
    elif conv.state is State.HANDED_TO_OPS and not flags:
        flags.append("handed_to_ops")
    return flags


# -- metrics ------------------------------------------------------------------
def _ratio(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}% ({part} of {whole})" if whole else "n/a (0 of 0)"


def duration(seconds: float | None) -> str:
    if seconds is None:
        return "n/a"
    minutes = int(seconds // 60)
    if minutes < 1:
        return f"{int(seconds)} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def _rate(name: str) -> float | None:
    try:
        value = float(os.environ.get(name, ""))
    except ValueError:
        return None
    return value if value >= 0 else None


def metrics(store: Store, tenant_id: str) -> dict[str, Any]:
    convs = all_conversations(store, tenant_id)
    events = store.timeline.recent(tenant_id, limit=_ALL)
    ingested = len(convs) + len(store.ndrs.uncontacted(tenant_id, _ALL))
    contacted = {c.ndr_id: c for c in convs if c.contacted_at is not None}
    replied = sum(1 for c in contacted.values() if c.replied_at is not None)

    actions: dict[str, set[str]] = {}
    first_confirmed: dict[str, Any] = {}
    for write in writes_from(store, events):
        if write.status == OutboxStatus.CONFIRMED.value and write.ndr_id in contacted:
            actions.setdefault(write.ndr_id, set()).add(write.action)
            first_confirmed[write.ndr_id] = min(write.at, first_confirmed.get(write.ndr_id, write.at))
    rescued = sum(1 for a in actions.values() if a & _RESCUE and Action.RTO.value not in a)

    to_resolve, to_contact = [], []
    for ndr_id, conv in contacted.items():
        ndr = store.ndrs.get(tenant_id, ndr_id)
        if ndr is None:
            continue
        to_contact.append((conv.contacted_at - ndr.attempted_at).total_seconds())
        if ndr_id in first_confirmed:
            to_resolve.append((first_confirmed[ndr_id] - ndr.attempted_at).total_seconds())

    calls = [e for e in events if e.kind is TimelineKind.LLM_CALL]
    tokens_in = sum(int(e.data.get("tokens_in") or 0) for e in calls)
    tokens_out = sum(int(e.data.get("tokens_out") or 0) for e in calls)
    price_in = _rate("LLM_INR_PER_1M_INPUT_TOKENS")
    price_out = _rate("LLM_INR_PER_1M_OUTPUT_TOKENS")
    if not calls:
        cost = "n/a: no LLM calls recorded"
    elif not rescued:
        cost = "n/a: nothing rescued yet"
    elif price_in is None or price_out is None:
        cost = f"price not configured; {(tokens_in + tokens_out) / rescued:.0f} tokens per rescue"
    else:
        total = (tokens_in * price_in + tokens_out * price_out) / 1_000_000
        cost = f"Rs {total / rescued:.4f}"

    n_contacted, resolved = len(contacted), len(actions)
    by_action = {a.value: sum(1 for s in actions.values() if a.value in s) for a in Action}
    rows = [
        ("Contacted", _ratio(n_contacted, ingested),
         "NDRs with an outbound message / NDRs ingested."),
        ("Replied", _ratio(replied, n_contacted),
         "NDRs with a customer reply / contacted."),
        ("Resolved", _ratio(resolved, n_contacted),
         "NDRs with a TMS-confirmed re-attempt, address, prepaid, RTO or opt-out / contacted."),
        ("Rescued (scheduled) %", _ratio(rescued, n_contacted),
         "NDRs with a re-attempt, address fix or prepaid switch confirmed by the TMS, and no "
         "confirmed RTO / contacted. Scheduled is not delivered."),
        ("Rescued (delivered) %", "not measured",
         "Rescued (scheduled) shipments later delivered. The console holds no delivery status."),
        ("Median time to resolve",
         duration(median(to_resolve)) if to_resolve else "n/a",
         "median(first TMS-confirmed outcome time - courier attempt time), resolved NDRs only."),
        ("Still unresolved", _ratio(ingested - resolved, ingested),
         "Ingested NDRs with no TMS-confirmed outcome. Read beside time to resolve."),
        ("Median time to first contact",
         duration(median(to_contact)) if to_contact else "n/a",
         "median(first message time - courier attempt time). Target 30 min."),
        ("LLM cost per rescue", cost,
         "LLM cost of all recorded calls / rescued (scheduled) shipments. Excludes messaging "
         "fees (web chat is free)."),
    ]
    return {"rows": rows, "by_action": by_action, "llm_calls": len(calls),
            "tokens_in": tokens_in, "tokens_out": tokens_out}
