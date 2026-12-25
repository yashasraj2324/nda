"""Local text normalising and language detection. No model is involved."""

from __future__ import annotations

import re
import unicodedata

from app.contracts import Language

_DIGITS = {ord(c): str(unicodedata.digit(c))
           for start in (0x0966, 0x0BE6) for c in map(chr, range(start, start + 10))}
_REPLACE = str.maketrans({
    "\u0964": ".", "\u0965": ".",  # danda
    "\u0901": "\u0902",  # chandrabindu -> anusvara
    "\u093c": None,  # nukta
    "\u200b": None, "\u200c": None, "\u200d": None, "\ufeff": None,
    "\u2019": "'", "\u2018": "'",
})

# A "word character" including Indic vowel signs, which \b and \w treat as breaks.
W = r"A-Za-z0-9\u0900-\u097F\u0B80-\u0BFF"
START, END = rf"(?<![{W}])", rf"(?![{W}])"


def normalise(text: str) -> str:
    """NFKC (full-width and styled letters), NFD (splits nukta letters), then the
    replacements above. Case is kept."""
    text = unicodedata.normalize("NFD", unicodedata.normalize("NFKC", text))
    text = text.translate(_REPLACE).translate(_DIGITS)
    return unicodedata.normalize("NFC", text)


def rx(pattern: str) -> re.Pattern[str]:
    """Compile a pattern written in natural spelling, normalised like the input."""
    return re.compile(normalise(pattern), re.I)


def phrase(pattern: str) -> re.Pattern[str]:
    """Like `rx`, matching whole words only."""
    return rx(rf"{START}(?:{pattern}){END}")


def words(text: str) -> list[str]:
    return re.findall(rf"[{W}']+", text.lower())


_HINGLISH = frozenset(
    "hai hain nahi nahin nhi haan kal parso parson aaj karo kar bhej bhejo bhejiye bhejna mujhe mera "
    "meri chahiye chaiye theek thik sahi subah shaam sham dopahar ghar paas kya tha thi toh bhaiya "
    "batao kaun jeeta lunga kijiye aap tum bekaar bekar pagal accha acha galat abhi wapas jao "
    "aao ko ka ki ke pe par mein hoon hu gaya raha rahega paise paisa din baad agle hafte".split())
_TANGLISH = frozenset(
    "aama aamam illa illai seri sari naalai nalai naalaikku nalaiku naalaiku venum vendum vendam vendaam "
    "venam pannunga pannu panren anupunga anuppunga anupu anuppu enga veetla veetu kaalai maalai "
    "innaiku inniku sollunga thappu romba irukku iruku panam kudunga vaanga vanga enaku enakku "
    "mudiyathu mudiyuma pakkathula naan neenga unga".split())
_ENGLISH = frozenset(
    "the is please pls plz deliver delivery tomorrow today yes correct i my you want address evening "
    "morning afternoon cancel order send can it not don't dont was come what recommend it's its "
    "wrong this me no thanks sorry pay online how when where will would stop".split())


def detect_language(text: str) -> Language | None:
    """The language of this message, or None if it gives no signal ("ok", a number)."""
    if any("\u0900" <= c <= "\u097f" for c in text):
        return Language.HI
    if any("\u0b80" <= c <= "\u0bff" for c in text):
        return Language.TA
    found = words(text)
    hinglish = sum(w in _HINGLISH for w in found)
    tanglish = sum(w in _TANGLISH for w in found)
    if hinglish or tanglish:
        return Language.TANGLISH if tanglish > hinglish else Language.HINGLISH
    return Language.EN if any(w in _ENGLISH for w in found) else None
