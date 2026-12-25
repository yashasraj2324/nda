"""AgentService for the walking skeleton: open, propose a re-attempt, confirm, write.

Also handles a bare "STOP". Everything else gets a clarifying question and no
write. Customer text is only ever classified: the shipment, tenant and action
always come from the stored conversation.

Logs hold ids and exception type names only.
"""

from __future__ import annotations

import logging
import time
import uuid
from contextlib import contextmanager
from typing import Iterator

from app.agent import dates
from app.agent.brands import Brands
from app.agent.rules import RulesClassifier
from app.agent.templates import EN, render
from app.contracts import (
    Action, Channel, ChannelAdapter, Classification, ClassifyContext, Clock, Conversation,
    Deadline, Draft, Event, HandoffReason, Intent, LLMClassifier, Message, NdrEvent,
    OptOutPayload, Outcome, OutboundMessage, OutboxEntry, OutboxStatus, OutcomeKind,
    ReattemptPayload, Redactor, SendBlocked, Sender, State, Store, TimelineEvent, TimelineKind,
    TmsClientFactory, TurnResult, WriteIntent, Writeback, WritebackResult, next_state,
)

log = logging.getLogger("app.agent")

_LOCK_TTL_S = 300
_BAD_INPUT = {"BAD_DATE", "SUNDAY", "BAD_SLOT"}
_STATE_CONFLICT = {"ALREADY_RTO", "ALREADY_SCHEDULED", "DIFFERENT_INTENT_EXISTS"}
_OPEN = (State.AWAITING_REPLY, State.COLLECTING, State.AWAITING_CONFIRM)


class NdrNotFound(LookupError):
    pass


class ConversationNotFound(LookupError):
    pass


class ConversationBusy(RuntimeError):
    pass


class _Turn:
    """The conversation being worked on and what this call has sent."""

    def __init__(self, conversation: Conversation) -> None:
        self.conv = conversation
        self.sent: list[OutboundMessage] = []

    def result(self) -> TurnResult:
        return TurnResult(conversation_id=self.conv.id, state=self.conv.state, messages=self.sent)


