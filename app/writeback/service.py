"""The transactional outbox: the only path to a TMS write (architecture.md section 3).

Rules, in the order they are applied:
1. The intent, its deterministic key and the exact body are committed before
   anything is sent. The entry id is derived from the key, so the same intent
   always finds the same row, in this process or after a restart.
2. Every send happens under a lease and after a successful shipment read. If the
   read shows our write (`ref:` in the timeline, or the state it sets), it is
   confirmed and nothing is sent.
3. 5xx, timeout or a dead process leaves the outcome unknown: read, then resend
   the same key and body. 4xx rejects; after an unknown attempt only once a read
   shows the write did not land.

Nothing is resent while an earlier attempt may still be running: in this process
an in-flight registry says so whatever the clock does, and across processes the
lease, restarted just before the POST, far outlasts one bounded request. There is
no separate start-up step: a dead process leaves no registry, only a lease, and
`drain` (or `submit` of the same intent) reconciles the entry once it expires.
"""

from __future__ import annotations

import hashlib
import logging
import random
import threading
import time
import uuid
from datetime import timedelta
from typing import Any, Callable

from app.contracts import (
    Action,
    Clock,
    Deadline,
    OutboxEntry,
    OutboxStatus,
    Priority,
    Shipment,
    Store,
    TimelineEvent,
    TimelineKind,
    TmsClientFactory,
    TmsError,
    TmsUnavailable,
    WritebackResult,
    WriteIntent,
    idempotency_key,
    request_body,
    write_ref,
)
from app.tms.client import NotApplied

log = logging.getLogger("app.writeback")

LEASE_S = 120  # from the start of an attempt, and again from the start of its POST
SEND_MARGIN_S = 30  # every call must end this long before the lease does
TIMEOUT_SETTLE_S = 10.0  # after a timeout the TMS may still be applying the write
MAX_INLINE_ROUNDS = 6  # per submit; after that the tick takes over
MAX_WAIT_S = 20.0  # longest inline sleep for an entry to become due
BACKOFF_CAP_S = 300.0  # waits above MAX_WAIT_S are left to the tick

TERMINAL = (OutboxStatus.CONFIRMED, OutboxStatus.REJECTED, OutboxStatus.CANCELLED)


# Entries this process is working on. Module level: shared by every instance here.
_in_flight: set[str] = set()
_in_flight_lock = threading.Lock()


def entry_id_for(key: str) -> str:
    return "ob_" + hashlib.sha256(key.encode()).hexdigest()[:30]


def _landed(action: Action, body: dict[str, Any], key: str, shipment: Shipment) -> bool:
    """Does the shipment show this write? Table in docs/tms-api.md."""
    ref = write_ref(key)

    def in_timeline(event: str) -> bool:
        return any(e.event == event and ref in e.detail.split() for e in shipment.timeline)

    if action is Action.REATTEMPT:
        return in_timeline("REATTEMPT_SCHEDULED")
    if action is Action.RTO:
        return in_timeline("RTO_CONFIRMED")
    if action is Action.ADDRESS:
        address = shipment.address
        return (address.line1, address.landmark, address.city, address.pincode) == (
            body["line1"], body["landmark"], body["city"], body["pincode"])
    if action is Action.PAYMENT_MODE:
        return shipment.payment_mode == "PREPAID_PENDING" or bool(shipment.payment_link)
    return shipment.opted_out


def _conflict(action: Action, shipment: Shipment) -> str | None:
    """Why this write must not be sent. Call only after `_landed` said no."""
    if action is Action.OPT_OUT:
        return None
    if shipment.opted_out:
        return "OPTED_OUT"
    if shipment.status == "RTO_CONFIRMED":
        return "ALREADY_RTO"  # T4: the TMS would accept it and undo the return
    if action is Action.REATTEMPT and shipment.status == "REATTEMPT_SCHEDULED":
        return "ALREADY_SCHEDULED"  # T3: the TMS would book a second one
    return None


def _matches(action: Action, body: dict[str, Any], response: Shipment) -> bool:
    """A 200 must describe our write, not a replay of something else (T2)."""
    if action is not Action.REATTEMPT:
        return True
    attempt = response.next_attempt
    return (response.status == "REATTEMPT_SCHEDULED" and attempt is not None
            and (attempt.date, attempt.slot) == (body["date"], body["slot"]))


