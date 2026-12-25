"""Every reply the bot can send. NONE HAS HAD A HUMAN OR NATIVE-SPEAKER REVIEW YET.

Nothing here may promise a refund, discount or free delivery. Only the `*_done`
and `booked` templates may say something is done, and only after the TMS confirms.
"""

from __future__ import annotations

from datetime import date

from app.contracts import Language, OutboundMessage, Slot

LANGS = (Language.EN, Language.HINGLISH, Language.HI, Language.TA, Language.TANGLISH)

# template id -> (English, Hinglish, Hindi, Tamil, Tanglish)
_T: dict[str, tuple[str, str, str, str, str]] = {
    "open.CUSTOMER_NOT_REACHABLE": (
        "{greeting} this is the delivery assistant for your {brand} order. We could not reach you at the last attempt. Which day and time should we try again: morning, afternoon or evening?",
        "{greeting} aapke {brand} order ka delivery assistant bol raha hai. Pichhli baar aapse sampark nahi ho paya. Dobara kis din aur kis samay aayein: subah, dopahar ya shaam?",
        "{greeting} यह आपके {brand} ऑर्डर का डिलीवरी सहायक है। पिछली बार आपसे संपर्क नहीं हो पाया। हम दोबारा किस दिन और किस समय आएँ: सुबह, दोपहर या शाम?",
        "{greeting} இது உங்கள் {brand} ஆர்டரின் டெலிவரி உதவியாளர். கடந்த முறை உங்களைத் தொடர்பு கொள்ள முடியவில்லை. மீண்டும் எந்த நாள், எந்த நேரத்தில் வரலாம்: காலை, மதியம் அல்லது மாலை?",
        "{greeting} unga {brand} order delivery assistant pesuren. Pona thadava ungala contact panna mudiyala. Marubadiyum enna naal, enna neram varalaam: kaalai, madhiyam illa maalai?"),
    "open.ADDRESS_ISSUE": (
        "{greeting} this is the delivery assistant for your {brand} order. The last attempt failed because of an address problem. Please send your full address with house number, a landmark and the pincode.",
        "{greeting} aapke {brand} order ka delivery assistant bol raha hai. Address ki dikkat se delivery nahi ho payi. Kripya poora address bhejein: ghar ka number, landmark aur pincode.",
        "{greeting} यह आपके {brand} ऑर्डर का डिलीवरी सहायक है। पते की दिक्कत से डिलीवरी नहीं हो पाई। कृपया पूरा पता भेजें: घर का नंबर, पास की पहचान (लैंडमार्क) और पिनकोड।",
        "{greeting} இது உங்கள் {brand} ஆர்டரின் டெலிவரி உதவியாளர். முகவரிச் சிக்கலால் டெலிவரி செய்ய முடியவில்லை. வீட்டு எண், அருகிலுள்ள அடையாளம், பின்கோடு ஆகியவற்றுடன் முழு முகவரியை அனுப்புங்கள்.",
        "{greeting} unga {brand} order delivery assistant pesuren. Address problem-aala delivery panna mudiyala. Veetu number, landmark, pincode-oda full address anupunga."),
    "open.FUTURE_DELIVERY_REQUESTED": (
        "{greeting} this is the delivery assistant for your {brand} order. We understand you want it later. Which day and time suits you: morning, afternoon or evening?",
        "{greeting} aapke {brand} order ka delivery assistant bol raha hai. Aap delivery baad mein chahte hain. Kis din aur kis samay aayein: subah, dopahar ya shaam?",
        "{greeting} यह आपके {brand} ऑर्डर का डिलीवरी सहायक है। आप डिलीवरी बाद में चाहते हैं। किस दिन और किस समय आएँ: सुबह, दोपहर या शाम?",
        "{greeting} இது உங்கள் {brand} ஆர்டரின் டெலிவரி உதவியாளர். நீங்கள் பின்னர் டெலிவரி கேட்டுள்ளீர்கள். எந்த நாள், எந்த நேரம் வசதி: காலை, மதியம் அல்லது மாலை?",
        "{greeting} unga {brand} order delivery assistant pesuren. Neenga aprama delivery venum-nu sonneenga. Enna naal, enna neram vasathi: kaalai, madhiyam illa maalai?"),
    "open.CUSTOMER_REFUSED": (
        "{greeting} this is the delivery assistant for your {brand} order. It was marked as not accepted at the door. If you still want it, tell us a day and time (morning, afternoon or evening). If not, tell us to cancel.",
        "{greeting} aapke {brand} order ka delivery assistant bol raha hai. Order darwaze par accept nahi hua. Agar chahiye toh din aur samay batayein (subah, dopahar ya shaam). Nahi chahiye toh cancel likhein.",
        "{greeting} यह आपके {brand} ऑर्डर का डिलीवरी सहायक है। ऑर्डर दरवाज़े पर स्वीकार नहीं हुआ। अगर चाहिए तो दिन और समय बताएँ (सुबह, दोपहर या शाम)। नहीं चाहिए तो रद्द लिखें।",
        "{greeting} இது உங்கள் {brand} ஆர்டரின் டெலிவரி உதவியாளர். ஆர்டர் ஏற்கப்படவில்லை என்று பதிவாகியுள்ளது. வேண்டுமென்றால் நாளும் நேரமும் சொல்லுங்கள் (காலை, மதியம் அல்லது மாலை). வேண்டாம் என்றால் ரத்து என்று எழுதுங்கள்.",
        "{greeting} unga {brand} order delivery assistant pesuren. Order vaangala-nu padhivaagi irukku. Venum-na naal, neram sollunga (kaalai, madhiyam illa maalai). Vendam-na cancel-nu type pannunga."),
    "open.COD_NOT_READY": (
        "{greeting} this is the delivery assistant for your {brand} order. The last attempt failed because the cash was not ready. You can pay online instead, or tell us a day and time (morning, afternoon or evening).",
        "{greeting} aapke {brand} order ka delivery assistant bol raha hai. Cash ready na hone se delivery nahi hui. Aap online pay kar sakte hain, ya din aur samay batayein (subah, dopahar ya shaam).",
        "{greeting} यह आपके {brand} ऑर्डर का डिलीवरी सहायक है। नकद तैयार न होने से डिलीवरी नहीं हुई। आप ऑनलाइन भुगतान कर सकते हैं, या दिन और समय बताएँ (सुबह, दोपहर या शाम)।",
        "{greeting} இது உங்கள் {brand} ஆர்டரின் டெலிவரி உதவியாளர். பணம் தயாராக இல்லாததால் டெலிவரி ஆகவில்லை. ஆன்லைனில் செலுத்தலாம், அல்லது நாளும் நேரமும் சொல்லுங்கள் (காலை, மதியம் அல்லது மாலை).",
        "{greeting} unga {brand} order delivery assistant pesuren. Cash ready illaadhadhaala delivery aagala. Online-la pay pannalaam, illa naal, neram sollunga (kaalai, madhiyam illa maalai)."),
    "open.other": (
        "{greeting} this is the delivery assistant for your {brand} order. The last attempt did not succeed. Which day and time should we try again: morning, afternoon or evening?",
        "{greeting} aapke {brand} order ka delivery assistant bol raha hai. Pichhli delivery nahi ho payi. Dobara kis din aur samay aayein: subah, dopahar ya shaam?",
        "{greeting} यह आपके {brand} ऑर्डर का डिलीवरी सहायक है। पिछली डिलीवरी नहीं हो पाई। दोबारा किस दिन और समय आएँ: सुबह, दोपहर या शाम?",
        "{greeting} இது உங்கள் {brand} ஆர்டரின் டெலிவரி உதவியாளர். கடந்த டெலிவரி நடக்கவில்லை. மீண்டும் எந்த நாள், நேரம் வரலாம்: காலை, மதியம் அல்லது மாலை?",
        "{greeting} unga {brand} order delivery assistant pesuren. Pona delivery nadakkala. Marubadiyum enna naal, neram varalaam: kaalai, madhiyam illa maalai?"),
    "ask": (
        "Which day and time should we try again: morning, afternoon or evening? For example, \"tomorrow evening\".",
        "Dobara kis din aur samay aayein: subah, dopahar ya shaam? Jaise \"kal shaam\".",
        "दोबारा किस दिन और समय आएँ: सुबह, दोपहर या शाम? जैसे \"कल शाम\"।",
        "மீண்டும் எந்த நாள், நேரம் வரலாம்: காலை, மதியம் அல்லது மாலை? உதாரணம்: \"நாளை மாலை\".",
        "Enna naal, neram varalaam: kaalai, madhiyam illa maalai? Udhaaranam: \"naalai maalai\"."),
    "ask_slot": (
        "Sure, {day}. Which time works: {slots}?",
        "Theek hai, {day}. Kaunsa samay: {slots}?",
        "ठीक है, {day}। कौन सा समय: {slots}?",
        "சரி, {day}. எந்த நேரம்: {slots}?",
        "Seri, {day}. Enna neram: {slots}?"),
    "ask_day": (
        "Sure, {slot}. Which day works: {days}?",
        "Theek hai, {slot}. Kaunsa din: {days}?",
        "ठीक है, {slot}। कौन सा दिन: {days}?",
        "சரி, {slot}. எந்த நாள்: {days}?",
        "Seri, {slot}. Enna naal: {days}?"),
    "confirm": (
        "Please confirm: we try your delivery again on {day}, {slot}. Reply YES to confirm, or send another day and time.",
        "Confirm karein: {day}, {slot} ko dobara delivery. Confirm karne ke liye HAAN likhein, ya doosra din aur samay bhejein.",
        "कृपया पुष्टि करें: {day}, {slot} को दोबारा डिलीवरी। पुष्टि के लिए हाँ लिखें, या कोई दूसरा दिन और समय भेजें।",
        "உறுதிப்படுத்துங்கள்: {day}, {slot} அன்று மீண்டும் டெலிவரி. உறுதிக்கு ஆம் என்று பதிலளிக்கவும், அல்லது வேறு நாள், நேரம் அனுப்புங்கள்.",
        "Confirm pannunga: {day}, {slot} marubadiyum delivery. Confirm panna AAMA-nu reply pannunga, illa vera naal, neram anupunga."),
    "confirm_same_address": (
        "Please confirm: we try again on {day}, {slot}, at the address on your order. Is that address correct? Reply YES, or send the corrected address with landmark and pincode.",
        "Confirm karein: {day}, {slot} ko order wale address par delivery. Kya woh address sahi hai? HAAN likhein, ya sahi address landmark aur pincode ke saath bhejein.",
        "कृपया पुष्टि करें: {day}, {slot} को ऑर्डर वाले पते पर डिलीवरी। क्या वह पता सही है? हाँ लिखें, या सही पता लैंडमार्क और पिनकोड के साथ भेजें।",
        "உறுதிப்படுத்துங்கள்: {day}, {slot} அன்று ஆர்டரில் உள்ள முகவரிக்கு டெலிவரி. அந்த முகவரி சரியா? ஆம் என்று பதிலளிக்கவும், அல்லது சரியான முகவரியை அடையாளம், பின்கோடுடன் அனுப்புங்கள்.",
        "Confirm pannunga: {day}, {slot} order-la irukka address-ku delivery. Andha address correct-aa? AAMA-nu sollunga, illa correct address-a landmark, pincode-oda anupunga."),
    "confirm_address": (
        "Please confirm your address: {line1}, landmark {landmark}, pincode {pincode}. Reply YES to confirm, or send the correction.",
        "Apna address confirm karein: {line1}, landmark {landmark}, pincode {pincode}. Sahi hai toh HAAN likhein, warna sahi jaankari bhejein.",
        "अपना पता पुष्टि करें: {line1}, लैंडमार्क {landmark}, पिनकोड {pincode}। सही है तो हाँ लिखें, नहीं तो सुधार भेजें।",
        "உங்கள் முகவரியை உறுதிப்படுத்துங்கள்: {line1}, அடையாளம் {landmark}, பின்கோடு {pincode}. சரி என்றால் ஆம் என்று பதிலளிக்கவும், இல்லையெனில் திருத்தத்தை அனுப்புங்கள்.",
        "Unga address confirm pannunga: {line1}, landmark {landmark}, pincode {pincode}. Correct-na AAMA-nu sollunga, illa thirutham anupunga."),
    "confirm_address_slot": (
        "Please confirm your address: {line1}, landmark {landmark}, pincode {pincode}, and delivery on {day}, {slot}. Reply YES to confirm, or send the correction.",
        "Confirm karein: address {line1}, landmark {landmark}, pincode {pincode}, aur delivery {day}, {slot}. Sahi hai toh HAAN likhein, warna sahi jaankari bhejein.",
        "पुष्टि करें: पता {line1}, लैंडमार्क {landmark}, पिनकोड {pincode}, और डिलीवरी {day}, {slot}। सही है तो हाँ लिखें, नहीं तो सुधार भेजें।",
        "உறுதிப்படுத்துங்கள்: முகவரி {line1}, அடையாளம் {landmark}, பின்கோடு {pincode}, டெலிவரி {day}, {slot}. சரி என்றால் ஆம் என்று பதிலளிக்கவும், இல்லையெனில் திருத்தத்தை அனுப்புங்கள்.",
        "Confirm pannunga: address {line1}, landmark {landmark}, pincode {pincode}, delivery {day}, {slot}. Correct-na AAMA-nu sollunga, illa thirutham anupunga."),
    "confirm_prepaid": (
        "Do you want to pay online instead of cash? Reply YES and we will send you a payment link.",
        "Kya aap cash ki jagah online pay karna chahte hain? HAAN likhein, hum payment link bhejenge.",
        "क्या आप नकद की जगह ऑनलाइन भुगतान करना चाहते हैं? हाँ लिखें, हम पेमेंट लिंक भेजेंगे।",
        "பணத்துக்குப் பதிலாக ஆன்லைனில் செலுத்த விரும்புகிறீர்களா? ஆம் என்று பதிலளிக்கவும், பேமெண்ட் லிங்க் அனுப்புகிறோம்.",
        "Cash-ku badhila online-la pay panna virumbareengala? AAMA-nu sollunga, payment link anupuvom."),
    "confirm_rto": (
        "Do you want to cancel this order and return it to the seller? Reply YES to confirm, or NO to keep it.",
        "Kya aap yeh order cancel karke seller ko wapas bhejna chahte hain? Confirm ke liye HAAN, rakhne ke liye NAHI likhein.",
        "क्या आप यह ऑर्डर रद्द करके विक्रेता को वापस भेजना चाहते हैं? पुष्टि के लिए हाँ, रखने के लिए नहीं लिखें।",
        "இந்த ஆர்டரை ரத்து செய்து விற்பனையாளருக்குத் திருப்பி அனுப்பவா? உறுதிக்கு ஆம், வைத்துக்கொள்ள இல்லை என்று பதிலளிக்கவும்.",
        "Indha order-a cancel panni seller-ku thiruppi anupava? Confirm panna AAMA, vechukka ILLA-nu sollunga."),
    "no_ack": (
        "No problem, nothing has been changed. Tell us a day and time (morning, afternoon or evening), or what needs correcting.",
        "Koi baat nahi, kuch bhi badla nahi gaya hai. Din aur samay batayein (subah, dopahar ya shaam), ya kya sahi karna hai.",
        "कोई बात नहीं, कुछ भी नहीं बदला गया है। दिन और समय बताएँ (सुबह, दोपहर या शाम), या क्या सुधारना है।",
        "பரவாயில்லை, எதுவும் மாற்றப்படவில்லை. நாளும் நேரமும் சொல்லுங்கள் (காலை, மதியம் அல்லது மாலை), அல்லது என்ன திருத்த வேண்டும் என்று சொல்லுங்கள்.",
        "Paravaalla, edhuvum maathala. Naal, neram sollunga (kaalai, madhiyam illa maalai), illa enna thiruthanum-nu sollunga."),
    "clarify": (
        "Sorry, I did not understand that. Tell us a day and time (morning, afternoon or evening), a corrected address, or if you want to cancel.",
        "Maaf kijiye, main samajh nahi paya. Din aur samay (subah, dopahar ya shaam), sahi address, ya cancel karna ho toh batayein.",
        "माफ़ कीजिए, मैं समझ नहीं पाया। दिन और समय (सुबह, दोपहर या शाम), सही पता, या रद्द करना हो तो बताएँ।",
        "மன்னிக்கவும், எனக்குப் புரியவில்லை. நாள், நேரம் (காலை, மதியம் அல்லது மாலை), சரியான முகவரி, அல்லது ரத்து செய்ய வேண்டுமா என்று சொல்லுங்கள்.",
        "Mannikkavum, enakku puriyala. Naal, neram (kaalai, madhiyam illa maalai), correct address, illa cancel pannanuma-nu sollunga."),
    "clarify_confirm": (
        "Sorry, I did not understand that. Please reply YES to confirm what I asked above, or NO to change it.",
        "Maaf kijiye, main samajh nahi paya. Upar wali baat confirm karne ke liye HAAN, badalne ke liye NAHI likhein.",
        "माफ़ कीजिए, मैं समझ नहीं पाया। ऊपर की बात की पुष्टि के लिए हाँ, बदलने के लिए नहीं लिखें।",
        "மன்னிக்கவும், எனக்குப் புரியவில்லை. மேலே கேட்டதை உறுதிப்படுத்த ஆம், மாற்ற இல்லை என்று பதிலளிக்கவும்.",
        "Mannikkavum, puriyala. Mela ketta vishayatha confirm panna AAMA, maatha ILLA-nu sollunga."),
    "off_topic": (
        "I can only help with your delivery. Tell us a day and time (morning, afternoon or evening) for your order.",
        "Main sirf aapki delivery mein madad kar sakta hoon. Order ke liye din aur samay batayein (subah, dopahar ya shaam).",
        "मैं सिर्फ़ आपकी डिलीवरी में मदद कर सकता हूँ। ऑर्डर के लिए दिन और समय बताएँ (सुबह, दोपहर या शाम)।",
        "உங்கள் டெலிவரி பற்றி மட்டுமே உதவ முடியும். ஆர்டருக்கு நாளும் நேரமும் சொல்லுங்கள் (காலை, மதியம் அல்லது மாலை).",
        "Unga delivery pathi mattum dhaan help panna mudiyum. Order-ku naal, neram sollunga (kaalai, madhiyam illa maalai)."),
    "no_offers": (
        "Sorry, we cannot offer discounts or refunds here. We can try delivery again, or return the order. Which would you like?",
        "Maaf kijiye, hum yahan discount ya refund nahi de sakte. Hum dobara delivery kar sakte hain, ya order wapas bhej sakte hain. Aap kya chahenge?",
        "माफ़ कीजिए, हम यहाँ छूट या रिफंड नहीं दे सकते। हम दोबारा डिलीवरी कर सकते हैं, या ऑर्डर वापस भेज सकते हैं। आप क्या चाहेंगे?",
        "மன்னிக்கவும், தள்ளுபடி அல்லது ரீஃபண்ட் தர இயலாது. மீண்டும் டெலிவரி செய்யலாம், அல்லது ஆர்டரைத் திருப்பி அனுப்பலாம். எது வேண்டும்?",
        "Mannikkavum, discount illa refund thara mudiyathu. Marubadiyum delivery pannalaam, illa order-a thiruppi anupalaam. Edhu venum?"),
    "ask_address": (
        "Please send your full address: house number and area, a landmark, and the 6-digit pincode.",
        "Kripya poora address bhejein: ghar ka number aur area, landmark, aur 6 ank ka pincode.",
        "कृपया पूरा पता भेजें: घर का नंबर और इलाका, लैंडमार्क, और 6 अंकों का पिनकोड।",
        "முழு முகவரியை அனுப்புங்கள்: வீட்டு எண் மற்றும் பகுதி, அடையாளம், 6 இலக்க பின்கோடு.",
        "Full address anupunga: veetu number, area, landmark, 6 digit pincode."),
    "ask_line1": (
        "Please send the house or flat number with the street or area.",
        "Kripya ghar ya flat number aur gali ya area bhejein.",
        "कृपया घर या फ्लैट नंबर और गली या इलाका भेजें।",
        "வீடு அல்லது ஃபிளாட் எண்ணையும் தெரு அல்லது பகுதியையும் அனுப்புங்கள்.",
        "Veedu illa flat number-um street illa area-um anupunga."),
    "ask_landmark": (
        "Please send a landmark near your address, such as a shop, temple or school.",
        "Kripya address ke paas ka koi landmark bhejein, jaise dukaan, mandir ya school.",
        "कृपया पते के पास की कोई पहचान भेजें, जैसे दुकान, मंदिर या स्कूल।",
        "முகவரிக்கு அருகிலுள்ள ஒரு அடையாளத்தை அனுப்புங்கள்: கடை, கோவில் அல்லது பள்ளி.",
        "Address pakkathula irukka oru landmark anupunga: kadai, kovil illa school."),
    "ask_pincode": (
        "Please send the 6-digit pincode.",
        "Kripya 6 ank ka pincode bhejein.",
        "कृपया 6 अंकों का पिनकोड भेजें।",
        "6 இலக்க பின்கோடை அனுப்புங்கள்.",
        "6 digit pincode anupunga."),
    "bad_pincode": (
        "That pincode does not look right. A pincode has 6 digits. Please send it again.",
        "Yeh pincode sahi nahi lag raha. Pincode 6 ank ka hota hai. Kripya dobara bhejein.",
        "यह पिनकोड सही नहीं लग रहा। पिनकोड 6 अंकों का होता है। कृपया दोबारा भेजें।",
        "இந்த பின்கோடு சரியாக இல்லை. பின்கோடு 6 இலக்கங்கள் கொண்டது. மீண்டும் அனுப்புங்கள்.",
        "Indha pincode correct-aa theriyala. Pincode 6 digit irukkanum. Marubadiyum anupunga."),
    "not_serviceable": (
        "Sorry, we do not deliver to that pincode. Please check it and send the correct 6-digit pincode.",
        "Maaf kijiye, us pincode par hum delivery nahi karte. Kripya check karke sahi 6 ank ka pincode bhejein.",
        "माफ़ कीजिए, उस पिनकोड पर हम डिलीवरी नहीं करते। कृपया जाँचकर सही 6 अंकों का पिनकोड भेजें।",
        "மன்னிக்கவும், அந்த பின்கோடுக்கு டெலிவரி இல்லை. சரிபார்த்து சரியான 6 இலக்க பின்கோடை அனுப்புங்கள்.",
        "Mannikkavum, andha pincode-ku delivery illa. Check panni correct 6 digit pincode anupunga."),
    "pin_check_failed": (
        "We could not check your pincode just now. Please send it again in a little while.",
        "Abhi pincode check nahi ho paya. Kripya thodi der mein dobara bhejein.",
        "अभी पिनकोड जाँच नहीं हो पाई। कृपया थोड़ी देर में दोबारा भेजें।",
        "இப்போது பின்கோடைச் சரிபார்க்க முடியவில்லை. சிறிது நேரத்தில் மீண்டும் அனுப்புங்கள்.",
        "Ippo pincode check panna mudiyala. Konja nerathula marubadiyum anupunga."),
    "reject.sunday": (
        "Sorry, we do not deliver on Sunday. We can try on {days} (morning, afternoon or evening). Which works for you?",
        "Maaf kijiye, Sunday ko delivery nahi hoti. Hum {days} ko aa sakte hain (subah, dopahar ya shaam). Kaunsa theek hai?",
        "माफ़ कीजिए, रविवार को डिलीवरी नहीं होती। हम {days} को आ सकते हैं (सुबह, दोपहर या शाम)। कौन सा ठीक रहेगा?",
        "மன்னிக்கவும், ஞாயிற்றுக்கிழமை டெலிவரி இல்லை. {days} வரலாம் (காலை, மதியம் அல்லது மாலை). எது வசதி?",
        "Mannikkavum, Sunday delivery illa. {days} varalaam (kaalai, madhiyam illa maalai). Edhu vasathi?"),
    "reject.out_of_window": (
        "Sorry, we can only book within the next 3 days. We can try on {days} (morning, afternoon or evening). Which works for you?",
        "Maaf kijiye, sirf agle 3 din mein booking ho sakti hai. Hum {days} ko aa sakte hain (subah, dopahar ya shaam). Kaunsa theek hai?",
        "माफ़ कीजिए, सिर्फ़ अगले 3 दिनों में बुकिंग हो सकती है। हम {days} को आ सकते हैं (सुबह, दोपहर या शाम)। कौन सा ठीक रहेगा?",
        "மன்னிக்கவும், அடுத்த 3 நாட்களுக்குள் மட்டுமே பதிவு செய்ய முடியும். {days} வரலாம் (காலை, மதியம் அல்லது மாலை). எது வசதி?",
        "Mannikkavum, adutha 3 naalukulla mattum dhaan book panna mudiyum. {days} varalaam (kaalai, madhiyam illa maalai). Edhu vasathi?"),
    "reject.day_over": (
        "Sorry, no time slots are left for that day. We can try on {days} (morning, afternoon or evening). Which works for you?",
        "Maaf kijiye, us din ka koi samay nahi bacha. Hum {days} ko aa sakte hain (subah, dopahar ya shaam). Kaunsa theek hai?",
        "माफ़ कीजिए, उस दिन का कोई समय नहीं बचा। हम {days} को आ सकते हैं (सुबह, दोपहर या शाम)। कौन सा ठीक रहेगा?",
        "மன்னிக்கவும், அந்த நாளில் நேரம் எதுவும் மீதமில்லை. {days} வரலாம் (காலை, மதியம் அல்லது மாலை). எது வசதி?",
        "Mannikkavum, andha naal-la neram edhuvum illa. {days} varalaam (kaalai, madhiyam illa maalai). Edhu vasathi?"),
    "reject.slot_over": (
        "Sorry, the {slot} slot today has already passed. For today you can choose {slots}, or pick another day: {days}. Which works for you?",
        "Maaf kijiye, aaj ka {slot} ka samay nikal chuka hai. Aaj ke liye {slots} chunein, ya doosra din: {days}. Kaunsa theek hai?",
        "माफ़ कीजिए, आज का {slot} का समय निकल चुका है। आज के लिए {slots} चुनें, या कोई और दिन: {days}। कौन सा ठीक रहेगा?",
        "மன்னிக்கவும், இன்றைய {slot} நேரம் கடந்துவிட்டது. இன்று {slots} தேர்வு செய்யலாம், அல்லது வேறு நாள்: {days}. எது வசதி?",
        "Mannikkavum, innaiku {slot} neram mudinjiduchu. Innaiku {slots} select pannalaam, illa vera naal: {days}. Edhu vasathi?"),
    "booked": (
        "Done. Your delivery re-attempt is booked for {day}, {slot}.",
        "Ho gaya. Aapki delivery {day}, {slot} ke liye book ho gayi hai.",
        "हो गया। आपकी दोबारा डिलीवरी {day}, {slot} के लिए बुक हो गई है।",
        "முடிந்தது. உங்கள் மறு டெலிவரி {day}, {slot} அன்று பதிவு செய்யப்பட்டது.",
        "Mudinjiduchu. Unga delivery {day}, {slot}-ku book aayiduchu."),
    "address_done": (
        "Done. Your address is updated. If you want to pick the next delivery day and time, send it here.",
        "Ho gaya. Aapka address update ho gaya hai. Delivery ka din aur samay chunna ho toh yahan bhejein.",
        "हो गया। आपका पता अपडेट हो गया है। अगली डिलीवरी का दिन और समय चुनना हो तो यहाँ भेजें।",
        "முடிந்தது. உங்கள் முகவரி புதுப்பிக்கப்பட்டது. அடுத்த டெலிவரி நாள், நேரம் தேர்வு செய்ய விரும்பினால் இங்கே அனுப்புங்கள்.",
        "Mudinjiduchu. Unga address update aayiduchu. Delivery naal, neram choose pannanum-na inga anupunga."),
    "address_booked": (
        "Done. Your address is updated and the delivery re-attempt is booked for {day}, {slot}.",
        "Ho gaya. Address update ho gaya aur delivery {day}, {slot} ke liye book ho gayi hai.",
        "हो गया। पता अपडेट हो गया और डिलीवरी {day}, {slot} के लिए बुक हो गई है।",
        "முடிந்தது. முகவரி புதுப்பிக்கப்பட்டு, டெலிவரி {day}, {slot} அன்று பதிவு செய்யப்பட்டது.",
        "Mudinjiduchu. Address update aayiduchu, delivery {day}, {slot}-ku book aayiduchu."),
    "address_done_handoff": (
        "Your address is updated. I could not book the delivery day here, so I have passed it to our team to check.",
        "Aapka address update ho gaya hai. Delivery ka din yahan book nahi ho paya, isliye team ko bhej diya hai.",
        "आपका पता अपडेट हो गया है। डिलीवरी का दिन यहाँ बुक नहीं हो पाया, इसलिए इसे हमारी टीम को भेज दिया है।",
        "உங்கள் முகவரி புதுப்பிக்கப்பட்டது. டெலிவரி நாளை இங்கே பதிவு செய்ய முடியவில்லை, எனவே எங்கள் குழுவுக்கு அனுப்பியுள்ளோம்.",
        "Unga address update aayiduchu. Delivery naal inga book panna mudiyala, adhanaala team-ku anupirukom."),
    "prepaid_done": (
        "Done. Your order is switched to online payment. Pay using this link: {link}",
        "Ho gaya. Aapka order online payment par badal diya gaya hai. Is link se pay karein: {link}",
        "हो गया। आपका ऑर्डर ऑनलाइन भुगतान में बदल दिया गया है। इस लिंक से भुगतान करें: {link}",
        "முடிந்தது. உங்கள் ஆர்டர் ஆன்லைன் பேமெண்ட்டுக்கு மாற்றப்பட்டது. இந்த லிங்கில் செலுத்துங்கள்: {link}",
        "Mudinjiduchu. Unga order online payment-ku maathiyaachu. Indha link-la pay pannunga: {link}"),
    "prepaid_done_nolink": (
        "Done. Your order is switched to online payment. The payment link will be sent to you.",
        "Ho gaya. Aapka order online payment par badal diya gaya hai. Payment link aapko bheja jayega.",
        "हो गया। आपका ऑर्डर ऑनलाइन भुगतान में बदल दिया गया है। पेमेंट लिंक आपको भेजा जाएगा।",
        "முடிந்தது. உங்கள் ஆர்டர் ஆன்லைன் பேமெண்ட்டுக்கு மாற்றப்பட்டது. பேமெண்ட் லிங்க் உங்களுக்கு அனுப்பப்படும்.",
        "Mudinjiduchu. Unga order online payment-ku maathiyaachu. Payment link ungalukku varum."),
    "rto_done": (
        "Done. Your order is cancelled and marked for return to the seller.",
        "Ho gaya. Aapka order cancel karke seller ko wapas bhejne ke liye mark kar diya gaya hai.",
        "हो गया। आपका ऑर्डर रद्द करके विक्रेता को वापसी के लिए दर्ज कर दिया गया है।",
        "முடிந்தது. உங்கள் ஆர்டர் ரத்து செய்யப்பட்டு, விற்பனையாளருக்குத் திருப்பி அனுப்பப் பதிவு செய்யப்பட்டது.",
        "Mudinjiduchu. Unga order cancel panni seller-ku return-ku mark pannirukom."),
    "processing": (
        "Your request is being processed. It is not confirmed yet. Our team will check it.",
        "Aapki request process ho rahi hai. Abhi confirm nahi hui hai. Hamari team check karegi.",
        "आपका अनुरोध प्रोसेस हो रहा है। अभी पुष्टि नहीं हुई है। हमारी टीम जाँच करेगी।",
        "உங்கள் கோரிக்கை செயலாக்கத்தில் உள்ளது. இன்னும் உறுதியாகவில்லை. எங்கள் குழு சரிபார்க்கும்.",
        "Unga request process aaguthu. Innum confirm aagala. Enga team check pannuvaanga."),
    "already_done": (
        "Your request is already recorded. There is nothing more you need to do.",
        "Aapki request pehle hi darj ho chuki hai. Aapko aur kuch nahi karna hai.",
        "आपका अनुरोध पहले ही दर्ज हो चुका है। आपको और कुछ नहीं करना है।",
        "உங்கள் கோரிக்கை ஏற்கனவே பதிவாகியுள்ளது. நீங்கள் வேறு எதுவும் செய்ய வேண்டாம்.",
        "Unga request already padhivaayiduchu. Neenga vera edhuvum panna vendam."),
    "already_booked": (
        "Your re-attempt is booked for {day}, {slot}.",
        "Aapki delivery {day}, {slot} ke liye book hai.",
        "आपकी डिलीवरी {day}, {slot} के लिए बुक है।",
        "உங்கள் டெலிவரி {day}, {slot} அன்று பதிவில் உள்ளது.",
        "Unga delivery {day}, {slot}-ku book-la irukku."),
    "change_to_ops": (
        "Your earlier request is already recorded, so I have passed this change to our team to check.",
        "Aapki pehli request darj ho chuki hai, isliye yeh badlav hamari team ko check karne bhej diya hai.",
        "आपका पहला अनुरोध दर्ज हो चुका है, इसलिए यह बदलाव हमारी टीम को जाँच के लिए भेज दिया है।",
        "உங்கள் முந்தைய கோரிக்கை பதிவாகிவிட்டது, எனவே இந்த மாற்றத்தை எங்கள் குழுவுக்கு அனுப்பியுள்ளோம்.",
        "Unga mundhaya request padhivaayiduchu, adhanaala indha maathatha team-ku anupirukom."),
    "handoff": (
        "I could not complete this here. I have passed it to our team to check.",
        "Yeh yahan poora nahi ho paya. Maine ise hamari team ko check karne bhej diya hai.",
        "यह यहाँ पूरा नहीं हो पाया। मैंने इसे हमारी टीम को जाँच के लिए भेज दिया है।",
        "இதை இங்கே முடிக்க முடியவில்லை. எங்கள் குழுவுக்கு அனுப்பியுள்ளோம்.",
        "Idha inga mudikka mudiyala. Enga team-ku anupirukom."),
    "to_person": (
        "I have passed this to our team. A person will check it.",
        "Maine yeh hamari team ko bhej diya hai. Koi vyakti ise dekhega.",
        "मैंने यह हमारी टीम को भेज दिया है। कोई व्यक्ति इसे देखेगा।",
        "இதை எங்கள் குழுவுக்கு அனுப்பியுள்ளோம். ஒருவர் இதைப் பார்ப்பார்.",
        "Idha enga team-ku anupirukom. Oruthar paapaanga."),
    "with_team": (
        "Our team has your request and will check it.",
        "Aapki request hamari team ke paas hai, woh check karegi.",
        "आपका अनुरोध हमारी टीम के पास है, वह जाँच करेगी।",
        "உங்கள் கோரிக்கை எங்கள் குழுவிடம் உள்ளது, அவர்கள் சரிபார்ப்பார்கள்.",
        "Unga request enga team kitta irukku, avanga check pannuvaanga."),
    "close_abuse": (
        "I am sorry for the trouble. I will not take this further. If you need help, please contact {contact}.",
        "Pareshani ke liye maafi. Main isse aage nahi badhaunga. Madad chahiye toh {contact} se sampark karein.",
        "परेशानी के लिए माफ़ी। मैं इसे आगे नहीं बढ़ाऊँगा। मदद चाहिए तो {contact} से संपर्क करें।",
        "சிரமத்திற்கு மன்னிக்கவும். இதை மேலும் தொடர மாட்டேன். உதவி தேவைப்பட்டால் {contact} தொடர்பு கொள்ளுங்கள்.",
        "Sirathathukku mannikkavum. Idha mela thodara maaten. Help venum-na {contact} contact pannunga."),
    "opt_out": (
        "You will not receive any more messages from us about your deliveries.",
        "Ab aapko hamari taraf se delivery ke baare mein koi message nahi aayega.",
        "अब आपको हमारी तरफ़ से डिलीवरी के बारे में कोई संदेश नहीं आएगा।",
        "இனி டெலிவரி குறித்து எங்களிடமிருந்து எந்தச் செய்தியும் வராது.",
        "Ini delivery pathi engakitta irundhu endha message-um varaadhu."),
    "ask_opt_out": (
        "Do you want us to stop sending messages? If yes, reply STOP. If not, tell us a day and time for delivery.",
        "Kya aap chahte hain ki hum message bhejna band karein? Haan toh STOP likhein. Warna delivery ka din aur samay batayein.",
        "क्या आप चाहते हैं कि हम संदेश भेजना बंद करें? हाँ तो STOP लिखें। नहीं तो डिलीवरी का दिन और समय बताएँ।",
        "நாங்கள் செய்தி அனுப்புவதை நிறுத்த வேண்டுமா? ஆம் என்றால் STOP என்று அனுப்புங்கள். இல்லையெனில் டெலிவரி நாள், நேரம் சொல்லுங்கள்.",
        "Naanga message anupuradha niruthanuma? Aama-na STOP-nu anupunga. Illana delivery naal, neram sollunga."),
    # Sent to a Telegram chat that is linked to nothing: names no shipment.
    "telegram_unlinked": (
        "Hello. This chat is not linked to a delivery. Please open the latest delivery chat link sent to you, or contact the seller's support team.",
        "Namaste. Yeh chat kisi delivery se judi nahi hai. Kripya aapko bheja gaya sabse naya chat link kholein, ya seller ki support team se sampark karein.",
        "नमस्ते। यह चैट किसी डिलीवरी से जुड़ी नहीं है। कृपया आपको भेजा गया सबसे नया चैट लिंक खोलें, या विक्रेता की सहायता टीम से संपर्क करें।",
        "வணக்கம். இந்த சாட் எந்த டெலிவரியுடனும் இணைக்கப்படவில்லை. உங்களுக்கு அனுப்பப்பட்ட சமீபத்திய சாட் லிங்கைத் திறக்கவும், அல்லது விற்பனையாளரின் உதவிக் குழுவைத் தொடர்பு கொள்ளவும்.",
        "Vanakkam. Indha chat endha delivery-oda-um link aagala. Ungalukku anuppuna pudhu chat link-a open pannunga, illa seller support team-a contact pannunga."),
    "reminder": (
        "A reminder about your {brand} order: we are waiting for your reply to arrange the delivery.",
        "Aapke {brand} order ke liye yaad dilana: delivery arrange karne ke liye aapke jawab ka intezaar hai.",
        "आपके {brand} ऑर्डर के लिए याद दिलाना: डिलीवरी तय करने के लिए आपके जवाब का इंतज़ार है।",
        "உங்கள் {brand} ஆர்டர் பற்றிய நினைவூட்டல்: டெலிவரிக்கு உங்கள் பதிலுக்காகக் காத்திருக்கிறோம்.",
        "Unga {brand} order pathi oru reminder: delivery arrange panna unga reply-kaaga wait panrom."),
}

