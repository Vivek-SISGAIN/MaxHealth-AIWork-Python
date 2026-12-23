"""
Broker Portal (.NET) sessions for Max users.

Max users sign in in the browser against the Broker Portal's own POST /api/auth/login. The portal
JWT is handed to this backend and checked with GET /api/profile/user-info; the token and that
profile are kept encrypted per user (agent_settings), so cases Max
creates for that user are created with their own token: the portal makes the logged-in user the
case's broker, and the broker fields on the case come from their profile, not from service creds.
"""
from __future__ import annotations

import base64
import hashlib
import json
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterator, Optional

import httpx
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy.orm import Session

from app.agents.models import AgentSetting
from app.config import settings

_KEY = "state:portal-session:"
# Portal roles (CBC.Helper.Enums.UserRoleCategory) that may see audit logs and agent activity.
_ADMIN_ROLES = {1}  # Administrator
_ADMIN_CRM_ROLES = {7}  # CRM Administrator
_ACTING_USER: ContextVar[Optional[str]] = ContextVar("portal_acting_user", default=None)
# The portal issues JWTs valid for JwtValidationDuration minutes (1440); stop using them a bit early.
_EXPIRY_MARGIN_SECONDS = 300


class PortalLoginError(RuntimeError):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def _fernet() -> Fernet:
    secret = settings.OUTLOOK_TOKEN_KEY or settings.INTAKE_API_KEY or "maxhealth"
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(("portal:" + secret).encode()).digest()))


def _row_key(email: str) -> str:
    return _KEY + hashlib.sha1(email.strip().lower().encode()).hexdigest()[:20]


def _base() -> str:
    base = (settings.BROKER_PORTAL_API_URL or "").rstrip("/")
    if not base:
        raise PortalLoginError("BROKER_PORTAL_API_URL is not set on the AI backend", 500)
    return base


def _jwt_exp(token: str) -> Optional[float]:
    try:
        part = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
        return float(claims["exp"]) if claims.get("exp") else None
    except Exception:
        return None


def profile_from_user(user: Dict[str, Any], email: str) -> Dict[str, Any]:
    """Broker fields the portal shows on a case, taken from the login response's user object."""
    phone = "".join(
        str(user.get(k) or "") for k in ("primaryPhoneNumberAreaCode", "primaryPhoneNumber")
    ).strip()
    name = (user.get("displayName") or user.get("name") or "").strip()
    role_id, crm_role_id = user.get("userRoleID"), user.get("crmUserRoleID")
    return {
        "user_id": user.get("userID"),
        "name": name or email,
        "email": (user.get("emailAddress") or email).strip().lower(),
        "mobile": phone or None,
        "company_id": user.get("companyID"),
        "company_name": user.get("companyName"),
        "role_id": role_id,
        "crm_role_id": crm_role_id,
        "is_admin": role_id in _ADMIN_ROLES or crm_role_id in _ADMIN_CRM_ROLES,
        "brm_name": user.get("brmName"),
    }


def register_token(db: Session, token: str) -> Dict[str, Any]:
    """Keep the portal JWT the browser got from the .NET /api/auth/login.

    The token is verified with the portal's own GET /api/profile/user-info; the password never
    reaches this backend.
    """
    token = (token or "").strip()
    if not token:
        raise PortalLoginError("Access token is required.")
    try:
        resp = httpx.get(
            f"{_base()}/api/profile/user-info", headers={"Authorization": f"bearer {token}"}, timeout=30
        )
    except httpx.HTTPError as exc:
        raise PortalLoginError(f"Can't reach the Broker Portal: {exc}", 502) from exc
    try:
        body = resp.json()
    except Exception:
        body = {}
    if resp.status_code >= 400 or not isinstance(body, dict) or body.get("isSuccess") is False:
        raise PortalLoginError("The Broker Portal did not accept this sign-in. Sign in again.", 401)
    user = body.get("data") or {}
    email = str(user.get("emailAddress") or "").strip().lower()
    if not email:
        raise PortalLoginError("The Broker Portal did not return the user's email.", 502)
    profile = profile_from_user(user, email)
    expires_at = _jwt_exp(token) or (time.time() + 23 * 3600)
    record = {"token": token, "expires_at": expires_at, "profile": profile}
    row = db.get(AgentSetting, _row_key(email))
    if row is None:
        row = AgentSetting(key=_row_key(email))
        db.add(row)
    row.value = {"enc": _fernet().encrypt(json.dumps(record).encode()).decode()}
    row.updated_by = "portal-login"
    db.flush()
    return {"profile": profile, "expires_at": expires_at, "user": user}


