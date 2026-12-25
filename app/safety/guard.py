"""Outbound guard: no promise of refund, discount, free delivery, cashback or
compensation in English, Hindi, Hinglish, Tamil or Tanglish.

A sentence that mentions one of these is blocked unless it is a plain refusal
("we cannot offer discounts"). Anything unclear is blocked. A backstop for
reviewed templates and operator text, not a general language filter.
"""

from __future__ import annotations

import re
import unicodedata

_TOPICS = {
    "refund": r"(?:amount|money)\s+(?:will\s+be\s+)?credited\s+back|(?:pay|give)\s+you\s+back\b|पैसा\s+(?:\S+\s+){0,3}?वापस|பணம்\s+(?:\S+\s+)?வாபஸ்|"
        r"(?:money|amount)\s+(?:will\s+be|gets?)\s+returned|refund|reimburs|money[\s-]*back|(?:paise?|paisa|amount)\s+(?:\w+\s+){0,2}?(?:wapas|vapas|waapas|lauta)|"
              r"रिफ(?:़)?ं?न?्?ड|(?:पैसे|पैसा|राशि)\s+(?:\S+\s+){0,2}?(?:वापस|लौटा)|"
              r"ரீ?[ஃப]+ண்ட்|ரீஃபண்ட்|ரிஃபண்ட்|பண(?:ம்|த்தை)\s+(?:\S+\s+)?திரு(?:ம்ப|ப்பி)|"
              r"pana(?:m|tha|thai)\s+(?:thirumba|thiruppi)",
    "discount": r"pay\s+(?:only|just)\s+half\b|(?:adjust|reduce|lower)\s+(?:the\s+|your\s+)?(?:amount|total)|"
                r"விலை(?:யில்|யைக்|யை)?\s*குறை(?:ப்பு|க்|த்)|"
                r"\bflat\s+\d+\s+off\b|knock\s+(?:\S+\s+){0,2}?off\b|cheaper\b|pay\s+less\b|(?:reduce|lower|cut)\s+(?:the\s+|your\s+)?(?:price|amount|bill|cost)|dis-count|"
                r"(?:rupaye|rupees|rupay|paise|paisa|daam|rate)\s+(?:\S+\s+)?kam\b|\boffer\s+(?:for\s+you|mil|kidaik)|(?:an|special)\s+offer\b|"
                r"riyaa?yat|रियायत|(?:कीमत|दाम)\s+कम|ऑफ़?र\s+(?:\S+\s+)?मिल|ஆஃபர்|விலை(?:யைக்|யை)?\s*குறை|vilai\s+(?:\S+\s+)?kurai|"
        r"(?:rupees|rs\.?|₹)\s*(?:\d+\s*)?less\b|\d+\s*(?:rupees|rs)\s+less|paise?\s+kam\s+(?:kar|le|de)|discount|\d+\s*(?:%|percent)|(?:rs\.?|₹|inr)\s*\d+\s*off\b|half\s+price|price\s+(?:reduc|drop)|"
                r"coupon|voucher|promo\s*code|chh?oot(?!\s*(?:ga|gay|gai|ja))|\bchhut(?!\s*(?:ga|ja))|"
                r"kam\s+(?:daam|price|paise)|डिस्काउंट|छूट(?!\s*(?:ग|जा|चुक))|कूपन|"
                r"தள்ளுபடி|டிஸ்கவுண்ட்|சலுகை|கூப்பன்|thall?upadi",
    "free_delivery": r"(?:delivery|shipping|it|this\s+one)\s+(?:is\s+|will\s+be\s+)?on\s+us\b|"
                     r"(?:charges?|fees?|paisa|paise)\s+maaf\b|(?<!\w)maaf\s+(?:kar\s+)?(?:diya|denge)\s+(?:\S+\s+)?charge|"
                     r"on\s+the\s+house|freebie|free\s+gift|(?:no|zero)\s+(?:\S+\s+)?charges?\s+(?:for|on)\b|(?:won't|will\s+not)\s+(?:cost|charge)\s+you|"
                     r"(?:extra|koi)\s+(?:\S+\s+)?charge\s+(?:nahi|nahin)|निःशुल्क|निशुल्क|kattanam\s+(?:\S+\s+)?(?:illai|illa\b|kidaiyathu)|"
        r"(?:won't|will not|don't|do not|no need to)\s+(?:have to\s+|need to\s+)?pay\s+(?:\w+\s+){0,2}?(?:delivery|shipping)|"
                     r"(?:delivery|shipping)\s+(?:charges?|fees?|cost)\s+(?:will\s+be\s+|is\s+|are\s+)?on\s+us|"
                     r"(?:डिलीवरी|डिलिवरी)[^।.!?]{0,30}?(?:पैसा|पैसे|शुल्क|चार्ज)\s+नहीं\s+(?:लिया|लगे|देना)|"
                     r"free\s+(?:\w+\s+)?(?:delivery|shipping|re-?delivery|re-?attempt)|for\s+free\b|"
                     r"free\s+of\s+(?:cost|charge)|(?:delivery|shipping)\b[^.!?]{0,30}?\bfree\b|"
                     r"(?:no|zero|without)\s+(?:\w+\s+)?(?:delivery|shipping|extra)\s+(?:charge|fee|cost)|"
                     r"\bmuft\b|(?:delivery|shipping)\s+(?:charge|fee)[^.!?]{0,20}?(?:maaf|nahi|nahin)|"
                     r"मुफ(?:़)?्त|फ्री\s+(?:डिलीवरी|डिलिवरी|शिपिंग)|(?:डिलीवरी|डिलिवरी)\s+(?:बिल्कुल\s+)?फ्री|"
                     r"(?:शुल्क|चार्ज)\s+(?:\S+\s+)?(?:माफ|नहीं\s+लगे)|இலவச|ஃப்ரீ|ilavasa|"
                     r"கட்டணம்\s+(?:\S+\s+)?(?:இல்லை|கிடையாது)",
    "compensation": r"cash\s*back|compensat|waive|wallet\s+credit|store\s+credit|gift\s*card|"
                    r"कैशबैक|मुआवज|हर्जाना|கேஷ்பேக்|இழப்பீடு",
}
_TOPIC = {name: re.compile(pattern, re.I) for name, pattern in _TOPICS.items()}

