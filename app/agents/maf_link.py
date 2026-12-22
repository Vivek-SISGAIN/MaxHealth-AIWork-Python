"""
Secure MAF link for clients: a signed, expiring token tied to the case and the recipient.

OTP verification on top of the link is still an open business decision; the portal page can call
verify_token() and then add OTP once agreed.
"""
import base64
import hashlib
import hmac
import json
import time
from typing import Any, Dict, Tuple
from urllib.parse import urlencode

from app.config import settings


class InvalidMafToken(ValueError):
    pass


def _secret() -> bytes:
    if not settings.MAF_LINK_SECRET:
        raise RuntimeError("MAF_LINK_SECRET must be set to issue MAF links")
    return settings.MAF_LINK_SECRET.encode()


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def create_token(case_ref: str, recipient_email: str, ttl_hours: int = None) -> Tuple[str, int]:
    ttl_hours = ttl_hours or settings.MAF_LINK_TTL_HOURS
    expires_at = int(time.time()) + ttl_hours * 3600
    payload = _b64(json.dumps({"case": case_ref, "to": (recipient_email or "").lower(), "exp": expires_at}, separators=(",", ":")).encode())
    signature = _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())
    return f"{payload}.{signature}", expires_at


def verify_token(token: str) -> Dict[str, Any]:
    try:
        payload, signature = token.split(".", 1)
    except ValueError as exc:
        raise InvalidMafToken("Malformed token") from exc
    expected = _b64(hmac.new(_secret(), payload.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(expected, signature):
        raise InvalidMafToken("Invalid signature")
    data = json.loads(_unb64(payload))
    if int(data.get("exp", 0)) < time.time():
        raise InvalidMafToken("Link has expired")
    return data


def build_link(case_ref: str, recipient_email: str) -> Tuple[str, int]:
    token, expires_at = create_token(case_ref, recipient_email)
    return f"{settings.MAF_LINK_BASE_URL}?{urlencode({'token': token})}", expires_at
