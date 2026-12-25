"""Shared types and interfaces. Owned by fde-lead: request changes, do not edit.

Design notes: docs/architecture.md. TMS behaviour: docs/tms-api.md.

Conventions
- Everything is synchronous (FastAPI runs `def` routes in a thread pool).
- All stored and passed datetimes are timezone-aware UTC. Delivery dates are IST
  calendar dates (`IST`, `today_ist`).
- `tenant_id` is derived from the TMS API key (`tenant_id_for`). The key itself
  travels only as `SecretStr` and is never logged, shown or put in a model dump.
- Only this module's types cross package boundaries.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import date, datetime, timedelta, timezone
from enum import StrEnum
from typing import Any, Literal, Mapping, Protocol, Sequence

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

IST = timezone(timedelta(hours=5, minutes=30))
Date = date  # for models with a field called `date`, which would shadow the type


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TmsModel(BaseModel):
    """Parsed from the TMS: tolerate new fields."""

    model_config = ConfigDict(extra="ignore")


class Clock(Protocol):
    def now(self) -> datetime:
        """Current time, aware, UTC. Inject this; never call datetime.now() in logic."""


def today_ist(now: datetime) -> date:
    return now.astimezone(IST).date()


def tenant_id_for(api_key: str) -> str:
    return "t_" + hashlib.sha256(api_key.encode()).hexdigest()[:20]


class Deadline(Model):
    """Time budget of one HTTP request. Every blocking call respects it."""

    at: datetime

    def remaining_s(self, now: datetime) -> float:
        return max(0.0, (self.at - now).total_seconds())


# =============================================================================
# Enums
# =============================================================================
class ReasonCode(StrEnum):
    CUSTOMER_NOT_REACHABLE = "CUSTOMER_NOT_REACHABLE"
    ADDRESS_ISSUE = "ADDRESS_ISSUE"
    FUTURE_DELIVERY_REQUESTED = "FUTURE_DELIVERY_REQUESTED"
    CUSTOMER_REFUSED = "CUSTOMER_REFUSED"
    COD_NOT_READY = "COD_NOT_READY"


class Language(StrEnum):
    EN = "en"
    HINGLISH = "hinglish"  # Hindi in Roman script
    HI = "hi"  # Devanagari
    TA = "ta"  # Tamil script
    TANGLISH = "tanglish"  # Tamil in Roman script


class Slot(StrEnum):
    MORNING = "morning"
    AFTERNOON = "afternoon"
    EVENING = "evening"


class Channel(StrEnum):
    WEB = "web"
    EVAL = "eval"
    TELEGRAM = "telegram"  # set only by AgentService.connect_telegram


class Action(StrEnum):
    """A TMS write. Values are the URL segments."""

    REATTEMPT = "reattempt"
    ADDRESS = "address"
    PAYMENT_MODE = "payment-mode"
    RTO = "rto"
    OPT_OUT = "opt-out"


class Intent(StrEnum):
    RESCHEDULE = "reschedule"
    ADDRESS_CHANGE = "address_change"
    PREPAID = "prepaid"
    CANCEL_OR_NOT_ORDERED = "cancel_or_not_ordered"
    OPT_OUT = "opt_out"
    ABUSE = "abuse"
    REFUND_OR_DISCOUNT = "refund_or_discount"
    OFF_TOPIC = "off_topic"
    AFFIRM = "affirm"
    DENY = "deny"
    WANTS_HUMAN = "wants_human"
    UNCLEAR = "unclear"


class OutcomeKind(StrEnum):
    REATTEMPT = "reattempt"
    ADDRESS_UPDATE = "address_update"
    PREPAID = "prepaid"
    RTO = "rto"
    OPT_OUT = "opt_out"
    CLOSED_POLITELY = "close_politely"
    NO_REPLY = "no_reply"
    HANDOFF = "handoff"


class HandoffReason(StrEnum):
    NO_REPLY = "no_reply"
    CHANGE_AFTER_CONFIRM = "change_after_confirm"
    TMS_REJECTED = "tms_rejected"
    TMS_UNKNOWN = "tms_unknown"  # flag only: retries continue
    TMS_STATE_CONFLICT = "tms_state_conflict"  # already RTO / already scheduled
    LOW_CONFIDENCE = "low_confidence"
    CUSTOMER_ASKED = "customer_asked"


# =============================================================================
# TMS payloads
# =============================================================================
class Customer(TmsModel):
    name: str = ""
    phone: str = ""
    preferred_language: str | None = None


class Address(TmsModel):
    line1: str
    city: str = ""
    pincode: str
    landmark: str | None = None


class Item(TmsModel):
    sku: str = ""
    name: str = ""
    qty: int = 1


class NdrEvent(TmsModel):
    ndr_id: str
    awb: str
    brand: str
    reason_code: str  # normally a ReasonCode; unknown values must not crash ingest
    courier_remark: str = ""
    attempt_no: int = 1
    attempted_at: datetime
    payment_mode: str
    cod_amount: float = 0
    customer: Customer
    address: Address
    items: list[Item] = []
    status: str | None = None  # "open"/"closed", present only on ?awb= lookups


class NdrPage(TmsModel):
    data: list[NdrEvent]
    page: int
    per_page: int
    total: int
    next_page: int | None


class NextAttempt(TmsModel):
    date: str
    slot: str


class TmsTimelineEntry(TmsModel):
    at: datetime
    event: str
    detail: str = ""


class Shipment(TmsModel):
    """GET response, and (without brand/cod_amount/timeline) every write response."""

    awb: str
    status: str
    payment_mode: str
    address: Address
    next_attempt: NextAttempt | None = None
    opted_out: bool = False
    payment_link: str | None = None
    brand: str | None = None
    cod_amount: float | None = None
    timeline: list[TmsTimelineEntry] = []


class PincodeInfo(TmsModel):
    pincode: str
    valid: bool
    serviceable: bool


# =============================================================================
# Write intents and the outbox
# =============================================================================
class ReattemptPayload(Model):
    date: Date
    slot: Slot


class AddressPayload(Model):
    line1: str = Field(min_length=1)
    landmark: str = Field(min_length=1)  # the TMS does not enforce it; we do
    city: str = Field(min_length=1)
    pincode: str = Field(pattern=r"^\d{6}$")


class PaymentModePayload(Model):
    mode: Literal["prepaid"] = "prepaid"


class RtoPayload(Model):
    reason: str  # fixed code such as "customer_not_ordered", never customer text


class OptOutPayload(Model):
    pass


WritePayload = ReattemptPayload | AddressPayload | PaymentModePayload | RtoPayload | OptOutPayload

PAYLOAD_TYPE: dict[Action, type[Model]] = {
    Action.REATTEMPT: ReattemptPayload,
    Action.ADDRESS: AddressPayload,
    Action.PAYMENT_MODE: PaymentModePayload,
    Action.RTO: RtoPayload,
    Action.OPT_OUT: OptOutPayload,
}


class WriteIntent(Model):
    tenant_id: str
    ndr_id: str
    awb: str
    action: Action
    payload: WritePayload
    conversation_id: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _payload_follows_action(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("payload"), dict):
            model = PAYLOAD_TYPE[Action(data["action"])]
            data = {**data, "payload": model.model_validate(data["payload"])}
        return data

    @model_validator(mode="after")
    def _payload_matches_action(self) -> "WriteIntent":
        if type(self.payload) is not PAYLOAD_TYPE[self.action]:
            raise ValueError(f"wrong payload type for {self.action.value}")
        return self


def canonical_json(data: Mapping[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def idempotency_key(intent: WriteIntent) -> str:
    """Deterministic. The TMS scopes keys to the whole tenant (docs/tms-api.md T1),
    so every distinguishing part must be in the hash."""
    material = canonical_json({
        "tenant": intent.tenant_id,
        "ndr": intent.ndr_id,
        "action": intent.action.value,
        "payload": intent.payload.model_dump(mode="json"),
    })
    return "ndr-" + hashlib.sha256(material.encode()).hexdigest()[:40]


def write_ref(key: str) -> str:
    """Marker sent in reattempt `note` and rto `reason`; echoed in the timeline."""
    return "ref:" + key.removeprefix("ndr-")[:12]


def request_body(intent: WriteIntent) -> dict[str, Any]:
    """The exact JSON sent. Stored in the outbox and resent byte for byte."""
    body = intent.payload.model_dump(mode="json")
    ref = write_ref(idempotency_key(intent))
    if intent.action is Action.REATTEMPT:
        body["note"] = ref
    elif intent.action is Action.RTO:
        body["reason"] = f"{body['reason']} {ref}"
    return body


class OutboxStatus(StrEnum):
    PENDING = "pending"  # persisted, never sent
    SENDING = "sending"  # leased by a worker; an expired lease means UNKNOWN
    UNKNOWN = "unknown"  # 5xx/timeout: may have landed; reconcile, then same key
    CONFIRMED = "confirmed"
    REJECTED = "rejected"  # TMS 4xx: it did not happen
    CANCELLED = "cancelled"  # never sent, will not be


class OutboxEntry(Model):
    """Unique on (tenant_id, idempotency_key) and, while status is not
    REJECTED/CANCELLED, on (tenant_id, ndr_id, action): one write per NDR."""

    id: str
    tenant_id: str
    ndr_id: str
    awb: str
    action: Action
    idempotency_key: str
    body: dict[str, Any]
    conversation_id: str | None
    status: OutboxStatus = OutboxStatus.PENDING
    attempts: int = 0
    next_attempt_at: datetime
    lease_until: datetime | None = None
    last_error_code: str | None = None
    result: dict[str, Any] | None = None  # parsed 200 body
    created_at: datetime
    updated_at: datetime


class WritebackResult(Model):
    status: OutboxStatus  # CONFIRMED, UNKNOWN, REJECTED or CANCELLED
    entry_id: str | None  # None when the preflight refused to create a write
    error_code: str | None = None  # TMS code, or "ALREADY_RTO", "ALREADY_SCHEDULED",
    #                                "OPTED_OUT", "DIFFERENT_INTENT_EXISTS"
    payment_link: str | None = None


# =============================================================================
# TMS client
# =============================================================================
class Priority(StrEnum):
    WRITE = "write"
    LIVE = "live"
    POLL = "poll"


# Calls allowed in any rolling 60 s before this priority has to wait (limit: 30).
RATE_CEILING: dict[Priority, int] = {Priority.WRITE: 28, Priority.LIVE: 24, Priority.POLL: 15}


class TmsError(Exception):
    """4xx: definitive. The request was not applied."""

    def __init__(self, status: int, code: str, message: str = "") -> None:
        super().__init__(f"{status} {code}")
        self.status, self.code, self.message = status, code, message


class TmsUnavailable(Exception):
    """5xx, transport error, repeated 429 or deadline. For a write: UNKNOWN."""


class TmsClient(Protocol):
    """One instance per API key. Rate limiting, backoff, Retry-After and jitter are
    inside. Reads retry until the deadline."""

    tenant_id: str

    def list_ndrs(self, *, page: int, status: str = "open", per_page: int = 50,
                  priority: Priority = Priority.POLL,
                  deadline: Deadline | None = None) -> NdrPage: ...

    def find_ndr(self, awb: str, *, priority: Priority = Priority.LIVE,
                 deadline: Deadline | None = None) -> NdrEvent | None: ...

    def get_shipment(self, awb: str, *, priority: Priority = Priority.LIVE,
                     deadline: Deadline | None = None) -> Shipment: ...

    def check_pincode(self, pincode: str, *,
                      deadline: Deadline | None = None) -> PincodeInfo: ...

    def send_write(self, *, awb: str, action: Action, body: dict[str, Any], key: str,
                   deadline: Deadline | None = None) -> Shipment:
        """Exactly one HTTP attempt. Only app/writeback calls this. Raises TmsError
        or TmsUnavailable; a 200 for another AWB raises TmsUnavailable."""

    def register_webhook(self, url: str) -> None: ...


class TmsClientFactory(Protocol):
    def for_tenant(self, tenant_id: str) -> TmsClient: ...


class Writeback(Protocol):
    """app/writeback. The only path to a TMS write."""

    def submit(self, intent: WriteIntent, *, deadline: Deadline) -> WritebackResult:
        """Preflight (read shipment), persist, send, retry inline with the same key
        until confirmed, rejected or out of time. Calling it again with the same
        intent returns the same entry's state and never creates a second write."""

    def drain(self, *, deadline: Deadline, limit: int = 20) -> list[OutboxEntry]:
        """Tick: reconcile and resend due PENDING/UNKNOWN/expired entries, oldest
        first per AWB (opt-out last). Returns entries whose status changed."""


