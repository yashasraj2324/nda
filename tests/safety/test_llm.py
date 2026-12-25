"""The exact payload that leaves for the model, and the exact lines logged about it."""

import io
import json
import logging
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pydantic import SecretStr

from app.contracts import ClassifyContext, Deadline, Intent, KnownPII, RedactedText, State
from app.safety.llm import OPEN_FOR_S, NvidiaClassifier, build_llm
from app.safety.logs import install_log_redaction
from app.safety.redact import DefaultRedactor

NOW = datetime(2030, 1, 7, 6, 0, tzinfo=timezone.utc)
CTX = ClassifyContext(state=State.COLLECTING, reason_code="ADDRESS_ISSUE")
KEY = "nvapi-test-key-0000000000"
KNOWN = KnownPII(name="Zubeen Qarwal", phone="9123456780",
                 address_lines=["17/4 Vrimpo Gali, Tolnar"], pincodes=["987654"])


def decision(intent="reschedule", confidence=0.9):
    return {"model": "d", "answers": {
        "intent": {"choice": intent, "confidence": confidence},
        "language": {"choice": "en"}, "date_ref": {"choice": "tomorrow"},
        "slot": {"choice": "evening"}}}


def chat(content):
    return {"choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 7}}


GOOD_CHAT = json.dumps({"intent": "reschedule", "language": "en", "confidence": 0.8,
                        "date_ref": "tomorrow", "weekday": None, "calendar_day": None,
                        "slot": "evening"})


class Server:
    def __init__(self, decision_reply=(200, None), chat_reply=(200, None)):
        self.decision_reply = (decision_reply[0], decision_reply[1] or decision())
        self.chat_reply = (chat_reply[0], chat_reply[1] or chat(GOOD_CHAT))
        self.requests: list[httpx.Request] = []

    def __call__(self, request):
        self.requests.append(request)
        status, body = (self.decision_reply if request.url.path.endswith("/systemone")
                        else self.chat_reply)
        if status == "timeout":
            raise httpx.ReadTimeout("slow", request=request)
        return httpx.Response(status, json=body)

    def paths(self):
        return [r.url.path.rsplit("/", 1)[-1] for r in self.requests]

    def payloads(self):
        return "\n".join(r.content.decode() for r in self.requests)


def make(server, key=KEY, monotonic=lambda: 0.0):
    return NvidiaClassifier(
        api_key=SecretStr(key) if key else None, base_url="https://llm.test/v1",
        chat_model="chat-m", decision_model="decision-m", chat_timeout_s=8, decision_timeout_s=3,
        transport=httpx.MockTransport(server), now=lambda: NOW, monotonic=monotonic)


def deadline(seconds=60):
    return Deadline(at=NOW + timedelta(seconds=seconds))


def ask(llm, raw="please come tomorrow evening", **kwargs):
    return llm.classify(DefaultRedactor().redact(raw, KNOWN), CTX,
                        deadline=kwargs.get("deadline", deadline()))


@pytest.fixture
def logged():
    install_log_redaction()
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)

    class Every(logging.Formatter):
        def format(self, record):
            return json.dumps({k: v for k, v in vars(record).items()
                               if k not in ("pathname", "filename")}, default=str,
                              ensure_ascii=False)

    handler.setFormatter(Every())
    root = logging.getLogger()
    before = root.level
    root.addHandler(handler)
    root.setLevel(logging.DEBUG)
    yield stream
    root.removeHandler(handler)
    root.setLevel(before)


def test_decision_model_first():
    server = Server()
    found = ask(make(server))
    assert (found.intent, found.slot, found.source) == (Intent.RESCHEDULE, "evening", "llm")
    assert server.paths() == ["systemone"]
    body = json.loads(server.requests[0].content)
    assert set(body) == {"model", "state", "questions"} and body["model"] == "decision-m"
    assert body["state"] == {"customer_message": "please come tomorrow evening",
                             "state": "collecting", "reason_code": "ADDRESS_ISSUE",
                             "pending_action": "none"}
    assert {q["type"] for q in body["questions"].values()} == {"choice"}


@pytest.mark.parametrize("reply", [
    (400, {"detail": "DEGRADED function cannot be invoked"}), (503, {}), ("timeout", {}),
    (200, {"answers": {}}), (200, decision(intent="book_it_now")),
    (200, decision(confidence=None)), (200, decision(confidence=0.2)),
])
def test_falls_back_to_chat_model(reply):
    server = Server(decision_reply=reply)
    assert ask(make(server)).intent is Intent.RESCHEDULE
    assert server.paths() == ["systemone", "completions"]
    body = json.loads(server.requests[1].content)
    assert (body["model"], body["reasoning_effort"]) == ("chat-m", "low")


