"""Audit trail: what the AI extracted, which rule fired, and what a human changed.

Every audit row can carry the browser request that caused it (`details["request"]`: client IP,
browser, page origin). The intake API sets that context per request via `AuditRequestContext`.
"""
from contextvars import ContextVar
from typing import Any, Dict, Optional, Tuple

from sqlalchemy.orm import Session

from app.agents.models import AuditLog

_USER_AGENT_MAX = 300
_request_info: ContextVar[Optional[Dict[str, Any]]] = ContextVar("audit_request_info", default=None)


def current_request_info() -> Optional[Dict[str, Any]]:
    """The browser request being handled right now, or None outside an intake API request."""
    return _request_info.get()


def audit(
    db: Session,
    action: str,
    entity_type: str,
    entity_id: Any = None,
    case_id: Optional[int] = None,
    details: Optional[Dict[str, Any]] = None,
    actor: str = "agent",
) -> None:
    payload = dict(details or {})
    info = _request_info.get()
    if info and "request" not in payload:
        payload["request"] = info
    db.add(
        AuditLog(
            case_id=case_id,
            entity_type=entity_type,
            entity_id=str(entity_id) if entity_id is not None else None,
            action=action,
            actor=actor,
            details=payload,
        )
    )


class AuditRequestContext:
    """ASGI middleware: remember the caller (IP, browser, page) for audit rows written by intake API requests."""

    def __init__(self, app, prefixes: Tuple[str, ...] = ("/api/v1/intake", "/api/v1/agent-settings")):
        self.app = app
        self.prefixes = prefixes

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or not str(scope.get("path") or "").startswith(self.prefixes):
            await self.app(scope, receive, send)
            return

        headers: Dict[str, str] = {}
        for key, value in scope.get("headers") or []:
            headers[key.decode("latin-1").lower()] = value.decode("latin-1")

        forwarded = (headers.get("x-forwarded-for") or "").split(",")[0].strip()
        client = scope.get("client") or ("", 0)
        info = {
            "ip": forwarded or (client[0] if client else "") or None,
            "user_agent": (headers.get("user-agent") or "")[:_USER_AGENT_MAX] or None,
            "origin": headers.get("origin") or headers.get("referer") or None,
            "method": scope.get("method"),
            "path": scope.get("path"),
        }
        from app.integrations.portal_session import acting_as

        token = _request_info.set(info)
        try:
            # Portal calls in this request run as the signed-in Max user (their Broker Portal token).
            with acting_as(headers.get("x-user-id")):
                await self.app(scope, receive, send)
        finally:
            _request_info.reset(token)