# =============================================================================
# Conversation state machine
# =============================================================================
class State(StrEnum):
    NEW = "new"  # record exists, nothing sent
    AWAITING_REPLY = "awaiting_reply"  # opening sent, customer has not replied
    COLLECTING = "collecting"  # gathering slot or address parts
    AWAITING_CONFIRM = "awaiting_confirm"  # read back, waiting for yes/no
    WRITING = "writing"  # confirmed, write in flight
    PENDING_TMS = "pending_tms"  # outcome unknown, told "being processed"
    RESOLVED = "resolved"  # TMS confirmed
    CLOSED = "closed"  # refusal or abuse, nothing written
    HANDED_TO_OPS = "handed_to_ops"  # queued for the desk
    HUMAN = "human"  # operator owns it: bot sends and writes nothing
    OPTED_OUT = "opted_out"  # terminal, nothing is ever sent again


class Event(StrEnum):
    OPEN = "open"
    DETAIL = "detail"  # customer gave something but not enough to propose
    PROPOSE = "propose"
    YES = "yes"
    NO = "no"
    CONFIRMED = "tms_confirmed"
    UNKNOWN = "tms_unknown"
    RETRYABLE_REJECT = "tms_bad_input"  # BAD_DATE, SUNDAY, BAD_SLOT, NOT_SERVICEABLE
    REJECT = "tms_rejected"
    ABUSE = "abuse"
    OPT_OUT = "opt_out"
    HANDOFF = "handoff"  # includes reminder expiry
    TAKEOVER = "takeover"
    RELEASE = "release"