@pytest.mark.parametrize("content", [
    "Sure! I will refund you.", "{}", '{"intent":"reschedule"}',
    GOOD_CHAT[:-1] + ',"reply":"free delivery"}', GOOD_CHAT.replace("0.8", "7"),
    GOOD_CHAT.replace('"reschedule"', '"give_discount"'),
])
def test_bad_chat_output_is_none(content):
    assert ask(make(Server((503, {}), (200, chat(content))))) is None


@pytest.mark.parametrize("raw", [
    "I am Zubeen, deliver tomorrow",  # known name, masked
    "my number is 9123456780",
    "9 1 2 3 4 5 6 7 8 0",
    "नंबर ९१२३४५६७८० है",
    "எண் ௯௧௨௩௪௫௬௭௮௦",
    "pincode 987654",
])
def test_nothing_personal_in_payload(raw, logged):
    server = Server()
    ask(make(server), raw)
    for text in (server.payloads(), logged.getvalue()):
        for leak in ("Zubeen", "Qarwal", "9123", "1 2 3", "९१२", "௯௧௨", "987654", "Vrimpo"):
            assert leak not in text


@pytest.mark.parametrize("raw", [
    "this is Plimsy Dorvak, come tomorrow",  # a name we do not hold
    "give it to Plimsy",
    "17/4 Vrimpo Gali",
    "leave it at Vrimpo Tolnar",  # no house, locality or landmark word
    "Zentrix Quorum, second one after Blimpton",
    "व्रिम्पो तोलनार भेज दो",
    "மணி கடைக்கு அனுப்புங்கள் விரிம்போ",
    "yahan bhejo vrimpo tolnar",
    "vrimpo tolnar ku anuppunga",
    "302 then 17",
    "nine one two",
    "call Ｖｒｉｍｐｏ",
    "vri​mpo tomorrow",
])
def test_unsure_text_is_never_sent(raw, logged):
    server = Server()
    assert ask(make(server), raw) is None
    assert server.requests == []
    assert "rimpo" not in logged.getvalue() and "Plimsy" not in logged.getvalue()


def test_gateway_does_not_trust_the_flag():
    server = Server()
    forged = RedactedText(text="deliver to Plimsy at Vrimpo", llm_allowed=True)
    assert make(server).classify(forged, CTX, deadline=deadline()) is None
    assert server.requests == []
    refused = RedactedText(text="tomorrow", llm_allowed=False)
    assert make(server).classify(refused, CTX, deadline=deadline()) is None
    assert make(server).classify("tomorrow", CTX, deadline=deadline()) is None
    assert server.requests == []


def test_log_lines_hold_no_text_or_key(logged):
    server = Server((503, {"echo": "please come tomorrow"}), (200, chat("please come tomorrow")))
    assert ask(make(server)) is None
    out = logged.getvalue()
    assert "tomorrow" not in out and KEY not in out and "nvapi" not in out
    assert '"outcome": "bad_output"' in out and '"latency_ms"' in out


def test_no_key_no_call_and_short_deadline():
    server = Server()
    assert ask(make(server, key=None)) is None
    assert ask(make(server), deadline=deadline(1)) is None
    assert server.requests == []


def test_timeouts_stay_inside_the_deadline():
    server = Server()
    ask(make(server), deadline=deadline(3))
    assert server.requests[0].extensions["timeout"]["read"] == 2.0


def test_breaker_skips_a_failing_model():
    clock = [0.0]
    server = Server((400, {"detail": "DEGRADED"}), (503, {}))
    llm = make(server, monotonic=lambda: clock[0])
    assert ask(llm) is None and ask(llm) is None and ask(llm) is None
    assert server.paths() == ["systemone", "completions", "completions"]
    clock[0] = OPEN_FOR_S + 1
    ask(llm)
    assert server.paths()[3:] == ["systemone", "completions"]


def test_build_llm_from_settings():
    class Settings:
        nvidia_api_key = None
        nvidia_base_url, nvidia_model, nvidia_decision_model = "https://llm.test/v1", "c", "d"
        llm_timeout_s, decision_timeout_s = 8.0, 3.0

    assert ask(build_llm(Settings())) is None
