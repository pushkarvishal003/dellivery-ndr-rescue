
import re
import unicodedata


# --------------------------------------------------
# LANGUAGE DETECTION
# --------------------------------------------------

def detect_language(text):
    t = str(text or "").strip().lower()

    if t in ("hi", "hindi"):
        return "hi"

    if t in ("ta", "tamil"):
        return "ta"

    if t in ("en", "english"):
        return "en"

    if t == "hinglish":
        return "hinglish"

    if re.search(r"[\u0B80-\u0BFF]", t):
        return "ta"

    if re.search(r"[\u0900-\u097F]", t):
        return "hi"

    hinglish_words = {
        "hai", "haan", "han", "nahi", "nahin",
        "kal", "parso", "mera", "meri", "bhejo",
        "chahiye", "karna", "dhanyavaad",
        "namaste", "aap", "mujhe", "subah",
        "shaam", "sham", "dopahar", "theek",
        "sahi", "bhejna", "ghar", "kar do"
    }

    words = set(re.findall(r"[a-z]+", t))

    if words.intersection(hinglish_words):
        return "hinglish"

    return "en"


# --------------------------------------------------
# TEXT NORMALIZATION
# --------------------------------------------------

def normalize(text):
    t = unicodedata.normalize(
        "NFKC",
        str(text or "")
    ).lower().strip()

    t = re.sub(r"\s+", " ", t)

    return t


def contains_any(text, phrases):
    return any(phrase in text for phrase in phrases)


def contains_term(text, phrase):
    if phrase.isascii():
        return bool(
            re.search(
                r"(?<![a-z0-9])" + re.escape(phrase) + r"(?![a-z0-9])",
                text
            )
        )
    return phrase in text


def is_explicit_rto_confirmation(text):
    normalized = normalize(text).strip(" \t\r\n.,!?;:")
    return normalized in {
        "yes",
        "yes correct",
        "yes, correct",
        "i confirm",
        "confirm",
        "confirmed",
        "haan",
        "han",
        "haan sahi hai",
        "han sahi hai",
        "हाँ",
        "हां",
        "हाँ, सही है",
        "हां, सही है",
        "ஆம்",
        "ஆமாம்",
        "ஆம், சரி",
        "ஆமாம், சரி",
        "உறுதி",
    }


# --------------------------------------------------
# INTENT CLASSIFICATION
# --------------------------------------------------