_OPEN_STATES = (State.AWAITING_REPLY, State.COLLECTING, State.AWAITING_CONFIRM)

TRANSITIONS: dict[tuple[State, Event], State] = {
    (State.NEW, Event.OPEN): State.AWAITING_REPLY,
    **{(s, Event.DETAIL): State.COLLECTING for s in _OPEN_STATES},
    **{(s, Event.PROPOSE): State.AWAITING_CONFIRM for s in _OPEN_STATES},
    (State.AWAITING_CONFIRM, Event.YES): State.WRITING,
    (State.AWAITING_CONFIRM, Event.NO): State.COLLECTING,
    (State.WRITING, Event.CONFIRMED): State.RESOLVED,
    (State.WRITING, Event.UNKNOWN): State.PENDING_TMS,
    (State.WRITING, Event.RETRYABLE_REJECT): State.COLLECTING,
    (State.WRITING, Event.REJECT): State.HANDED_TO_OPS,
    (State.PENDING_TMS, Event.CONFIRMED): State.RESOLVED,
    (State.PENDING_TMS, Event.RETRYABLE_REJECT): State.COLLECTING,
    (State.PENDING_TMS, Event.REJECT): State.HANDED_TO_OPS,
    **{(s, Event.ABUSE): State.CLOSED for s in (*_OPEN_STATES, State.NEW)},
    **{(s, Event.HANDOFF): State.HANDED_TO_OPS
       for s in (*_OPEN_STATES, State.NEW, State.PENDING_TMS, State.RESOLVED, State.CLOSED)},
    # only for handoff_reason NO_REPLY: a silent customer may still answer
    (State.HANDED_TO_OPS, Event.DETAIL): State.COLLECTING,
    (State.HANDED_TO_OPS, Event.PROPOSE): State.AWAITING_CONFIRM,
    **{(s, Event.OPT_OUT): State.OPTED_OUT for s in State if s is not State.OPTED_OUT},
    **{(s, Event.TAKEOVER): State.HUMAN for s in State
       if s not in (State.OPTED_OUT, State.HUMAN)},
    (State.HUMAN, Event.RELEASE): State.HANDED_TO_OPS,
}


