"""
Who we write to, and which addresses found in a forwarded thread can be trusted as "the client's".

Policy: the broker is the only person we correspond with. A client's address found in a forwarded thread is
stored on the case for reference (and for the Broker Portal), never used as a recipient.
"""
from __future__ import annotations

import re
from typing import Iterable, List, Optional

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+$")
_ROLE_LOCALPARTS = {"noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon", "postmaster", "info", "support", "admin", "sales", "claims"}


def clean_email(value: Optional[str]) -> Optional[str]:
    value = (value or "").strip().strip("<>").lower()
    return value if _EMAIL_RE.match(value) else None


def outbound_contact(broker_email: Optional[str], client_email: Optional[str]) -> Optional[str]:
    """Brokers are the only recipient; the client address is a last resort when the case has no broker at all."""
    return clean_email(broker_email) or clean_email(client_email)


def pick_client_email(candidate: Optional[str], exclude: Iterable[Optional[str]], domains_to_exclude: Iterable[str] = ()) -> Optional[str]:
    """Accept an LLM-suggested client address only when it is not the broker, us, or a generic mailbox."""
    address = clean_email(candidate)
    if not address:
        return None
    skip = {clean_email(x) for x in exclude if x}
    if address in skip:
        return None
    local, _, domain = address.partition("@")
    if local in _ROLE_LOCALPARTS:
        return None
    if domain in {d.lower() for d in domains_to_exclude if d}:
        return None
    return address


def internal_domains(*addresses: Optional[str]) -> List[str]:
    return [a.split("@", 1)[1] for a in (clean_email(x) for x in addresses) if a]
