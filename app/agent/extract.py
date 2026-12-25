"""Local extraction of address, landmark, city and pincode from a chat message.

Nothing here leaves the process. Whatever is extracted is read back to the
customer and written only after a plain yes.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.agent import rules
from app.agent.text import END, START, normalise, phrase, rx, words

_PIN_WORD = r"(?:pin ?code|pin|पिन ?कोड|पिन|பின் ?கோடு|பின்கோட்)"
_PIN_LABEL = rx(rf"{START}{_PIN_WORD}(?: (?:is|no\.?|number|hai|है))?\s*[:\-=]?\s*(?=\d)")
# 6 digits (maybe "400 021") is a pincode; 5 or 7 is a mistyped one.
_PIN = re.compile(r"(?<![\dA-Za-z/-])(\d{3} \d{3}|\d{5,7})(?![\dA-Za-z/-])")
_PIN_SHORT = rx(rf"{START}{_PIN_WORD}\s*[:\-=]?\s*(\d{{3,4}}|\d{{8}})(?!\d)")

_LOCALITY = phrase(
    r"flat|house|plot|door|h\.? ?no|building|bldg|block|floor|tower|wing|apartments?|apt|society|colony|"
    r"nagar|road|rd|street|st|lane|gali|marg|sector|phase|stage|cross|layout|enclave|extension|extn|"
    r"vihar|puram|pura|chowk|bazaa?r|village|gaon|mohalla|residency|heights|villa|chawl|niwas|nivas|"
    r"bhavan|salai|park|garden|market|circle|area|post|ward|"
    r"मकान|फ्लैट|गली|सड़क|मोहल्ला|कॉलोनी|नगर|मार्ग|रोड|अपार्टमेंट|सेक्टर|गांव|बाजार|"
    r"வீடு|தெரு|நகர்|சாலை|குடியிருப்பு|கிராமம்|மாடி") 
_SUFFIXED = rx(r"\w{3,}(?:nagar|puram|pura|ganj|abad|halli|wadi|palayam)(?![A-Za-z])")

_LANDMARK_BEFORE = rx(  # "near X", "landmark: X"
    rf"{START}(?:land ?mark(?: is| hai)?|लैंडमार्क|லேண்ட்மார்க்|near(?:by)?|opp(?:osite|\.)?(?: to)?|behind|beside|"
    rf"next to|in front of){END}\s*[:\-]?\s*")
_LANDMARK_AFTER = rx(  # "X ke paas"
    r"\s*(?:ke (?:paas|pass|pas|samne|saamne|peeche|piche|bagal|nazdeek)|"
    r"के (?:पास|सामने|पीछे|बगल में|नजदीक)|"
    r"(?:க்கு )?(?:அருகில்|அருகே|பக்கத்தில்|எதிரில்|பின்புறம்|பின்னால்)|"
    r"(?:ku )?(?:pakk?ath?(?:il|ula|la)|arugil|edh?irla|kitta)|(?:க்கு )?(?:பக்கத்துல|பக்கத்தில|எதிர்ல|பின்னாடி|கிட்ட)|land ?mark)" + END)

_META = rx(  # talk about the address, not part of it
    r"(?:address|पता|एड्रेस|முகவரி|அட்ரஸ|pata)(?![A-Za-z]).*?(?:wrong|incorrect|galat|गलत|தவறு|thappu|change|update|badal|बदल|மாற்ற)|"
    r"(?:wrong|incorrect|galat|change|update)\b.*?address|missing|"
    r"^(?:(?:the|my) )?(?:(?:full|new|correct|complete|sahi|updated) )?(?:address|पता|முகவரி)(?: (?:is|hai|है))?$|"
    r"^(?:sorry|oh|ok|okay|yes|haan|no|nahi|please|pls|thanks|thank you|hi|hello|माफ कीजिए|माफ करें|क्षमा करें|மன்னிக்கவும்|"
    r"हां|नहीं|ஆம்|சரி)(?: (?:ji|sir|madam))?$")
_PREFIX = rx(
    r"^(?:(?:sorry|oh|no|yes|please|pls|ok)[ ,]+)?(?:(?:it is|it's|its)(?= )|"
    r"(?:(?:my|the) )?(?:(?:full|new|correct|complete|updated) )?address(?: is)?\b|"
    r"(?:(?:मेरा|सही|नया|पूरा) )?पता(?: है)?(?= |:)|(?:புதிய |சரியான )?முகவரி(?= |:)|deliver (?:it )?(?:to|at)\b|"
    r"(?:new|naya|sahi) (?:address|pata)(?: hai)?\b|(?:my |the )?land ?mark(?= is))\s*[:\-]?\s*")
_CHANGE_TO = rx(  # "please change the address to X": X is the address
    r"^(?:(?:please|pls|kindly|can you|could you) )*(?:change|update)(?: (?:my|the))?(?: delivery)? address (?:to|as)(?![A-Za-z])\s*")
_CHATTER = rx(r"deliver|send|bhej|भेज|அனுப்ப|please|sorry|thank|माफ|மன்னி|call|come|aa ?jao|आ ?जा|வாருங்கள்|"
              r"^(?:it is|it's|hai|है)$")
_SEPARATORS = re.compile(r"[,;\n:!?]+|\.(?=\s|$)(?<!\bNo\.)(?<!\bno\.)(?<!\bH\.)(?<!\bopp\.)(?<!\bSt\.)")
_CITIES = {c.lower(): c for c in (
    "Hyderabad", "Delhi", "New Delhi", "Bengaluru", "Bangalore", "Pune", "Lucknow", "Patna", "Mumbai",
    "Chennai", "Coimbatore", "Jaipur", "Kolkata", "Gurugram", "Gurgaon", "Noida", "Ahmedabad")}


@dataclass
class Parts:
    line1: str | None = None
    landmark: str | None = None
    city: str | None = None
    pincode: str | None = None  # 6 digits, not yet checked for serviceability
    bad_pincode: bool = False
    rest: str = ""  # the text that is not address, for day and slot detection

    @property
    def found(self) -> bool:
        return bool(self.line1 or self.landmark or self.pincode or self.bad_pincode)


def _tidy(value: str) -> str:
    return value.strip(" .-\u2013\"'()")[:200]


def extract(text: str) -> Parts:
    text = normalise(text)[:600]
    parts = Parts()
    short = _PIN_SHORT.search(text)
    if short:
        parts.bad_pincode = True
        text = text[:short.start()] + "\n" + text[short.end():]
    text = _PIN_LABEL.sub("\n", text)
    pins = [m.group(1).replace(" ", "") for m in _PIN.finditer(text)]
    if pins:
        if len(pins[-1]) == 6 and pins[-1][0] != "0":
            parts.pincode, parts.bad_pincode = pins[-1], False
        else:
            parts.bad_pincode = True
        text = _PIN.sub("\n", text)

    line: list[str] = []
    rest: list[str] = []
    wants_landmark = False
    for chunk in _SEPARATORS.split(text):
        chunk = _tidy(chunk)
        if not chunk:
            continue
        chunk = _tidy(_CHANGE_TO.sub("", chunk))
        if not chunk:
            continue
        if _META.search(chunk):
            rest.append(chunk)
            continue
        chunk = _tidy(_PREFIX.sub("", chunk))
        if not chunk:
            continue
        if wants_landmark:  # "landmark: X" split at the colon
            parts.landmark, wants_landmark = chunk, False
            continue
        if rules.when(chunk).found and not re.search(r"\d", chunk):
            rest.append(chunk)  # "kal dopahar theek hai" is not a street
            continue
        before = _LANDMARK_BEFORE.search(chunk)
        after = _LANDMARK_AFTER.search(chunk)
        if after and after.start() > 0:
            head = _tidy(chunk[:after.start()])
            head = _tidy(_LANDMARK_BEFORE.sub("", head))
            parts.landmark = head or parts.landmark
        elif before:
            head, tail = _tidy(chunk[:before.start()]), _tidy(chunk[before.end():])
            if tail:
                parts.landmark = tail
                if head and (_LOCALITY.search(head) or re.search(r"\d", head)):
                    line.append(head)
            elif head:  # "SBI ATM landmark"
                parts.landmark = head
            else:
                wants_landmark = True
        elif chunk.lower() in _CITIES:
            parts.city = _CITIES[chunk.lower()]
        elif _CHATTER.search(chunk) and not _LOCALITY.search(chunk):
            rest.append(chunk)
        else:
            line.append(chunk)

    def addressish(c: str) -> bool:
        return bool(_LOCALITY.search(c) or _SUFFIXED.search(c)
                    or re.search(r"(?<!\d)\d{1,4}[A-Za-z]?\s*[-/]\s*\d|^[A-Za-z]{1,2}[- ]?\d{1,4}$", c))

    named = sum(addressish(c) for c in line)
    numbered = any(re.search(r"\d", c) for c in line)
    # a street with no locality word, given with the rest of an address
    unnamed = bool(line) and bool(parts.pincode or parts.bad_pincode or parts.landmark) and (
        bool(parts.pincode and parts.landmark)
        or any(re.search(r"\d", c) and len(words(c)) >= 3 for c in line))
    if unnamed:
        parts.line1 = ", ".join(line)[:250]
    elif named and (parts.landmark or parts.pincode or parts.bad_pincode or named >= 2
                  or (numbered and (len(line) >= 2 or len(words(line[0])) >= 3))):
        parts.line1 = ", ".join(line)[:250]
    else:
        rest.extend(line)
    parts.rest = ". ".join(rest)
    return parts


_BARE_PREFIX = rx(r"^(?:(?:it is|it's|its|the)(?= ) *)?(?:(?:land ?mark|address|लैंडमार्क)(?: is| hai)? *[:\-]? *)?")


def bare(text: str) -> str | None:
    """A reply to "what is the landmark?" that carries no marker: take it whole."""
    value = _tidy(_BARE_PREFIX.sub("", normalise(text).strip()))
    if "?" in text or not 3 <= len(value) <= 120 or len(words(value)) > 12:
        return None
    if value.lower() in ("yes", "no", "ok", "okay", "thanks", "hi", "hello", "idk", "dont know", "none"):
        return None
    return value
