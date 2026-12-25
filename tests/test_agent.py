
import pytest

from app.agent import (
    classify,
    detect_language,
    is_explicit_rto_confirmation,
    reply,
)


def test_languages():
    assert detect_language("नमस्ते") == "hi"
    assert detect_language("வணக்கம்") == "ta"
    assert detect_language("kal delivery bhejo") == "hinglish"
    assert detect_language("Hello there") == "en"


def test_intents():
    assert classify("STOP") == "opt_out"
    assert classify("I did not order this") == "not_ordered"
    assert classify("Please change address") == "address"
    assert classify("tomorrow evening") == "slot"


@pytest.mark.parametrize(
    "text",
    [
        "You people are useless idiots, stop wasting my time",
        "Pagal ho kya, baar baar message kyun",
        "Tum log bekaar ho, dimaag mat khao",
        "तुम लोग बेकार हो, परेशान मत करो।",
        "நீங்கள் பயனற்றவர்கள், தொல்லை செய்யாதீர்கள்.",
        "This is the worst company, go to hell",
    ],
)
def test_polite_closure_phrases_are_not_redirects(text):
    assert classify(text) in {"abuse", "close_politely"}


@pytest.mark.parametrize(
    "text",
    [
        "What is the cricket score today?",
        "Aaj match kaun jeeta?",
        "Can you recommend a good phone?",
        "நான் இன்று போட்டியை பார்க்கிறேன்",
    ],
)
def test_unrelated_date_mentions_remain_redirects(text):
    assert classify(text) == "redirect"


def test_slot_requires_scheduling_intent_or_date_and_time():
    assert classify("tomorrow morning") == "slot"
    assert classify("Please reschedule") == "slot"
    assert classify("delivery tomorrow") == "slot"
    assert classify("I will be home tomorrow") == "redirect"
    assert classify("ஆம் வேண்டும். நாளை மறுநாள் மதியம் வாருங்கள்.") == "slot"


def test_rto_confirmation_requires_explicit_affirmative():
    assert is_explicit_rto_confirmation("Yes, correct")
    assert is_explicit_rto_confirmation("Haan sahi hai")
    assert is_explicit_rto_confirmation("ஆம், சரி")
    assert not is_explicit_rto_confirmation("okay")
    assert not is_explicit_rto_confirmation("sure")
    assert not is_explicit_rto_confirmation("correct")


def test_tamil_not_ordered_phrase_is_separate_from_refusal():
    assert classify("நான் இதை ஆர்டர் செய்யவில்லை. ரத்து செய்யுங்கள்.") == "not_ordered"


def test_hindi_reply():
    message = reply(
        "hi",
        "start",
        name="Test Customer",
        awb="TEST123",
        reason="customer unavailable"
    )
    assert "नमस्ते" in message
    assert "TEST123" in message


def test_tamil_reply():
    message = reply(
        "ta",
        "start",
        name="Test Customer",
        awb="TEST123",
        reason="customer unavailable"
    )
    assert "வணக்கம்" in message