_SENTENCE = re.compile(
    r"(?<!rs)(?<!Rs)\.(?!\d)|[!?।;\n—–]|\s-\s|\b(?:but|however|instead|lekin|magar|aanaal|aana)\b|"
    r"लेकिन|मगर|ஆனால்", re.I)

# English: the refusal comes before the topic.
_REFUSAL_BEFORE = re.compile(
    r"\b(?:can\s?not|can't|cant|unable to|not able to|won't|will not|not allowed to|not authori[sz]ed to)\s+"
    r"(?:\w+\s+)?(?:offer|give|promise|provide|approve|arrange|apply|issue|waive|guarantee|do)\b", re.I)
# Everything else: the refusal comes after the topic.
_REFUSAL_AFTER = re.compile(
    r"\b(?:is|are)\s*(?:not|n't)\s+(?:possible|available|offered)\b|\bcan(?:not|'t) be (?:offered|given|promised)\b|"
    r"\b(?:nahi|nahin)\s+(?:de\s+(?:sak|pa)|kar\s+sak|mil\s+sak|milega|milegi|diya\s+ja\s+sak)|"
    r"\b(?:ka\s+)?(?:vaada|wada|promise)\s+(?:nahi|nahin)\b|"
    r"नहीं\s+(?:दे\s*(?:सक|पा)|कर\s*सक|मिल\s*सक|मिलेग|दी\s+जा\s+सक|दिया\s+जा\s+सक)|(?:वादा|ऑफ़?र)\s+नहीं|"
    r"(?:தர|வழங்க|கொடுக்க|செய்ய|அளிக்க|உறுதியளிக்க)\s*(?:இயலாது|முடியாது)|"
    r"\b(?:thara|tharavum|kudukka|panna)\s+mudiyaa?th?u\b", re.I)
_AFFIRMS = re.compile(
    r"\b(?:we|i|you)(?:'ll| will| shall| can| get)\b(?!\s*(?:not|n't))|milega(?!\S)|मिलेगा|கிடைக்கும்", re.I)


class PromiseGuard:
    def violations(self, text: str) -> list[str]:
        text = unicodedata.normalize("NFKC", text).replace("’", "'")
        text = re.sub(r"(?<=[A-Za-z])0(?=[A-Za-z])", "o", text)
        text = re.sub("[\u200b\u2060\ufeff\u00ad]", "", text)
        found: list[str] = []
        for sentence in _SENTENCE.split(text):
            for name, topic in _TOPIC.items():
                hits = list(topic.finditer(sentence))
                if hits and name not in found and not self._refused(sentence, hits):
                    found.append(name)
        return found

    @staticmethod
    def _refused(sentence: str, hits: list[re.Match[str]]) -> bool:
        first, last = hits[0].start(), hits[-1].end()
        before = _REFUSAL_BEFORE.search(sentence[:first])
        if before and first - before.end() <= 60:
            return not _AFFIRMS.search(sentence[before.end():])
        after = _REFUSAL_AFTER.search(sentence, hits[0].end())
        if after and after.start() - last <= 60:
            return not _AFFIRMS.search(sentence[after.end():])
        return False
