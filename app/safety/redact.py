"""Local, rule-based PII redaction. Fails closed.

`llm_allowed` is True only if every word left after masking is on the allow list
in `vocab.py`, so an unknown name, or an address with no house, locality or
landmark word, keeps the whole message away from a model.

`text` also serves the log handler, which needs developer messages kept
readable: unknown words stay in it. Never send or store it when `llm_allowed`
is False.

Limit: a name or place made only of everyday words is not recognised.
"""

from __future__ import annotations

import re
import unicodedata

from app.contracts import KnownPII, RedactedText
from app.safety.vocab import NUMBER_WORDS, WORDS

MAX_LLM_CHARS = 300
_DIGITS = {code: str(unicodedata.decimal(chr(code)))
           for code in range(0x80, 0x20000) if unicodedata.category(chr(code)) == "Nd"}
_INVISIBLE = dict.fromkeys(map(ord, "\u200b\u200c\u200d\u2060\ufeff\u00ad"))

# Our own identifiers and timestamps: digit runs inside them are not PII.
_PROTECTED = re.compile(
    r"\b\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?)?"
    r"|\b(?:DLV|NDR)[A-Z0-9]{4,}\b"
    r"|\bt_[0-9a-f]{20}\b|\bob_[0-9a-f]{30}\b|\bndr-[0-9a-f]{40}\b|\bref:[0-9a-f]{12}\b"
    r"|\b[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\b"
    r"|\b(?=[0-9]*[a-f])(?:[0-9a-f]{32}|[0-9a-f]{40}|[0-9a-f]{64})\b"
)

_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*")
_SPACED = re.compile(r"(?<!\d)\d(?:[\s,.\-_*/]{1,3}\d(?!\d)){5,}")  # 9 1 6 7 0 2 ...
_NUMBER = re.compile(r"\+?\(?\d(?:[ \t\-.()_*]{0,3}\d)+")

_NUMBER_WORD = (
    r"(?:zero|oh|one|two|three|four|five|six|seven|eight|nine|double|triple|"
    r"shunya|sifar|ek|do|teen|char|chaar|paanch|panch|chhe|chheh|che|saat|sat|aath|ath|nau|"
    r"poojyam|onnu|ondru|rendu|irandu|moonu|moondru|naalu|naangu|anju|aindhu|aaru|ezhu|yezhu|ettu|"
    r"onbadhu|ombodhu|"
    r"शून्य|ज़ीरो|जीरो|एक|दो|तीन|चार|पांच|पाँच|छह|छः|सात|आठ|नौ|डबल|"
    r"பூஜ்யம்|பூஜ்ஜியம்|ஜீரோ|ஒன்று|ஒன்னு|இரண்டு|ரெண்டு|மூன்று|மூணு|நான்கு|நாலு|ஐந்து|அஞ்சு|ஆறு|"
    r"ஏழு|எட்டு|ஒன்பது|ஒம்பது|[0-9])"
)
_SPELLED = re.compile(rf"(?<!\w){_NUMBER_WORD}(?:[\s,.\-]+{_NUMBER_WORD}){{3,}}(?!\w)", re.I)

_NAME_INTRO = re.compile(
    r"(?i)(\b(?:my name is|name is|mera naam|en peyar|en per)\s+|मेरा नाम\s+|என் பெயர்\s+)"
    r"[^\s,.!?।]+(?:\s+(?!hai\b|है)[A-Z][a-z]+)?"
)

_ADDRESS = re.compile(
    # house / unit numbers
    r"\b(?:flat|house|h\.?\s?no|door|plot|floor|shop|room|block|tower|wing|sector|phase|gali|lane|"
    r"makaan|makan|veedu)\b\W{0,3}(?:(?:no|number)\b\W{0,3})?\d"
    r"|\b\d+\s?(?:st|nd|rd|th)\s+(?:floor|cross|main|street|block|stage)\b"
    r"|(?<![\w-])[a-z]-\d{1,4}\b|\b\d{1,4}/\d{1,4}\b"
    r"|^\W*\d{1,4}[a-z]?\s*,\s*[a-z]"
    # locality and landmark words
    r"|\b(?:nagar|colony|road|street|marg|apartments?|society|enclave|layout|chowk|bazaa?r|vihar|"
    r"salai|mohalla|villa|residency|heights|towers|chawl|niwas|nivas|bhavan|sector|lane|gali|extension|landmark|near|opposite|behind|beside|next to|"
    r"ke (?:paas|pass|peeche|piche|samne|saamne)|pakkath?il|pakkathula|arugil|arugula)\b"
    r"|\b\w{3,}(?:nagar|puram|pura|ganj|abad|halli|wadi)\b"
    r"|के (?:पास|पीछे|सामने)|नगर|गली|सड़क|मोहल्ला|कॉलोनी|मकान|फ्लैट|अपार्टमेंट|मार्ग"
    r"|தெரு|நகர்|சாலை|அருகில்|அருகே|பக்கத்தில்|எதிரில்|குடியிருப்பு|வீடு எண்",
    re.I,
)