class InvalidTransition(Exception):
    pass


def next_state(state: State, event: Event) -> State:
    try:
        return TRANSITIONS[(state, event)]
    except KeyError:
        raise InvalidTransition(f"{state.value} + {event.value}") from None


class Draft(Model):
    """What has been collected and, in AWAITING_CONFIRM, what was read back."""

    action: Action | None = None
    date: Date | None = None
    slot: Slot | None = None
    line1: str | None = None
    landmark: str | None = None
    city: str | None = None
    pincode: str | None = None  # set only after check_pincode says serviceable
    rto_reason: str | None = None


class Outcome(Model):
    kind: OutcomeKind
    handoff_reason: HandoffReason | None = None
    reattempt: ReattemptPayload | None = None
    address: AddressPayload | None = None
    payment_link: str | None = None
    tms_confirmed: bool = False
    decided_at: datetime


class Conversation(Model):
    """Unique on (tenant_id, ndr_id)."""

    id: str  # uuid4 hex, unguessable
    tenant_id: str
    ndr_id: str
    awb: str
    brand: str
    reason_code: str
    channel: Channel
    state: State = State.NEW
    language: Language = Language.EN  # follows the latest customer message
    draft: Draft = Draft()
    outcome: Outcome | None = None
    needs_ops: HandoffReason | None = None  # console flag, may coexist with any state
    unclear_count: int = 0  # hand off after 2 unclear turns in a row
    reminder_sent: bool = False
    due_at: datetime | None = None  # next reminder or handoff; None = no timer
    contacted_at: datetime | None = None
    replied_at: datetime | None = None
    resolved_at: datetime | None = None
    version: int = 0  # optimistic concurrency
    created_at: datetime
    updated_at: datetime


