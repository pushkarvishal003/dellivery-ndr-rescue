
from app.agent import detect_language, classify, reply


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
