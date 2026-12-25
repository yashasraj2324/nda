"""Rules classifier for English, Hinglish, Hindi, Tamil and Tanglish. Runs locally.

Requests (a day, a slot, cancel, pay online) are matched leniently because each
one is read back before anything is written. A "yes" is matched strictly: every
word of the message must be a word of agreement. Negated or competing dates are
UNCLEAR, which can never lead to a write.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.agent.text import detect_language, normalise, phrase, rx, words
from app.contracts import Classification, ClassifyContext, DateRef, Intent, Language, Slot

MAX_CHARS = 600


def _set(text: str) -> frozenset[str]:
    return frozenset(normalise(text).split())


# -- yes / no (whole message) --------------------------------------------------
_YES = _set("yes y yeah yep yup ok okay okk sure confirm confirmed correct right "
            "haan haa han ha ji sahi theek thik thike bilkul "
            "aama aamam ama seri sari "
            "हां हाँ हा जी सही ठीक बिल्कुल बिलकुल "
            "ஆம் ஆமாம் ஆமா சரி சரிதான் ஓகே")
_YES_FILLER = _set("please pls plz that's thats that it it's is fine go ahead book do done thanks thank "
                   "you one the works good perfect yes deliver send proceed sounds "
                   "hai h kar karo karein kijiye kardo de dijiye bhej diya "
                   "है कर करो करें कीजिए दो दें दीजिए भेज "
                   "pannunga pannu panunga thaan than தான் செய்யுங்கள் பண்ணுங்க உறுதி")
_NO = _set("no nope wrong incorrect not nahi nahin nhi galat mat na "
           "illa illai thappu vendam vendaam venam "
           "नहीं नही ना गलत मत இல்லை இல்ல தவறு வேண்டாம்")
_NO_FILLER = _set("correct that that's thats is it thanks thank you please ji this the one "
                  "hai h जी है இது")

# -- intents ---------------------------------------------------------------------
# A whole message made of these, with at least one stop word, is an opt-out.
_STOP_WORDS = _set("stop unsubscribe optout स्टॉप स्टाप ஸ்டாப் ஸ்டாப்பு நிறுத்து நிறுத்துங்கள் நிறுத்துங்க")
_STOP_FILLER = _set("please pls plz kindly now it ok okay yes haan han ha ji sir madam just all right "
                    "messages message messaging msg msgs "
                    "हां हाँ जी कृपया अभी करो करें कीजिए दो प्लीज़ प्लीज "
                    "ஆம் சரி தயவுசெய்து பண்ணுங்க பண்ணுங்கள் செய்யுங்கள் ப்ளீஸ்")
_STOP_AS_WORD = phrase(r"s[ .\-_*]*t[ .\-_*]*o[ .\-_*]*p|opt[ -]?out|band (?:karo|kar do|kijiye|karein)|बंद (?:करो|करें|कीजिए|कर दो)")
_OPT_OUT = phrase(
    r"unsubscribe(?: me)?|opt[ -]?out|leave me alone|"
    r"(?:msg|message|sms)\S* (?:\w+ )?pann?aa?(?:th|dh|t|d)(?:inga|eenga|ee|e)\w*|"
    r"(?:மெசேஜ்|மெஸேஜ்|செய்தி|குறுஞ்செய்தி)\S* (?:\S+ )?(?:(?:பண்ண|செய்ய) ?வேண்டாம்|(?:பண்ண|செய்ய)ாத\S*)|"
    r"(?:டோன்ட்|டோண்ட்) (?:மெசேஜ்|மெஸேஜ்) மீ|(?:डोंट|डोन्ट) (?:मेसेज|मैसेज) मी|मुझे अकेला छोड़\S*|"
    r"stop (?:(?:sending|these|the|all|your) )*(?:me )?(?:messag\w*|msg\w*|texting|whatsapp\w*|contacting)|"
    r"(?:don't|dont|do not|never) (?:ever )?(?:message|msg|text|contact|whatsapp|ping)(?: to)? me|"
    r"(?:don't|dont|do not) send (?:me )?(?:any ?)?(?:more )?(?:messages?|msgs?)|"
    r"no more (?:messages?|msgs?)|remove my number|"
    r"stop (?:bhejna|karna) band (?:karo|kar do|karein|kijiye)|"
    r"(?:message|messages|msg|sms)s? (?:\w+ )?(?:mat (?:bhej\w*|karo|karna|kijiye)|(?:bhejna |karna )?band (?:karo|kar do|kijiye|karein))|"
    r"(?:मैसेज|संदेश|मेसेज)\S* (?:\S+ )?(?:मत (?:भेज\S*|कर\S*)|(?:भेजना |करना )?बंद (?:करो|करें|कीजिए|कर दो|कर दीजिए))|"
    r"(?:மெசேஜ்|செய்தி|குறுஞ்செய்தி)\S* (?:\S+ )?(?:அனுப்ப(?: ?வேண்டாம்|ாதீர்\S*|ாதே\S*)|நிறுத்து\S*)|"
    r"(?:message|msg) (?:anup?pa? ?(?:vendam|vendaam|koodathu)|anup?padh?(?:inga|eenga)|niruth?t?\w*)")
_STOPPISH = phrase(r"stop|स्टॉप|स्टाप|ஸ்டாப்\S*|बंद करो|நிறுத்து\S*")

_ABUSE = phrase(
    r"useless|idiots?|stupid|nonsense|bloody|bullshit|go to hell|shut up|wasting my time|waste of time|"
    r"harass\w*|fraud|scam\w*|cheat(?:er|ers|ing)|worst (?:company|service|people)|f+u+c+k\w*|wtf|"
    r"asshole|bastards?|moron|pathetic|get lost|"
    r"pagal|bekaa?r|bakwaa?s|dimaa?g mat|chutiya\w*|madarchod|bhenchod|harami|kamine|gadhe|"
    r"pareshan mat|tang mat|baar baar (?:message|msg|call)\w* ky(?:un|o)\w*|"
    r"बेकार|पागल|बकवास|परेशान मत|तंग मत|बेवकूफ\S*|गधे|हरामी|चूतिया\S*|"
    r"பயனற்ற\S*|முட்டாள\S*|தொல்லை (?:செய்யாதீ|பண்ணாதீ)\S*|கேவலம\S*|"
    r"thollai pann?ath?(?:inga|eenga)|muttal|loosu")
_OFFERS = phrase(
    r"discounts?|refunds?|cash ?back|coupons?|voucher|promo ?code|money back|compensation|"
    r"free (?:delivery|shipping)|\d+ ?% ?(?:off)?|reduce (?:the )?price|price (?:kam|reduce)\w*|"
    r"chh?oot(?! ?(?:gaya|gayi|gaye|ja))|paise? (?:wapas|kam)|"
    r"डिस्काउंट|रिफंड|कैशबैक|पैसे (?:वापस|कम)|छूट(?! (?:गया|गई|गए|जा))|"
    r"தள்ளுபடி\S*|டிஸ்கவுண்ட\S*|ரீஃபண்ட\S*|ரிஃபண்ட\S*|சலுகை\S*|thall?upadi\w*")
_HUMAN = phrase(
    r"(?:talk|speak|connect)(?: me)? (?:to|with) (?:a |an |the |your )?(?:human|person|agent|someone|executive|manager|representative)|"
    r"customer (?:care|support|service)|real person|call me|"
    r"(?:insaan|aadmi|kisi|manager|executive) se baa?t|call karo|"
    r"(?:किसी|इंसान|आदमी|मैनेजर) से बात|कस्टमर केयर|मुझे कॉल करें|"
    r"(?:மனிதரிடம்|ஒருவரிடம்|மேனேஜரிடம்) பேச\S*|கஸ்டமர் கேர்")
_NOT_ORDERED = phrase(
    r"(?:never|not|didn't|didnt|did not|haven't|havent) (?:ever )?(?:order(?:ed)?|placed? (?:this|any|an|the) order)\b.*?|"
    r"(?:not|isn't|isnt) my order|wrong order|"
    r"order (?:hi )?(?:nahi|nahin|nhi) (?:kiya|diya|kia)|(?:maine|humne) (?:\w+ )?(?:nahi|nahin|nhi) (?:mangaya|mangwaya)|"
    r"(?:ऑर्डर|आर्डर) (?:ही )?नहीं (?:किया|दिया)|(?:नहीं (?:मंगाया|मंगवाया))|"
    r"ஆர்டர் (?:\S+ )?(?:செய்யவில்லை|பண்ணல\S*|போடவில்லை|போடல\S*)|"
    r"order (?:\w+ )?(?:pann?ala|pann?alai|seiyavillai|podala)")
_CANCEL = phrase(
    r"cancel(?:led|lation)?|return (?:it|this|the (?:order|parcel|product))|send (?:it|this) back|take (?:it|this) back|"
    r"(?:don't|dont|do not|no longer) (?:want|need)(?: it| this| the (?:order|parcel|product))?|not interested|"
    r"(?:nahi|nahin|nhi) (?:chahiye|chaiye)|cancel (?:karo|kar do|kardo|kijiye)|wapas (?:le (?:jao|jaiye|lo)|bhej (?:do|dijiye))|"
    r"नहीं चाहिए|रद्द|कैंसल|कैंसिल|वापस (?:ले (?:जाइए|जाओ|लो|जाएं)|भेज (?:दो|दीजिए))|"
    r"(?:இனி )?வேண்டாம்|ரத்து|கேன்சல்|திருப்பி (?:அனுப்ப|எடுத்து)\S*|"
    r"vend?a+m|venam|cancel pann?\w*|thiru[mp]p?i anup?p\w*")
_CANCEL_NEGATED = rx(r"(?:don't|dont|do not|not) cancel|cancel (?:mat|nahi|nahin)|कैंसल मत|रद्द मत|"
                     r"ரத்து (?:செய்ய )?வேண்டாம்|cancel (?:pann?a )?vend")
_PREPAID = phrase(
    r"pre-?paid|pay(?:ing)? (?:\w+ )?(?:online|now|by (?:upi|card))|pay online|online (?:pay\w*|la|transfer)|"
    r"upi|g ?pay|google pay|phone ?pe|paytm|payment link|"
    r"ऑनलाइन|यूपीआई|पेमेंट लिंक|प्रीपेड|"
    r"ஆன்லைன\S*|யுபிஐ|பேமெண்ட் லிங்க\S*")
_PREPAID_NEGATED = rx(r"(?:don't|dont|do not|not|can't|cant|cannot) (?:want to )?(?:pay (?:online|by)|use upi)|"
                      r"(?:online|upi) (?:\w+ )?(?:nahi|nahin|nhi|vendam|illa)|ऑनलाइन नहीं|ஆன்லைன\S* வேண்டாம்")
_OFF_TOPIC = phrase(
    r"cricket|match|score|weather|movie|film|song|joke|recommend|election|news|who won|"
    r"(?:accha|acha|good) phone|girlfriend|boyfriend|kaun jeeta|"
    r"मैच|क्रिकेट|मौसम|फिल्म|गाना|चुटकुला|कौन जीता|"
    r"மேட்ச்|கிரிக்கெட்|வானிலை|படம்|ஜெயித்த\S*")
_ADDRESS_WORD = phrase(r"address|pata|पता|एड्रेस|முகவரி\S*|அட்ரஸ\S*|pin ?code|पिन ?कोड|பின் ?கோடு\S*")
_ADDRESS_CHANGE = rx(r"wrong|incorrect|change|update|new|missing|different|galat|badal|naya|गलत|बदल|नया|"
                     r"தவறு|மாற்ற|புதிய|thappu|maath")
_ADDRESS_OK = rx(r"(?:address|pata) (?:\w+ )?(?:is )?(?:correct|right|fine|sahi|theek|thik|same)|same address|"
                 r"(?:पता|एड्रेस) (?:\S+ )?(?:सही|ठीक|वही)|(?:முகவரி|அட்ரஸ்) (?:\S+ )?(?:சரி|சரியானது|சரியாக)|"
                 r"address (?:correct|sari|seri)")

# -- dates and slots ---------------------------------------------------------
_GREETING = phrase(r"good (?:morning|afternoon|evening|night)|सुप्रभात|காலை வணக்கம்|மாலை வணக்கம்|kaalai vanakkam")
_WEEKDAYS = (
    r"monday|somvaa?r|somwaa?r|सोमवार|திங்கள\S*|திங்கட\S*",
    r"tuesday|mangalvaa?r|mangalwaa?r|मंगलवार|செவ்வாய\S*",
    r"wednesday|budhvaa?r|budhwaa?r|बुधवार|புதன\S*",
    r"thursday|guruvaa?r|guruwaa?r|गुरुवार|बृहस्पतिवार|வியாழ\S*",
    r"friday|shukravaa?r|shukrawaa?r|शुक्रवार|வெள்ளிக்\S*|வெள்ளி",
    r"saturday|shanivaa?r|shaniwaa?r|शनिवार|சனிக்\S*|சனி",
    r"sunday|ravivaa?r|raviwaa?r|itvaa?r|itwaa?r|रविवार|इतवार|ஞாயி\S*",
)
_DATE_PATTERNS: tuple[tuple[re.Pattern[str], DateRef | None, int | None], ...] = tuple(
    (phrase(p), ref, weekday) for p, ref, weekday in (
        # longest first: each match is blanked before the next pattern runs
        (r"(?:the )?day after (?:tomorrow|tmrw|tmr)|day after|parso+n?|परसों|परसो|"
         r"(?:நாளை|நாளைக்கு) ?மறு ?நாள்\S*|நாளன்னைக்கு|naa?lai(?:kku)? marunaa?l\w*|naa?lann?ik[ik]u",
         DateRef.DAY_AFTER, None),
        (r"(?:in|after) (?:3|three) days?|(?:3|three) days? (?:later|after)|(?:3|teen) din (?:baad|ke baad|mein)|"
         r"(?:3|तीन) दिन (?:बाद|के बाद|में)|(?:3|மூன்று|மூணு) (?:நாள்|நாட்கள்)\S*|(?:3|moonu) naa?l\w*",
         DateRef.IN_THREE_DAYS, None),
        (r"(?:in|after) (?:2|two) days?|(?:2|two) days? (?:later|after)|(?:2|do) din (?:baad|ke baad|mein)|"
         r"(?:2|दो) दिन (?:बाद|के बाद|में)|(?:2|இரண்டு|ரெண்டு) (?:நாள்|நாட்கள்)\S*|(?:2|rendu) naa?l\w*",
         DateRef.DAY_AFTER, None),
        (r"next (?:week|month)|(?:in|after) (?:[4-9]|\d\d|four|five|six|seven|ten) days?|(?:[4-9]|\d\d) din\b.*?|"
         r"(?:agle|next) (?:hafte|week|mahine)|अगले (?:हफ्ते|सप्ताह|महीने)|(?:[4-9]|\d\d) दिन|"
         r"அடுத்த (?:வாரம்|மாதம்)\S*|adutha (?:vaa?ram|maa?sam)", None, None),
        (r"tomorrow|tomorow|tommorow|tommorrow|2morrow|tmrw|tmr|tmw|kal|कल|"
         r"நாளை\S*|நாளைக்கு|naa?lai(?:kku|ku)?|naa?laiku", DateRef.TOMORROW, None),
        (r"today|tonight|aaj|आज|இன்று|இன்னைக்கு|இன்றைக்கு|inn?aikk?u|inn?ikk?u|indru", DateRef.TODAY, None),
        *((name, DateRef.WEEKDAY, index) for index, name in enumerate(_WEEKDAYS)),
    ))
_CALENDAR = rx(
    r"(?<![\d/])(3[01]|[12]?\d)(?:(?:st|nd|rd|th)(?![A-Za-z])(?! ?(?:cross|floor|main|lane|street|block|stage|phase|sector|road))"
    r"| ?(?:tarikh|tareekh|तारीख|(?:ம் |ஆம் )?தேதி|(?:am |aam )?th?ethi)"
    r"| ?(?:dec(?:ember)?|jan(?:uary)?|दिसंबर|जनवरी|டிசம்பர்|ஜனவரி)"
    r"|/(?:12|0?1)(?!\d))|(?:dec(?:ember)?|jan(?:uary)?) (3[01]|[12]?\d)(?!\d)")
_SLOT_PATTERNS = {
    Slot.MORNING: phrase(r"morning|subah|subeh|सुबह|सवेरे|காலை\S*|kaa?lai(?:la)?"),
    Slot.AFTERNOON: phrase(r"after ?noon|noon|dopahar|dopehar|दोपहर|மதிய\S*|பிற்பகல்\S*|mad?t?hiyam\w*"),
    Slot.EVENING: phrase(r"evening|eve|shaa?m|शाम|மாலை\S*|சாயங்கால\S*|saa?yang?aa?lam\w*|maa?lai(?:la)?"),
}
_CLOCK_TIME = re.compile(r"(?<!\d)(1[0-2]|[1-9])(?::[0-5]\d)? ?([ap])\.?m\.?(?![a-z])", re.I)
_CLAUSE = rx(r"[.,;!?\n]+| but | lekin | magar | लेकिन | मगर | ஆனால் | aana | aanaa ")
# English negation comes before the day; Indian-language negation after it.
_NEG_BEFORE = phrase(r"not|don't|dont|can't|cant|cannot|won't|wont|never|except|avoid|busy|unavailable|"
                     r"(?:am|will be|i'm|im) (?:travell?ing|away|out)|out of (?:town|station)|no one")
_NEG_AFTER = phrase(r"not|nahi|nahin|nhi|mat|busy|bahar|नहीं|नही|मत|बाहर|"
                    r"வேண்டாம்|முடியாது|இல்லை|இருக்க மாட்டேன்|illa|illai|vend?a+m|mudiyath?u")
_PAST = phrase(r"tha|thi|thaa|था|थी|थे")
_REQUEST = phrase(r"bhej\w*|aa ?jao|aao|aaiye|karo|kar do|kijiye|deliver\w*|भेज\S*|आ जा\S*|आइए|आओ|करें|कीजिए|कर दो")


@dataclass
class When:
    date_ref: DateRef | None = None
    weekday: int | None = None
    calendar_day: int | None = None
    beyond: bool = False  # "next week": certainly outside the window
    slot: Slot | None = None
    conflict: bool = False  # two different days or slots
    negated: bool = False

    @property
    def found(self) -> bool:
        return bool(self.date_ref or self.beyond or self.slot)

    def fields(self) -> dict:
        ref = DateRef.CALENDAR if self.beyond else self.date_ref
        return {"date_ref": ref, "weekday": self.weekday, "calendar_day": self.calendar_day,
                "slot": self.slot}


def when(text: str) -> When:
    """Days and slots asked for, ignoring negated ones and "kal" meaning yesterday."""
    out = When()
    days: set[tuple] = set()
    slots: set[Slot] = set()
    for clause in _CLAUSE.split(_GREETING.sub(" ", normalise(text))):
        masked = clause
        day_hits: list[tuple[int, int, tuple]] = []
        for pattern, ref, weekday in _DATE_PATTERNS:
            for m in pattern.finditer(masked):
                day_hits.append((m.start(), m.end(), (ref, weekday, None)))
                masked = masked[:m.start()] + " " * len(m[0]) + masked[m.end():]
        for m in _CALENDAR.finditer(masked):
            day_hits.append((m.start(), m.end(), (DateRef.CALENDAR, None, int(m[1] or m[2]))))
        slot_hits = [(m.start(), m.end(), slot) for slot, p in _SLOT_PATTERNS.items()
                     for m in p.finditer(clause)]
        for m in _CLOCK_TIME.finditer(clause):
            hour = int(m[1]) % 12 + (12 if m[2].lower() == "p" else 0)
            if 8 <= hour < 20 and not slot_hits:
                slot = Slot.MORNING if hour < 12 else Slot.AFTERNOON if hour < 16 else Slot.EVENING
                slot_hits.append((m.start(), m.end(), slot))
        day_hits.sort(key=lambda h: h[0])
        slot_hits.sort(key=lambda h: h[0])

        def negated(start: int, end: int, same: list, others: list) -> bool:
            before = max((e for _, e, _ in same if e <= start), default=0)
            after = min((s for s, _, _ in [*same, *others] if s >= end), default=len(clause))
            return bool(_NEG_BEFORE.search(clause[before:start]) or _NEG_AFTER.search(clause[end:after]))

        past = _PAST.search(clause) and not _REQUEST.search(clause)
        for start, end, value in day_hits:
            if past and value[0] in (DateRef.TOMORROW, DateRef.TODAY):
                continue
            if negated(start, end, day_hits, []):
                out.negated = True
            else:
                days.add(value)
        for start, end, slot in slot_hits:
            if negated(start, end, slot_hits, []):
                out.negated = True
            else:
                slots.add(slot)
    if len(days) > 1 or len(slots) > 1:
        out.conflict = True
        return out
    if days:
        ref, weekday, calendar_day = next(iter(days))
        out.beyond = ref is None
        out.date_ref, out.weekday, out.calendar_day = ref, weekday, calendar_day
    out.slot = next(iter(slots), None)
    return out


def is_opt_out(text: str) -> bool:
    clean = normalise(text).strip().lower()
    found = set(words(_STOP_AS_WORD.sub(" stop ", clean)))
    if found & _STOP_WORDS and found <= _STOP_WORDS | _STOP_FILLER:
        return True
    return bool(_OPT_OUT.search(clean))


def mentions_stop(text: str) -> bool:
    """Says "stop" without being a clear opt-out or anger: ask, never assume."""
    return bool(_STOPPISH.search(normalise(text)))


def not_ordered(text: str) -> bool:
    return bool(_NOT_ORDERED.search(normalise(text)))


def has_negation(text: str) -> bool:
    return bool(_NEG_AFTER.search(normalise(text)) or _NEG_BEFORE.search(normalise(text)))


def address_ok(text: str) -> bool:
    return bool(_ADDRESS_OK.search(normalise(text))) and not has_negation(text)


def starts_with_yes(text: str) -> bool:
    found = words(normalise(text))
    return bool(found) and found[0] in _YES


def _plain_reply(clean: str) -> Intent | None:
    """AFFIRM or DENY only when nothing else is in the message."""
    if "?" in clean:
        return None
    bare = re.sub("[\U0001F44D\u2705\U0001F64F\U0001F3FB-\U0001F3FF\uFE0F]", " ", clean)
    if any(ord(c) > 0x2000 for c in bare):  # any other emoji may mean "no"
        return None
    found = words(bare)
    if not found:
        return Intent.AFFIRM if "\U0001F44D" in clean else None
    every = set(found)
    if every <= _NO | _NO_FILLER and every & _NO:
        return Intent.DENY
    if every <= _YES | _YES_FILLER and (every & _YES or "go ahead" in " ".join(found)):
        return Intent.AFFIRM
    return None


class RulesClassifier:
    def classify(self, text: str, ctx: ClassifyContext) -> Classification:
        language = detect_language(text) or Language.EN

        def result(intent: Intent, confidence: float = 1.0, **fields) -> Classification:
            return Classification(intent=intent, language=language, confidence=confidence, **fields)

        unclear = result(Intent.UNCLEAR, 0.0)
        clean = normalise(text).strip().lower()
        if not clean or len(clean) > MAX_CHARS:
            return unclear
        if is_opt_out(clean):
            return result(Intent.OPT_OUT)
        plain = _plain_reply(clean)
        if plain:
            return result(plain)

        asked = when(clean)
        cancel = not _CANCEL_NEGATED.search(clean) and bool(_CANCEL.search(clean) or not_ordered(clean))
        prepaid = bool(_PREPAID.search(clean)) and not _PREPAID_NEGATED.search(clean)
        if _ABUSE.search(clean) and not (asked.found or prepaid):
            return result(Intent.ABUSE)
        if _OFFERS.search(clean):
            return result(Intent.REFUND_OR_DISCOUNT)
        if _HUMAN.search(clean) and not asked.found:
            return result(Intent.WANTS_HUMAN)
        # "naalaikku vendam, Monday" turns down a day, not the order
        if cancel and not (asked.found and asked.negated and not not_ordered(clean)):
            return unclear if asked.found and not not_ordered(clean) else result(Intent.CANCEL_OR_NOT_ORDERED)
        if prepaid:
            return result(Intent.PREPAID)
        if _ADDRESS_WORD.search(clean) and _ADDRESS_CHANGE.search(clean):
            return result(Intent.ADDRESS_CHANGE, **({} if asked.conflict else asked.fields()))
        if _OFF_TOPIC.search(clean):  # before dates: "who won today's match"
            return result(Intent.OFF_TOPIC)
        if asked.conflict:
            return unclear
        if asked.found:
            return result(Intent.RESCHEDULE, **asked.fields())
        if _ABUSE.search(clean):
            return result(Intent.ABUSE)
        return unclear
