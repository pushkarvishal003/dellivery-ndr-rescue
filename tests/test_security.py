from app.security import mask_pii, mask_address


def test_masks_indian_mobile():
    assert mask_pii("Call 9358647758") == "Call ******7758"


def test_masks_mobile_with_country_code():
    assert mask_pii("+91 9358647758") == "********7758"


def test_masks_email():
    assert mask_pii("Email testuser@gmail.com") == "Email t***@gmail.com"


def test_masks_phone_and_email_together():
    result = mask_pii("9358647758 testuser@gmail.com")
    assert "******7758" in result
    assert "t***@gmail.com" in result


def test_masks_address():
    assert mask_address("House 24, MG Road, Patna") == "[ADDRESS_MASKED]"


def test_keeps_normal_text():
    assert mask_pii("Please deliver tomorrow") == "Please deliver tomorrow"