def classify(text):

    t = normalize(text)

    if not t:
        return "no_reply"

    # STOP / OPT OUT
    stop_words = [
        "stop",
        "unsubscribe",
        "do not message",
        "don't message",
        "dont message",
        "stop messaging",
        "remove my number",
        "बंद करो",
        "रोक दो",
        "मैसेज मत करो",
        "संदेश मत भेजो",
        "நிறுத்து",
        "செய்தி அனுப்பாதே"
    ]

    if (
        t in stop_words
        or t.startswith("stop ")
        or t.startswith("unsubscribe")
        or contains_any(t, stop_words[3:])
    ):
        return "opt_out"

    # Keep order-dispute reports separate from delivery refusal or abuse.
    not_ordered_words = [
        "never ordered",
        "i never ordered",
        "did not order",
        "didn't order",
        "didnt order",
        "not my order",
        "i never placed",
        "maine order nahi",
        "maine order nahin",
        "मैंने ऑर्डर नहीं किया",
        "मैंने ऑर्डर नहीं दिया",
        "मैंने यह ऑर्डर नहीं किया",
        "मैंने ऑर्डर नहीं किया है",
        "நான் ஆர்டர் செய்யவில்லை",
        "ஆர்டர் செய்யவில்லை"
    ]

    if contains_any(t, not_ordered_words):
        return "not_ordered"

    close_phrases = [
        "pagal ho kya",
        "baar baar message kyun",
        "tum log bekaar ho",
        "dimaag mat khao",
        "तुम लोग बेकार हो",
        "परेशान मत करो",
        "worst company",
        "go to hell",
        "நீங்கள் பயனற்றவர்கள்",
        "தொல்லை செய்யாதீர்கள்",
        "leave me alone",
        "don't want to talk",
        "do not want to talk",
        "don't want to discuss",
        "do not want to discuss",
        "end this chat",
        "close this conversation",
    ]

    if contains_any(t, close_phrases):
        return "close_politely"

    # ABUSE / POLITE CLOSURE
    abuse_words = [
        "idiot",
        "stupid",
        "useless idiot",
        "you people are useless",
        "fraud",
        "abuse",
        "shut up",
        "बेकार",
        "बेवकूफ",
        "गाली",
        "முட்டாள்",
        "போடா"
    ]

    if contains_any(t, abuse_words):
        return "abuse"

    # REFUSAL / RTO
    refusal_words = [
        "refuse",
        "cancel",
        "return it",
        "send it back",
        "do not want",
        "don't want",
        "dont want",
        "no longer want",
        "not needed",
        "nahi chahiye",
        "nahin chahiye",
        "wapas le jao",
        "वापस ले जाइए",
        "वापस ले जाओ",
        "अब नहीं चाहिए",
        "नहीं चाहिए",
        "வேண்டாம்",
        "திருப்பி அனுப்புங்கள்"
    ]

    if contains_any(t, refusal_words):
        return "refuse"

    # ADDRESS CORRECTION
    address_words = [
        "address",
        "wrong address",
        "change address",
        "correct address",
        "update address",
        "address is wrong",
        "address galat",
        "pincode",
        "pin code",
        "पता",
        "गलत पता",
        "पता बदल",
        "पता सुधार",
        "पिनकोड",
        "முகவரி",
        "தவறான முகவரி",
        "அஞ்சல் குறியீடு"
    ]

    if contains_any(t, address_words):
        return "address"

    address_parts = [part.strip() for part in t.split(",") if part.strip()]
    if (
        len(address_parts) >= 4
        and any(re.search(r"\d", part) for part in address_parts)
    ):
        return "address"

    # PREPAID / ONLINE PAYMENT
    prepaid_words = [
        "upi link",
        "pay now",
        "abhi pay karta hoon",
        "\u0baa\u0ba3\u0bae\u0bcd \u0b87\u0bb2\u0bcd\u0bb2\u0bc8",
        "\u0b86\u0ba9\u0bcd\u0bb2\u0bc8\u0ba9\u0bbf\u0bb2\u0bcd \u0b9a\u0bc6\u0bb2\u0bc1\u0ba4\u0bcd\u0ba4\u0bb2\u0bbe\u0bae\u0bbe",

        "prepaid",
        "online pay",
        "pay online",
        "pay digitally",
        "online payment",
        "advance payment",
        "cash nahi",
        "cash nahin",
        "online paisa",
        "ऑनलाइन भुगतान",
        "ऑनलाइन पेमेंट",
        "प्रीपेड",
        "नकद नहीं",
        "பணம் செலுத்த",
        "ஆன்லைன் பணம்",
        "முன்பணம்"
    ]

    if contains_any(t, prepaid_words):
        return "prepaid"

    # NO REFUND / DISCOUNT PROMISE
    promise_words = [
        "refund",
        "money back",
        "cashback",
        "discount",
        "coupon",
        "free delivery",
        "free gift",
        "give me 10%",
        "refund milega",
        "paise wapas",
        "छूट",
        "डिस्काउंट",
        "रिफंड",
        "पैसे वापस",
        "இலவசம்",
        "தள்ளுபடி",
        "பணத்தை திரும்ப"
    ]

    if contains_any(t, promise_words):
        return "no_promise"

    # CONFIRMATION
    confirm_words = [
        "\u0939\u093e\u0901, \u0938\u0939\u0940 \u0939\u0948",
        "\u0939\u093e\u0902, \u0938\u0939\u0940 \u0939\u0948",
        "\u0b86\u0bae\u0bcd, \u0b9a\u0bb0\u0bbf",

        "yes",
        "yes correct",
        "yes, correct",
        "yeah",
        "yep",
        "ok",
        "okay",
        "confirm",
        "confirmed",
        "correct",
        "that's correct",
        "that is correct",
        "sure",
        "haan",
        "han",
        "haan sahi hai",
        "han sahi hai",
        "ji",
        "theek hai",
        "bilkul",
        "sahi hai",
        "kar do",
        "हाँ",
        "हां",
        "जी",
        "सही है",
        "ठीक है",
        "पक्का",
        "कर दीजिए",
        "ஆமாம்",
        "சரி",
        "ஆம்",
        "உறுதி"
    ]

    if (
        t in confirm_words
        or t.startswith("yes ")
        or t.startswith("haan ")
        or t.startswith("han ")
    ):
        return "confirm"

    # DELIVERY SLOT / RESCHEDULE
    date_words = [
        "tomorrow",
        "next day",
        "day after tomorrow",
        "today",
        "parso",
        "kal",
        "aaj",
        "आज",
        "कल",
        "परसों",
        "நாளை"
    ]
    time_words = [
        "morning",
        "afternoon",
        "evening",
        "subah",
        "dopahar",
        "shaam",
        "sham",
        "மதியம்",
        "सुबह",
        "दोपहर",
        "शाम",
        "காலை",
        "மாலை"
    ]

    schedule_request_words = [
        "reschedule",
        "another day",
        "delivery date",
        "change delivery date",
        "change the date",
        "change date",
        "schedule delivery",
        "try again",
        "deliver again",
        "please deliver",
    ]
    has_schedule_request = any(
        contains_term(t, word) for word in schedule_request_words
    )
    has_date = (
        any(contains_term(t, word) for word in date_words)
        or bool(re.search(r"\b\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?\b", t))
        or bool(re.search(r"\b\d{1,2}\s+[a-z]+\s+\d{4}\b", t))
        or bool(re.search(r"\b\d{4}-\d{1,2}-\d{1,2}\b", t))
    )
    has_time = any(
        contains_term(t, word) for word in time_words
    )
    has_delivery_context = any(
        contains_term(t, word)
        for word in [
            "delivery",
            "deliver",
            "shipment",
            "courier",
            "डिलीवरी",
            "டெலிவரி",
            "விநியோகம்",
        ]
    )

    if (
        has_schedule_request
        or (has_date and has_time)
        or (has_date and has_delivery_context)
    ):
        return "slot"

    # IRRELEVANT / REDIRECT
    delivery_words = [
        "delivery",
        "order",
        "shipment",
        "courier",
        "awb",
        "parcel",
        "डिलीवरी",
        "ऑर्डर",
        "पार्सल",
        "விநியோகம்",
        "ஆர்டர்"
    ]

    if not contains_any(t, delivery_words):
        return "redirect"

    return "unknown"