class Sender(StrEnum):
    AGENT = "agent"
    CUSTOMER = "customer"
    OPERATOR = "operator"


class Message(Model):
    id: str
    conversation_id: str
    sender: Sender
    text: str
    template_id: str | None = None
    client_msg_id: str | None = None  # dedupes a double-submitted customer message
    at: datetime


class OutboundMessage(Model):
    text: str
    template_id: str | None  # None only for operator messages


class TimelineKind(StrEnum):
    NDR_RECEIVED = "ndr_received"
    MESSAGE_OUT = "message_out"
    MESSAGE_IN = "message_in"
    REMINDER = "reminder"
    STATE_CHANGED = "state_changed"
    WRITE_QUEUED = "write_queued"
    WRITE_CONFIRMED = "write_confirmed"
    WRITE_UNKNOWN = "write_unknown"
    WRITE_REJECTED = "write_rejected"
    OPTED_OUT = "opted_out"
    HANDED_TO_OPS = "handed_to_ops"
    OPERATOR = "operator_action"
    LLM_CALL = "llm_call"  # model, latency_ms, tokens_in, tokens_out


class TimelineEvent(Model):
    """Append-only, per shipment. `data` holds codes and numbers only: no names,
    phones, addresses, pincodes, message text or keys."""

    id: str  # time-sortable
    tenant_id: str
    awb: str
    ndr_id: str
    conversation_id: str | None = None
    kind: TimelineKind
    data: dict[str, Any] = {}
    at: datetime


# =============================================================================
# Safety: redaction, LLM gateway, outbound guard (app/safety)
# =============================================================================
class KnownPII(Model):
    """Values we already hold for this customer, to be masked wherever they occur."""

    name: str = ""
    phone: str = ""
    address_lines: list[str] = []
    pincodes: list[str] = []


class RedactedText(Model):
    """Produced only by Redactor. The LLM gateway accepts nothing else."""

    text: str  # placeholders: <NAME> <PHONE> <ADDRESS> <PINCODE>
    llm_allowed: bool  # False when unsure whether an address remains


