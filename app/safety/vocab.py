"""The words a message may contain and still be sent to a model.

This is an allow list, not a list of things to block: a name or a place we have
never seen is simply not on it. So add only everyday words of a delivery chat.
Never add a person's name, a locality, or a word that commonly forms one
(park, hill, lake, temple, station, market, main, cross, green, new, old).
"""

from __future__ import annotations

import unicodedata

_EN = """
a an the and or but if so then than that this these those it its is am are was were be been being
i i'm i'll i've i'd me my mine we we're we'll us our you you're your u ur r he she they them
do does did done don't doesn't didn't will won't would wouldn't can can't cannot could couldn't
should shall may might must have has had haven't not no nope yes yeah yep yup ok okay k sure fine
good great correct right wrong confirm confirmed cancel cancelled stop start unsubscribe opt out
please pls plz kindly thanks thank sorry hi hello hey sir madam bro
what when where why how who which whom there here now later soon again once ever never already
yet still just only also too very much more less some any all none every each other another same
to of in on at for from with without by as about into up down off over after before till until
since during between because
today tonight tomorrow tomorow tommorow tmrw tmr yesterday day days week weeks weekend month
morning afternoon evening night noon am pm time date slot hour hours minute minutes anytime
monday tuesday wednesday thursday friday saturday sunday mon tue wed thu fri sat sun
one two three four first second next last
deliver delivered delivery deliveries redeliver reschedule rescheduled schedule attempt re
reattempt send sent sending resend ship shipped shipping order ordered ordering parcel package
packet item product return returned returning refund refunds discount discounts offer offers
free charge charges fee fees cost price money cash cod pay paid paying payment prepaid online
upi card link amount rupees rs extra waive cashback coupon compensation
address change changed update updated pincode pin code number phone contact details landmark
call called calls calling message messages msg messaging text chat reply talk speak told said
tell ask asked say saying send receive received get got give gave take took keep come came
coming go going gone leave left wait waiting want wanted need needed like try tried missed miss
pick picked make made let know think see check book booked arrange accept accepted refuse
refused reject rejected ready busy available unavailable away travelling traveling travel
office home work working meeting outside town city back
problem issue help support team agent person human someone somebody nobody anyone anything
nothing something things thing team customer service manager complaint company courier boy guy
bot app
bad worst useless stupid idiot fraud scam cheat waste wasting nonsense shut hell damn hate angry
bother bothering disturb disturbing spam enough annoying
weather cricket match movie joke song news politics food
possible instead actually really maybe perhaps please definitely
works anymore score match people idiot idiots recommend online
"""

_HINGLISH = """
haan han ha ji nahi nahin nai na mat kya kyu kyun kyon kab kaise kahan kidhar kaun kitna kitne
mai main mein me mera meri mere mujhe mujhko hum hame hamein humko aap aapka aapki aapke aapko
tum tumhara tu yeh ye wo woh is us iska uska hai hain ho hoga hogi honge tha thi the hun hoon hu
ka ki ke ko se par pe tak bhi hi to toh aur ya lekin magar agar kyunki wala wali wale
kal aaj parso abhi baad pehle phir fir dobara subah dopahar shaam sham raat din hafta mahina baje
somvar somwar mangalvar budhvar guruvar shukravar shanivar ravivar itvar
karo karna kar karenge karunga karungi karke kiya kijiye karein karen de do dena dedo dijiye
dunga dungi denge deta lo lena lunga lungi loonga le liya aao aana aaunga aayega ayega aa jao
jana jaunga jayega jayenge gaya gayi gaye bhej bhejo bhejna bhejein bhejiye bhejenge mil milega
milegi milenge mila chahiye chahie sakta sakte sakti paunga pata bata batao batana bataiye
bolo bola bol raha rahi rahe rahunga rahungi wapas vapas band bas ruko rukiye chhod chhodo
ghar office kaam bahar bahaar shahar paisa paise rupaye rupay wala saman samaan cheez
pareshan galat sahi thik theek accha acha bilkul zaroor jarur matlab wahi yahi koi kuch kisi
sab dikkat samasya vyast busy kripya dhanyavaad shukriya maaf namaste bhai yaar didi
bekar bakwas chor dhokha pagal faltu dimag mat kharab tang chhoot discount
bhaiya baar maine karta bekaar dimaag khao ab
"""

