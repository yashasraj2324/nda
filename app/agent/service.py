"""AgentService: the one conversation path for web chat, eval hooks, ingest, tick
and console.

Deterministic code decides every action. Rules read the message; the injected
LLM classifier is asked only when rules cannot, sees redacted text only, and can
never opt a customer out or confirm a write. A write happens only after a plain
"yes" to a read-back, and only through the writeback outbox. The shipment and
tenant always come from the stored conversation, never from customer text.

Logs hold AWBs and exception type names only. Never the conversation id: it is the
credential for the chat page.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, Iterator

from app.agent import dates, extract, rules
from app.agent.brands import Brands
from app.agent.templates import EN, render, support_text
from app.agent.text import detect_language
from app.contracts import (
    IST, Action, AddressPayload, Channel, ChannelAdapter, Classification, ClassifyContext, Clock,
    Conversation, Deadline, Draft, Event, HandoffReason, Intent, KnownPII, Language, LLMClassifier,
    Message, NdrEvent, OptOutPayload, Outcome, OutboundMessage, OutboxEntry, OutboxStatus,
    OutcomeKind, PaymentModePayload, ReasonCode, ReattemptPayload, Redactor, RtoPayload,
    SendBlocked, Sender, State, Store, TimelineEvent, TimelineKind, TmsClientFactory, TmsError,
    TRANSITIONS, TmsUnavailable, TurnResult, VersionConflict, WriteIntent, Writeback, WritebackResult, next_state,
    telegram_token_hash,
)

log = logging.getLogger("app.agent")

_LOCK_TTL_S = 10  # a dead process frees its conversations this soon
_LOCK_BEAT_S = 2.0
_LLM_MIN_CONFIDENCE = 0.7
_MAX_TEXT = 2000
_RECOVER_AFTER = timedelta(minutes=5)  # a write or opt-out that may never have been queued
_BAD_DATE = {"BAD_DATE", "SUNDAY", "BAD_SLOT"}
_BAD_PIN = {"BAD_PINCODE", "NOT_SERVICEABLE"}
_STATE_CONFLICT = {"ALREADY_RTO", "ALREADY_SCHEDULED", "DIFFERENT_INTENT_EXISTS"}
_OPEN = (State.AWAITING_REPLY, State.COLLECTING, State.AWAITING_CONFIRM)
_IN_FLIGHT = (State.WRITING, State.PENDING_TMS)
_TAMIL_CITIES = {"chennai", "coimbatore"}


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
                 clock: Clock, settings: Any = None) -> None:
        self.store, self.tms, self.writeback, self.channel = store, tms, writeback, channel
        self.redactor, self.llm, self.clock = redactor, llm, clock
        self.rules = rules.RulesClassifier()
        self.brands = Brands()
        self.reminder_after = timedelta(minutes=getattr(settings, "reminder_after_minutes", 120))
        self.handoff_after = timedelta(minutes=getattr(settings, "handoff_after_minutes", 120))
        self.window = (getattr(settings, "send_window_start_hour", 9),
                       getattr(settings, "send_window_end_hour", 21))
        self.ops_contact = getattr(settings, "ops_contact", "")

    # -- entry points -----------------------------------------------------------
    def start_conversation(self, tenant_id: str, awb: str, *, channel: Channel,
                           deadline: Deadline) -> TurnResult:
        client = self.tms.for_tenant(tenant_id)
        ndr = client.find_ndr(awb, deadline=deadline)
        if ndr is None or ndr.awb != awb:
            raise NdrNotFound("no NDR for this shipment")
        new = self.store.ndrs.upsert(tenant_id, ndr)
        now = self.clock.now()
        if new:
            reason = ndr.reason_code if ndr.reason_code in set(ReasonCode) else "other"
            self.store.timeline.append(TimelineEvent(
                id=f"{int(now.timestamp() * 1_000_000):017d}-{uuid.uuid4().hex[:8]}",
                tenant_id=tenant_id, awb=ndr.awb, ndr_id=ndr.ndr_id,
                kind=TimelineKind.NDR_RECEIVED, at=now,
                data={"reason_code": reason, "attempt_no": ndr.attempt_no,
                      "source": channel.value}))
        conv = self.store.conversations.create(Conversation(
            id=uuid.uuid4().hex, tenant_id=tenant_id, ndr_id=ndr.ndr_id, awb=ndr.awb,
            brand=ndr.brand, reason_code=ndr.reason_code, channel=channel,
            created_at=now, updated_at=now))
        with self._locked(conv.id):
            turn = _Turn(self._load(conv.id))
            if turn.conv.state is not State.NEW:
                return self._replay_opening(turn, ndr)
            self._first_contact(turn, ndr, deadline)
            return turn.result()

    def connect_telegram(self, token: str, chat_id: int, *,
                         deadline: Deadline) -> TurnResult | None:
        """Redeem a "/start <token>" link, then say where things stand. None if
        the token is unknown, used or expired."""
        conversation_id = self.store.telegram.redeem(
            telegram_token_hash(token), chat_id, now=self.clock.now())
        if conversation_id is None:
            return None
        try:
            return self._greet_telegram(conversation_id, deadline)
        except ConversationBusy:  # linked all the same: `_load` reads the binding
            conv = self._load(conversation_id)
            return TurnResult(conversation_id=conv.id, state=conv.state, messages=[])

    def _greet_telegram(self, conversation_id: str, deadline: Deadline) -> TurnResult:
        with self._locked(conversation_id):
            turn = _Turn(self._load(conversation_id))
            turn.conv.channel = Channel.TELEGRAM
            self._save(turn)
            conv = turn.conv
            ndr = self.store.ndrs.get(conv.tenant_id, conv.ndr_id)
            if ndr is None or conv.state in (State.OPTED_OUT, State.HUMAN):
                return turn.result()
            if self.store.opt_outs.is_opted_out(conv.tenant_id, ndr.customer.phone):
                self._move(turn, Event.OPT_OUT)
            elif conv.state is State.NEW:
                try:
                    self._first_contact(turn, ndr, deadline)
                except (TmsError, TmsUnavailable) as exc:  # opt-out unverified: send nothing
                    log.warning("telegram opening not sent", extra={
                        "awb": conv.awb, "error_type": type(exc).__name__})
                    turn.conv.needs_ops = HandoffReason.TMS_UNKNOWN
                    self._move(turn, Event.HANDOFF)
            else:
                self._where_things_stand(turn, ndr)
            return turn.result()

    def _first_contact(self, turn: _Turn, ndr: NdrEvent, deadline: Deadline) -> None:
        """The opening, unless the TMS says there is nothing to open."""
        shipment = self.tms.for_tenant(turn.conv.tenant_id).get_shipment(
            ndr.awb, deadline=deadline)
        if shipment.opted_out:
            self._remember_opt_out(turn.conv, ndr)
            self._move(turn, Event.OPT_OUT)
        elif shipment.status == "RTO_CONFIRMED":
            self._handoff(turn, HandoffReason.TMS_STATE_CONFLICT, "with_team")
        elif self._open(turn, ndr):
            turn.conv.contacted_at = self.clock.now()
            turn.conv.due_at = self.clock.now() + self.reminder_after
            self._move(turn, Event.OPEN)

    def _where_things_stand(self, turn: _Turn, ndr: NdrEvent) -> None:
        """One reviewed message for a conversation that moves to a new chat. It
        never changes what a later "yes" would confirm without reading it back."""
        conv, draft = turn.conv, turn.conv.draft
        if conv.state is State.AWAITING_REPLY or self._was_silent(conv):
            self._open(turn, ndr)
        elif conv.state is State.AWAITING_CONFIRM and draft.action:
            self._repeat_read_back(turn)
        elif conv.state is State.COLLECTING:
            self._repeat_question(turn)
        elif conv.state in _IN_FLIGHT or (
                conv.state is State.RESOLVED and conv.needs_ops is HandoffReason.TMS_UNKNOWN):
            self._say(turn, "processing")
        elif conv.state is State.RESOLVED:
            booked = conv.outcome.reattempt if conv.outcome else None
            if booked:
                self._say(turn, "already_booked", day=booked.date, slot=booked.slot)
            elif draft.action is Action.REATTEMPT and draft.date and draft.slot:
                self._repeat_read_back(turn)
            else:
                self._say(turn, "already_done")
        elif conv.state is State.CLOSED:
            self._say(turn, "close_abuse",
                      contact=self.ops_contact or support_text(conv.brand, self._lang(conv)))
        else:  # HANDED_TO_OPS
            self._say(turn, "with_team")

    def _repeat_read_back(self, turn: _Turn) -> None:
        conv, draft = turn.conv, turn.conv.draft
        values: dict[str, Any] = {}
        if draft.action is Action.REATTEMPT:
            unfixed = (conv.reason_code == ReasonCode.ADDRESS_ISSUE
                       and conv.state is not State.RESOLVED)
            template_id = "confirm_same_address" if unfixed else "confirm"
            values = {"day": draft.date, "slot": draft.slot}
        elif draft.action is Action.ADDRESS:
            template_id = "confirm_address"
            values = {"line1": draft.line1, "landmark": draft.landmark, "pincode": draft.pincode}
            if draft.date and draft.slot:
                template_id = "confirm_address_slot"
                values.update(day=draft.date, slot=draft.slot)
        else:
            template_id = "confirm_prepaid" if draft.action is Action.PAYMENT_MODE else "confirm_rto"
        self._read_back(turn, draft, template_id, **values)

    def _repeat_question(self, turn: _Turn) -> None:
        conv, draft, now = turn.conv, turn.conv.draft, self.clock.now()
        if draft.action is Action.ADDRESS or (
                draft.action is None and conv.reason_code == ReasonCode.ADDRESS_ISSUE):
            missing = [n for n in ("line1", "landmark", "pincode") if not getattr(draft, n)]
            one = len(missing) == 1 or missing == ["landmark", "pincode"]
            self._say(turn, f"ask_{missing[0]}" if one else "ask_address")
        elif draft.date and not draft.slot and dates.open_slots(draft.date, now):
            self._say(turn, "ask_slot", day=draft.date, slots=dates.open_slots(draft.date, now))
        elif draft.slot and not draft.date and dates.open_days(now, draft.slot):
            self._say(turn, "ask_day", slot=draft.slot, days=dates.open_days(now, draft.slot))
        else:
            self._say(turn, "ask")

    def handle_message(self, conversation_id: str, text: str, *, deadline: Deadline,
                       client_msg_id: str | None = None) -> TurnResult:
        text = text[:_MAX_TEXT]
        # An opt-out is recorded before anything that can be busy or fail.
        stop = self._is_stop(conversation_id, text)
        if stop:
            self._record_stop(conversation_id)
        try:
            return self._message_turn(conversation_id, text, deadline, client_msg_id)
        except VersionConflict:
            log.warning("conversation changed during a turn")
            return self._after_conflict(conversation_id, deadline)
        except ConversationBusy:
            if not stop:
                raise
            conv = self._load(conversation_id)
            if not self._store_inbound(conv, text, client_msg_id):
                return TurnResult(conversation_id=conv.id, state=conv.state, messages=[])
            return self._stop_unlocked(conv, deadline)

    def _after_conflict(self, conversation_id: str, deadline: Deadline) -> TurnResult:
        """Reply from what was saved: read back again, or say where things stand.
        Never writes anything new (an owed opt-out excepted)."""
        with self._locked(conversation_id):
            turn = _Turn(self._load(conversation_id))
            conv = turn.conv
            ndr = self.store.ndrs.get(conv.tenant_id, conv.ndr_id)
            if ndr is None:
                return turn.result()
            if self._owes_stop(conv):
                self._opt_out(turn, ndr, deadline)
            elif conv.state not in (State.OPTED_OUT, State.HUMAN):
                self._where_things_stand(turn, ndr)
            return turn.result()

    def stop_from_replaced_chat(self, conversation_id: str, *, deadline: Deadline) -> None:
        """STOP from a chat that a newer link replaced: it is still this customer."""
        self._record_stop(conversation_id)
        try:
            with self._locked(conversation_id):
                turn = _Turn(self._load(conversation_id))
                ndr = self.store.ndrs.get(turn.conv.tenant_id, turn.conv.ndr_id)
                if ndr and self._owes_stop(turn.conv):
                    self._opt_out(turn, ndr, deadline)
        except ConversationBusy:
            self._stop_unlocked(self._load(conversation_id), deadline)

    def _is_stop(self, conversation_id: str, text: str) -> bool:
        return rules.is_opt_out(text) or self._agrees_to_stop(self._load(conversation_id), text)

    def _record_stop(self, conversation_id: str) -> None:
        """Takes no lock and saves no conversation. The timeline event marks this
        conversation as owing the confirmation and the TMS write."""
        conv = self._load(conversation_id)
        ndr = self.store.ndrs.get(conv.tenant_id, conv.ndr_id)
        if (ndr is None or not ndr.customer.phone or conv.state is State.OPTED_OUT
                or self.store.opt_outs.is_opted_out(conv.tenant_id, ndr.customer.phone)):
            return
        self._event(conv, TimelineKind.OPTED_OUT, {})
        self._remember_opt_out(conv, ndr)

    def _owes_stop(self, conv: Conversation) -> bool:
        return conv.state is not State.OPTED_OUT and any(
            e.kind is TimelineKind.OPTED_OUT and e.conversation_id == conv.id
            for e in self.store.timeline.for_shipment(conv.tenant_id, conv.awb))

    def _stop_unlocked(self, conv: Conversation, deadline: Deadline) -> TurnResult:
        """Another turn holds the conversation: confirm and tell the TMS now. The
        state is left to that turn; the timer or next message finishes it."""
        turn = _Turn(conv)
        if self._owes_stop(conv):
            self._say(turn, "opt_out", is_opt_out_confirmation=True)
            try:
                self._submit_opt_out(conv, deadline)
            except Exception as exc:
                log.error("opt-out submit failed", extra={"awb": conv.awb,
                                                          "error_type": type(exc).__name__})
        return turn.result()

    def _store_inbound(self, conv: Conversation, text: str, client_msg_id: str | None) -> bool:
        if not self.store.conversations.add_message(Message(
                id=uuid.uuid4().hex, conversation_id=conv.id, sender=Sender.CUSTOMER,
                text=text, client_msg_id=client_msg_id, at=self.clock.now())):
            return False
        self._event(conv, TimelineKind.MESSAGE_IN, {})
        return True

    def _message_turn(self, conversation_id: str, text: str, deadline: Deadline,
                      client_msg_id: str | None) -> TurnResult:
        with self._locked(conversation_id):
            turn = _Turn(self._load(conversation_id))
            conv = turn.conv
            now = self.clock.now()
            fresh = self._store_inbound(conv, text, client_msg_id)
            # A retry of a STOP whose turn failed still has to finish.
            if not fresh and not self._owes_stop(conv):
                return turn.result()
            ndr = self.store.ndrs.get(conv.tenant_id, conv.ndr_id)
            if ndr is None or conv.state is State.OPTED_OUT:
                return turn.result()
            language = detect_language(text)
            conv.language = language or conv.language
            if self._owes_stop(conv):
                conv.replied_at = now
                self._opt_out(turn, ndr, deadline)
                return turn.result()
            if self.store.opt_outs.is_opted_out(conv.tenant_id, ndr.customer.phone):
                self._move(turn, Event.OPT_OUT)
                return turn.result()
            conv.replied_at = now
            conv.due_at = None

            if conv.state is State.HUMAN:  # the operator owns it; only STOP is acted on
                if rules.is_opt_out(text):
                    self._opt_out(turn, ndr, deadline)
                else:
                    self._save(turn)
                return turn.result()

            if len(text) >= _MAX_TEXT:  # cut short: what was lost may take it back
                self._drop_read_back(turn)
            found = self._classify(text, turn.conv, ndr, deadline)
            turn.conv.language = language or turn.conv.language
            if found.intent is Intent.OPT_OUT or self._agrees_to_stop(turn.conv, text):
                self._opt_out(turn, ndr, deadline)
            elif found.source == "llm_opt_out" or (
                    found.intent is Intent.UNCLEAR and rules.maybe_opt_out(text)
                    and not extract.extract(text).found):
                self._say(turn, "ask_opt_out")
            elif turn.conv.state in _IN_FLIGHT:
                self._pending(turn, found, text, deadline)
            elif turn.conv.state is State.RESOLVED:
                self._resolved(turn, found, text, deadline)
            elif turn.conv.state in _OPEN or self._was_silent(turn.conv):
                self._open_turn(turn, ndr, found, text, deadline)
            elif turn.conv.state is State.CLOSED:
                if found.intent not in (Intent.ABUSE, Intent.UNCLEAR, Intent.OFF_TOPIC):
                    self._handoff(turn, HandoffReason.CUSTOMER_ASKED, "with_team")
                else:
                    self._save(turn)
            else:  # NEW, HANDED_TO_OPS
                self._say(turn, "with_team")
                self._save(turn)
            # A read-back stays live only if this reply put the question again.
            if not any(m.template_id.startswith("confirm") for m in turn.sent):
                self._drop_read_back(turn)
            self._arm_timer(turn)
            return turn.result()

    def on_timer(self, conversation_id: str, *, deadline: Deadline) -> TurnResult:
        """One reminder, then hand to ops. Also recovers a write or opt-out that a
        crash may have lost before it was queued. Safe to call early or twice."""
        with self._locked(conversation_id):
            turn = _Turn(self._load(conversation_id))
            conv = turn.conv
            now = self.clock.now()
            if conv.due_at is None or conv.due_at > now:
                return turn.result()
            ndr = self.store.ndrs.get(conv.tenant_id, conv.ndr_id)
            if ndr is not None and self._owes_stop(conv):
                self._opt_out(turn, ndr, deadline)
            elif conv.state in _IN_FLIGHT:
                self._apply(turn, self._submit(conv, deadline), deadline, quiet=True)
                self._save(turn)
            elif (conv.state is State.OPTED_OUT and ndr is not None and conv.outcome is not None
                    and conv.outcome.kind is OutcomeKind.OPT_OUT):
                self._remember_opt_out(conv, ndr)
                self._send_opt_out(turn, deadline)
            elif (conv.state not in _OPEN or ndr is None
                    or self.store.opt_outs.is_opted_out(conv.tenant_id, ndr.customer.phone)):
                conv.due_at = None
                self._save(turn)
            # The one reminder is for silence. After any reply, even one we could
            # not read (it may have asked us to stop), the next step is ops.
            elif conv.reminder_sent or any(
                    m.sender is Sender.CUSTOMER
                    for m in self.store.conversations.messages(conv.id)):
                conv.due_at = None
                conv.needs_ops = HandoffReason.NO_REPLY
                conv.outcome = Outcome(kind=OutcomeKind.NO_REPLY,
                                       handoff_reason=HandoffReason.NO_REPLY, decided_at=now)
                conv.draft = Draft()
                self._event(conv, TimelineKind.HANDED_TO_OPS,
                            {"reason": HandoffReason.NO_REPLY.value})
                self._move(turn, Event.HANDOFF)
            elif not self.window[0] <= now.astimezone(IST).hour < self.window[1]:
                opens = now.astimezone(IST).replace(hour=self.window[0], minute=0, second=0,
                                                    microsecond=0)
                if opens <= now:
                    opens += timedelta(days=1)
                conv.due_at = opens
                self._save(turn)
            else:
                conv.reminder_sent = True  # saved first: never two reminders
                conv.due_at = now + self.handoff_after
                self._save(turn)
                if self._say(turn, "reminder", brand=turn.conv.brand):
                    self._event(turn.conv, TimelineKind.REMINDER, {})
            return turn.result()

    def on_write_resolved(self, entry: OutboxEntry) -> None:
        """A tick settled a write we had reported as being processed."""
        if entry.conversation_id is None or entry.status not in (
                OutboxStatus.CONFIRMED, OutboxStatus.REJECTED, OutboxStatus.CANCELLED):
            return
        with self._locked(entry.conversation_id):
            turn = _Turn(self._load(entry.conversation_id))
            conv = turn.conv
            if entry.action is Action.OPT_OUT:
                if (entry.status is OutboxStatus.CONFIRMED and conv.outcome
                        and conv.outcome.kind is OutcomeKind.OPT_OUT):
                    conv.outcome.tms_confirmed = True
                    if conv.needs_ops is HandoffReason.TMS_UNKNOWN:
                        conv.needs_ops = None
                    self._save(turn)
                return
            waiting = conv.state in _IN_FLIGHT or (
                conv.state is State.RESOLVED and conv.needs_ops is HandoffReason.TMS_UNKNOWN)
            if conv.draft.action is not entry.action or not waiting:
                return
            self._apply(turn, WritebackResult(
                status=entry.status, entry_id=entry.id, error_code=entry.last_error_code,
                payment_link=(entry.result or {}).get("payment_link")),
                Deadline(at=self.clock.now() + timedelta(seconds=30)))

    def take_over(self, conversation_id: str) -> None:
        with self._locked(conversation_id):
            self._take_over(_Turn(self._load(conversation_id)))

    def release(self, conversation_id: str) -> None:
        with self._locked(conversation_id):
            turn = _Turn(self._load(conversation_id))
            if turn.conv.state is not State.HUMAN:
                return
            turn.conv.draft = Draft()
            self._event(turn.conv, TimelineKind.OPERATOR, {"action": "release"})
            self._move(turn, Event.RELEASE)

    def operator_message(self, conversation_id: str, text: str) -> TurnResult:
        """Sends as the operator, taking the conversation over first. Raises
        SendBlocked for an opted-out customer or text the guard refuses."""
        with self._locked(conversation_id):
            turn = _Turn(self._load(conversation_id))
            if turn.conv.state is State.OPTED_OUT:
                raise SendBlocked("customer is opted out")
            text = text.strip()[:_MAX_TEXT]
            if not text:
                return turn.result()
            self._take_over(turn)
            message = OutboundMessage(text=text, template_id=None)
            self.channel.send(turn.conv, message, sender=Sender.OPERATOR)
            turn.sent.append(message)
            self._event(turn.conv, TimelineKind.OPERATOR, {"action": "message"})
            return turn.result()

    def _take_over(self, turn: _Turn) -> None:
        if turn.conv.state in (State.HUMAN, State.OPTED_OUT):
            return
        turn.conv.draft = Draft()  # a later "yes" must not confirm the bot's read-back
        turn.conv.due_at = None
        self._event(turn.conv, TimelineKind.OPERATOR, {"action": "takeover"})
        self._move(turn, Event.TAKEOVER)

    # -- classification ---------------------------------------------------------
    def _classify(self, text: str, conv: Conversation, ndr: NdrEvent,
                  deadline: Deadline) -> Classification:
        ctx = ClassifyContext(state=conv.state, reason_code=conv.reason_code,
                              pending_action=conv.draft.action)
        found = self.rules.classify(text, ctx)
        if found.intent is not Intent.UNCLEAR:
            return found
        # Address text never goes to a model, and needs none.
        if (extract.extract(text).found or conv.draft.action is Action.ADDRESS
                or rules.maybe_opt_out(text)):
            return found
        asked = rules.when(text)
        if asked.conflict or asked.negated:  # ambiguous on purpose: ask, do not guess
            return found
        try:
            redacted = self.redactor.redact(text, KnownPII(
                name=ndr.customer.name, phone=ndr.customer.phone,
                address_lines=[v for v in (ndr.address.line1, ndr.address.landmark) if v],
                pincodes=[ndr.address.pincode]))
            if not redacted.llm_allowed:
                return found
            started = time.monotonic()
            guess = self.llm.classify(redacted, ctx, deadline=deadline)
        except Exception as exc:
            log.warning("llm classify failed", extra={"awb": conv.awb,
                                                      "error_type": type(exc).__name__})
            return found
        if guess is None:
            return found
        self._event(conv, TimelineKind.LLM_CALL,
                    {"intent": guess.intent.value,
                     "latency_ms": int((time.monotonic() - started) * 1000)})
        if guess.confidence < _LLM_MIN_CONFIDENCE or guess.intent in (Intent.AFFIRM, Intent.DENY):
            return found
        if guess.intent is Intent.OPT_OUT:  # a model may only make us ask
            return found.model_copy(update={"source": "llm_opt_out"})
        return guess

    def _agrees_to_stop(self, conv: Conversation, text: str) -> bool:
        return (len(text) < _MAX_TEXT and self._asked_to_stop(conv)
                and rules.agrees_to_stop(text))

    def _asked_to_stop(self, conv: Conversation) -> bool:
        """Our last message is "do you want us to stop?"."""
        sent = [m for m in self.store.conversations.messages(conv.id)
                if m.sender is not Sender.CUSTOMER]
        return bool(sent) and (sent[-1].template_id or "").startswith("ask_opt_out.")

    # -- open conversation -------------------------------------------------------
    def _open_turn(self, turn: _Turn, ndr: NdrEvent, found: Classification, text: str,
                   deadline: Deadline) -> None:
        conv = turn.conv
        confirming = conv.state is State.AWAITING_CONFIRM
        intent = found.intent
        parts = extract.extract(text)
        unclear = 0

        if intent is Intent.ABUSE:
            self._close(turn)
        elif intent is Intent.WANTS_HUMAN:
            self._handoff(turn, HandoffReason.CUSTOMER_ASKED, "to_person")
        elif intent is Intent.REFUND_OR_DISCOUNT:
            self._say(turn, "no_offers")
        elif intent is Intent.OFF_TOPIC and not parts.found:
            self._say(turn, "off_topic")
        elif confirming and conv.draft.action and (
                rules.confirms(text, conv.draft.action)
                or self._repeats(conv.draft, found, text)):
            self._write(turn, deadline)
        elif confirming and intent is Intent.DENY:
            if conv.draft.action is not Action.ADDRESS:  # keep address parts to correct
                conv.draft = Draft()
            self._say(turn, "no_ack")
            self._move(turn, Event.NO)
        elif intent is Intent.CANCEL_OR_NOT_ORDERED:
            reason = "customer_not_ordered" if rules.not_ordered(text) else "customer_refused"
            self._read_back(turn, Draft(action=Action.RTO, rto_reason=reason), "confirm_rto")
        elif intent is Intent.PREPAID and not parts.line1:
            if ndr.payment_mode.upper() == "COD":
                self._read_back(turn, Draft(action=Action.PAYMENT_MODE), "confirm_prepaid")
            else:
                self._say(turn, "ask")
        elif parts.found:
            self._address(turn, ndr, parts, rules.when(parts.rest), deadline)
        elif intent is Intent.RESCHEDULE:
            if conv.draft.action is Action.ADDRESS and (
                    conv.draft.line1 or conv.draft.landmark or conv.draft.pincode):
                self._address(turn, ndr, extract.Parts(), rules.when(text), deadline)
            else:
                self._propose(turn, found)
        elif intent is Intent.ADDRESS_CHANGE:
            kept = rules.when(text)
            conv.draft = Draft(action=Action.ADDRESS, slot=kept.slot,
                               date=self._date_of(kept.fields()))
            self._say(turn, "ask_address")
            self._move_if(turn, Event.DETAIL)
        elif intent is Intent.AFFIRM and conv.draft.action is Action.ADDRESS \
                and not rules.address_ok(text):
            self._address(turn, ndr, extract.Parts(), rules.When(), deadline)  # ask what is missing
        elif rules.address_ok(text) or (intent is Intent.AFFIRM and not confirming):
            if conv.draft.action is Action.ADDRESS:
                conv.draft = Draft(date=conv.draft.date, slot=conv.draft.slot)
            if conv.draft.date and conv.draft.slot:
                self._propose(turn, found.model_copy(update={"date_ref": None, "slot": None}))
            else:
                self._say(turn, "ask")
        elif conv.draft.action is Action.ADDRESS and self._fill_bare(turn, ndr, text, deadline):
            pass
        else:
            unclear = conv.unclear_count + 1
            if unclear >= 2:
                self._handoff(turn, HandoffReason.LOW_CONFIDENCE, "to_person")
            else:
                if confirming and conv.draft.action:
                    self._say(turn, "clarify_confirm")
                    self._repeat_read_back(turn)
                else:
                    self._say(turn, "clarify")
        turn.conv.unclear_count = unclear
        self._save(turn)

    def _open(self, turn: _Turn, ndr: NdrEvent) -> bool:
        """The opening, in the preferred language or else bilingual."""
        key = f"open.{ndr.reason_code}"
        key = key if key in EN else "open.other"
        brand = self.brands.get(ndr.brand)
        preferred = (ndr.customer.preferred_language or "").strip().lower()
        known = preferred if preferred in [v.value for v in Language] else None
        if known:
            languages = [self._allowed(ndr.brand, Language(known))]
        else:
            second = Language.TA if ndr.address.city.strip().lower() in _TAMIL_CITIES else Language.HI
            languages = list(dict.fromkeys(
                [self._allowed(ndr.brand, Language.EN), self._allowed(ndr.brand, second)]))
        turn.conv.language = languages[0]
        rendered = [render(key, lang, tone=brand.tone, brand=ndr.brand) for lang in languages]
        message = OutboundMessage(
            text="\n\n".join(m.text for m in rendered),
            template_id=f"{key}." + "+".join(lang.value for lang in languages))
        return self._send(turn, message)

    def _close(self, turn: _Turn) -> None:
        conv = turn.conv
        if conv.state in _OPEN:  # a write in flight or done keeps its draft and outcome
            conv.draft = Draft()
            conv.outcome = Outcome(kind=OutcomeKind.CLOSED_POLITELY, decided_at=self.clock.now())
        self._say(turn, "close_abuse",
                  contact=self.ops_contact or support_text(conv.brand, self._lang(conv)))
        self._move_if(turn, Event.ABUSE)

    def _propose(self, turn: _Turn, found: Classification) -> None:
        """Merge what was just said into the draft, check it, read it back."""
        now = self.clock.now()
        draft = turn.conv.draft
        if draft.action not in (None, Action.REATTEMPT):
            draft = Draft()
        slot = found.slot or draft.slot
        day, why = draft.date, None
        if found.date_ref is not None:
            day = dates.resolve(found.date_ref, found.weekday, found.calendar_day, now)
            why = "out_of_window" if day is None else None
        if day is not None:
            why = dates.problem(day, now)

        if why:
            turn.conv.draft = Draft(action=Action.REATTEMPT, slot=slot)
            self._say(turn, f"reject.{why}", days=dates.open_days(now, slot) or dates.open_days(now))
            self._move_if(turn, Event.DETAIL)
        elif day is not None and slot is not None and slot not in dates.open_slots(day, now):
            turn.conv.draft = Draft(action=Action.REATTEMPT, date=day)
            self._say(turn, "reject.slot_over", slot=slot, slots=dates.open_slots(day, now),
                      days=[d for d in dates.open_days(now) if d != day])
            self._move_if(turn, Event.DETAIL)
        else:
            new = Draft(action=Action.REATTEMPT, date=day, slot=slot)
            if day is None:
                turn.conv.draft = new
                self._say(turn, "ask_day", slot=slot, days=dates.open_days(now, slot))
                self._move_if(turn, Event.DETAIL)
            elif slot is None:
                turn.conv.draft = new
                self._say(turn, "ask_slot", day=day, slots=dates.open_slots(day, now))
                self._move_if(turn, Event.DETAIL)
            else:
                unfixed = (turn.conv.reason_code == ReasonCode.ADDRESS_ISSUE
                           and turn.conv.state is not State.RESOLVED)
                self._read_back(turn, new, "confirm_same_address" if unfixed else "confirm",
                                day=day, slot=slot)

    def _address(self, turn: _Turn, ndr: NdrEvent, parts: extract.Parts, asked: rules.When,
                 deadline: Deadline) -> None:
        """Merge address parts; check the pincode before it is ever read back."""
        old = turn.conv.draft
        draft = Draft(action=Action.ADDRESS, date=old.date, slot=old.slot)
        if old.action is Action.ADDRESS:
            draft.line1, draft.landmark, draft.city, draft.pincode = (
                old.line1, old.landmark, old.city, old.pincode)
        if asked.found and not asked.conflict:
            draft.slot = asked.slot or draft.slot
            draft.date = self._date_of(asked.fields()) or draft.date
        draft.line1 = parts.line1 or draft.line1
        draft.landmark = parts.landmark or draft.landmark
        draft.city = parts.city or draft.city or ndr.address.city or None
        problem = None
        if parts.bad_pincode:
            draft.pincode, problem = None, "bad_pincode"
        elif parts.pincode:
            draft.pincode = None
            try:
                info = self.tms.for_tenant(turn.conv.tenant_id).check_pincode(
                    parts.pincode, deadline=deadline)
                if info.serviceable and info.valid:
                    draft.pincode = parts.pincode
                else:
                    problem = "not_serviceable"
            except (TmsError, TmsUnavailable) as exc:
                log.warning("pincode check failed", extra={"awb": turn.conv.awb,
                                                           "error_type": type(exc).__name__})
                problem = "pin_check_failed"
        turn.conv.draft = draft
        missing = [n for n in ("line1", "landmark", "pincode") if not getattr(draft, n)]
        if problem or missing:
            if problem:
                self._say(turn, problem)
            elif len(missing) == 3 or missing == ["line1", "landmark"]:
                self._say(turn, "ask_address")
            else:
                self._say(turn, f"ask_{missing[0]}")
            self._move_if(turn, Event.DETAIL)
            return
        values = {"line1": draft.line1, "landmark": draft.landmark, "pincode": draft.pincode}
        now = self.clock.now()
        if draft.date and draft.slot and draft.slot in dates.open_slots(draft.date, now):
            self._read_back(turn, draft, "confirm_address_slot", day=draft.date, slot=draft.slot,
                            **values)
        else:  # no usable slot: write the address now, book the day afterwards
            draft.date = draft.slot = None
            self._read_back(turn, draft, "confirm_address", **values)

    def _fill_bare(self, turn: _Turn, ndr: NdrEvent, text: str, deadline: Deadline) -> bool:
        """An unmarked answer to the landmark or street question."""
        draft = turn.conv.draft
        value = extract.bare(text)
        if value is None or (draft.line1 and draft.landmark):
            return False
        if not draft.landmark and draft.line1:
            parts = extract.Parts(landmark=value)
        elif not draft.line1 and (draft.landmark or draft.pincode):
            parts = extract.Parts(line1=value)
        else:
            return False
        self._address(turn, ndr, parts, rules.When(), deadline)
        return True

    def _read_back(self, turn: _Turn, draft: Draft, template_id: str, **values) -> None:
        turn.conv.draft = draft
        if self._say(turn, template_id, **values):
            if turn.conv.state is not State.RESOLVED:
                self._move_if(turn, Event.PROPOSE)
        else:  # read-back not sent: a "yes" must not count
            turn.conv.draft = Draft()
            self._move_if(turn, Event.DETAIL)

    def _drop_read_back(self, turn: _Turn) -> None:
        """We asked something else, so a later "yes" must not confirm the old draft."""
        conv = turn.conv
        offered = (conv.state is State.RESOLVED and conv.draft.action is Action.REATTEMPT
                   and conv.outcome is not None and conv.outcome.reattempt is None
                   and conv.needs_ops is not HandoffReason.TMS_UNKNOWN)
        if conv.state is State.AWAITING_CONFIRM:
            conv.draft = Draft()
            self._move(turn, Event.NO)
        elif offered:  # a follow-up booking read back after an address or payment change
            conv.draft = Draft()
            self._save(turn)

    def _repeats(self, draft: Draft, found: Classification, text: str) -> bool:
        """A yes in other words to what was just read back: "haan kal shaam theek
        hai", "yes cancel it", "the address is correct"."""
        if "?" in text or draft.action is Action.RTO:  # RTO: `rules.confirms` only
            return False
        if rules.address_ok(text) and not extract.extract(text).found \
                and draft.action in (Action.REATTEMPT, Action.ADDRESS):
            return found.date_ref is None or self._matches(draft, found)
        if not rules.starts_with_yes(text) or rules.has_negation(text):
            return False
        if found.intent is Intent.RESCHEDULE and draft.action is Action.REATTEMPT:
            return self._matches(draft, found)
        return (found.intent, draft.action) == (Intent.PREPAID, Action.PAYMENT_MODE)

    def _matches(self, draft: Draft, found: Classification) -> bool:
        day = self._date_of(found.model_dump()) if found.date_ref else draft.date
        return day == draft.date and (found.slot or draft.slot) == draft.slot

    def _date_of(self, fields: dict):
        if fields.get("date_ref") is None:
            return None
        return dates.resolve(fields["date_ref"], fields.get("weekday"),
                             fields.get("calendar_day"), self.clock.now())

    # -- writing -----------------------------------------------------------------
    def _write(self, turn: _Turn, deadline: Deadline) -> None:
        conv, draft = turn.conv, turn.conv.draft
        now = self.clock.now()
        if draft.action is Action.REATTEMPT and (
                draft.date is None or draft.slot not in dates.open_slots(draft.date, now)):
            # Time passed between the read-back and the yes.
            why = (dates.problem(draft.date, now) if draft.date else None) or "day_over"
            conv.draft = Draft(action=Action.REATTEMPT)
            self._say(turn, f"reject.{why}", days=dates.open_days(now))
            self._move_if(turn, Event.NO)
            return
        if draft.action not in self.brands.get(conv.brand).allowed_actions:
            self._handoff(turn, HandoffReason.CUSTOMER_ASKED, "handoff")
            return
        turn.conv.due_at = now + _RECOVER_AFTER
        self._move_if(turn, Event.YES)  # persisted before the call: a crash leaves WRITING
        self._apply(turn, self._submit(turn.conv, deadline), deadline)

    def _submit(self, conv: Conversation, deadline: Deadline) -> WritebackResult:
        """Same draft, same intent, same idempotency key: safe to call again."""
        draft = conv.draft
        try:
            if draft.action is Action.REATTEMPT:
                payload: Any = ReattemptPayload(date=draft.date, slot=draft.slot)
            elif draft.action is Action.ADDRESS:
                payload = AddressPayload(line1=draft.line1, landmark=draft.landmark,
                                         city=draft.city or "-", pincode=draft.pincode)
            elif draft.action is Action.PAYMENT_MODE:
                payload = PaymentModePayload()
            else:
                payload = RtoPayload(reason=draft.rto_reason or "customer_refused")
            return self.writeback.submit(WriteIntent(
                tenant_id=conv.tenant_id, ndr_id=conv.ndr_id, awb=conv.awb, action=draft.action,
                payload=payload, conversation_id=conv.id), deadline=deadline)
        except Exception as exc:  # outcome unknown; never claim either way
            log.error("write submit failed", extra={"awb": conv.awb,
                                                    "error_type": type(exc).__name__})
            return WritebackResult(status=OutboxStatus.UNKNOWN, entry_id=None)

    def _apply(self, turn: _Turn, result: WritebackResult, deadline: Deadline, *,
               quiet: bool = False) -> None:
        conv, draft = turn.conv, turn.conv.draft
        now = self.clock.now()
        conv.due_at = None
        action = draft.action
        refused = result.status in (OutboxStatus.REJECTED, OutboxStatus.CANCELLED)
        address_saved = (action is Action.REATTEMPT and conv.outcome is not None
                         and conv.outcome.kind is OutcomeKind.ADDRESS_UPDATE
                         and conv.outcome.tms_confirmed)

        if result.status is OutboxStatus.CONFIRMED:
            if conv.needs_ops is HandoffReason.TMS_UNKNOWN:
                conv.needs_ops = None
            self._record_outcome(conv, result, confirmed=True)
            if action is Action.ADDRESS and draft.date and draft.slot:
                if draft.slot in dates.open_slots(draft.date, now):
                    conv.draft = draft.model_copy(update={"action": Action.REATTEMPT})
                    conv.due_at = now + _RECOVER_AFTER
                    self._save(turn)
                    self._apply(turn, self._submit(turn.conv, deadline), deadline, quiet=quiet)
                    return
                draft.date = draft.slot = None
            conv.resolved_at = now
            self._move_if(turn, Event.CONFIRMED)
            if action is Action.REATTEMPT:
                self._say(turn, "address_booked" if address_saved else "booked",
                          day=draft.date, slot=draft.slot)
            elif action is Action.ADDRESS:
                self._say(turn, "address_done")
            elif action is Action.PAYMENT_MODE:
                if result.payment_link:
                    self._say(turn, "prepaid_done", link=result.payment_link)
                else:
                    self._say(turn, "prepaid_done_nolink")
            else:
                self._say(turn, "rto_done")
            self._save(turn)
        elif refused and result.error_code == "OPTED_OUT":
            ndr = self.store.ndrs.get(conv.tenant_id, conv.ndr_id)
            if ndr:
                self._remember_opt_out(conv, ndr)
            self._move(turn, Event.OPT_OUT)
        elif refused and result.error_code in _BAD_DATE and not address_saved \
                and conv.state in _IN_FLIGHT:
            conv.draft = Draft(action=Action.REATTEMPT)
            conv.outcome = None
            conv.due_at = now + self.reminder_after
            self._move(turn, Event.RETRYABLE_REJECT)
            self._say(turn, "reject.out_of_window", days=dates.open_days(now))
        elif refused and result.error_code in _BAD_PIN and conv.state in _IN_FLIGHT:
            conv.draft = draft.model_copy(update={"pincode": None})
            conv.outcome = None
            conv.due_at = now + self.reminder_after
            self._move(turn, Event.RETRYABLE_REJECT)
            self._say(turn, "not_serviceable")
        elif refused:
            reason = (HandoffReason.TMS_STATE_CONFLICT if result.error_code in _STATE_CONFLICT
                      else HandoffReason.TMS_REJECTED)
            if not address_saved:
                conv.outcome = None
            self._handoff(turn, reason, "address_done_handoff" if address_saved else "handoff")
        else:
            if not address_saved:
                self._record_outcome(conv, result, confirmed=False)
            conv.needs_ops = HandoffReason.TMS_UNKNOWN
            already_told = conv.state is State.PENDING_TMS
            if result.entry_id is None:  # perhaps never queued: try the same intent again
                conv.due_at = now + _RECOVER_AFTER
            self._move_if(turn, Event.UNKNOWN)
            if not (quiet and already_told):
                self._say(turn, "processing")

    def _record_outcome(self, conv: Conversation, result: WritebackResult, *,
                        confirmed: bool) -> None:
        draft = conv.draft
        now = self.clock.now()
        booked = (ReattemptPayload(date=draft.date, slot=draft.slot)
                  if draft.action is Action.REATTEMPT else None)
        if booked and conv.outcome and conv.outcome.kind in (OutcomeKind.ADDRESS_UPDATE,
                                                            OutcomeKind.PREPAID):
            conv.outcome.reattempt = booked
            return
        kind = {Action.REATTEMPT: OutcomeKind.REATTEMPT, Action.ADDRESS: OutcomeKind.ADDRESS_UPDATE,
                Action.PAYMENT_MODE: OutcomeKind.PREPAID, Action.RTO: OutcomeKind.RTO}[draft.action]
        address = None
        if draft.action is Action.ADDRESS:
            address = AddressPayload(line1=draft.line1, landmark=draft.landmark,
                                     city=draft.city or "-", pincode=draft.pincode)
        conv.outcome = Outcome(kind=kind, reattempt=booked, address=address,
                               payment_link=result.payment_link, tms_confirmed=confirmed,
                               decided_at=now)

    # -- after confirming --------------------------------------------------------
    def _pending(self, turn: _Turn, found: Classification, text: str,
                 deadline: Deadline) -> None:
        if turn.conv.state is State.WRITING:  # a crash: queue or reconcile it first
            change = found.intent in (Intent.RESCHEDULE, Intent.ADDRESS_CHANGE, Intent.PREPAID,
                                      Intent.CANCEL_OR_NOT_ORDERED, Intent.WANTS_HUMAN)
            self._apply(turn, self._submit(turn.conv, deadline), deadline)
            if change:
                turn.conv.needs_ops = HandoffReason.CHANGE_AFTER_CONFIRM
                self._say(turn, "with_team")
        elif found.intent is Intent.ABUSE:
            self._close(turn)
        elif (found.intent in (Intent.RESCHEDULE, Intent.DENY, Intent.ADDRESS_CHANGE,
                               Intent.PREPAID, Intent.CANCEL_OR_NOT_ORDERED, Intent.WANTS_HUMAN)
              or extract.extract(text).found):
            turn.conv.needs_ops = HandoffReason.CHANGE_AFTER_CONFIRM
            self._say(turn, "with_team")
        else:  # reconcile through the outbox
            self._apply(turn, self._submit(turn.conv, deadline), deadline)
        self._save(turn)

    def _resolved(self, turn: _Turn, found: Classification, text: str,
                  deadline: Deadline) -> None:
        conv = turn.conv
        outcome, draft, intent = conv.outcome, conv.draft, found.intent
        # After an address fix or prepaid switch, one re-attempt may still be booked.
        can_book = (outcome is not None and outcome.reattempt is None
                    and outcome.kind in (OutcomeKind.ADDRESS_UPDATE, OutcomeKind.PREPAID))
        offered = can_book and draft.action is Action.REATTEMPT
        parts = extract.extract(text)

        if intent is Intent.ABUSE:
            self._close(turn)
        elif conv.needs_ops is HandoffReason.TMS_UNKNOWN and draft.action is Action.REATTEMPT \
                and intent in (Intent.AFFIRM, Intent.UNCLEAR):
            self._apply(turn, self._submit(conv, deadline), deadline)
        elif offered and draft.date and draft.slot and rules.confirms(text, draft.action):
            self._write(turn, deadline)
        elif offered and intent is Intent.DENY:
            conv.draft = Draft()
            self._say(turn, "no_ack")
        elif can_book and intent is Intent.RESCHEDULE and not parts.found:
            self._propose(turn, found)
        elif outcome and outcome.reattempt and (
                intent is Intent.AFFIRM or (intent is Intent.RESCHEDULE and self._matches(
                    Draft(date=outcome.reattempt.date, slot=outcome.reattempt.slot), found))):
            self._say(turn, "already_booked", day=outcome.reattempt.date,
                      slot=outcome.reattempt.slot)
        elif intent is Intent.AFFIRM or _is_thanks(text):
            self._say(turn, "already_done")
        elif intent is Intent.OFF_TOPIC:
            self._say(turn, "already_done")
        elif intent is Intent.REFUND_OR_DISCOUNT:
            self._say(turn, "no_offers")
        else:  # a change of mind, or something we cannot read: a person decides
            self._handoff(turn, HandoffReason.CHANGE_AFTER_CONFIRM, "change_to_ops")
        self._save(turn)

    # -- opt-out ------------------------------------------------------------------
    def _remember_opt_out(self, conv: Conversation, ndr: NdrEvent) -> None:
        if ndr.customer.phone:
            self.store.opt_outs.add(conv.tenant_id, ndr.customer.phone, awb=conv.awb,
                                    at=self.clock.now())

    def _opt_out(self, turn: _Turn, ndr: NdrEvent, deadline: Deadline) -> None:
        conv = turn.conv
        recorded = self._owes_stop(conv)
        self._remember_opt_out(conv, ndr)
        conv.outcome = Outcome(kind=OutcomeKind.OPT_OUT, decided_at=self.clock.now())
        conv.due_at = self.clock.now() + _RECOVER_AFTER
        self._move(turn, Event.OPT_OUT)
        if not recorded:
            self._event(turn.conv, TimelineKind.OPTED_OUT, {})
        self._say(turn, "opt_out", is_opt_out_confirmation=True)
        self._send_opt_out(turn, deadline)

    def _send_opt_out(self, turn: _Turn, deadline: Deadline) -> None:
        """Tell the TMS. The same intent every time, so repeating it is safe."""
        conv = turn.conv
        try:
            result = self._submit_opt_out(conv, deadline)
            confirmed = result.status is OutboxStatus.CONFIRMED
            conv.due_at = None  # queued: the outbox owns the retries from here
        except Exception as exc:
            log.error("opt-out submit failed", extra={"awb": conv.awb,
                                                      "error_type": type(exc).__name__})
            confirmed = False
            conv.due_at = self.clock.now() + _RECOVER_AFTER
        conv.outcome.tms_confirmed = confirmed
        if not confirmed:
            conv.needs_ops = HandoffReason.TMS_UNKNOWN
        elif conv.needs_ops is HandoffReason.TMS_UNKNOWN:
            conv.needs_ops = None
        self._save(turn)

    def _submit_opt_out(self, conv: Conversation, deadline: Deadline) -> WritebackResult:
        return self.writeback.submit(WriteIntent(
            tenant_id=conv.tenant_id, ndr_id=conv.ndr_id, awb=conv.awb, action=Action.OPT_OUT,
            payload=OptOutPayload(), conversation_id=conv.id), deadline=deadline)

    # -- helpers ------------------------------------------------------------------
    @staticmethod
    def _was_silent(conv: Conversation) -> bool:
        """Handed over for silence only: the customer may still answer."""
        return conv.state is State.HANDED_TO_OPS and conv.needs_ops is HandoffReason.NO_REPLY

    def _arm_timer(self, turn: _Turn) -> None:
        conv = turn.conv
        if conv.state in _IN_FLIGHT or conv.state is State.OPTED_OUT:
            self._save(turn)  # their recovery timer is set where the write is made
            return
        due = None
        if conv.state in _OPEN:
            # they have replied: no reminder, ops takes over if nothing more comes
            due = self.clock.now() + self.reminder_after + self.handoff_after
        if conv.state is not State.HANDED_TO_OPS and conv.needs_ops is HandoffReason.NO_REPLY:
            conv.needs_ops = None
        conv.due_at = due
        self._save(turn)

    def _replay_opening(self, turn: _Turn, ndr: NdrEvent) -> TurnResult:
        if (turn.conv.state is not State.OPTED_OUT
                and not self.store.opt_outs.is_opted_out(turn.conv.tenant_id, ndr.customer.phone)):
            for message in self.store.conversations.messages(turn.conv.id):
                if message.sender is Sender.AGENT:
                    turn.sent.append(OutboundMessage(text=message.text,
                                                     template_id=message.template_id))
                    break
        return turn.result()

    def _allowed(self, brand: str, language: Language) -> Language:
        languages = self.brands.get(brand).languages
        return language if language in languages else languages[0]

    def _lang(self, conv: Conversation) -> Language:
        return self._allowed(conv.brand, conv.language)

    def _say(self, turn: _Turn, template_id: str, *, is_opt_out_confirmation: bool = False,
             **values) -> bool:
        message = render(template_id, self._lang(turn.conv),
                         tone=self.brands.get(turn.conv.brand).tone, **values)
        return self._send(turn, message, is_opt_out_confirmation=is_opt_out_confirmation)

    def _send(self, turn: _Turn, message: OutboundMessage, *,
              is_opt_out_confirmation: bool = False) -> bool:
        try:
            self.channel.send(turn.conv, message,
                              is_opt_out_confirmation=is_opt_out_confirmation)
        except SendBlocked:
            log.warning("send blocked", extra={"awb": turn.conv.awb,
                                               "template_id": message.template_id})
            return False
        turn.sent.append(message)
        return True

    def _handoff(self, turn: _Turn, reason: HandoffReason, template_id: str) -> None:
        turn.conv.needs_ops = reason
        if turn.conv.outcome is None:
            turn.conv.outcome = Outcome(kind=OutcomeKind.HANDOFF, handoff_reason=reason,
                                        decided_at=self.clock.now())
        self._event(turn.conv, TimelineKind.HANDED_TO_OPS, {"reason": reason.value})
        self._say(turn, template_id)
        if turn.conv.state is State.WRITING:
            self._move(turn, Event.REJECT)
        else:
            self._move_if(turn, Event.REJECT if turn.conv.state is State.PENDING_TMS
                          else Event.HANDOFF)

    def _move_if(self, turn: _Turn, event: Event) -> None:
        """Apply `event` if the state machine allows it here; always save."""
        if (turn.conv.state, event) in TRANSITIONS:
            self._move(turn, event)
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
        if conv.channel is Channel.WEB and self.store.telegram.chat_for(conv.id) is not None:
            conv.channel = Channel.TELEGRAM  # linked while the conversation was busy
        return conv

    @contextmanager
    def _locked(self, conversation_id: str) -> Iterator[None]:
        name, owner = f"conv:{conversation_id}", uuid.uuid4().hex
        for _ in range(_LOCK_TTL_S * 10 + 20):  # outlasts a lease left by a dead process
            taken = self.clock.now()
            if self.store.locks.acquire(name, owner, now=taken, ttl_s=_LOCK_TTL_S):
                break
            time.sleep(0.1)
        else:
            raise ConversationBusy("conversation is busy")
        done = threading.Event()
        beat = threading.Thread(target=self._keep_lease, daemon=True,
                                args=(name, owner, taken + timedelta(seconds=_LOCK_TTL_S), done))
        beat.start()
        try:
            yield
        finally:
            done.set()
            beat.join()  # before the release, or a late beat would take the lock again
            self.store.locks.release(name, owner)

    def _keep_lease(self, name: str, owner: str, expires: datetime,
                    done: threading.Event) -> None:
        """A live turn keeps its lock however long it takes. `acquire` with
        now=our own expiry succeeds only while the lease is still ours: anyone
        who took it after it lapsed has a later expiry."""
        while not done.wait(_LOCK_BEAT_S):
            try:
                extend = int((self.clock.now() + timedelta(seconds=_LOCK_TTL_S)
                              - expires).total_seconds())
                if extend < 1:
                    continue
                if not self.store.locks.acquire(name, owner, now=expires, ttl_s=extend):
                    return
                expires += timedelta(seconds=extend)
            except Exception as exc:
                log.warning("lock renewal failed", extra={"error_type": type(exc).__name__})


_THANKS = frozenset("thanks thank you thx ty ok okay great good fine dhanyavad dhanyawad shukriya nandri "
                    "धन्यवाद शुक्रिया நன்றி super".split())


def _is_thanks(text: str) -> bool:
    found = [w.strip(".,!।🙏👍") for w in text.lower().split()]
    found = [w for w in found if w]
    return all(w in _THANKS for w in found) if found else True