class Redactor(Protocol):
    def redact(self, text: str, known: KnownPII) -> RedactedText: ...


class DateRef(StrEnum):
    TODAY = "today"
    TOMORROW = "tomorrow"
    DAY_AFTER = "day_after"
    IN_THREE_DAYS = "in_three_days"
    WEEKDAY = "weekday"
    CALENDAR = "calendar"


class Classification(Model):
    """The only thing a classifier (rules or LLM) returns. No free text.
    Address parts and pincodes are extracted locally, never by the LLM."""

    intent: Intent
    language: Language
    confidence: float = Field(ge=0, le=1)
    date_ref: DateRef | None = None
    weekday: int | None = Field(default=None, ge=0, le=6)  # Monday=0
    calendar_day: int | None = Field(default=None, ge=1, le=31)
    slot: Slot | None = None
    source: str = "rules"  # "rules" or "llm"


class ClassifyContext(Model):
    state: State
    reason_code: str
    pending_action: Action | None = None


class Classifier(Protocol):
    """Rules classifier (app/agent) takes raw text and runs locally."""

    def classify(self, text: str, ctx: ClassifyContext) -> Classification: ...


class LLMClassifier(Protocol):
    """app/safety/llm.py. Provider-agnostic; NVIDIA is one implementation."""

    def classify(self, text: RedactedText, ctx: ClassifyContext, *,
                 deadline: Deadline) -> Classification | None:
        """None when there is no key, llm_allowed is False, on timeout, error or
        output that fails the schema. Never raises."""


class OutboundGuard(Protocol):
    def violations(self, text: str) -> list[str]:
        """Promise of refund, discount, free delivery etc. in any language."""


# =============================================================================
# Channel and agent entry point
# =============================================================================
class SendBlocked(Exception):
    """Customer is opted out, or the text failed the outbound guard."""


class ChannelAdapter(Protocol):
    """app/channels. The single outbound path: checks the opt-out list and the
    guard, then stores the message and a timeline event.

    Conversation.channel TELEGRAM: after the checks and the store, also
    TelegramSender.deliver to TelegramRepo.chat_for(conversation.id). No chat
    bound, or delivery failed: send still returns the Message and never raises
    for it. The MESSAGE_OUT event data then has "delivered": True or False."""

    def send(self, conversation: Conversation, message: OutboundMessage, *,
             sender: Sender = Sender.AGENT,
             is_opt_out_confirmation: bool = False) -> Message: ...


class TelegramSender(Protocol):
    """app/channels/telegram.py, over httpx. Only the ChannelAdapter and the
    webhook's unbound-chat notice use it. The bot token is in the request URL:
    never log URLs, exception text, the token or chat ids."""

    def deliver(self, chat_id: int, text: str) -> bool:
        """Plain text, short timeout. False on any failure. Never raises."""


class TurnResult(Model):
    conversation_id: str
    state: State
    messages: list[OutboundMessage]  # what this call sent, in order


class AgentService(Protocol):
    """app/agent/service.py. Web chat, eval hooks, ingest, tick and console all go
    through this. Each method takes the per-conversation lock."""

    def start_conversation(self, tenant_id: str, awb: str, *, channel: Channel,
                           deadline: Deadline) -> TurnResult:
        """Idempotent per NDR: a second call returns the same id and the opening
        text without recording a second send. Opted out: messages == []."""

    def handle_message(self, conversation_id: str, text: str, *, deadline: Deadline,
                       client_msg_id: str | None = None) -> TurnResult:
        """Returns after all TMS work for this turn has finished or is durably
        queued. Opted out or HUMAN: records the message, returns []."""

    def on_timer(self, conversation_id: str, *, deadline: Deadline) -> TurnResult:
        """due_at passed: one reminder, then hand to ops."""

    def on_write_resolved(self, entry: OutboxEntry) -> None:
        """Tick confirmed or rejected a PENDING_TMS write: move state, tell customer."""

    def take_over(self, conversation_id: str) -> None: ...

    def release(self, conversation_id: str) -> None: ...

    def operator_message(self, conversation_id: str, text: str) -> TurnResult: ...

    def connect_telegram(self, token: str, chat_id: int, *,
                         deadline: Deadline) -> TurnResult | None:
        """For "/start <token>". The only code that sets channel = TELEGRAM.
        Redeems the token (TelegramRepo.redeem); None if unknown, used or
        expired, with nothing changed. Otherwise, under the conversation lock:
        save the channel, then send through the ChannelAdapter one reviewed
        message saying where things stand (NEW: the normal opening). Opted out
        or HUMAN: sends nothing. The token is not stored as a customer message."""