_HI = """
हाँ हां हा जी नहीं नही ना न मत क्या क्यों कब कैसे कहाँ कहां किधर कौन कितना कितने
मैं में मेरा मेरी मेरे मुझे मुझको हम हमें आप आपका आपकी आपके आपको तुम तू यह ये वह वो इस उस
इसका उसका है हैं हो होगा होगी होंगे था थी थे हूँ हूं का की के को से पर पे तक भी ही तो और या
लेकिन मगर अगर क्योंकि वाला वाली वाले
कल आज परसों अभी बाद पहले फिर दोबारा सुबह दोपहर शाम रात दिन हफ्ता हफ़्ता महीना बजे
सोमवार मंगलवार बुधवार गुरुवार शुक्रवार शनिवार रविवार इतवार
करो करना कर करें करूँ करूं करेंगे करूँगा करूंगा करूँगी किया कीजिए कीजिये करके
दो देना दे दूँ दूं दूँगा दूंगा देंगे दीजिए दीजिये लो लेना लूँगा लूंगा लूँगी लूंगी ले लिया
आओ आना आऊँगा आएगा आयेगा आ जाओ जाना जाऊँगा जाएगा गया गयी गई गए
भेज भेजो भेजना भेजें भेजिए भेजिये मिल मिलेगा मिलेगी मिला चाहिए चाहिये सकता सकते सकती
पता बता बताओ बताना बताइए बोलो बोला बोल रहा रही रहे रहूँगा रहूंगा वापस बंद बस रुको छोड़ो
घर ऑफिस दफ्तर काम बाहर शहर पैसा पैसे रुपये रुपए सामान चीज़ चीज
परेशान गलत ग़लत सही ठीक अच्छा बिल्कुल ज़रूर जरूर मतलब वही यही कोई कुछ किसी सब दिक्कत समस्या
व्यस्त कृपया धन्यवाद शुक्रिया माफ माफ़ नमस्ते भाई
बेकार बकवास चोर धोखा पागल फालतू फ़ालतू दिमाग खराब ख़राब तंग
ऑर्डर आर्डर डिलीवरी डिलिवरी पार्सल पैकेट पता एड्रेस कैंसल रद्द रिफंड डिस्काउंट छूट फ्री मुफ्त
फोन फ़ोन कॉल मैसेज संदेश नंबर पिनकोड पिन कोड
जाइए जाइये अब मैंने नकद ऑनलाइन भुगतान लोग मैच
"""

