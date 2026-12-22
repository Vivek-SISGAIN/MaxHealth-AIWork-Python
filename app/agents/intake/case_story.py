"""Plain-language account of what a broker's forwarded conversation and ID documents told us (for Ask Max)."""
from __future__ import annotations

from typing import Any, Dict, List, Optional


def build_case_story(case_ref: str, client_name: Optional[str], details: Dict[str, Any], member_count: int = 0) -> Optional[str]:
    """Returns markdown-ish text, or None when the case has neither a thread nor ID documents."""
    thread = details.get("thread_context") or {}
    ids: List[Dict[str, Any]] = [i for i in details.get("identity_documents") or [] if isinstance(i, dict)]
    if not thread and not ids:
        return None

    lines: List[str] = []
    who = client_name or "the client"
    if thread:
        lines.append(f"**{case_ref} — the conversation the broker forwarded ({thread.get('message_count') or '?'} message(s))**")
        if thread.get("summary"):
            lines.append(str(thread["summary"]))
        if thread.get("broker_request"):
            lines.append(f"**What the broker asked us:** {thread['broker_request']}")
        facts = []
        for label, key in (
            ("Policy start", "policy_effective_date"),
            ("Current insurer", "current_insurer"),
            ("Budget / target premium", "target_premium"),
            ("Client phone", "client_phone"),
        ):
            if details.get(key):
                facts.append(f"{label}: {details[key]}")
        if facts:
            lines.append(" · ".join(facts))
        docs = thread.get("documents_mentioned") or []
        if docs:
            lines.append("**Documents the thread mentions:** " + ", ".join(str(d) for d in docs))
        files = thread.get("files_from_thread") or []
        if files:
            lines.append("**Files taken from the forwarded emails:** " + ", ".join(f"{f.get('filename')} ({f.get('from')})" for f in files[:10]))
        if thread.get("participants"):
            lines.append("**People in the thread:** " + ", ".join(thread["participants"][:8]))
        history = details.get("thread_history") or []
        if history:
            lines.append(f"{len(history)} earlier forward(s) on this case are also stored.")
    if ids:
        lines.append(f"**Identity documents read for {who} ({len(ids)})**")
        for item in ids:
            kind = str(item.get("kind") or "document").replace("_", " ")
            bits = [f"{item.get('name') or 'unreadable name'} — {kind}"]
            if item.get("id_number"):
                bits.append(f"no. {item['id_number']}")
            if item.get("expiry_date"):
                bits.append(("EXPIRED " if item.get("expired") else "valid until ") + str(item["expiry_date"]))
            bits.append(f"matched to {item['matched_member']}" if item.get("matched_member") else "not matched to a member")
            lines.append("- " + ", ".join(bits))
    if details.get("identity_conflicts"):
        lines.append("**Needs a look — IDs disagree with the request:**")
        lines.extend(f"- {c}" for c in details["identity_conflicts"][:8])
    if details.get("unmatched_identity_documents"):
        lines.append("**IDs for people not on the member list:**")
        lines.extend(f"- {c}" for c in details["unmatched_identity_documents"][:8])
    # Ask Max shows plain text, so no markdown markers
    return "\n\n".join(lines).replace("**", "")
