import base64
import hashlib
import hmac
import json
import secrets
import time

from fastapi import Depends, HTTPException, Request

from .config import (
    OPERATOR_AUTH_ENABLED,
    OPERATOR_PASSWORD_HASH,
    OPERATOR_USERNAME,
    OPERATOR_TOKEN_SECRET,
    OPERATOR_TOKEN_TTL_SECONDS,
    OPERATOR_ADMIN_USERNAME,
    OPERATOR_ADMIN_PASSWORD_HASH,
    CHAT_TOKEN_SECRET,
    CHAT_TOKEN_TTL_SECONDS,
)


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, iterations_text, salt, digest = encoded.split("$", 3)
        if scheme != "pbkdf2_sha256":
            return False
        iterations = int(iterations_text)
        candidate = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            salt.encode("utf-8"),
            iterations,
        )
        return hmac.compare_digest(candidate.hex(), digest)
    except (ValueError, AttributeError):
        return False


def hash_password(password: str, iterations: int = 200_000) -> str:
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt.encode("utf-8"),
        iterations,
    )
    return f"pbkdf2_sha256${iterations}${salt}${digest.hex()}"


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def create_token(username: str, role: str = "operator") -> str:
    if not OPERATOR_TOKEN_SECRET:
        raise RuntimeError("OPERATOR_TOKEN_SECRET is not configured")
    payload = {
        "sub": username,
        "role": role,
        "iat": int(time.time()),
        "exp": int(time.time()) + OPERATOR_TOKEN_TTL_SECONDS,
        "nonce": secrets.token_hex(8),
    }
    encoded_payload = _b64(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    )
    signature = hmac.new(
        OPERATOR_TOKEN_SECRET.encode("utf-8"),
        encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{encoded_payload}.{_b64(signature)}"


def verify_token(token: str) -> dict:
    if not OPERATOR_TOKEN_SECRET:
        raise HTTPException(503, "Operator authentication is not configured")
    try:
        encoded_payload, encoded_signature = token.split(".", 1)
        signature = _b64decode(encoded_signature)
        expected = hmac.new(
            OPERATOR_TOKEN_SECRET.encode("utf-8"),
            encoded_payload.encode("ascii"),
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(signature, expected):
            raise HTTPException(401, "Invalid operator token")
        payload = json.loads(_b64decode(encoded_payload).decode("utf-8"))
        if int(payload["exp"]) < int(time.time()):
            raise HTTPException(401, "Operator token expired")
        if payload.get("role") not in {"operator", "admin"}:
            raise HTTPException(403, "Operator role required")
        return payload
    except HTTPException:
        raise
    except (ValueError, KeyError, json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(401, "Invalid operator token")


def create_chat_token(awb: str) -> str:
    if not CHAT_TOKEN_SECRET:
        raise RuntimeError("CHAT_TOKEN_SECRET is not configured")
    payload = {
        "sub": "customer",
        "awb": awb.upper(),
        "role": "customer",
        "iat": int(time.time()),
        "exp": int(time.time()) + CHAT_TOKEN_TTL_SECONDS,
        "nonce": secrets.token_hex(8),
    }
    encoded_payload = _b64(
        json.dumps(payload, separators=(",", ":")).encode("utf-8")
    )
    signature = hmac.new(
        CHAT_TOKEN_SECRET.encode("utf-8"),
        encoded_payload.encode("ascii"),
        hashlib.sha256,
    ).digest()
    return f"{encoded_payload}.{_b64(signature)}"


def verify_chat_token(token: str, awb: str) -> dict:
    if not CHAT_TOKEN_SECRET:
        raise HTTPException(503, "Customer chat authentication is not configured")
    try:
        encoded_payload, encoded_signature = token.split(".", 1)
        signature = _b64decode(encoded_signature)
        expected = hmac.new(
            CHAT_TOKEN_SECRET.encode("utf-8"),
            encoded_payload.encode("ascii"),
            hashlib.sha256,
        ).digest()
        if not hmac.compare_digest(signature, expected):
            raise HTTPException(401, "Invalid customer chat token")
        payload = json.loads(_b64decode(encoded_payload).decode("utf-8"))
        if int(payload["exp"]) < int(time.time()):
            raise HTTPException(401, "Customer chat token expired")
        if payload.get("role") != "customer":
            raise HTTPException(403, "Customer chat role required")
        if payload.get("awb") != awb.upper():
            raise HTTPException(403, "Customer chat token does not match this AWB")
        return payload
    except HTTPException:
        raise
    except (ValueError, KeyError, json.JSONDecodeError, UnicodeDecodeError):
        raise HTTPException(401, "Invalid customer chat token")


def require_operator(request: Request) -> dict:
    if not OPERATOR_AUTH_ENABLED:
        return {"sub": "local-mode", "role": "admin"}

    authorization = request.headers.get("Authorization", "")
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Operator authentication required")
    token = authorization[7:].strip()
    if not token:
        raise HTTPException(401, "Operator authentication required")
    payload = verify_token(token)

    allowed_usernames = {
        value
        for value in (OPERATOR_USERNAME, OPERATOR_ADMIN_USERNAME)
        if value
    }
    if allowed_usernames and payload.get("sub") not in allowed_usernames:
        raise HTTPException(403, "Operator is not authorized")
    return payload


def login(username: str, password: str) -> str:
    if not OPERATOR_AUTH_ENABLED:
        raise HTTPException(404, "Operator login is disabled")
    if not OPERATOR_TOKEN_SECRET:
        raise HTTPException(503, "Operator authentication is not configured")

    role = None
    if OPERATOR_ADMIN_USERNAME and OPERATOR_ADMIN_PASSWORD_HASH:
        if hmac.compare_digest(username, OPERATOR_ADMIN_USERNAME):
            role = "admin" if verify_password(password, OPERATOR_ADMIN_PASSWORD_HASH) else None

    if role is None and OPERATOR_USERNAME and OPERATOR_PASSWORD_HASH:
        if hmac.compare_digest(username, OPERATOR_USERNAME):
            role = "operator" if verify_password(password, OPERATOR_PASSWORD_HASH) else None

    if role is None:
        raise HTTPException(401, "Invalid credentials")
    return create_token(username, role)