class Agent:
    def __init__(self, store: Store, tms: TmsClientFactory, writeback: Writeback,
                 channel: ChannelAdapter, redactor: Redactor, llm: LLMClassifier,
                 clock: Clock) -> None:
        self.store, self.tms, self.writeback, self.channel = store, tms, writeback, channel
        self.redactor, self.llm, self.clock = redactor, llm, clock
        self.rules = RulesClassifier()
        self.brands = Brands()

    # -- entry points -----------------------------------------------------------
    def start_conversation(self, tenant_id: str, awb: str, *, channel: Channel,
                           deadline: Deadline) -> TurnResult:
        client = self.tms.for_tenant(tenant_id)
        ndr = client.find_ndr(awb, deadline=deadline)
        if ndr is None or ndr.awb != awb:
            raise NdrNotFound("no NDR for this shipment")
        self.store.ndrs.upsert(tenant_id, ndr)
        now = self.clock.now()
        conv = self.store.conversations.create(Conversation(
            id=uuid.uuid4().hex, tenant_id=tenant_id, ndr_id=ndr.ndr_id, awb=ndr.awb,
            brand=ndr.brand, reason_code=ndr.reason_code, channel=channel,
            created_at=now, updated_at=now))
        with self._locked(conv.id):
            turn = _Turn(self._load(conv.id))
            if turn.conv.state is not State.NEW:
                return self._replay_opening(turn, ndr)
            if self.store.opt_outs.is_opted_out(tenant_id, ndr.customer.phone):
                self._move(turn, Event.OPT_OUT)
                return turn.result()
            shipment = client.get_shipment(ndr.awb, deadline=deadline)
            if shipment.opted_out:
                if ndr.customer.phone:
                    self.store.opt_outs.add(tenant_id, ndr.customer.phone, awb=ndr.awb,
                                            at=self.clock.now())
                self._move(turn, Event.OPT_OUT)
            elif shipment.status == "RTO_CONFIRMED":
                self._handoff(turn, HandoffReason.TMS_STATE_CONFLICT, "with_team")
            else:
                key = f"open.{ndr.reason_code}"
                if self._say(turn, key if key in EN else "open.other", brand=ndr.brand):
                    turn.conv.contacted_at = self.clock.now()
                    self._move(turn, Event.OPEN)
            return turn.result()

    def handle_message(self, conversation_id: str, text: str, *, deadline: Deadline,
                       client_msg_id: str | None = None) -> TurnResult:
        with self._locked(conversation_id):
            turn = _Turn(self._load(conversation_id))
            conv = turn.conv
            now = self.clock.now()
            if not self.store.conversations.add_message(Message(
                    id=uuid.uuid4().hex, conversation_id=conv.id, sender=Sender.CUSTOMER,
                    text=text, client_msg_id=client_msg_id, at=now)):
                return turn.result()
            self._event(conv, TimelineKind.MESSAGE_IN, {})
            ndr = self.store.ndrs.get(conv.tenant_id, conv.ndr_id)
            if ndr is None or conv.state in (State.OPTED_OUT, State.HUMAN):
                return turn.result()
            if self.store.opt_outs.is_opted_out(conv.tenant_id, ndr.customer.phone):
                self._move(turn, Event.OPT_OUT)
                return turn.result()

            found = self._classify(text, conv, deadline)
            conv.replied_at = now
            conv.language = found.language
            conv.due_at = None
            conv.unclear_count = conv.unclear_count + 1 if found.intent is Intent.UNCLEAR else 0

            if found.intent is Intent.OPT_OUT:
                self._opt_out(turn, ndr, deadline)
            elif conv.state in (State.WRITING, State.PENDING_TMS):
                self._pending(turn, found, deadline)
            elif conv.state is State.RESOLVED:
                self._resolved(turn, found)
            elif conv.state in _OPEN:
                self._open_turn(turn, found, deadline)
            else:  # NEW, CLOSED, HANDED_TO_OPS
                self._say(turn, "with_team")
                self._save(turn)
            return turn.result()

    def on_write_resolved(self, entry: OutboxEntry) -> None:
        """A tick settled a write we had reported as being processed."""
        if entry.conversation_id is None or entry.action is not Action.REATTEMPT:
            return
        with self._locked(entry.conversation_id):
            turn = _Turn(self._load(entry.conversation_id))
            if turn.conv.state not in (State.WRITING, State.PENDING_TMS):
                return
            if entry.status in (OutboxStatus.CONFIRMED, OutboxStatus.REJECTED,
                                OutboxStatus.CANCELLED):
                self._apply(turn, WritebackResult(status=entry.status, entry_id=entry.id,
                                                  error_code=entry.last_error_code))

    def on_timer(self, conversation_id: str, *, deadline: Deadline) -> TurnResult:
        """Reminders are not built yet: clear the timer and send nothing."""
        with self._locked(conversation_id):
            turn = _Turn(self._load(conversation_id))
            turn.conv.due_at = None
            self._save(turn)
            return turn.result()

    def take_over(self, conversation_id: str) -> None:
        raise NotImplementedError("human takeover is not built yet")

    def release(self, conversation_id: str) -> None:
        raise NotImplementedError("human takeover is not built yet")

    def operator_message(self, conversation_id: str, text: str) -> TurnResult:
        raise NotImplementedError("human takeover is not built yet")

    # -- classification ---------------------------------------------------------
    def _classify(self, text: str, conv: Conversation, deadline: Deadline) -> Classification:
        ctx = ClassifyContext(state=conv.state, reason_code=conv.reason_code,
                              pending_action=conv.draft.action)
        found = self.rules.classify(text, ctx)
        # Seam: when `found` is UNCLEAR, the NVIDIA System One decision model and then
        # self.llm go here, on self.redactor output only. Neither may on its own
        # trigger an opt-out or a write. No model is called yet.
        return found

    # -- turns ------------------------------------------------------------------
    def _open_turn(self, turn: _Turn, found: Classification, deadline: Deadline) -> None:
        conv, draft = turn.conv, turn.conv.draft
        confirming = conv.state is State.AWAITING_CONFIRM
        if found.intent is Intent.AFFIRM and confirming:
            self._write(turn, deadline)
        elif found.intent is Intent.DENY and confirming:
            conv.draft = Draft()
            self._say(turn, "no_ack")
            self._move(turn, Event.NO)
        elif found.intent is Intent.RESCHEDULE:
            self._propose(turn, found)
        else:
            if conv.unclear_count >= 2:
                conv.needs_ops = HandoffReason.LOW_CONFIDENCE  # flag only
            if confirming:
                self._say(turn, "clarify_confirm", day=draft.date, slot=draft.slot)
            else:
                self._say(turn, "clarify")
            self._save(turn)

    def _propose(self, turn: _Turn, found: Classification) -> None:
        """Merge what was just said into the draft, check it, read it back."""
        now = self.clock.now()
        draft = turn.conv.draft
        slot = found.slot or draft.slot
        day, why = draft.date, None
        if found.date_ref is not None:
            day = dates.resolve(found.date_ref, found.weekday, found.calendar_day, now)
            why = "out_of_window" if day is None else None
        if day is not None:
            why = dates.problem(day, now)

        if why:
            turn.conv.draft = Draft(action=Action.REATTEMPT, slot=slot)
            days = dates.open_days(now, slot) or dates.open_days(now)
            self._say(turn, f"reject.{why}", days=days)
            self._move(turn, Event.DETAIL)
        elif day is not None and slot is not None and slot not in dates.open_slots(day, now):
            turn.conv.draft = Draft(action=Action.REATTEMPT, date=day)
            self._say(turn, "reject.slot_over", slot=slot, slots=dates.open_slots(day, now),
                      days=[d for d in dates.open_days(now) if d != day])
            self._move(turn, Event.DETAIL)
        else:
            turn.conv.draft = Draft(action=Action.REATTEMPT, date=day, slot=slot)
            if day is None:
                self._say(turn, "ask_day", slot=slot, days=dates.open_days(now, slot))
                self._move(turn, Event.DETAIL)
            elif slot is None:
                self._say(turn, "ask_slot", day=day, slots=dates.open_slots(day, now))
                self._move(turn, Event.DETAIL)
            elif self._say(turn, "confirm", day=day, slot=slot):
                self._move(turn, Event.PROPOSE)
            else:  # read-back not sent: a "yes" must not count
                turn.conv.draft = Draft()
                self._move(turn, Event.DETAIL)

    def _write(self, turn: _Turn, deadline: Deadline) -> None:
        conv, draft = turn.conv, turn.conv.draft
        now = self.clock.now()
        if draft.date is None or draft.slot not in dates.open_slots(draft.date, now):
            # Time passed between the read-back and the yes.
            conv.draft = Draft(action=Action.REATTEMPT)
            why = (dates.problem(draft.date, now) if draft.date else None) or "day_over"
            self._say(turn, f"reject.{why}", days=dates.open_days(now))
            self._move(turn, Event.NO)
            return
        if Action.REATTEMPT not in self.brands.get(conv.brand).allowed_actions:
            self._handoff(turn, HandoffReason.CUSTOMER_ASKED, "handoff")
            return
        self._move(turn, Event.YES)  # persisted before the call: a crash leaves WRITING
        self._apply(turn, self._submit(turn.conv, deadline))

    def _submit(self, conv: Conversation, deadline: Deadline) -> WritebackResult:
        """Same draft, same intent, same idempotency key: safe to call again."""
        intent = WriteIntent(
            tenant_id=conv.tenant_id, ndr_id=conv.ndr_id, awb=conv.awb, action=Action.REATTEMPT,
            payload=ReattemptPayload(date=conv.draft.date, slot=conv.draft.slot),
            conversation_id=conv.id)
        try:
            return self.writeback.submit(intent, deadline=deadline)
        except Exception as exc:  # outcome unknown; never claim either way
            log.error("write submit failed", extra={"conversation_id": conv.id,
                                                    "error_type": type(exc).__name__})
            return WritebackResult(status=OutboxStatus.UNKNOWN, entry_id=None)

    def _apply(self, turn: _Turn, result: WritebackResult) -> None:
        conv, draft = turn.conv, turn.conv.draft
        now = self.clock.now()
        booked = ReattemptPayload(date=draft.date, slot=draft.slot)
        if result.status is OutboxStatus.CONFIRMED:
            conv.outcome = Outcome(kind=OutcomeKind.REATTEMPT, reattempt=booked,
                                   tms_confirmed=True, decided_at=now)
            conv.resolved_at = now
            if conv.needs_ops is HandoffReason.TMS_UNKNOWN:
                conv.needs_ops = None
            self._move(turn, Event.CONFIRMED)
            self._say(turn, "booked", day=booked.date, slot=booked.slot)
        elif (result.status in (OutboxStatus.REJECTED, OutboxStatus.CANCELLED)
              and result.error_code == "OPTED_OUT"):
            ndr = self.store.ndrs.get(conv.tenant_id, conv.ndr_id)
            if ndr and ndr.customer.phone:
                self.store.opt_outs.add(conv.tenant_id, ndr.customer.phone, awb=conv.awb, at=now)
            self._move(turn, Event.OPT_OUT)
        elif result.status is OutboxStatus.REJECTED and result.error_code in _BAD_INPUT:
            conv.draft = Draft(action=Action.REATTEMPT)
            self._move(turn, Event.RETRYABLE_REJECT)
            self._say(turn, "reject.out_of_window", days=dates.open_days(now))
        elif result.status in (OutboxStatus.REJECTED, OutboxStatus.CANCELLED):
            reason = (HandoffReason.TMS_STATE_CONFLICT if result.error_code in _STATE_CONFLICT
                      else HandoffReason.TMS_REJECTED)
            self._handoff(turn, reason, "handoff")
        else:
            conv.outcome = Outcome(kind=OutcomeKind.REATTEMPT, reattempt=booked,
                                   tms_confirmed=False, decided_at=now)
            conv.needs_ops = HandoffReason.TMS_UNKNOWN
            if conv.state is State.WRITING:
                self._move(turn, Event.UNKNOWN)
            else:
                self._save(turn)
            self._say(turn, "processing", day=booked.date, slot=booked.slot)

    def _pending(self, turn: _Turn, found: Classification, deadline: Deadline) -> None:
        if found.intent in (Intent.RESCHEDULE, Intent.DENY):
            turn.conv.needs_ops = HandoffReason.CHANGE_AFTER_CONFIRM
            self._save(turn)
            self._say(turn, "with_team")
        else:  # reconcile through the outbox
            self._apply(turn, self._submit(turn.conv, deadline))

    def _resolved(self, turn: _Turn, found: Classification) -> None:
        draft = turn.conv.draft
        same = found.intent is Intent.RESCHEDULE and self._matches(draft, found)
        if found.intent is Intent.AFFIRM or same:
            self._say(turn, "already_booked", day=draft.date, slot=draft.slot)
            self._save(turn)
        else:  # a change of mind, or something we cannot read: a person decides
            self._handoff(turn, HandoffReason.CHANGE_AFTER_CONFIRM, "change_to_ops")

    def _matches(self, draft: Draft, found: Classification) -> bool:
        day = (dates.resolve(found.date_ref, found.weekday, found.calendar_day, self.clock.now())
               if found.date_ref else draft.date)
        return day == draft.date and (found.slot or draft.slot) == draft.slot

    def _opt_out(self, turn: _Turn, ndr: NdrEvent, deadline: Deadline) -> None:
        conv = turn.conv
        now = self.clock.now()
        if ndr.customer.phone:
            self.store.opt_outs.add(conv.tenant_id, ndr.customer.phone, awb=conv.awb, at=now)
        conv.outcome = Outcome(kind=OutcomeKind.OPT_OUT, decided_at=now)
        self._move(turn, Event.OPT_OUT)
        self._event(conv, TimelineKind.OPTED_OUT, {})
        self._say(turn, "opt_out", is_opt_out_confirmation=True)
        try:
            result = self.writeback.submit(WriteIntent(
                tenant_id=conv.tenant_id, ndr_id=conv.ndr_id, awb=conv.awb, action=Action.OPT_OUT,
                payload=OptOutPayload(), conversation_id=conv.id), deadline=deadline)
            confirmed = result.status is OutboxStatus.CONFIRMED
        except Exception as exc:
            log.error("opt-out submit failed", extra={"conversation_id": conv.id,
                                                      "error_type": type(exc).__name__})
            confirmed = False
        conv.outcome.tms_confirmed = confirmed
        if not confirmed:
            conv.needs_ops = HandoffReason.TMS_UNKNOWN
        self._save(turn)

    # -- helpers ----------------------------------------------------------------
    def _replay_opening(self, turn: _Turn, ndr: NdrEvent) -> TurnResult:
        if (turn.conv.state is not State.OPTED_OUT
                and not self.store.opt_outs.is_opted_out(turn.conv.tenant_id, ndr.customer.phone)):
            for message in self.store.conversations.messages(turn.conv.id):
                if message.sender is Sender.AGENT:
                    turn.sent.append(OutboundMessage(text=message.text,
                                                     template_id=message.template_id))
                    break
        return turn.result()

    def _say(self, turn: _Turn, template_id: str, *, is_opt_out_confirmation: bool = False,
             **values) -> bool:
        message = render(template_id, tone=self.brands.get(turn.conv.brand).tone, **values)
        try:
            self.channel.send(turn.conv, message,
                              is_opt_out_confirmation=is_opt_out_confirmation)
        except SendBlocked:
            log.warning("send blocked", extra={"conversation_id": turn.conv.id,
                                               "template_id": message.template_id})
            return False
        turn.sent.append(message)
        return True

    def _handoff(self, turn: _Turn, reason: HandoffReason, template_id: str) -> None:
        turn.conv.needs_ops = reason
        self._event(turn.conv, TimelineKind.HANDED_TO_OPS, {"reason": reason.value})
        self._say(turn, template_id)
        if turn.conv.state is State.WRITING:
            self._move(turn, Event.REJECT)
        elif turn.conv.state is not State.HANDED_TO_OPS:
            self._move(turn, Event.HANDOFF)
        else:
            self._save(turn)

    def _move(self, turn: _Turn, event: Event) -> None:
        before = turn.conv.state
        turn.conv.state = next_state(before, event)
        self._save(turn)
        if turn.conv.state is not before:
            self._event(turn.conv, TimelineKind.STATE_CHANGED,
                        {"from": before.value, "to": turn.conv.state.value})

    def _save(self, turn: _Turn) -> None:
        turn.conv.updated_at = self.clock.now()
        turn.conv = self.store.conversations.save(turn.conv)

    def _event(self, conv: Conversation, kind: TimelineKind, data: dict) -> None:
        now = self.clock.now()
        self.store.timeline.append(TimelineEvent(
            id=f"{int(now.timestamp() * 1_000_000):017d}-{uuid.uuid4().hex[:8]}",
            tenant_id=conv.tenant_id, awb=conv.awb, ndr_id=conv.ndr_id, conversation_id=conv.id,
            kind=kind, data=data, at=now))

    def _load(self, conversation_id: str) -> Conversation:
        conv = self.store.conversations.get(conversation_id)
        if conv is None:
            raise ConversationNotFound("no such conversation")
        return conv

    @contextmanager
    def _locked(self, conversation_id: str) -> Iterator[None]:
        name, owner = f"conv:{conversation_id}", uuid.uuid4().hex
        for _ in range(100):  # about 10 s: a double submit waits for the first turn
            if self.store.locks.acquire(name, owner, now=self.clock.now(), ttl_s=_LOCK_TTL_S):
                break
            time.sleep(0.1)
        else:
            raise ConversationBusy("conversation is busy")
        try:
            yield
        finally:
            self.store.locks.release(name, owner)