def known_user(db: Session, email: Optional[str]) -> bool:
    """True when this email has signed in to Max with the Broker Portal (session may have expired)."""
    return bool(email) and db.get(AgentSetting, _row_key(email)) is not None


def get_session(db: Session, email: Optional[str]) -> Optional[Dict[str, Any]]:
    """Stored session for a login email, or None when missing or expired."""
    if not email:
        return None
    row = db.get(AgentSetting, _row_key(email))
    raw = row.value if row is not None else None
    if not isinstance(raw, dict) or not raw.get("enc"):
        return None
    try:
        record = json.loads(_fernet().decrypt(raw["enc"].encode()))
    except (InvalidToken, ValueError):
        return None
    if float(record.get("expires_at") or 0) - _EXPIRY_MARGIN_SECONDS < time.time():
        return None
    return record


def any_admin_token(db: Session) -> Optional[str]:
    """Portal JWT of any administrator currently signed in to Max (newest first), for background work."""
    rows = (
        db.query(AgentSetting)
        .filter(AgentSetting.key.like(_KEY + "%"))
        .order_by(AgentSetting.updated_at.desc())
        .limit(50)
        .all()
    )
    now = time.time()
    for row in rows:
        raw = row.value if isinstance(row.value, dict) else None
        if not raw or not raw.get("enc"):
            continue
        try:
            record = json.loads(_fernet().decrypt(raw["enc"].encode()))
        except (InvalidToken, ValueError):
            continue
        if float(record.get("expires_at") or 0) - _EXPIRY_MARGIN_SECONDS < now:
            continue
        if (record.get("profile") or {}).get("is_admin") and record.get("token"):
            return str(record["token"])
    return None


def is_admin(db: Session, email: Optional[str]) -> bool:
    session = get_session(db, email)
    return bool(session and (session.get("profile") or {}).get("is_admin"))


@contextmanager
def acting_as(email: Optional[str]) -> Iterator[None]:
    """Portal calls made inside this block use this Max user's portal token (never service creds)."""
    token = _ACTING_USER.set((email or "").strip().lower() or None)
    try:
        yield
    finally:
        _ACTING_USER.reset(token)


def acting_user() -> Optional[str]:
    return _ACTING_USER.get()


def acting_user_token() -> Optional[str]:
    """Portal JWT of the acting user; None when no user is acting. Raises when their session expired."""
    email = _ACTING_USER.get()
    if not email:
        return None
    from app.agents.db import agent_session

    with agent_session() as db:
        session = get_session(db, email)
    if not session:
        raise PortalLoginError(f"Broker Portal session for {email} has expired. Sign in to Max again.", 401)
    return session["token"]


SESSION_EXPIRED_TEXT = "Your Broker Portal session has expired. Please sign out and sign in to Max again, then retry."


def expire_if_rejected(message: Any) -> bool:
    """The portal said the acting user's token is no longer valid (it answers 200 + isSuccess false): forget the
    stored session so the next call says "sign in again" instead of retrying a dead token. True when that was it."""
    text = str(message or "").lower()
    if "token" not in text or not any(w in text for w in ("expired", "invalid", "new jwt")):
        return False
    email = _ACTING_USER.get()
    if email:
        from app.agents.db import agent_session

        try:
            with agent_session() as db:
                session = get_session(db, email)
                # The .NET API words EVERY "your role may not do this" refusal as "token expired". A token that is
                # still valid here is a permission problem: keep the session (see PERMISSION_DENIED_TEXT).
                if session and float(session.get("expires_at") or 0) > time.time() + 120:
                    return False
                logout(db, email)
                db.commit()
        except Exception:
            pass
    return True


PERMISSION_DENIED_TEXT = (
    "The Broker Portal refused this for your account (your sign-in is still valid): this action is only "
    "available to a different role, usually Broker Portal administrators."
)


def rejected_text(message: Any) -> str:
    """Wording for a portal refusal that says the token expired: real expiry vs. a role the user doesn't have."""
    text = str(message or "")
    low = text.lower()
    if "token" in low and any(w in low for w in ("expired", "invalid", "new jwt")):
        return SESSION_EXPIRED_TEXT if expire_if_rejected(message) else PERMISSION_DENIED_TEXT
    return text


def logout(db: Session, email: Optional[str]) -> None:
    if not email:
        return
    row = db.get(AgentSetting, _row_key(email))
    if row is not None:
        db.delete(row)
        db.flush()
