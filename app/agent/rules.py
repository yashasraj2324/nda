"""Rules classifier for English, Hinglish, Hindi, Tamil and Tanglish. Runs locally.

Requests (a day, a slot, cancel, pay online) are matched leniently because each
one is read back before anything is written. A "yes" is matched strictly: every
word of the message must be a word of agreement. Negated or competing dates are
UNCLEAR, which can never lead to a write.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

from app.agent.text import W, detect_language, normalise, phrase, rx, words
from app.contracts import Action, Classification, ClassifyContext, DateRef, Intent, Language, Slot

MAX_CHARS = 600


def _set(text: str) -> frozenset[str]:
    return frozenset(normalise(text).split())


# -- yes / no (whole message) --------------------------------------------------
_YES = _set("yes y yeah yep yup ok okay okk sure confirm confirmed correct right "
            "haanji hanji haaji hanjee haan haa han ha ji sahi theek thik thike bilkul "
            "aama aamam ama seri sari "
            "हां हाँ हा जी सही ठीक बिल्कुल बिलकुल "
            "ஆம் ஆமாம் ஆமா சரி சரிதான் ஓகே")
_YES_FILLER = _set("haanji ji please pls plz that's thats that it it's is fine go ahead book do done thanks thank "
                   "you one the works good perfect yes deliver send proceed sounds "
                   "hai h kar karo karein kijiye kardo de dijiye bhej diya "
                   "है कर करो करें कीजिए दो दें दीजिए भेज "
                   "pannunga pannu panunga thaan than தான் செய்யுங்கள் பண்ணுங்க உறுதி")
_NO = _set("no nope wrong incorrect not nahi nahin nhi galat mat na "
           "illa illai thappu vendam vendaam venam "
           "नहीं नही ना गलत मत இல்லை இல்ல தவறு வேண்டாம்")
_NO_FILLER = _set("correct that that's thats is it thanks thank you please ji this the one "
                  "hai h जी है இது")

_READABLE = re.compile(rf"[{W}]")
_AGREEING_EMOJI = re.compile("[\U0001F44D\u2705\U0001F64F\U0001F3FB-\U0001F3FF\uFE0F]")

# -- what counts as a yes to a write -------------------------------------------
# A confirmation only counts for the thing being confirmed. BARE words name no
# action; each action then allows its own words. Anything else (a hedge, a
# refusal, a different action) means: ask again.
_SEND = _set("send sms whatsapp share bhej bhejo bhejiye bhejen dijiye dena diya anuppu anupu anuppunga "
             "anupunga pannidunga panniduga kodunga kudunga भेज भेजो भेजें भेजिए "
             "அனுப்புங்க அனுப்புங்கள் அனுப்பு அனுப்பவும் கொடுங்க")
_BARE = (_YES | _YES_FILLER) - _SEND - _set("deliver book")
_WHEN_AND_WHOM = _set("now and me my us the this to on of for your abhi ab turant mujhe udane ippo "
                      "ippove अभी मुझे तुरंत உடனே இப்போ இப்போதே எனக்கு")
_DELIVER = _SEND | _set("deliver delivery redeliver book aa jao aao डिलीवरी बुक டெலிவரி புக்")
_EXTRA = {
    Action.REATTEMPT: _DELIVER,
    Action.ADDRESS: _DELIVER | _set("save update address pata पता एड्रेस முகவரி அட்ரஸ்"),
    Action.PAYMENT_MODE: _SEND | _set("link payment pay online upi gpay prepaid ka ki wala "
                                      "लिंक पेमेंट का की ऑनलाइन லிங்க் பேமெண்ட் ஆன்லைன்"),
}

# A return cannot be undone. Only a whole message on this list confirms one: no
# word is stripped and nothing is pattern-matched. Anything else asks again.
def _phrases(text: str) -> tuple[str, ...]:
    return tuple(normalise(p.strip()).casefold() for p in text.split("|"))


_RTO_BARE = _phrases(
    "yes|y|yeah|yep|yup|ok|okay|okk|sure|confirm|confirmed|correct|yes confirm|ok confirm|go ahead|"
    "yes correct|yes that's correct|yes that is correct|yes that's right|yes cancel|haan cancel|"
    "haan sahi|han sahi hai|हां सही है|हाँ सही है|जी सही है|हां ठीक है|हाँ ठीक है|ஆம் சரி|ஆமா சரி|ஆமாம் சரி|"
    "yes go ahead|ok go ahead|ok yes|yes ok|haan|han|haa|ha|ji|haanji|hanji|haan ji|ji haan|sahi hai|theek hai|"
    "thik hai|haan sahi hai|haan theek hai|bilkul|haan kar do|aama|aamam|ama|seri|sari|"
    "हां|हाँ|हा|जी|जी हां|जी हाँ|हां जी|हाँ जी|सही है|ठीक है|बिल्कुल|हां कर दो|हाँ कर दो|"
    "ஆம்|ஆமாம்|ஆமா|சரி|சரிதான்|ஓகே")
_RTO_FULL = _phrases(
    "cancel it|cancel the order|cancel my order|cancel order|return it|return the order|"
    "return the parcel|send it back|i want to return it|"
    "cancel karo|cancel kar do|cancel kardo|order cancel karo|order cancel kar do|return karo|"
    "return kar do|"
    "कैंसल करो|कैंसल कर दो|कैंसिल कर दो|ऑर्डर कैंसल करो|ऑर्डर कैंसल कर दो|रद्द करो|रद्द कर दो|"
    "रद्द करें|"
    "ரத்து செய்யுங்கள்|ஆர்டரை ரத்து செய்யுங்கள்|கேன்சல் பண்ணுங்க|ஆர்டர் கேன்சல் பண்ணுங்க|"
    "cancel pannunga|cancel pannidunga|order cancel pannunga|return pannunga")
_RTO_POLITE = _phrases("please|pls|plz|ji|sir|madam|thanks|thank you|जी|प्लीज़")
_RTO_YES_FIRST = ("",) + _phrases("yes|ok|okay|sure|haan|haan ji|ji haan|aama|seri|हां|हाँ|जी हाँ|ஆம்|ஆமா|சரி")


def _join(*parts: str) -> str:
    return " ".join(p for p in parts if p)


_RTO_CONSENT = frozenset(
    said
    for core in (*_RTO_BARE, *(_join(y, p) for y in _RTO_YES_FIRST for p in _RTO_FULL))
    for polite in ("",) + _RTO_POLITE
    for said in (_join(core, polite), _join(polite, core)))


def _foreign(text: str) -> bool:
    """A letter or number in a script we cannot read: it may say no."""
    return any(unicodedata.category(c)[0] in "LMN" and not _READABLE.match(c) for c in text)


def _bare_thumbs_up(text: str) -> bool:
    """A thumbs-up speaks for itself only in a message with no letters or numbers."""
    return "\U0001F44D" in text and not any(
        unicodedata.category(c)[0] in "LN" for c in text)


def confirms(text: str, action: Action | None) -> bool:
    """The only test for a yes that leads to a write."""
    clean = _AGREEING_EMOJI.sub(" ", normalise(text)).lower()
    if action is None or "?" in clean or any(ord(c) > 0x2000 for c in clean) or _foreign(clean):
        return False  # any other emoji may mean "no"
    found = words(clean)
    if not found:
        return _bare_thumbs_up(text)
    if action is Action.RTO:
        said = " ".join(re.sub(r"[.,!;:\-]+", " ", clean.casefold()).split())
        return said in _RTO_CONSENT
    if len(found) > 12:
        return False
    every = set(found)
    if not every <= _BARE | _WHEN_AND_WHOM | _EXTRA[action]:
        return False
    if every & _YES or "go ahead" in " ".join(found):
        return True
    # "send me the link" is itself the yes to "shall I send a payment link?"
    return (action is Action.PAYMENT_MODE and bool(every & _set("link लिंक லிங்க்"))
            and bool(every & _SEND))


def agrees_to_stop(text: str) -> bool:
    """A bare yes, or "stop" again, to "do you want us to stop?". Anything about
    the parcel or a delivery is not consent."""
    clean = _AGREEING_EMOJI.sub(" ", normalise(text)).lower()
    if "?" in clean or any(ord(c) > 0x2000 for c in clean) or _foreign(clean):
        return False
    found = words(_STOP_AS_WORD.sub(" stop ", clean))
    if not found:
        return _bare_thumbs_up(text)
    every = set(found)
    consent = _YES | _STOP_WORDS
    return bool(every & consent) and every <= consent | _set(
        "please pls plz do that it just only ji sir madam karo kar do kijiye go ahead pannunga "
        "करो कर दो कीजिए பண்ணுங்க செய்யுங்கள் தான்")


# -- intents ---------------------------------------------------------------------
# A whole message made of these, with at least one stop word, is an opt-out.
_STOP_WORDS = _set("stop stopp stoppp sotp stpo stahp unsubscribe unsubscrib optout अनसब्सक्राइब அன்சப்ஸ்கிரைப் स्टॉप स्टाप ஸ்டாப் ஸ்டாப்பு நிறுத்து நிறுத்துங்கள் நிறுத்துங்க")
_STOP_FILLER = _set("please pls plz kindly now it ok okay yes haan han ha ji sir madam just all right "
                    "messages message messaging msg msgs "
                    "हां हाँ जी कृपया अभी करो करें कीजिए दो प्लीज़ प्लीज "
                    "ஆம் சரி தயவுசெய்து பண்ணுங்க பண்ணுங்கள் செய்யுங்கள் ப்ளீஸ்")
_STOP_AS_WORD = phrase(r"s[ .\-_*]*t[ .\-_*]*o[ .\-_*]*p|opt[ -]?out|band (?:karo|kar do|kijiye|karein)|बंद (?:करो|करें|कीजिए|कर दो)")
# Nouns for our messages. Calls are left out: "don't call, message me" picks a channel.
_NOUN = r"(?:messag\w*|msgs?|sms(?:es)?|texts|texting|reminders?|updates|notifications?|whats ?app(?: messages)?)"
_DET = r"(?:(?:me|us|any|anymore|these|this|the|those|that|your|more|all|such|of|further|to|get|receive) )*"
_NOT = r"(?:don't|dont|do not|never|no need to|no longer)"
_MSG_HI = r"(?:मैसेज|मेसेज|संदेश|एसएमएस|रिमाइंडर)\S*"
_MSG_TA = r"(?:மெசேஜ்|மெஸேஜ்|செய்தி|குறுஞ்செய்தி|எஸ்எம்எஸ்|நினைவூட்டல்|ரிமைண்டர்)\S*"
_MSG_LATIN = r"(?:message|messages|msg|msgs|sms|text|texts|reminder|reminders)"
_OPT_OUT = phrase(
    r"unsu?[bs]\w*c[ri]{2}\w*|"
    # "don't send reminders", "stop these updates", "quit texting"
    r"(?:lose|delete|remove|erase|forget) (?:my|this) (?:(?:phone|mobile) )?(?:number|no\b|contact)|"
    r"(?:cease|end|halt|stop) (?:(?:all|any|further) )*(?:communications?|contact|correspondence)|"
    r"(?:number|no)(?: ?(?:ah|a))? (?:\w+ )?(?:hata\w*|nikal\w*|mita\w*|(?:delete|remove) (?:kar\w*|pann?\w*))|"
    r"(?:नंबर|नम्बर)\S* (?:\S+ )?(?:हटा\S*|निकाल\S*|मिटा\S*|डिलीट\S*)|"
    r"(?:நம்பர|எண்ண)\S* (?:\S+ )?(?:நீக்க\S*|அழி\S*|ரிமூவ்\S*|டிலீட்\S*)|"
    r"(?<!don't )(?<!dont )(?<!not )(?:stop|quit) (?:calling|ringing|phoning)(?: me)? (?:and|or|&) (?:\w+ )?(?:messag\w*|msg\w*|texting|whatsapp\w*)(?: me)?|"
    r"(?:don't|dont|do not|never) (?:call|phone|ring)(?: me)? (?:or|and|nor) (?:message|msg|text|whatsapp)(?: me)?|"
    rf"(?<!don't )(?<!dont )(?<!not )(?:stop|quit) (?:(?:send|sending) )?{_DET}{_NOUN}|"
    rf"{_NOT} (?:ever )?(?:send|sending) {_DET}{_NOUN}(?! (?:to|for) (?!me))|"
    rf"(?:{_NOT}|not) (?:want|need|wish|like) {_DET}{_NOUN}|"
    rf"no more {_NOUN}|(?:no|stop) (?:reminders|messages) (?:please|pls)|"
    rf"(?<!don't )(?<!dont )(?<!not )(?:stop|quit) (?:whatsapping|pinging|contacting|bothering|disturbing)(?: me)?|"
    rf"{_NOT} (?:ever )?(?:message|msg|text|contact|whatsapp|ping)(?: (?:me|us)|(?: again| any ?more)?(?= ?(?:$|[.!,])))|"
    r"(?:remove|delete) (?:me|my (?:number|contact))|take me off|"
    # Hinglish and Tanglish, either word order
    rf"{_MSG_LATIN} (?:\w+ ){{0,2}}(?:mat (?:bhej\w*|karo|karna|kijiye|karein)|(?:bhejna |karna )?band (?:karo|kar do|kijiye|karein)|(?:nahi|nahin|nhi) (?:chahiye|chaiye))|"
    rf"(?:mat bhej\w*|bhejna (?:band karo|mat)|band (?:karo|kar do|kijiye)) (?:(?:ye|yeh|apne|apna|ab|saare|sare) )*{_MSG_LATIN}|"
    rf"{_MSG_LATIN} (?:\w+ )?(?:vend?a+m|venam|anupp?a(?:th|dh)\w*)|"
    r"(?:sampark|disturb) (?:mat|na) (?:karo|karna|kijiye|karein)|"
    # Devanagari
    rf"{_MSG_HI} (?:\S+ ){{0,2}}(?:(?:मत|ना|न) (?:भेज\S*|कर\S*|दो|दीजिए)|(?:भेजना |करना )?बंद (?:करो|करें|कीजिए|कर दो|कर दीजिए)|नहीं चाहिए)|"
    rf"(?:(?:मत|न|ना) भेज\S*|भेजना बंद करो|बंद (?:करो|करें|कीजिए|कर दो)) (?:(?:ये|यह|अपने|अब|सारे) )*{_MSG_HI}|"
    r"(?:संपर्क|कॉन्टैक्ट|डिस्टर्ब) (?:करना )?(?:(?:मत|ना|न) (?:करो|करें|करना|कीजिए|करिए)|बंद (?:करो|करें|कीजिए))|"
    # Tamil
    rf"{_MSG_TA} (?:\S+ )?(?:வேண்டாம்|(?:பண்ண|செய்ய)ாத\S*|நிறுத்து\S*|அனுப்பா\S*)|"
    r"(?:தொடர்பு ?கொள்(?:ள ?வேண்டாம்|ளா\S*)|(?:தொடர்பு|டிஸ்டர்ப்) (?:(?:பண்ண|செய்ய) ?வேண்டாம்|(?:பண்ண|செய்ய)ா\S*))|"
    r"unsubscribe(?: me)?|opt[ -]?out|leave me alone|"
    r"(?:msg|message|sms)\S* (?:\w+ )?pann?aa?(?:th|dh|t|d)(?:inga|eenga|ee|e)\w*|"
    r"(?:மெசேஜ்|மெஸேஜ்|செய்தி|குறுஞ்செய்தி)\S* (?:\S+ )?(?:(?:பண்ண|செய்ய) ?வேண்டாம்|(?:பண்ண|செய்ய)ாத\S*)|"
    r"(?:டோன்ட்|டோண்ட்) (?:மெசேஜ்|மெஸேஜ்) மீ|(?:डोंट|डोन्ट) (?:मेसेज|मैसेज) मी|मुझे अकेला छोड़\S*|"
    r"(?:don't|dont|do not|never) (?:ever )?(?:message|msg|text|contact|whatsapp|ping)(?: to)? me|"
    r"(?:don't|dont|do not) send (?:me )?(?:any ?)?(?:more )?(?:messages?|msgs?)|"
    r"no more (?:messages?|msgs?)|remove my number|"
    r"stop (?:bhejna|karna) band (?:karo|kar do|karein|kijiye)|"
    r"(?:message|messages|msg|sms)s? (?:\w+ )?(?:mat (?:bhej\w*|karo|karna|kijiye)|(?:bhejna |karna )?band (?:karo|kar do|kijiye|karein))|"
    r"(?:मैसेज|संदेश|मेसेज)\S* (?:\S+ )?(?:मत (?:भेज\S*|कर\S*)|(?:भेजना |करना )?बंद (?:करो|करें|कीजिए|कर दो|कर दीजिए))|"
    r"(?:மெசேஜ்|செய்தி|குறுஞ்செய்தி)\S* (?:\S+ )?(?:அனுப்ப(?: ?வேண்டாம்|ாதீர்\S*|ாதே\S*)|நிறுத்து\S*)|"
    r"(?:message|msg) (?:anup?pa? ?(?:vendam|vendaam|koodathu)|anup?padh?(?:inga|eenga)|niruth?t?\w*)")
_STOPPISH = phrase(r"stop|स्टॉप|स्टाप|ஸ்டாப்\S*|बंद करो|நிறுத்து\S*")
_STOP_COMMAND = rx(r"^/(?:stop|unsubscribe)(?:@\w+)?(?![\w@])")
# Opt-out when nothing else explains it: no insult (that is anger) and no day asked for.
_DISTURB = phrase(r"(?:don't|dont|do not|stop) (?:disturb|bother)(?:ing)?(?: me)?|"
                  r"thollai (?:pann?|seiy)a+(?:th|dh|t|d)\w*")
# A refusal of messages that also asks for a call picks another channel: ask.
_WANTS_CALL = rx(r"(?<!don't )(?<!dont )(?<!not )(?<!or )(?<!and )(?:call (?:me|karo|kijiye)|just call|only call)|"
                 r"कॉल (?:करें|करो|कीजिए)")
# "don't send" and nothing else, in Tamil or Tanglish.
_ONLY_DONT_SEND = rx(r"^(?:(?:இனி|இனிமேல்|இனிமே|எனக்கு|தயவுசெய்து|தயவு செய்து|எதுவும்|please|pls|ini|inime|enaku) )*"
                     r"(?:அனுப்பாத\S*|anupp?a(?:th|dh)(?:inga|eenga|e|ee)\w*)[ .!]*$|"
                     r"^(?:(?:enaku|enakku|எனக்கு|please|pls) )*(?:இனி|இனிமேல்|இனிமே|ini|inime) "
                     r"(?:(?:enaku|enakku|எனக்கு|எதுவும்|ஏதும்|edhuvum|ethuvum) )*"
                     r"(?:அனுப்ப ?வேண்டாம்|anupp?a ?(?:vend?a+m|venam))[ .!]*$")
# Unsure: ask the opt-out question, never guess.
_HALT = phrase(r"mat bhej\w*|bhejna mat|band (?:karo|kar do|kijiye)|bas karo|ruk ?ja(?:o|iye)|rukiye|ruko|"
               r"मत भेज\S*|रुक (?:जाओ|जाइए|जाइये)|रुकिए|रुको|बस करो|"
               r"niruth?th?\w*|போதும்|அனுப்பாத\S*|அனுப்ப ?வேண்டாம்|anupp?a ?(?:vend?a+m|venam)")
_STOP_SIGN = re.compile("^[\\s\U0001F6D1\u26D4\U0001F6AB\u270B\U0001F91A\U0001F515\U0001F4F5\uFE0F\U0001F3FB-\U0001F3FF!.]+$")
_BLOCK = rx(r"^(?:please |pls )?block(?:ed|ing)?(?: (?:me|you|this|it|karo|kar do|pannunga))?(?: please| pls)?[ .!]*$")
_MSG_WORD = phrase(rf"{_NOUN}|{_MSG_HI}|{_MSG_TA}")
_REFUSAL = phrase(r"don't want|dont want|(?:nahi|nahin|nhi) (?:chahiye|chaiye)|नहीं चाहिए|(?:இனி )?வேண்டாம்|vend?a+m|venam")
_EXPLICIT_CANCEL = phrase(r"cancel\w*|return|रद्द|कैंसल|कैंसिल|वापस|ரத்து|கேன்சல்|order|parcel|ऑर्डर|पार्सल|ஆர்டர்\S*|பார்சல்\S*")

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
    r"waive\w*|(?:charges?|fees?|amount) (?:\w+ )?(?:waive\w*|maa?f)|"
    r"(?:rate|price|amount|charges?|fees?|paisa|paise|daam) (?:(?:thoda|thora|kuch) )?(?:kam (?:kar\w*|ho|kijiye)|kammi\w*|less)|"
    r"(?:lower|reduce|less) (?:the |my )?(?:rate|price|amount|charges?|fee)|cheaper|for free|free (?:mein|me|of cost)|"
    r"only if (?:(?:it'?s|it is) )?free|if (?:it'?s|it is) free|free (?:ah |aa )?(?:na |irundha)\w*|muft|"
    r"(?:रेट|दाम|कीमत|चार्ज|फीस|पैसा|पैसे) (?:(?:थोड़ा|कुछ) )?(?:कम|माफ)|मुफ्त|फ्री (?:में|डिलीवरी)|"
    r"(?:விலை|ரேட்|கட்டணம்|சார்ஜ்|பணம்)\S* (?:\S+ )?(?:குறை\S*|கம்மி\S*)|இலவச\S*|ஃப்ரீயா (?:டெலிவரி|கொடு|குடு|அனுப்ப)\S*|"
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
    r"order (?:\w+ ){0,3}(?:pann?ala|pann?alai|seiyavillai|podala)|"
    r"order (?:\w+ ){0,3}(?:nahi|nahin|nhi) (?:\w+ ){0,2}(?:kiya|diya|kia)(?! (?:gaya|ja))|"
    r"order (?:\w+ ){0,2}(?:kiya|diya|kia) (?:hi )?(?:nahi|nahin|nhi)|"
    r"(?:maine|humne|mene|hamne) (?:\w+ ){0,6}(?:nahi|nahin|nhi) (?:\w+ ){0,2}(?:mangaya|mangwaya|order kiya)|"
    r"(?:ऑर्डर|आर्डर) (?:\S+ ){0,3}(?:नहीं|नही) (?:\S+ ){0,2}(?:किया|दिया)(?! (?:गया|जा))|"
    r"(?:मैंने|हमने) (?:\S+ ){0,6}(?:नहीं|नही) (?:\S+ ){0,2}(?:मंगाया|मंगवाया|ऑर्डर किया)|"
    r"ஆர்டர் (?:\S+ ){0,3}(?:செய்யவில்லை|பண்ணல\S*|போடவில்லை|போடல\S*|(?:செய்ய|பண்ண|போட)(?:வே)? ?இல்லை?)")
_CANCEL = phrase(
    r"cancel(?:led|lation)?|return (?:it|this|the (?:order|parcel|product))|send (?:it|this) back|take (?:it|this) back|"
    r"(?:don't|dont|do not|no longer) (?:want|need)(?: it| this| the (?:order|parcel|product))?|not interested|"
    r"(?:nahi|nahin|nhi) (?:chahiye|chaiye)|cancel (?:karo|kar do|kardo|kijiye)|wapas (?:le (?:jao|jaiye|lo)|bhej (?:do|dijiye))|"
    r"नहीं चाहिए|रद्द|कैंसल|कैंसिल|वापस (?:ले (?:जाइए|जाओ|लो|जाएं)|भेज (?:दो|दीजिए))|"
    r"(?:இனி )?வேண்டாம்|ரத்து|கேன்சல்|திருப்பி (?:அனுப்ப|எடுத்து)\S*|"
    r"vend?a+m|venam|cancel pann?\w*|thiru[mp]p?i anup?p\w*")
# A refusal of something that is not the parcel: paying, a link, a call, sending.
_NOT_A_PARCEL = rx(
    r"(?:don't|dont|do not) (?:want|need) to (?!cancel|return|receive|accept|take|keep)\w+|"
    r"(?:don't|dont|do not) (?:want|need) (?:(?:a|the|any) )?(?:payment )?(?:link|messages?|calls?|sms|otp)\w*|"
    r"(?:link|payment|pay|online|upi|calls?|messages?|msg|sms|லிங்க்|பேமெண்ட்)\S* (?:\S+ )?"
    r"(?:(?:nahi|nahin|nhi) (?:chahiye|chaiye)|नहीं चाहिए|vend?a+m|venam|வேண்டாம்)|"
    r"(?:அனுப்ப|பண்ண|செய்ய|கட்ட|கூப்பிட|பேச|அழைக்க) ?வேண்டாம்|"
    r"(?:anupp?a|pann?a|seiya|katta|koopida|pesa) ?(?:vend?a+m|venam)")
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
    r"monday|soma?[vw]aa?r|सोमवार|திங்கள\S*|திங்கட\S*",
    r"tuesday|manga?l[vw]aa?r|मंगलवार|செவ்வாய\S*",
    r"wednesday|budha?[vw]aa?r|बुधवार|புதன\S*",
    r"thursday|guru?[vw]aa?r|गुरुवार|बृहस्पतिवार|வியாழ\S*",
    r"friday|shukra?[vw]aa?r|शुक्रवार|வெள்ளிக்\S*|வெள்ளி",
    r"saturday|shani?[vw]aa?r|शनिवार|சனிக்\S*|சனி",
    r"sunday|ravivaa?r|raviwaa?r|itvaa?r|itwaa?r|रविवार|इतवार|ஞாயி\S*",
)
_DATE_PATTERNS: tuple[tuple[re.Pattern[str], DateRef | None, int | None], ...] = tuple(
    (phrase(p), ref, weekday) for p, ref, weekday in (
        # longest first: each match is blanked before the next pattern runs
        (r"(?:the )?day after (?:tom+or+ow|2morrow|tmrw|tmr|tmw)|day after|parso+n?|परसों|परसो|"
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
        (r"tom+or+ow|2morrow|tmrw|tmr|tmw|kal|kl|कल|"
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
    Slot.MORNING: phrase(r"morn+(?:i?n+g?)?|subah|subeh|सुबह|सवेरे|காலை\S*|kaa?lai(?:la)?"),
    Slot.AFTERNOON: phrase(r"after ?noon|noon|dopahar|dopehar|दोपहर|மதிய\S*|பிற்பகல்\S*|mad?t?hiyam\w*"),
    Slot.EVENING: phrase(r"ev(?:e?n+i+n+g?|e?n+i*n*g)|eve|shaa?m|शाम|மாலை\S*|சாயங்கால\S*|saa?yang?aa?lam\w*|maa?lai(?:la)?"),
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
    if _STOP_COMMAND.search(clean):
        return True
    found = set(words(_STOP_AS_WORD.sub(" stop ", clean)))
    if found & _STOP_WORDS and found <= _STOP_WORDS | _STOP_FILLER:
        return True
    if _ONLY_DONT_SEND.search(clean):
        return True
    if _OPT_OUT.search(clean):
        return not _WANTS_CALL.search(clean)
    return bool(_DISTURB.search(clean) and not _ABUSE.search(_DISTURB.sub(" ", clean))
                and not _WANTS_CALL.search(clean) and not when(clean).found)


def maybe_opt_out(text: str) -> bool:
    """Might be asking us to stop: the caller asks, and sends no reminder meanwhile."""
    clean = normalise(text).strip().lower()
    if _STOPPISH.search(clean) or _STOP_SIGN.match(clean) or _BLOCK.search(clean):
        return True
    if _MSG_WORD.search(clean) and _REFUSAL.search(clean):
        return True
    return bool((_HALT.search(clean) or _OPT_OUT.search(clean)) and not when(clean).found)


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
    bare = _AGREEING_EMOJI.sub(" ", clean)
    if any(ord(c) > 0x2000 for c in bare) or _foreign(bare):
        return None  # any other emoji may mean "no"
    found = words(bare)
    if not found:
        return Intent.AFFIRM if _bare_thumbs_up(clean) else None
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
        # "yes deliver it" is no yes to a return
        if (plain is Intent.AFFIRM and ctx.pending_action is Action.RTO
                and not confirms(clean, Action.RTO)):
            plain = None
        if plain:
            return result(plain)

        asked = when(clean)
        cancel = not _CANCEL_NEGATED.search(clean) and bool(
            _CANCEL.search(_NOT_A_PARCEL.sub(" ", clean)) or not_ordered(clean))
        prepaid = bool(_PREPAID.search(clean)) and not _PREPAID_NEGATED.search(clean)
        if _ABUSE.search(clean) and not (asked.found or prepaid):
            return result(Intent.ABUSE)
        if _OFFERS.search(clean):
            return result(Intent.REFUND_OR_DISCOUNT)
        if _HUMAN.search(clean) and not asked.found:
            return result(Intent.WANTS_HUMAN)
        # turning down messages is never turning down the parcel
        if cancel and _MSG_WORD.search(clean) and not (_EXPLICIT_CANCEL.search(clean)
                                                       or not_ordered(clean)):
            return unclear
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