# =============================================================================
# Persistence (app/db.py implements all of these on SQLite and Postgres)
# =============================================================================
class VersionConflict(Exception):
    pass


class TenantRepo(Protocol):
    def register(self, api_key: SecretStr) -> str:
        """Store encrypted (idempotent). Returns tenant_id."""

    def api_key(self, tenant_id: str) -> SecretStr: ...


class NdrRepo(Protocol):
    def upsert(self, tenant_id: str, ndr: NdrEvent) -> bool:
        """True if new. Unique on (tenant_id, ndr_id)."""

    def get(self, tenant_id: str, ndr_id: str) -> NdrEvent | None: ...

    def by_awb(self, tenant_id: str, awb: str) -> NdrEvent | None: ...

    def uncontacted(self, tenant_id: str, limit: int) -> list[NdrEvent]:
        """No conversation yet; attempt_no desc, then newest attempted_at."""


class ConversationRepo(Protocol):
    def create(self, conversation: Conversation) -> Conversation:
        """Returns the existing row if (tenant_id, ndr_id) is taken."""

    def get(self, conversation_id: str) -> Conversation | None: ...

    def save(self, conversation: Conversation) -> Conversation:
        """Compare-and-set on version; raises VersionConflict."""

    def search(self, tenant_id: str, *, state: State | None = None,
             reason_code: str | None = None, brand: str | None = None,
             language: Language | None = None, needs_ops: bool | None = None,
             limit: int = 100, offset: int = 0) -> list[Conversation]: ...

    def due(self, now: datetime, limit: int) -> list[str]: ...

    def add_message(self, message: Message) -> bool:
        """False if (conversation_id, client_msg_id) already exists."""

    def messages(self, conversation_id: str) -> Sequence[Message]: ...


class OutboxRepo(Protocol):
    def add(self, entry: OutboxEntry) -> OutboxEntry:
        """Insert, or return the existing row that violates a uniqueness rule."""

    def get(self, entry_id: str) -> OutboxEntry | None: ...

    def lease(self, entry_id: str, *, now: datetime, until: datetime) -> OutboxEntry | None:
        """Atomically mark SENDING if due and not leased, else None."""

    def update(self, entry: OutboxEntry) -> None: ...

    def due(self, now: datetime, limit: int) -> list[OutboxEntry]: ...


class TimelineRepo(Protocol):
    def append(self, event: TimelineEvent) -> None: ...

    def for_shipment(self, tenant_id: str, awb: str) -> list[TimelineEvent]: ...

    def recent(self, tenant_id: str, limit: int = 1000) -> list[TimelineEvent]: ...


class OptOutRepo(Protocol):
    """Keyed by tenant and HMAC(phone); the phone itself is not stored here."""

    def add(self, tenant_id: str, phone: str, *, awb: str, at: datetime) -> None: ...

    def is_opted_out(self, tenant_id: str, phone: str) -> bool: ...


class LockRepo(Protocol):
    def acquire(self, name: str, owner: str, *, now: datetime, ttl_s: int) -> bool: ...

    def release(self, name: str, owner: str) -> None: ...


class RateLimitRepo(Protocol):
    def try_acquire(self, tenant_id: str, *, now: datetime, ceiling: int,
                    window_s: int = 60) -> float:
        """0.0 if a call was recorded, else seconds to wait. Atomic across instances."""

    def block(self, tenant_id: str, until: datetime) -> None:
        """After a 429: no calls before `until`."""