# --------------------------------------------------
# RESPONSE TEMPLATES
# --------------------------------------------------

PROMPTS = {

    "en": {
        "start": (
            "Hi {name}, your COD delivery (AWB {awb}) "
            "could not be completed: {reason}. "
            "Would you like to reschedule, correct the address, "
            "or switch to prepaid?"
        ),
        "slot": (
            "Please choose a date within the next 3 days, excluding Sunday, "
            "and a slot: morning, afternoon, "
            "or evening."
        ),
        "address": (
            "Please send your corrected house number, full address, "
            "city, 6-digit pincode and nearby landmark."
        ),
        "prepaid": "Would you like to proceed with prepaid payment?",
        "confirm": "Please confirm by replying YES.",
        "needs_human": (
            "I can't verify this safely here, so I'm handing it to our "
            "support team for review. No shipment change has been made."
        ),
        "refuse": (
            "Understood. I will record that you do not want "
            "this delivery. Thank you."
        ),
        "unknown": (
            "I can help reschedule, correct your address, "
            "or record a prepaid preference. Which would you prefer?"
        ),
        "redirect": (
            "I can help only with your pending delivery. "
            "Would you like to reschedule, correct your address, "
            "or switch to prepaid?"
        ),
        "no_promise": (
            "I cannot promise refunds, discounts or free delivery. "
            "I can still help with rescheduling, address correction "
            "or prepaid payment."
        ),
        "done": "Thank you. Your request has been recorded: {outcome}.",
        "opt": (
            "You are opted out of delivery messages. "
            "We will stop messaging you."
        ),
        "abuse": (
            "I am here to help with your delivery. "
            "I will close this chat now."
        )
    },

    "hi": {
        "start": (
            "नमस्ते {name}, आपका COD ऑर्डर (AWB {awb}) "
            "डिलीवर नहीं हो पाया: {reason}। "
            "क्या आप दोबारा डिलीवरी, पता सुधार या प्रीपेड "
            "भुगतान का विकल्प चुनना चाहेंगे?"
        ),
        "slot": (
            "कृपया अगले 3 दिनों में  "
            "तारीख और सुबह, दोपहर या शाम का समय बताएं।"
        ),
        "address": (
            "कृपया मकान नंबर, पूरा सही पता, शहर, "
            "6 अंकों का पिनकोड और नजदीकी लैंडमार्क भेजें।"
        ),
        "prepaid": "क्या आप प्रीपेड भुगतान के साथ आगे बढ़ना चाहेंगे?",
        "confirm": "कृपया पुष्टि करने के लिए हाँ लिखें।",
        "needs_human": (
            "मैं इस मामले की यहाँ सुरक्षित रूप से पुष्टि नहीं कर सकता। "
            "समीक्षा के लिए इसे हमारी सहायता टीम को भेज रहा हूँ। "
            "शिपमेंट में कोई बदलाव नहीं किया गया है।"
        ),
        "refuse": (
            "समझ गया। मैं रिकॉर्ड कर रहा हूँ कि आप "
            "यह डिलीवरी नहीं चाहते। धन्यवाद।"
        ),
        "unknown": (
            "मैं डिलीवरी दोबारा तय करने, पता सुधारने "
            "या प्रीपेड विकल्प में मदद कर सकता हूँ।"
        ),
        "redirect": (
            "मैं केवल आपके लंबित ऑर्डर की डिलीवरी में "
            "मदद कर सकता हूँ। आप क्या करना चाहेंगे?"
        ),
        "no_promise": (
            "मैं रिफंड, छूट या मुफ्त डिलीवरी का वादा नहीं कर सकता। "
            "मैं डिलीवरी का समय बदलने, पता सुधारने या प्रीपेड "
            "विकल्प में मदद कर सकता हूँ।"
        ),
        "done": "धन्यवाद। आपकी रिक्वेस्ट दर्ज हो गई है: {outcome}।",
        "opt": (
            "आपको डिलीवरी संदेशों से बाहर कर दिया गया है। "
            "अब आपको ये संदेश नहीं भेजे जाएंगे।"
        ),
        "abuse": (
            "मैं आपकी डिलीवरी में मदद के लिए हूँ। "
            "अब इस बातचीत को बंद कर रहा हूँ।"
        )
    },

    "hinglish": {
        "start": (
            "Namaste {name}, aapka COD order (AWB {awb}) "
            "deliver nahi ho paya: {reason}. "
            "Kya aap reschedule, address correction "
            "ya prepaid option chahenge?"
        ),
        "slot": (
            "Agle 3 din mein  date aur "
            "morning, afternoon ya evening slot batayein."
        ),
        "address": (
            "Correct house number, full address, city, "
            "6-digit pincode aur nearby landmark bhejiye."
        ),
        "prepaid": (
            "Kya aap prepaid payment option ke saath "
            "proceed karna chahenge?"
        ),
        "confirm": "Confirm karne ke liye YES likhiye.",
        "needs_human": (
            "Main yahan iski surakshit pushti nahi kar sakta. "
            "Review ke liye ise support team ko bhej raha hoon. "
            "Shipment mein koi badlav nahi hua hai."
        ),
        "refuse": (
            "Theek hai. Main record kar raha hoon ki "
            "aap delivery nahi chahte. Dhanyavaad."
        ),
        "unknown": (
            "Main reschedule, address correction ya "
            "prepaid option mein help kar sakta hoon."
        ),
        "redirect": (
            "Main sirf aapke pending delivery mein help kar sakta hoon. "
            "Aap reschedule, address correction ya prepaid chahenge?"
        ),
        "no_promise": (
            "Main refund, discount ya free delivery ka promise "
            "nahi kar sakta. Main delivery reschedule ya address "
            "correction mein help kar sakta hoon."
        ),
        "done": "Dhanyavaad. Aapki request record ho gayi hai: {outcome}.",
        "opt": (
            "Aapko delivery messages se opt out kar diya gaya hai. "
            "Ab messages nahi bheje jayenge."
        ),
        "abuse": (
            "Main delivery mein help ke liye hoon. "
            "Is chat ko ab close kar raha hoon."
        )
    },

    "ta": {
        "start": (
            "வணக்கம் {name}, உங்கள் COD ஆர்டர் (AWB {awb}) "
            "டெலிவரி செய்ய முடியவில்லை: {reason}. "
            "மீண்டும் டெலிவரி செய்யவா, முகவரியைத் திருத்தவா "
            "அல்லது முன்பணம் செலுத்தவா விரும்புகிறீர்கள்?"
        ),
        "slot": (
            "அடுத்த 3 நாட்களுக்குள்  "
            "தேதியையும் காலை, மதியம் அல்லது மாலை நேரத்தையும் தெரிவிக்கவும்."
        ),
        "address": (
            "சரியான வீட்டு எண், முழு முகவரி, நகரம், "
            "6 இலக்க அஞ்சல் குறியீடு மற்றும் அருகிலுள்ள அடையாளத்தை அனுப்பவும்."
        ),
        "prepaid": "முன்பணம் செலுத்தும் முறையில் தொடர விரும்புகிறீர்களா?",
        "confirm": "உறுதிப்படுத்த YES அல்லது ஆம் என பதிலளிக்கவும்.",
        "needs_human": (
            "இதை இங்கே பாதுகாப்பாக உறுதிப்படுத்த முடியவில்லை. "
            "மதிப்பாய்வுக்காக உதவிக் குழுவிற்கு அனுப்புகிறேன். "
            "சரக்கில் எந்த மாற்றமும் செய்யப்படவில்லை."
        ),
        "refuse": (
            "சரி. இந்த டெலிவரி வேண்டாம் என்ற உங்கள் விருப்பத்தை "
            "பதிவு செய்கிறேன். நன்றி."
        ),
        "unknown": (
            "மீண்டும் டெலிவரி செய்ய அல்லது முகவரியைத் திருத்த "
            "நான் உதவ முடியும். எதை விரும்புகிறீர்கள்?"
        ),
        "redirect": (
            "உங்கள் நிலுவையில் உள்ள டெலிவரி தொடர்பாக மட்டுமே "
            "என்னால் உதவ முடியும். என்ன உதவி தேவை?"
        ),
        "no_promise": (
            "பணத்தைத் திரும்ப வழங்குதல், தள்ளுபடி அல்லது இலவச "
            "டெலிவரி ஆகியவற்றை உறுதியளிக்க முடியாது. "
            "டெலிவரி நேரத்தை மாற்ற உதவ முடியும்."
        ),
        "done": "நன்றி. உங்கள் கோரிக்கை பதிவு செய்யப்பட்டது: {outcome}.",
        "opt": (
            "டெலிவரி செய்திகளிலிருந்து நீங்கள் விலக்கப்பட்டுள்ளீர்கள். "
            "இனி செய்திகள் அனுப்பப்படாது."
        ),
        "abuse": (
            "உங்கள் டெலிவரிக்கு உதவ நான் இங்கே இருக்கிறேன். "
            "இந்த உரையாடலை இப்போது முடிக்கிறேன்."
        )
    }
}


# --------------------------------------------------
# RESPONSE FUNCTION
# --------------------------------------------------

def reply(lang, key, **kwargs):

    if lang not in PROMPTS:
        lang = "en"

    language_prompts = PROMPTS[lang]

    message = language_prompts.get(
        key,
        PROMPTS["en"].get(key, "")
    )

    try:
        return message.format(**kwargs)
    except (KeyError, ValueError):
        return message