def _loose(value: str) -> str:
    """Pattern matching `value` whatever the spacing and punctuation between words."""
    words = re.split(r"[\s,.\-/]+", value.strip())
    return r"[\s,.\-/]*".join(re.escape(w) for w in words if w)


def _mask_known(text: str, known: KnownPII) -> str:
    for line in known.address_lines:
        parts = [line, *(p for p in line.split(",") if len(p.strip()) >= 5)]
        for part in parts:
            if _loose(part):
                text = re.sub(_loose(part), "<ADDRESS>", text, flags=re.I)
    name = unicodedata.normalize("NFKC", known.name).strip()
    for part in [name, *name.split()]:
        if len(part) < 3:
            continue
        pattern = _loose(part)
        if part.isascii():  # \b does not work next to Indic vowel signs
            pattern = rf"(?<![A-Za-z]){pattern}(?![A-Za-z])"
        text = re.sub(pattern, "<NAME>", text, flags=re.I)
    return text


def _mask_number(match: re.Match[str]) -> str:
    found = match.group()
    digits = sum(c.isdigit() for c in found)
    if digits >= 7:
        return "<PHONE>"
    # A bare 5-digit run is a mistyped pincode.
    if digits == 6 or (digits == 5 and found.isdigit()):
        return "<PINCODE>"
    return found


_PLACEHOLDER = re.compile(r"<(?:NAME|PHONE|PINCODE)>")
_SHORT_NUMBER = re.compile(r"\d{1,2}(?:st|nd|rd|th|am|pm)?")
_AMBIGUOUS = frozenset("do one ek दो एक".split())
_CLOCK_WORDS = frozenset(("mani", "மணி"))


def _tokens(text: str) -> list[str]:
    """Split on punctuation, symbols and space. Indic vowel signs stay attached."""
    spaced = "".join(c if c == "'" or unicodedata.category(c)[0] in "LMN" else " " for c in text)
    return [t for t in (w.strip("'") for w in spaced.lower().split()) if t]


def safe_for_llm(text: str) -> bool:
    """True if masked `text` holds nothing but placeholders, everyday words and at
    most two short numbers. The gateway checks this again before sending."""
    if len(text) > MAX_LLM_CHARS or "<ADDRESS>" in text or _ADDRESS.search(text):
        return False
    rest = _PLACEHOLDER.sub(" ", unicodedata.normalize("NFKC", text).replace("\u2019", "'"))
    short = strong = everything = run = 0
    previous = ""
    for token in _tokens(rest):
        digits = bool(_SHORT_NUMBER.fullmatch(token))
        if not digits and token not in WORDS and token not in NUMBER_WORDS:
            return False
        # "mani" is the time after a number, and a common name anywhere else.
        if token in _CLOCK_WORDS and not (previous.isdigit() or previous in NUMBER_WORDS):
            return False
        # "do", "one" and the like are words too, so they only count towards
        # a run and a looser total. Filler between digits must not hide a number.
        number = digits or token in NUMBER_WORDS or token in _AMBIGUOUS
        short += digits
        everything += number
        strong += number and token not in _AMBIGUOUS
        run = run + 1 if number else 0
        if run > 2:
            return False
        previous = token
    return short <= 2 and strong <= 2 and everything <= 5


class DefaultRedactor:
    def redact(self, text: str, known: KnownPII) -> RedactedText:
        text = unicodedata.normalize("NFKC", text).translate(_DIGITS).translate(_INVISIBLE)
        kept: list[str] = []

        def stash(match: re.Match[str]) -> str:
            kept.append(match.group())
            return f"\x00{chr(0xE000 + len(kept) - 1)}\x00"

        text = _PROTECTED.sub(stash, text.replace("\x00", ""))
        text = _mask_known(text, known)
        text = _EMAIL.sub("<NAME>", text)
        text = _NAME_INTRO.sub(r"\1<NAME>", text)
        text, spelled = _SPELLED.subn("<PHONE>", text)
        text = _SPACED.sub("<PHONE>", text)
        text = _NUMBER.sub(_mask_number, text)

        address = bool(_ADDRESS.search(text)) or "<ADDRESS>" in text or (
            "<PINCODE>" in text and text.count(",") >= 2)
        if address:
            # Which words belong to the address is a guess, so none of them are kept.
            return RedactedText(text="<ADDRESS>", llm_allowed=False)
        text = re.sub("\x00(.)\x00", lambda m: kept[ord(m[1]) - 0xE000], text)
        return RedactedText(text=text, llm_allowed=not spelled and safe_for_llm(text))