_TA = """
ஆமா ஆமாம் ஆம் சரி ஓகே இல்லை இல்ல வேண்டாம் வேண்டா வேணாம் வேணும் வேண்டும் முடியாது முடியும்
நான் எனக்கு என் என்னை என்னுடைய நாங்கள் எங்கள் நீங்கள் நீங்க உங்கள் உங்களுக்கு உங்க அது இது
அவர் அவங்க என்ன ஏன் எப்போது எப்போ எப்படி எங்கே யார் எவ்வளவு
நாளை நாளைக்கு இன்று இன்னைக்கு இப்போ இப்போது நேற்று மறுநாள் பிறகு அப்புறம் முன் மீண்டும் திரும்ப
காலை காலையில் மதியம் மதியத்தில் மாலை மாலையில் இரவு நாள் வாரம் மணி மணிக்கு
திங்கள் திங்கட்கிழமை செவ்வாய் செவ்வாய்க்கிழமை புதன் புதன்கிழமை வியாழன் வியாழக்கிழமை
வெள்ளி வெள்ளிக்கிழமை சனி சனிக்கிழமை ஞாயிறு ஞாயிற்றுக்கிழமை
வாங்க வாருங்கள் வரவும் வரும் வர வந்து வருகிறேன் அனுப்பு அனுப்புங்கள் அனுப்புங்க அனுப்பவும்
கொடுங்கள் கொடுங்க கொடுத்தால் தாருங்கள் தாங்க தாருங்க வாங்குகிறேன் வாங்கிக்கிறேன் பண்ணுங்க
பண்ணுங்கள் செய்யுங்கள் செய்யவும் செய்ய செய் சொல்லுங்கள் சொல்லுங்க தெரியாது தெரியும்
இருக்கிறேன் இருக்கேன் இருப்பேன் இருக்கு இருக்கிறது இல்லையே போங்க நிறுத்து நிறுத்துங்கள் நிறுத்துங்க
வீட்டில் வீட்ல அலுவலகத்தில் ஆபீஸ்ல வேலை ஊரில் வெளியே பணம் காசு
தவறு தப்பு சரியான நன்றி மன்னிக்கவும் வணக்கம் தயவுசெய்து கொஞ்சம் மட்டும் தான்
ஆர்டர் டெலிவரி பார்சல் முகவரி கேன்சல் ரத்து ரீஃபண்ட் தள்ளுபடி டிஸ்கவுண்ட் இலவசம்
போன் கால் மெசேஜ் செய்தி நம்பர் எண்
எடுக்கவில்லை இனி திருப்பி இதை செய்யவில்லை செய்யாதீர்கள் தொல்லை பயனற்றவர்கள் ஆன்லைனில்
செலுத்தலாமா மேட்ச்
"""

_TANGLISH = """
aama aamam aam sari seri illa illai vendam venda venaam venam venum vendum mudiyathu mudiyadhu
mudiyum naan enakku en ennai naanga neenga neengal unga ungal ungalukku athu ithu adhu idhu
avanga enna yen eppo eppadi enga yaar evlo evvalavu
ku naalai nalai naalaikku nalaikku innaikku inniku inaiku indru ippo ippothu nethu appuram piragu
marupadiyum thirumba kaalai kalai kaalaila madhiyam mathiyam maalai malai maalaila iravu naal
vaaram mani manikku
vaanga vanga vaarungal varum vara vandhu varen anuppu anuppunga anupunga kudunga kodunga
kudunga thaanga thaarunga vaangikiren pannunga pannu panren pannuren pannanum sollunga solren
theriyathu theriyum irukken iruken iruppen irukku irukkum iruku ponga niruthu niruthunga
veetla veetil officela velai oorla veliya panam kaasu
thappu nandri mannikkavum vanakkam konjam mattum dhaan thaan than pa la ah
"""


def _build() -> frozenset[str]:
    text = " ".join((_EN, _HINGLISH, _HI, _TA, _TANGLISH))
    return frozenset(unicodedata.normalize("NFKC", text).lower().split())


WORDS = _build()

NUMBER_WORDS = frozenset(unicodedata.normalize("NFKC", """
zero one two three four five six seven eight nine ten double triple
shunya sifar ek do teen char chaar paanch panch chhe chheh saat sat aath ath nau
poojyam onnu ondru rendu irandu moonu moondru naalu naangu anju aindhu aaru ezhu yezhu ettu
onbadhu ombodhu
शून्य ज़ीरो जीरो एक तीन चार पांच पाँच छह छः सात आठ नौ डबल
பூஜ்யம் பூஜ்ஜியம் ஜீரோ ஒன்று ஒன்னு இரண்டு ரெண்டு மூன்று மூணு நான்கு நாலு ஐந்து அஞ்சு ஆறு
ஏழு எட்டு ஒன்பது ஒம்பது
""").split())