def _summary(shipment: Shipment) -> dict[str, Any]:
    """What we keep of a response: no address."""
    return shipment.model_dump(
        mode="json", include={"status", "payment_mode", "next_attempt", "payment_link"})


class OutboxWriteback:
    def __init__(self, store: Store, tms: TmsClientFactory, clock: Clock, *,
                 sleep: Callable[[float], None] | None = None,
                 rng: random.Random | None = None) -> None:
        self._store = store
        self._tms = tms
        self._clock = clock
        self._sleep = sleep or getattr(tms, "sleep", time.sleep)
        self._rng = rng or random.Random()
        # Entries a caller was told are unknown. Another worker may settle one, so
        # that no later drain sees it change: report it from here instead.
        self._owed: set[str] = set()

    # -- public ---------------------------------------------------------------
    def submit(self, intent: WriteIntent, *, deadline: Deadline) -> WritebackResult:
        key = idempotency_key(intent)
        entry_id = entry_id_for(key)
        entry = self._store.outbox.get(entry_id)
        snapshot: Shipment | None = None
        if entry is None:
            entry, snapshot, refusal = self._create(intent, key, entry_id, deadline)
            if refusal is not None:
                return refusal
        assert entry is not None
        entry = self._drive(entry, deadline, snapshot)
        if entry.status not in TERMINAL:
            self._owed.add(entry.id)
        return self._result(entry)

    def drain(self, *, deadline: Deadline, limit: int = 20) -> list[OutboxEntry]:
        changed: list[OutboxEntry] = []
        for entry in self._store.outbox.due(self._clock.now(), limit):
            if deadline.remaining_s(self._clock.now()) <= 0:
                break
            try:
                after = self._attempt(entry, self._tms.for_tenant(entry.tenant_id), deadline, None)
            except Exception as exc:  # one bad entry must not stop the rest
                log.error("outbox drain failed", extra={"entry_id": entry.id,
                                                        "error": type(exc).__name__})
                continue
            if after is not None and after.status != entry.status:
                changed.append(after)
        reported = {e.id for e in changed}
        for entry_id in list(self._owed):
            settled = self._store.outbox.get(entry_id)
            if settled is None or settled.status in TERMINAL:
                self._owed.discard(entry_id)
                if settled is not None and entry_id not in reported:
                    changed.append(settled)
        return changed

    # -- creating -------------------------------------------------------------
    def _create(self, intent: WriteIntent, key: str, entry_id: str, deadline: Deadline,
                ) -> tuple[OutboxEntry | None, Shipment | None, WritebackResult | None]:
        """Preflight, then persist. Returns (entry, preflight read, refusal)."""
        body = request_body(intent)
        shipment: Shipment | None = None
        try:
            shipment = self._tms.for_tenant(intent.tenant_id).get_shipment(
                intent.awb, priority=Priority.WRITE, deadline=deadline)
        except TmsError as exc:
            return None, None, self._refuse(intent, exc.code)
        except TmsUnavailable:
            pass  # keep the confirmed intent; it is read again before any send
        if shipment is not None and not _landed(intent.action, body, key, shipment):
            conflict = _conflict(intent.action, shipment)
            if conflict is not None:
                if conflict == "ALREADY_SCHEDULED" and self._queued_before(intent):
                    conflict = "DIFFERENT_INTENT_EXISTS"  # ours, with another date or slot
                return None, None, self._refuse(intent, conflict)

        now = self._clock.now()
        new = OutboxEntry(
            id=entry_id, tenant_id=intent.tenant_id, ndr_id=intent.ndr_id, awb=intent.awb,
            action=intent.action, idempotency_key=key, body=body,
            conversation_id=intent.conversation_id, next_attempt_at=now,
            created_at=now, updated_at=now)
        entry = self._store.outbox.add(new)
        if entry.idempotency_key != key:  # one write per (tenant, ndr, action)
            return None, None, self._refuse(intent, "DIFFERENT_INTENT_EXISTS")
        self._record(entry, TimelineKind.WRITE_QUEUED)
        return entry, shipment, None

    def _queued_before(self, intent: WriteIntent) -> bool:
        return any(e.kind is TimelineKind.WRITE_QUEUED and e.ndr_id == intent.ndr_id
                   and e.data.get("action") == intent.action.value
                   for e in self._store.timeline.for_shipment(intent.tenant_id, intent.awb))

    def _refuse(self, intent: WriteIntent, code: str) -> WritebackResult:
        self._append(intent.tenant_id, intent.awb, intent.ndr_id, intent.conversation_id,
                     TimelineKind.WRITE_REJECTED,
                     {"action": intent.action.value, "error_code": code, "sent": False})
        return WritebackResult(status=OutboxStatus.REJECTED, entry_id=None, error_code=code)

    # -- sending --------------------------------------------------------------
    def _drive(self, entry: OutboxEntry, deadline: Deadline,
               snapshot: Shipment | None) -> OutboxEntry:
        """Attempt until final, out of rounds or out of time."""
        client = self._tms.for_tenant(entry.tenant_id)
        for _ in range(MAX_INLINE_ROUNDS):
            if entry.status in TERMINAL:
                break
            now = self._clock.now()
            busy = (entry.status is OutboxStatus.SENDING and entry.lease_until is not None
                    and entry.lease_until > now)
            if busy:
                break  # another worker (or a dead one) holds it
            wait = (entry.next_attempt_at - now).total_seconds()
            if wait > 0:
                if wait > MAX_WAIT_S or wait >= deadline.remaining_s(now):
                    break
                self._sleep(wait)
            if deadline.remaining_s(self._clock.now()) <= 0:
                break
            after = self._attempt(entry, client, deadline, snapshot)
            snapshot = None
            if after is None:
                entry = self._store.outbox.get(entry.id) or entry
                break
            entry = after
        return entry

    def _attempt(self, entry: OutboxEntry, client: Any, deadline: Deadline,
                 snapshot: Shipment | None) -> OutboxEntry | None:
        """Lease, read, send at most once. None if someone else has the entry."""
        with _in_flight_lock:
            if entry.id in _in_flight:
                return None  # an expired lease does not make a running send dead
            _in_flight.add(entry.id)
        try:
            return self._leased_attempt(entry, client, deadline, snapshot)
        finally:
            with _in_flight_lock:
                _in_flight.discard(entry.id)

    def _leased_attempt(self, entry: OutboxEntry, client: Any, deadline: Deadline,
                        snapshot: Shipment | None) -> OutboxEntry | None:
        now = self._clock.now()
        until = now + timedelta(seconds=LEASE_S)
        leased = self._store.outbox.lease(entry.id, now=now, until=until)
        if leased is None:
            return None
        # Calls must end before the lease does.
        within = Deadline(at=min(deadline.at, until - timedelta(seconds=SEND_MARGIN_S)))
        sent_before = leased.attempts  # > 0: an earlier request may have landed
        # T6: after an opt-out the TMS refuses every other write, so it goes last.
        if leased.action is Action.OPT_OUT and self._earlier_unsettled(leased):
            return self._defer(leased, "AFTER_EARLIER_WRITE")
        # A preflight read is only current if nothing was sent since.
        shipment = snapshot if sent_before == 0 else None
        if shipment is None:
            try:
                shipment = client.get_shipment(leased.awb, priority=Priority.WRITE, deadline=within)
            except TmsError as exc:
                if sent_before == 0:
                    return self._finish(leased, OutboxStatus.REJECTED, exc.code)
                return self._defer(leased, exc.code)
            except TmsUnavailable as exc:
                return self._defer(leased, getattr(exc, "code", "UNAVAILABLE"))

        if _landed(leased.action, leased.body, leased.idempotency_key, shipment):
            return self._confirm(leased, shipment, via="read")
        conflict = _conflict(leased.action, shipment)
        if conflict is not None:
            status = OutboxStatus.CANCELLED if sent_before == 0 else OutboxStatus.REJECTED
            return self._finish(leased, status, conflict)

        # Persist "a request is going out" first: a crash from here means unknown.
        leased.attempts = sent_before + 1
        leased.updated_at = self._clock.now()
        leased.lease_until = leased.updated_at + timedelta(seconds=LEASE_S)
        self._store.outbox.update(leased)
        within = Deadline(at=min(deadline.at,
                                 leased.lease_until - timedelta(seconds=SEND_MARGIN_S)))
        try:
            response = client.send_write(awb=leased.awb, action=leased.action, body=leased.body,
                                         key=leased.idempotency_key, deadline=within)
        except NotApplied as exc:
            leased.attempts = sent_before
            return self._defer(leased, exc.code)
        except TmsUnavailable as exc:
            return self._defer(leased, getattr(exc, "code", "UNAVAILABLE"))
        except TmsError as exc:
            if sent_before == 0:
                return self._finish(leased, OutboxStatus.REJECTED, exc.code)
            # The earlier, unknown attempt may be what caused this 4xx.
            try:
                shipment = client.get_shipment(leased.awb, priority=Priority.WRITE,
                                               deadline=within)
            except (TmsError, TmsUnavailable):
                return self._defer(leased, exc.code)
            if _landed(leased.action, leased.body, leased.idempotency_key, shipment):
                return self._confirm(leased, shipment, via="read")
            return self._finish(leased, OutboxStatus.REJECTED, exc.code)
        if not _matches(leased.action, leased.body, response):
            return self._defer(leased, "RESPONSE_MISMATCH")
        return self._confirm(leased, response, via="response")

    def _earlier_unsettled(self, opt_out: OutboxEntry) -> bool:
        ids = {e.data.get("entry_id")
               for e in self._store.timeline.for_shipment(opt_out.tenant_id, opt_out.awb)
               if e.kind is TimelineKind.WRITE_QUEUED
               and e.data.get("action") != Action.OPT_OUT.value}
        others = (self._store.outbox.get(i) for i in ids if i)
        return any(o is not None and o.status not in TERMINAL for o in others)

    # -- recording ------------------------------------------------------------
    def _confirm(self, entry: OutboxEntry, shipment: Shipment, *, via: str) -> OutboxEntry:
        entry.status = OutboxStatus.CONFIRMED
        entry.result = _summary(shipment)
        entry.last_error_code = None
        entry.lease_until = None
        entry.updated_at = self._clock.now()
        self._record(entry, TimelineKind.WRITE_CONFIRMED, via=via)
        self._store.outbox.update(entry)
        return entry

    def _finish(self, entry: OutboxEntry, status: OutboxStatus, code: str) -> OutboxEntry:
        entry.status = status
        entry.last_error_code = code
        entry.lease_until = None
        entry.updated_at = self._clock.now()
        self._record(entry, TimelineKind.WRITE_REJECTED, error_code=code, status=status.value)
        self._store.outbox.update(entry)
        return entry

    def _defer(self, entry: OutboxEntry, code: str) -> OutboxEntry:
        """Release the lease and try again later. PENDING if nothing ever went out."""
        now = self._clock.now()
        previous = entry.last_error_code
        delay = min(BACKOFF_CAP_S, 2.0 ** min(entry.attempts, 9))
        entry.status = OutboxStatus.UNKNOWN if entry.attempts else OutboxStatus.PENDING
        delay *= self._rng.uniform(0.5, 1.0)
        if code == "TIMEOUT" and entry.attempts:
            delay = max(delay, TIMEOUT_SETTLE_S)
        entry.next_attempt_at = now + timedelta(seconds=delay)
        entry.last_error_code = code
        entry.lease_until = None
        entry.updated_at = now
        self._store.outbox.update(entry)
        if entry.attempts or code != previous:
            self._record(entry, TimelineKind.WRITE_UNKNOWN, error_code=code,
                         sent=entry.attempts > 0)
        return entry

    def _record(self, entry: OutboxEntry, kind: TimelineKind, **data: Any) -> None:
        fields = {"action": entry.action.value, "entry_id": entry.id, "attempts": entry.attempts}
        if entry.action is Action.REATTEMPT:
            fields.update(date=entry.body["date"], slot=entry.body["slot"])
        self._append(entry.tenant_id, entry.awb, entry.ndr_id, entry.conversation_id, kind,
                     {**fields, **data})

    def _append(self, tenant_id: str, awb: str, ndr_id: str, conversation_id: str | None,
                kind: TimelineKind, data: dict[str, Any]) -> None:
        now = self._clock.now()
        self._store.timeline.append(TimelineEvent(
            id=f"{int(now.timestamp() * 1_000_000):017d}-{uuid.uuid4().hex[:12]}",
            tenant_id=tenant_id, awb=awb, ndr_id=ndr_id, conversation_id=conversation_id,
            kind=kind, data=data, at=now))

    @staticmethod
    def _result(entry: OutboxEntry) -> WritebackResult:
        status = entry.status if entry.status in TERMINAL else OutboxStatus.UNKNOWN
        link = (entry.result or {}).get("payment_link")
        return WritebackResult(status=status, entry_id=entry.id,
                               error_code=entry.last_error_code, payment_link=link)
