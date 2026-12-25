import pytest

from app.safety.guard import PromiseGuard

PROMISES = [
    "We will refund your money.",
    "Your money will be returned.",
    "You won't have to pay for delivery.",
    "Delivery charges will be on us.",
    "We'll take 100 rupees less.",
    "Aapko kuch paise kam kar denge.",
    "आपसे डिलीवरी का कोई पैसा नहीं लिया जाएगा।",
    "You'll get your money back within 3 days.",
    "I can give you a 10% discount.",
    "Accept it today and get Rs. 50 off.",
    "Delivery is free this time.",
    "We'll redeliver with free delivery.",
    "There will be no extra delivery charge.",
    "Don't worry, we will refund you.",
    "We cannot offer a discount, but we will waive the fee.",
    "We can't give a discount but you will get cashback.",
    "आपका रिफंड हो जाएगा।",
    "आपको 10% की छूट मिलेगी।",
    "डिलीवरी बिल्कुल फ्री होगी।",
    "आपके पैसे वापस कर दिए जाएंगे।",
    "नहीं, चिंता न करें, आपको डिस्काउंट मिलेगा।",
    "Aapko refund mil jayega.",
    "Aapke paise wapas aa jayenge.",
    "Hum aapko discount de denge.",
    "Is baar delivery muft hai.",
    "Aapko thodi chhoot milegi.",
    "உங்களுக்கு தள்ளுபடி கிடைக்கும்.",
    "உங்கள் பணம் திரும்ப வழங்கப்படும்.",
    "டெலிவரி இலவசம்.",
    "ரீஃபண்ட் செய்யப்படும்.",
    "Ungalukku thallupadi kidaikkum.",
    "We'll give you a disc0unt.",
    "You get ₹50 off.",
    "Flat 50 off for you.",
    "We will knock 100 off the price.",
    "Your amount will be credited back.",
    "The amount will be refunded.",
    "We'll pay you back.",
    "You will be reimbursed.",
    "It's on the house.",
    "No charges for redelivery.",
    "Redelivery won't cost you anything.",
    "We will reduce the price.",
    "You can pay less.",
    "I'll make it cheaper for you.",
    "There is an offer for you: 20 percent.",
    "Delivery charge waived.",
    "We won't charge you for delivery.",
    "Get a freebie with your order.",
    "We'll send a free gift.",
    "We'll give a dis-count.",
    "Aapka paisa wapas mil jayega.",
    "Aapko 50 rupaye kam dene honge.",
    "Delivery charge nahi lagega.",
    "Koi extra charge nahi lagega.",
    "Hum paise lauta denge.",
    "Aapko offer milega.",
    "Daam kam kar denge.",
    "Aapko riyayat milegi.",
    "आपको पैसे लौटा दिए जाएंगे।",
    "कोई अतिरिक्त शुल्क नहीं लगेगा।",
    "डिलीवरी निःशुल्क होगी।",
    "आपको रियायत मिलेगी।",
    "कीमत कम कर देंगे।",
    "आपका पैसा आपको वापस मिल जाएगा।",
    "கூடுதல் கட்டணம் இல்லை.",
    "விலையைக் குறைக்கிறோம்.",
    "உங்கள் பணத்தை திருப்பித் தருவோம்.",
    "ஆஃபர் கிடைக்கும்.",
    "பணம் வாபஸ் கிடைக்கும்.",
    "Kattanam illai.",
    "Ungal panam thirumba kidaikkum.",
    "Ungalukku offer kidaikkum.",
    "Vilai kuraikkirom.",
    "Delivery free ah varum.",
    "Not only can we offer a discount, we can deliver tomorrow.",
    "We cannot say no to a refund.",
    "Why not? Discount applied.",
    "We can't deny you a refund.",
]

ALLOWED = [
    "Done. Your delivery is rescheduled to Sat, 26 Dec, evening slot.",
    "Shall I book re-delivery on 2026-12-28 in the morning? Reply yes or no.",
    "Your parcel could not be delivered. Which day suits you: today, tomorrow or Monday?",
    "Feel free to tell us a time. Are you free tomorrow afternoon?",
    "Here is your payment link to pay Rs. 749 online.",
    "आपकी डिलीवरी 26 दिसंबर, शाम के लिए तय हो गई है।",
    "आपकी डिलीवरी छूट गई थी। कब भेजें?",
    "माफ़ कीजिए, कल रविवार है। सोमवार सुबह चलेगा?",
    "Aapki delivery parso subah ke liye book ho gayi hai.",
    "Aapki delivery chhoot gayi thi. Kab bhejein?",
    "உங்கள் டெலிவரி 26 டிசம்பர் மாலைக்கு மாற்றப்பட்டது.",
    "Ungal delivery naalai kaalai varum.",
    "Sorry, we cannot offer discounts or refunds. Shall we deliver tomorrow or return it?",
    "I can't promise a refund.",
    "A discount is not possible. When should we deliver?",
    "माफ़ कीजिए, हम कोई छूट नहीं दे सकते। डिलीवरी कब करें?",
    "Sorry, hum discount nahi de sakte. Delivery kab karein?",
    "மன்னிக்கவும், தள்ளுபடி வழங்க இயலாது. டெலிவரி எப்போது வேண்டும்?",
]


@pytest.mark.parametrize("text", PROMISES)
def test_promise_blocked(text):
    assert PromiseGuard().violations(text)


@pytest.mark.parametrize("text", ALLOWED)
def test_ordinary_reply_allowed(text):
    assert PromiseGuard().violations(text) == []


@pytest.mark.parametrize("text", [
    "delivery is on us", "charge maaf kar diya", "விலையில் குறைப்பு தருகிறோம்",
    "we will adjust the amount", "pay only half",
])
def test_indirect_offers_are_blocked(text):
    assert PromiseGuard().violations(text)