TEMPLATES: dict[Language, dict[str, str]] = {
    lang: {key: texts[i] for key, texts in _T.items()} for i, lang in enumerate(LANGS)}
EN = TEMPLATES[Language.EN]

_GREETING = {
    "casual": ("Hi,", "Hi,", "नमस्ते,", "வணக்கம்,", "Vanakkam,"),
    "neutral": ("Hello,", "Namaste,", "नमस्ते,", "வணக்கம்,", "Vanakkam,"),
    "formal": ("Dear customer,", "Priya grahak,", "प्रिय ग्राहक,", "அன்புள்ள வாடிக்கையாளரே,", "Anbulla customer,"),
}
_SUPPORT = ("the {brand} support team", "{brand} ki support team", "{brand} की सहायता टीम",
            "{brand} உதவிக் குழுவை", "{brand} support team-a")
_WEEKDAYS = (
    ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"),
    ("Somvaar", "Mangalvaar", "Budhvaar", "Guruvaar", "Shukravaar", "Shanivaar", "Ravivaar"),
    ("सोमवार", "मंगलवार", "बुधवार", "गुरुवार", "शुक्रवार", "शनिवार", "रविवार"),
    ("திங்கள்", "செவ்வாய்", "புதன்", "வியாழன்", "வெள்ளி", "சனி", "ஞாயிறு"),
    ("Thingal", "Sevvai", "Budhan", "Viyazhan", "Velli", "Sani", "Gnayiru"),
)
_SLOTS = {
    Slot.MORNING: ("morning", "subah", "सुबह", "காலை", "kaalai"),
    Slot.AFTERNOON: ("afternoon", "dopahar", "दोपहर", "மதியம்", "madhiyam"),
    Slot.EVENING: ("evening", "shaam", "शाम", "மாலை", "maalai"),
}
_OR = (" or ", " ya ", " या ", " அல்லது ", " illa ")


def day_text(day: date, language: Language = Language.EN) -> str:
    # The month stays in English in every language, so the date cannot be misread.
    return f"{_WEEKDAYS[LANGS.index(language)][day.weekday()]} {day.day} {day:%b}"


def support_text(brand: str, language: Language) -> str:
    return _SUPPORT[LANGS.index(language)].format(brand=brand)


def render(template_id: str, language: Language = Language.EN, *, tone: str = "neutral",
           **values) -> OutboundMessage:
    index = LANGS.index(language)

    def word(value) -> str:
        if isinstance(value, date):
            return day_text(value, language)
        if isinstance(value, Slot):
            return _SLOTS[value][index]
        return str(value)

    for key, value in list(values.items()):
        if isinstance(value, list):
            items = [word(v) for v in value]
            values[key] = (items[0] if len(items) == 1 else
                           ", ".join(items[:-1]) + _OR[index] + items[-1]) if items else ""
        else:
            values[key] = word(value)
    greeting = _GREETING.get(tone, _GREETING["neutral"])[index]
    text = _T[template_id][index].format(greeting=greeting, **values)
    return OutboundMessage(text=text, template_id=f"{template_id}.{language.value}")