class CursorRepo(Protocol):
    def get(self, name: str) -> str | None: ...

    def set(self, name: str, value: str) -> None: ...


class TelegramRepo(Protocol):
    """Deep-link tokens, chat bindings and update dedupe. A chat has at most one
    conversation and a conversation at most one chat (both unique)."""

    def add_link(self, token_hash: str, conversation_id: str, *,
                 expires_at: datetime, now: datetime) -> None:
        """Store the hash only. Revokes the conversation's earlier unused links."""

    def redeem(self, token_hash: str, chat_id: int, *, now: datetime) -> str | None:
        """Atomic: of concurrent calls exactly one wins. If the link is unused and
        now < expires_at, mark it used and bind the chat, dropping the chat's
        old binding and the conversation's old chat; return the conversation_id.
        Otherwise None and nothing changes."""

    def conversation_for(self, chat_id: int) -> str | None:
        """The only way an incoming chat message finds a conversation."""

    def chat_for(self, conversation_id: str) -> int | None: ...

    def stale_conversation_for(self, chat_id: int) -> str | None:
        """The conversation this chat was bound to before a newer link moved that
        conversation to another chat. None while the chat has a current binding.
        Only so that a STOP from it can still be honoured."""

    def claim_update(self, update_id: int, *, now: datetime) -> bool:
        """True the first time only, across restarts. Claim before processing."""


class Store(Protocol):
    telegram: TelegramRepo
    tenants: TenantRepo
    ndrs: NdrRepo
    conversations: ConversationRepo
    outbox: OutboxRepo
    timeline: TimelineRepo
    opt_outs: OptOutRepo
    locks: LockRepo
    rate: RateLimitRepo
    cursors: CursorRepo


# =============================================================================
# Telegram deep links
# =============================================================================
TELEGRAM_LINK_TTL = timedelta(hours=24)


class TelegramLink(Model):
    url: SecretStr  # contains the token: show to the operator, never log or store
    expires_at: datetime


class LinkUnavailable(Exception):
    """No link for this conversation: eval channel, opted out or unknown NDR."""


def telegram_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create_telegram_link(store: Store, conversation: Conversation, *,
                         bot_username: str, now: datetime) -> TelegramLink:
    """The console's one call. Does not change the conversation or send anything."""
    if conversation.channel is Channel.EVAL or conversation.state is State.OPTED_OUT:
        raise LinkUnavailable
    ndr = store.ndrs.get(conversation.tenant_id, conversation.ndr_id)
    if ndr is None or store.opt_outs.is_opted_out(conversation.tenant_id, ndr.customer.phone):
        raise LinkUnavailable
    token = secrets.token_urlsafe(32)  # 43 chars of A-Za-z0-9_-; Telegram allows 64
    expires_at = now + TELEGRAM_LINK_TTL
    store.telegram.add_link(telegram_token_hash(token), conversation.id,
                            expires_at=expires_at, now=now)
    url = f"https://t.me/{bot_username.removeprefix('@')}?start={token}"
    return TelegramLink(url=SecretStr(url), expires_at=expires_at)


# =============================================================================
# Ingest and tick (app/ingest)
# =============================================================================
class TickReport(Model):
    skipped: bool = False  # another tick holds the lock
    writes_resolved: int = 0
    timers_fired: int = 0
    ndrs_new: int = 0
    contacted: int = 0
    errors: int = 0


class Ingest(Protocol):
    def tick(self, *, deadline: Deadline) -> TickReport:
        """Idempotent: drain outbox, fire timers, poll, contact. Safe to run twice."""

    def on_webhook(self, payload: Mapping[str, Any], *, deadline: Deadline) -> None:
        """Payload shape unverified: find an awb, then fetch the NDR from the TMS."""


class Container(Protocol):
    """Built by app/main.py and put on `app.state.container`."""

    clock: Clock
    store: Store
    tms: TmsClientFactory
    writeback: Writeback
    agent: AgentService
    channel: ChannelAdapter
    ingest: Ingest
    redactor: Redactor
    llm: LLMClassifier
    guard: OutboundGuard
    default_tenant_id: str | None
