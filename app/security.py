import re

PHONE_PATTERN = re.compile(
    r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\d)"
)

EMAIL_PATTERN = re.compile(
    r"\b([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]*"
    r"@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b"
)


def mask_phone(match):
    digits = re.sub(r"\D", "", match.group(0))
    return "*" * (len(digits) - 4) + digits[-4:]


def mask_email(match):
    return match.group(1) + "***@" + match.group(2)


def mask_pii(text):
    if not isinstance(text, str):
        return text

    text = EMAIL_PATTERN.sub(mask_email, text)
    text = PHONE_PATTERN.sub(mask_phone, text)
    return text


def mask_address(address):
    if not address:
        return address
    return "[ADDRESS_MASKED]"

from cryptography.fernet import Fernet, InvalidToken
from .config import ADDRESS_ENCRYPTION_KEY


def _get_fernet():
    if not ADDRESS_ENCRYPTION_KEY:
        raise RuntimeError("Address encryption key is missing.")
    try:
        return Fernet(ADDRESS_ENCRYPTION_KEY.encode())
    except (ValueError, TypeError) as exc:
        raise RuntimeError("Address encryption key is invalid.") from exc


def encrypt_address(value):
    if not value:
        return value
    if not isinstance(value, str):
        raise TypeError("Address data must be a string.")
    return _get_fernet().encrypt(value.encode("utf-8")).decode("utf-8")


def decrypt_address(value):
    if not value:
        return value
    if not isinstance(value, str):
        raise TypeError("Encrypted address data must be a string.")
    try:
        return _get_fernet().decrypt(value.encode("utf-8")).decode("utf-8")
    except InvalidToken as exc:
        raise RuntimeError("Address decryption failed.") from exc



def encrypt_secret(value):
    """Encrypt an API secret using the configured Fernet key."""
    return encrypt_address(value)


def decrypt_secret(value):
    """Read encrypted secrets; temporarily support legacy plaintext records."""
    if not value:
        return value
    if value.startswith("gAAAA"):
        return decrypt_address(value)
    return value
