"""Broker Portal action automation: intent → slots → settings gate → execute/clarify/approve."""

from typing import Any

__all__ = ["handle_portal_intent"]


def handle_portal_intent(*args: Any, **kwargs: Any):
    from app.agents.intake.portal_actions.service import handle_portal_intent as _handle

    return _handle(*args, **kwargs)
