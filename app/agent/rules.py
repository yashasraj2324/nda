"""Rules classifier: a strict whole-message grammar, English only for now.

A message is understood only if every word of it is accounted for. Anything else
("not tomorrow", "I am travelling tomorrow", an address, another language) is
UNCLEAR, which can never lead to a write.
"""

from __future__ import annotations

import re

from app.contracts import Classification, ClassifyContext, DateRef, Intent, Language, Slot

MAX_CHARS = 300

_OPT_OUT = {"stop", "unsubscribe", "stop messaging me", "stop messages", "stop sending messages"}

# Whole phrases that explain the failed attempt and change nothing about the request.
_PREAMBLES = (
    "sorry i missed the call", "i missed the call", "sorry i missed your call",
    "i missed your call", "i was travelling", "i was traveling", "sorry for that",
)
_FILLER = frozenset(
    "please pls plz kindly deliver delivery send come it the a on in at for me to can could you "
    "would will be is works work fine good ok okay yes yeah sure i want need re attempt "
    "reattempt redeliver reschedule thanks thank hi hello sorry then instead make".split())
_YES_WORDS = frozenset("yes y yeah yep yup ok okay sure confirm confirmed correct".split())
_AFFIRM_WORDS = _YES_WORDS | frozenset(
    "please pls thats that's that it it's is fine right go ahead book do done thanks thank you".split())
_DENY_CORE = ("no", "nope", "wrong", "incorrect", "not correct")
_DENY_WORDS = frozenset("no nope wrong incorrect not correct that that's thats is it thanks".split())
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")

_DATE_PATTERNS: tuple[tuple[str, DateRef], ...] = (
    (r"(?:the )?day after (?:tomorrow|tmrw|tmr)", DateRef.DAY_AFTER),
    (r"(?:in|after) (?:2|two) days", DateRef.DAY_AFTER),
    (r"(?:in|after) (?:3|three) days", DateRef.IN_THREE_DAYS),
    (r"tomorrow|tomorow|tommorow|tmrw|tmr", DateRef.TOMORROW),
    (r"today", DateRef.TODAY),
    *((name, DateRef.WEEKDAY) for name in _WEEKDAYS),
    (r"(?:[12]?\d|3[01])(?:st|nd|rd|th)", DateRef.CALENDAR),
)


def _script_language(text: str) -> Language:
    if any("\u0900" <= c <= "\u097f" for c in text):
        return Language.HI
    if any("\u0b80" <= c <= "\u0bff" for c in text):
        return Language.TA
    return Language.EN


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text)


class RulesClassifier:
    def classify(self, text: str, ctx: ClassifyContext) -> Classification:
        language = _script_language(text)

        def result(intent: Intent, confidence: float = 1.0, **fields) -> Classification:
            return Classification(intent=intent, language=language, confidence=confidence, **fields)

        unclear = result(Intent.UNCLEAR, 0.0)
        clean = text.strip().lower().replace("\u2019", "'")
        # Other scripts and emoji carry meaning these rules cannot read.
        if not clean or len(clean) > MAX_CHARS or not clean.isascii():
            return unclear

        words = _words(clean)
        plain = " ".join(words)
        if plain in _OPT_OUT:
            return result(Intent.OPT_OUT)

        if words and "?" not in clean:
            if set(words) <= _AFFIRM_WORDS and (set(words) & _YES_WORDS or "go ahead" in plain):
                return result(Intent.AFFIRM)
            if set(words) <= _DENY_WORDS and any(
                    re.search(rf"\b{core}\b", plain) for core in _DENY_CORE):
                return result(Intent.DENY)

        # A correction: "no, make it morning". Without the comma it is ambiguous.
        clean = re.sub(r"^(?:no|nope)\s*[,.]\s*", "", clean)
        rest = " ".join(_words(clean))
        for phrase in _PREAMBLES:
            rest = re.sub(rf"\b{phrase}\b", " ", rest)

        dates: list[tuple[DateRef, str]] = []
        for pattern, ref in _DATE_PATTERNS:
            def take(match: re.Match, ref: DateRef = ref) -> str:
                dates.append((ref, match.group(0)))
                return " "
            rest = re.sub(rf"\b(?:{pattern})\b", take, rest)

        slots = [s for s in Slot if re.search(rf"\b{s.value}\b", rest)]
        for s in slots:
            rest = re.sub(rf"\b{s.value}\b", " ", rest)

        leftover = [w for w in rest.split() if w not in _FILLER]
        if leftover or len(dates) > 1 or len(slots) > 1 or not (dates or slots):
            return unclear

        fields: dict = {"slot": slots[0] if slots else None}
        if dates:
            ref, found = dates[0]
            fields["date_ref"] = ref
            if ref is DateRef.WEEKDAY:
                fields["weekday"] = _WEEKDAYS.index(found)
            elif ref is DateRef.CALENDAR:
                fields["calendar_day"] = int(found[:-2])
        return result(Intent.RESCHEDULE, **fields)
