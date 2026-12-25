"""The tick and the webhook (contracts.Ingest).

One tick, in order: settle due writes, fire timers, register the webhook, poll,
contact. A failure in one step or one item never stops the rest, and everything
needed to resume is in the database, so a restart only delays the next run.

Request budget: background work (poll pages, and two calls per new contact) stays
under BACKGROUND_PER_MINUTE of the 30/min, so a live conversation always has room.
A full sweep of the open list therefore spans several ticks, resumed by cursor.

Logs hold ids, counts and exception type names only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import uuid
from datetime import datetime, timedelta
from typing import Any, Iterator, Mapping
from urllib.parse import quote

from app.contracts import (
    IST,
    Action,
    AgentService,
    Channel,
    Clock,
    Deadline,
    NdrEvent,
    NdrPage,
    OutboxStatus,
    Priority,
    ReasonCode,
    State,
    Store,
    TickReport,
    TimelineEvent,
    TimelineKind,
    TmsClientFactory,
    TmsUnavailable,
    Writeback,
)

log = logging.getLogger("app.ingest")

TICK_LOCK_TTL_S = 90
BACKGROUND_PER_MINUTE = 14  # poll pages + contacts; the poll ceiling is 15 of 30
CALLS_PER_CONTACT = 2  # start_conversation: NDR by awb, shipment
MIN_POLL_PAGES = 4  # never give all the background budget to contacting
TIMER_BATCH = 200
CANDIDATES = 2500  # uncontacted NDRs looked at, so skipped ones cannot block new ones
MIN_STEP_S = 1.0  # less time than this left: leave the rest to the next tick
REGISTER_EVERY = timedelta(hours=24)  # the sandbox may forget the webhook
MAX_WEBHOOK_AWBS = 3
_AWB = re.compile(r"[A-Za-z0-9_-]{4,64}")
_TERMINAL = (OutboxStatus.CONFIRMED, OutboxStatus.REJECTED, OutboxStatus.CANCELLED)
_NO_TIME = ("RATE_LIMITED", "DEADLINE")  # no slot before the deadline: not a failure


def _pairs(value: Any, depth: int = 0) -> Iterator[tuple[str, str]]:
    """Every (key, string value) in an unknown JSON shape."""
    if depth > 6:
        return
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(item, str):
                yield str(key).lower().replace("_", ""), item
            else:
                yield from _pairs(item, depth + 1)
    elif isinstance(value, list):
        for item in value[:100]:
            yield from _pairs(item, depth + 1)


class NdrIngest:
    def __init__(self, store: Store, tms: TmsClientFactory, writeback: Writeback,
                 agent: AgentService, clock: Clock, settings: Any) -> None:
        self._store = store
        self._tms = tms
        self._writeback = writeback
        self._agent = agent
        self._clock = clock
        self._settings = settings

    # -- entry points ---------------------------------------------------------
    def tick(self, *, deadline: Deadline) -> TickReport:
        now = self._clock.now()
        owner = uuid.uuid4().hex
        ttl = max(TICK_LOCK_TTL_S, int(deadline.remaining_s(now) * 3))
        if not self._store.locks.acquire("tick", owner, now=now, ttl_s=ttl):
            return TickReport(skipped=True)
        report = TickReport()
        try:
            tenant = self._tenant()
            self._step(report, "drain", self._drain, deadline)
            if tenant:
                self._step(report, "reconcile", self._reconcile, deadline, tenant)
            self._step(report, "timers", self._timers, deadline)
            if tenant:
                self._step(report, "webhook", self._register_webhook, deadline, tenant)
                self._step(report, "poll", self._poll, deadline, tenant)
                self._step(report, "contact", self._contact, deadline, tenant)
        finally:
            self._store.locks.release("tick", owner)
        return report

    def on_webhook(self, payload: Mapping[str, Any], *, deadline: Deadline) -> None:
        """The body is only a hint: take the AWB and read the NDR from the TMS.
        Anything missed here is found by polling."""
        tenant = self._tenant()
        if tenant is None:
            return
        pairs = list(_pairs(payload))
        ids = {value for key, value in pairs if key == "ndrid"}
        if ids and all(self._store.ndrs.get(tenant, i) for i in ids):
            return  # a repeat delivery costs no TMS call
        awbs = dict.fromkeys(v for k, v in pairs if k in ("awb", "awbno", "awbnumber")
                             and _AWB.fullmatch(v))
        if not awbs:
            log.warning("webhook without a usable awb")
        for awb in list(awbs)[:MAX_WEBHOOK_AWBS]:
            try:
                # POLL priority: a flood of deliveries must not starve conversations.
                ndr = self._tms.for_tenant(tenant).find_ndr(
                    awb, priority=Priority.POLL, deadline=deadline)
                if ndr is not None and ndr.status != "closed":
                    self._ingest(tenant, ndr, "webhook")
            except Exception as exc:
                log.warning("webhook lookup failed", extra={"error_type": type(exc).__name__})

    # -- steps ----------------------------------------------------------------
    def _step(self, report: TickReport, name: str, step: Any, deadline: Deadline,
              *args: Any) -> None:
        if deadline.remaining_s(self._clock.now()) < MIN_STEP_S:
            return
        try:
            step(report, deadline, *args)
        except Exception as exc:
            self._failed(report, name, exc)

    def _failed(self, report: TickReport, step: str, exc: Exception) -> None:
        report.errors += 1
        log.error("tick step failed", extra={"step": step, "error_type": type(exc).__name__})

    def _drain(self, report: TickReport, deadline: Deadline) -> None:
        for entry in self._writeback.drain(deadline=deadline):
            if entry.status in _TERMINAL:
                self._resolved(report, entry)

    def _resolved(self, report: TickReport, entry: Any) -> None:
        try:
            self._agent.on_write_resolved(entry)
            report.writes_resolved += 1
        except Exception as exc:  # `_reconcile` offers it again next tick
            self._failed(report, "on_write_resolved", exc)

    def _reconcile(self, report: TickReport, deadline: Deadline, tenant: str) -> None:
        """A write can settle without the conversation hearing of it (the process
        died in between, or the agent raised). Offer those again."""
        for state in (State.PENDING_TMS, State.WRITING):
            for conv in self._store.conversations.search(tenant, state=state, limit=100):
                ids = [e.data.get("entry_id")
                       for e in self._store.timeline.for_shipment(tenant, conv.awb)
                       if e.conversation_id == conv.id and e.data.get("entry_id")
                       and e.data.get("action") != Action.OPT_OUT.value]
                entry = self._store.outbox.get(ids[-1]) if ids else None
                if entry is not None and entry.status in _TERMINAL:
                    self._resolved(report, entry)
                if deadline.remaining_s(self._clock.now()) < MIN_STEP_S:
                    return

    def _timers(self, report: TickReport, deadline: Deadline) -> None:
        # Every due timer goes to the agent, at any hour: it defers reminders to the
        # send window itself, while write recovery and handoffs must not wait.
        for conversation_id in self._store.conversations.due(self._clock.now(), TIMER_BATCH):
            if deadline.remaining_s(self._clock.now()) < MIN_STEP_S:
                return
            try:
                self._agent.on_timer(conversation_id, deadline=deadline)
                report.timers_fired += 1
            except Exception as exc:
                self._failed(report, "on_timer", exc)

    def _register_webhook(self, report: TickReport, deadline: Deadline, tenant: str) -> None:
        base = self._settings.public_base_url.rstrip("/")
        secret = self._settings.webhook_secret
        if not base or secret is None:
            return
        url = f"{base}/api/tms/webhook/{quote(secret.get_secret_value(), safe='')}"
        digest = hashlib.sha256(url.encode()).hexdigest()[:16]  # the URL holds a secret
        name, now = f"webhook:{tenant}", self._clock.now()
        stored = self._store.cursors.get(name)
        if stored:
            previous, at = stored.split("|", 1)
            if previous == digest and now - datetime.fromisoformat(at) < REGISTER_EVERY:
                return
        self._tms.for_tenant(tenant).register_webhook(url)
        self._store.cursors.set(name, f"{digest}|{now.isoformat()}")

    # -- polling --------------------------------------------------------------
    def _poll(self, report: TickReport, deadline: Deadline, tenant: str) -> None:
        """First the tail, where new NDRs appear; then carry on the full sweep,
        which catches anything that moved between pages (T8)."""
        reserve = CALLS_PER_CONTACT * self._settings.contact_batch if self._may_contact() else 0
        available = self._available(tenant)
        pages = min(available, max(MIN_POLL_PAGES, available - reserve))
        now = self._clock.now()
        # Leave part of the tick for contacting.
        within = Deadline(at=now + timedelta(seconds=deadline.remaining_s(now) * 0.6))
        sweep = f"poll:{tenant}:sweep"
        start = int(self._store.cursors.get(sweep) or 1)
        last = int(self._store.cursors.get(f"poll:{tenant}:last_page") or 0)
        try:
            if last:
                page: int | None = max(1, last - 1)
                if page > start:  # otherwise the sweep is about to read these
                    tail = min(2, pages)
                    while page is not None and tail:
                        result = self._page(report, tenant, page, within)
                        page, tail, pages = self._next(result, page), tail - 1, pages - 1
            page = start
            while page is not None and pages > 0:
                result = self._page(report, tenant, page, within)
                page, pages = self._next(result, page), pages - 1
                self._store.cursors.set(sweep, str(page or 1))
        except TmsUnavailable as exc:  # the cursor still points at the unread page
            if getattr(exc, "code", "") not in _NO_TIME:
                raise

    def _page(self, report: TickReport, tenant: str, number: int, deadline: Deadline) -> NdrPage:
        self._spend(tenant, 1)
        result = self._tms.for_tenant(tenant).list_ndrs(
            page=number, priority=Priority.POLL, deadline=deadline)
        for ndr in result.data:
            try:
                report.ndrs_new += self._ingest(tenant, ndr, "poll")
            except Exception as exc:
                self._failed(report, "ingest", exc)
        self._store.cursors.set(f"poll:{tenant}:last_page",
                                str(max(1, math.ceil(result.total / max(1, result.per_page)))))
        return result

    @staticmethod
    def _next(result: NdrPage, current: int) -> int | None:
        return result.next_page if result.next_page and result.next_page > current else None

    def _ingest(self, tenant: str, ndr: NdrEvent, source: str) -> bool:
        """Dedupe by NDR id. True if new."""
        if not self._store.ndrs.upsert(tenant, ndr):
            return False
        now = self._clock.now()
        reason = ndr.reason_code if ndr.reason_code in set(ReasonCode) else "other"
        self._store.timeline.append(TimelineEvent(
            id=f"{int(now.timestamp() * 1_000_000):017d}-{uuid.uuid4().hex[:8]}",
            tenant_id=tenant, awb=ndr.awb, ndr_id=ndr.ndr_id, kind=TimelineKind.NDR_RECEIVED,
            data={"reason_code": reason, "attempt_no": ndr.attempt_no, "source": source},
            at=now))
        return True

    # -- contacting -----------------------------------------------------------
    def _may_contact(self) -> bool:
        return (self._settings.auto_contact and self._settings.contact_batch > 0
                and self._in_send_window(self._clock.now()))

    def _in_send_window(self, now: datetime) -> bool:
        hour = now.astimezone(IST).hour
        return self._settings.send_window_start_hour <= hour < self._settings.send_window_end_hour

    def _candidates(self, tenant: str) -> Iterator[tuple[str, str, str]]:
        """(ndr_id, awb, phone). First those whose opening never went out."""
        for conv in self._store.conversations.search(tenant, state=State.NEW, limit=50):
            if conv.channel in (Channel.WEB, Channel.TELEGRAM):
                ndr = self._store.ndrs.get(tenant, conv.ndr_id)
                if ndr is not None:
                    yield ndr.ndr_id, ndr.awb, ndr.customer.phone
        for ndr in self._store.ndrs.uncontacted(tenant, CANDIDATES):
            yield ndr.ndr_id, ndr.awb, ndr.customer.phone

    def _contact(self, report: TickReport, deadline: Deadline, tenant: str) -> None:
        if not self._may_contact():
            return
        room = min(self._settings.contact_batch, self._available(tenant) // CALLS_PER_CONTACT)
        for ndr_id, awb, phone in self._candidates(tenant):
            if room <= 0 or deadline.remaining_s(self._clock.now()) < MIN_STEP_S:
                return
            if self._store.opt_outs.is_opted_out(tenant, phone):
                continue
            # One entry per NDR that has been tried, so one bad NDR cannot be
            # retried every tick: "<tries>|<not before>".
            name, now = f"contact:{tenant}:{ndr_id}", self._clock.now()
            tries, _, not_before = (self._store.cursors.get(name) or "0|").partition("|")
            if not_before and now < datetime.fromisoformat(not_before):
                continue
            room -= 1
            self._spend(tenant, CALLS_PER_CONTACT)
            wait = timedelta(minutes=min(360, 2 ** min(int(tries), 9)))
            try:
                result = self._agent.start_conversation(tenant, awb, channel=Channel.WEB,
                                                        deadline=deadline)
                report.contacted += bool(result.messages)
            except Exception as exc:
                if getattr(exc, "code", "") in _NO_TIME:
                    return
                self._failed(report, "start_conversation", exc)
            self._store.cursors.set(name, f"{int(tries) + 1}|{(now + wait).isoformat()}")

    # -- helpers --------------------------------------------------------------
    def _tenant(self) -> str | None:
        """Only the tenant of TMS_API_KEY is polled."""
        key = self._settings.tms_api_key
        return self._store.tenants.register(key) if key else None

    def _spent(self, tenant: str) -> list[str]:
        cutoff = self._clock.now() - timedelta(seconds=60)
        stored = json.loads(self._store.cursors.get(f"background:{tenant}") or "[]")
        return [t for t in stored if datetime.fromisoformat(t) > cutoff]

    def _available(self, tenant: str) -> int:
        return max(0, BACKGROUND_PER_MINUTE - len(self._spent(tenant)))

    def _spend(self, tenant: str, calls: int) -> None:
        """Only called under the tick lock."""
        spent = self._spent(tenant) + [self._clock.now().isoformat()] * calls
        self._store.cursors.set(f"background:{tenant}", json.dumps(spent))
