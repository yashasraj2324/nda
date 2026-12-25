import io
import logging

import pytest

from app.contracts import KnownPII
from app.safety.logs import install_log_redaction
from app.safety.redact import DefaultRedactor

# (text, substrings that must not survive)
PII = [
    ("call me on 9876543210", ["9876543210"]),
    ("+91 98765-43210 pe call karo", ["98765", "43210"]),
    ("9 8 7 6 5 4 3 2 1 0", ["9 8 7", "3 2 1"]),
    ("मेरा नंबर ९८७६५४३२१० है", ["९८७६", "9876"]),
    ("என் எண் ௯௮௭௬௫௪௩௨௧௦", ["௯௮௭", "987"]),
    ("number nine eight seven six five four three two one zero", ["nine eight", "two one"]),
    ("nau aath saat chhe paanch chaar teen do ek shunya", ["aath saat", "teen do"]),
    ("नौ आठ सात छह पांच चार तीन दो एक शून्य", ["आठ सात"]),
    ("ஒன்பது எட்டு ஏழு ஆறு ஐந்து நான்கு", ["எட்டு ஏழு"]),
    ("pin560038", ["560038"]),
    ("pincode 560 038", ["560 038"]),
    ("pincode 41102", ["41102"]),
    ("mail me at asha.k@example.com", ["asha", "example"]),
    ("my name is Ketaki Bhonsle", ["Ketaki", "Bhonsle"]),
]

ADDRESSES = [
    "Flat 914, Quillon Apartments, Sector 88, near SBI ATM, pincode 560038",
    "House 97, 8th Cross, Velmurugan Nagar, landmark Hanuman temple, pin 411021",
    "Z-97, Quillon Grove Extension, 400021",
    "981, Quillon Lines",
    "I stay at Rose Villa, Andheri West",
    "मकान 12, गांधी नगर, मंदिर के पास",
    "गांधी नगर में रहता हूँ",
    "எண் 5, காந்தி தெரு, கோயில் அருகில், 600020",
    "Gandhi Nagar mein, school ke peeche",
    "rajajinagar bus stand pakkathula",
]


@pytest.mark.parametrize("text,leaks", PII)
def test_numbers_and_names_removed(text, leaks):
    out = DefaultRedactor().redact(text, KnownPII())
    for leak in leaks:
        assert leak not in out.text


@pytest.mark.parametrize("text", ADDRESSES)
def test_address_never_reaches_llm(text):
    out = DefaultRedactor().redact(text, KnownPII())
    assert (out.text, out.llm_allowed) == ("<ADDRESS>", False)


def test_known_values_masked():
    known = KnownPII(name="Zubina Thevar", address_lines=["Rosewood, Hill View"], pincodes=["400013"])
    out = DefaultRedactor().redact("Zubina here, kal aana", known)
    assert out.text == "<NAME> here, kal aana" and out.llm_allowed
    out = DefaultRedactor().redact("rosewood hill view mein chhod do", known)
    assert (out.text, out.llm_allowed) == ("<ADDRESS>", False)


@pytest.mark.parametrize("text", [
    "kal subah aana", "I never ordered this. Cancel it.", "STOP", "address galat hai",
    "छूट दो तो ले लूँगा।", "தள்ளுபடி கொடுத்தால் வாங்குகிறேன்.", "do it on 26 at 5",
])
def test_ordinary_text_still_goes_to_llm(text):
    out = DefaultRedactor().redact(text, KnownPII())
    assert (out.text, out.llm_allowed) == (text, True)


def test_identifiers_and_dates_kept():
    text = ("DLVSAMPLE100000 NDRSAMPLE00001 t_0123456789abcdef0123 2026-12-25T10:57:03.180+00:00 "
            "c_id 3f2a9c1b4d5e6f708192a3b4c5d6e7f8 status 200")
    assert DefaultRedactor().redact(text, KnownPII()).text == text


@pytest.fixture
def lines():
    install_log_redaction()
    install_log_redaction()  # idempotent
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s|%(detail)s", defaults={"detail": ""}))
    log = logging.getLogger("tests.safety.pii")
    log.addHandler(handler)
    log.setLevel("INFO")
    yield log, stream
    log.removeHandler(handler)


PHONE, PIN, LINE = "9876543210", "560038", "Flat 914, Quillon Apartments, Sector 88"


def assert_clean(text):
    for leak in (PHONE, PIN, "Quillon", "302"):
        assert leak not in text


def test_log_message_args_and_extra(lines):
    log, stream = lines
    log.info("phone %s pin %s", PHONE, PIN)
    log.info("got %s", {"address": f"{LINE}, {PIN}"})
    log.info("x", extra={"detail": {"phone": int(PHONE), "to": [LINE, PIN]}})
    out = stream.getvalue()
    assert_clean(out)
    assert out.splitlines()[0] == "phone <PHONE> pin <PINCODE>|"


def test_log_exception_text(lines):
    log, stream = lines
    try:
        raise ValueError(f"bad input {PHONE} {LINE}")
    except ValueError:
        log.exception("failed")
    out = stream.getvalue()
    assert "ValueError" in out
    # The frames name this file, whose source is not printed.
    assert PHONE not in out and "Quillon" not in out


def test_app_json_formatter(lines, monkeypatch, tmp_path):
    # Importing app.main builds an app: keep it off the local database and .env values.
    monkeypatch.setenv("DATABASE_URL", f"sqlite:///{(tmp_path / 'a.db').as_posix()}")
    monkeypatch.setenv("APP_SECRET_KEY", "test-secret")
    monkeypatch.setenv("TMS_API_KEY", "test-key-000000")
    from app.main import JsonFormatter

    log, _ = lines
    handler = logging.StreamHandler(stream := io.StringIO())
    handler.setFormatter(JsonFormatter(["tms-key-SECRET-1"]))
    log.addHandler(handler)
    try:
        log.warning("key tms-key-SECRET-1 for %s", PHONE, extra={"note": f"{LINE} {PIN}"})
    finally:
        log.removeHandler(handler)
    out = stream.getvalue()
    assert_clean(out)
    assert "tms-key" not in out
