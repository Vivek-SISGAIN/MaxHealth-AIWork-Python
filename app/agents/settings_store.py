"""
Runtime settings for the intake agent, editable from the Control Center (agent_settings table).

Thresholds and switches are business decisions, so they live in the database rather than code.
Values not yet saved fall back to DEFAULTS.
"""
from typing import Any, Dict, List, Optional

from sqlalchemy.orm import Session

from app.agents.intake.maf_triage_defaults import DEFAULT_MAF_TRIAGE_RULES
from app.agents.intake.portal_actions.catalog import default_action_settings
from app.agents.models import AgentSetting

DEFAULTS: Dict[str, Dict[str, Any]] = {
    "auto_create_case": {
        "value": False,
        "description": "Create cases without human approval. Keep False during the shadow-mode pilot.",
    },
    "auto_send": {
        "value": False,
        "description": "Send broker/client emails without human approval. Keep False during the shadow-mode pilot.",
    },
    "auto_send_conversation": {
        "value": False,
        "description": "Send conversational replies (greetings, answers, clarifying questions) without approval. "
        "Requires 'Send emails automatically' to also be on. Keep False in shadow mode.",
    },
    "assistant_name": {
        "value": "Max AI",
        "description": "Name used in email sign-offs from MaxHealth's individual health insurance team.",
    },
    "classification_confidence_threshold": {
        "value": 0.75,
        "description": "Emails classified below this confidence go to the review queue.",
    },
    "extraction_confidence_threshold": {
        "value": 0.8,
        "description": "Extracted fields below this confidence are flagged for review on the MAF screen.",
    },
    "min_member_fields": {
        "value": ["full_name", "dob", "gender", "nationality", "emirate", "relation"],
        "description": "Compulsory census fields before a case is info-complete. Controlled from "
        "Agent settings → Data rules (tick/untick full_name, dob, gender, nationality, emirate, "
        "relation, category). Untick emirate to stop asking for emirate of visa. "
        "Individual / MaxWell still uses .NET principal bands (1–2 family heads).",
    },
    "duplicate_overlap_threshold": {
        "value": 0.8,
        "description": "Share of members (name + DOB) matching an open case that auto-attaches the email to that case.",
    },
    "thread_subject_window_days": {
        "value": 30,
        "description": "How far back a same-sender, same-subject email can be matched to an existing case.",
    },
    "reminder_interval_hours": {
        "value": 48,
        "description": "Hours between reminders for unanswered missing-information requests.",
    },
    "max_reminders": {
        "value": 2,
        "description": "Reminders sent before the request is escalated to a human.",
    },
    "send_maf_link_on_case_creation": {
        "value": True,
        "description": "Send the client the MAF link as soon as a case is created without a MAF attached.",
    },
    "send_offer_letter_on_green_case": {
        "value": True,
        "description": "After a GREEN case is created in the Broker Portal, generate the offer letter PDF and email it to the client.",
    },
    "request_confirmation_documents": {
        "value": True,
        "description": "When a case is Emailed, analyse the missing documents and wait until the broker says the client accepted the offer. Then ask for the MAF, classify it green or critical, and email the broker to confirm the case on the Broker Portal. Max does not confirm the case itself.",
    },
    "confirm_docs_auto_send": {
        "value": False,
        "description": "Kept for the Confirmations page. The MAF request is sent after the broker confirms the client accepted the offer, not merely because the case turned Emailed.",
    },
    "confirm_watch_days": {
        "value": 60,
        "description": "Max analyses Emailed cases on the Broker Portal issued within this many days (newest first).",
    },
    "confirm_required_docs": {
        "value": ["maf"],
        "description": "Documents that must be in before a case can be confirmed (keys: maf, census, signed_quote, signed_tob, id_document, kyc, trade_license, establishment_card, vat_certificate). Anything else is still asked for, as optional.",
    },
    "auto_confirm_maf_attachment": {
        "value": True,
        "description": "On GREEN cases, auto-confirm a filled MAF PDF/email extract when confidence is high and required fields are complete (same hand-off as the public form).",
    },
    "maf_attachment_auto_confirm_threshold": {
        "value": 0.75,
        "description": "Minimum overall MAF extraction confidence required to auto-confirm an attached MAF on a GREEN case.",
    },
    "max_llm_input_chars": {
        "value": 24000,
        "description": "Token control: maximum characters of email/document text sent to the LLM per call.",
    },
    "ignored_sender_patterns": {
        "value": ["no-reply", "noreply", "mailer-daemon", "postmaster"],
        "description": "Senders containing any of these are treated as unrelated without calling the LLM.",
    },
    "triage_rules": {
        "value": list(DEFAULT_MAF_TRIAGE_RULES),
        "description": "Green/critical MAF underwriting rules (PEC, adult/child BMI, pregnancy). Any match → CRITICAL "
        "(manual intervention); otherwise GREEN. Edit freely from the portal Control Center.",
    },
    "auto_create_green_case": {
        "value": True,
        "description": "Create GREEN cases in the Broker Portal without approval, even in shadow mode. Critical cases always wait for a person.",
    },
    "manual_intervention_email": {
        "value": "",
        "description": "Internal underwriting inbox for full critical-case reasons. Brokers/clients always get a short "
        "holding email without internal triage wording. Leave empty to skip the detailed internal email "
        "(review queue still has the reasons).",
    },
    "portal_actions": {
        "value": default_action_settings(),
        "description": "Per Broker Portal action: mode off|auto|require_approval, and whether email / Ask Max may trigger it.",
    },
    "portal_api_write_mode": {
        "value": "confirm",
        "description": (
            "How Max runs changes on the rest of the Broker Portal (plans, brokers, users, CRM, compliance tables, …): "
            "confirm = Max shows the change and runs it after the user says yes; auto = run at once; off = read only."
        ),
    },
    "portal_action_confidence_threshold": {
        "value": 0.7,
        "description": "Minimum intent confidence before a portal action is considered (below this the agent asks or ignores).",
    },
    "max_clarifying_turns": {
        "value": 3,
        "description": "How many times the agent may ask for missing details (case number, variation, members) before stopping.",
    },
    "auto_resolve_case_from_thread": {
        "value": True,
        "description": "When a mail is already matched to a case with a portal CS id, use that case if the sender omits the number.",
    },
    "allow_outbound_to_outsiders": {
        "value": True,
        "description": "When False, Max may send email only to addresses ending with outbound_allowed_email_suffixes "
        "(for example .maxhealth.ae). Use this on production so client mail cannot go out by mistake.",
    },
    "outbound_allowed_email_suffixes": {
        "value": [".maxhealth.ae"],
        "description": "Recipient domains allowed when sending to outsiders is off. "
        "For example .maxhealth.ae matches a broker at maxhealth.ae and a subdomain mailbox.",
    },
}


# These two are a production safety lock. Brokers cannot override them on their own copy.
SHARED_ONLY_KEYS = {"allow_outbound_to_outsiders", "outbound_allowed_email_suffixes"}


class OutboundRecipientBlocked(RuntimeError):
    """Raised when an outbound email is addressed outside the allowed suffixes."""


def normalize_email_suffix(raw: str) -> str:
    suffix = (raw or "").strip().lower()
    if suffix.startswith("@"):
        suffix = suffix[1:]
    if suffix and not suffix.startswith("."):
        suffix = "." + suffix
    return suffix


def normalize_email_suffixes(values: Any) -> List[str]:
    if isinstance(values, str):
        values = [part for part in values.split(",")]
    if not isinstance(values, list):
        raise ValueError("outbound_allowed_email_suffixes must be a list of domain suffixes")
    suffixes = []
    for item in values:
        suffix = normalize_email_suffix(str(item))
        if not suffix:
            continue
        if "." not in suffix[1:] or any(ch.isspace() for ch in suffix):
            raise ValueError(f"Invalid outbound email suffix '{item}'")
        if suffix not in suffixes:
            suffixes.append(suffix)
    return suffixes


def outbound_recipient_allowed(db: Session, email: Optional[str]) -> bool:
    """True when this recipient may receive agent mail under the current safety lock."""
    if bool(get_setting(db, "allow_outbound_to_outsiders", user="")):
        return True
    address = (email or "").strip().lower()
    if "@" not in address:
        return False
    suffixes = normalize_email_suffixes(get_setting(db, "outbound_allowed_email_suffixes", user="") or [".maxhealth.ae"])
    if not suffixes:
        suffixes = [".maxhealth.ae"]
    domain = address.rsplit("@", 1)[-1]
    for suffix in suffixes:
        bare = suffix[1:] if suffix.startswith(".") else suffix
        if domain == bare or domain.endswith("." + bare):
            return True
    return False


def assert_outbound_recipients_allowed(db: Session, recipients: Optional[List[str]]) -> None:
    blocked = [str(addr).strip() for addr in (recipients or []) if str(addr).strip() and not outbound_recipient_allowed(db, addr)]
    if blocked:
        raise OutboundRecipientBlocked(
            "Outbound email blocked: recipient must end with the allowed domain suffix "
            f"({', '.join(blocked)})."
        )


STATE_PREFIX = "state:"


def get_state(db: Session, key: str, default: Optional[Any] = None) -> Any:
    """Internal agent state (Graph delta link, subscription id). Not shown in the Control Center."""
    row = db.get(AgentSetting, STATE_PREFIX + key)
    return row.value if row is not None else default


def set_state(db: Session, key: str, value: Any) -> None:
    row = db.get(AgentSetting, STATE_PREFIX + key)
    if row is None:
        row = AgentSetting(key=STATE_PREFIX + key)
        db.add(row)
    row.value = value
    row.updated_by = "agent"


# Each Max user (broker) has their own copy of the settings. A setting they never saved falls back to the
# shared value (what the team had before, or the built-in default), so a new broker starts from the defaults.
USER_PREFIX = "user-setting:"


def _user_key(user: str, key: str) -> str:
    import hashlib

    return f"{USER_PREFIX}{hashlib.sha1(user.encode()).hexdigest()[:20]}:{key}"


def _acting_user() -> Optional[str]:
    from app.integrations.portal_session import acting_user

    return acting_user()


def _effective(key: str, value: Any) -> Any:
    # Empty triage_rules list means "use MAF underwriting defaults" until custom rules are saved.
    if key == "triage_rules" and isinstance(value, list) and len(value) == 0:
        return list(DEFAULTS["triage_rules"]["value"])
    return value


def get_setting(db: Session, key: str, default: Optional[Any] = None, user: Optional[str] = None) -> Any:
    user = user if user is not None else _acting_user()
    if key in SHARED_ONLY_KEYS:
        user = None
    if user and key in DEFAULTS:
        own = db.get(AgentSetting, _user_key(user, key))
        if own is not None:
            return _effective(key, own.value)
    row = db.get(AgentSetting, key)
    if row is not None:
        return _effective(key, row.value)
    if key in DEFAULTS:
        return DEFAULTS[key]["value"]
    return default


def get_all_settings(db: Session, user: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    user = user if user is not None else _acting_user()
    stored = {row.key: row for row in db.query(AgentSetting).filter(~AgentSetting.key.like(USER_PREFIX + "%")).all()}
    own = {}
    if user:
        own = {
            key: db.get(AgentSetting, _user_key(user, key)) for key in DEFAULTS
        }
    result: Dict[str, Dict[str, Any]] = {}
    for key, meta in DEFAULTS.items():
        shared = stored.get(key)
        mine = None if key in SHARED_ONLY_KEYS else own.get(key)
        row = mine if mine is not None else shared
        value = _effective(key, row.value if row else meta["value"])
        result[key] = {
            "value": value,
            # What a broker gets until they save their own: the shared value, else the built-in default.
            "default": _effective(key, shared.value if shared else meta["value"]),
            "description": meta["description"],
            "updated_by": row.updated_by if row else None,
            "updated_at": row.updated_at.isoformat() if row and row.updated_at else None,
            "customized": mine is not None,
        }
    return result


def reset_user_setting(db: Session, key: str, user: str) -> None:
    row = db.get(AgentSetting, _user_key(user, key))
    if row is not None:
        db.delete(row)


def set_setting(db: Session, key: str, value: Any, updated_by: str, user: Optional[str] = None) -> AgentSetting:
    """Save a setting. With `user` it is that broker's own copy; without, the shared default."""
    if key not in DEFAULTS:
        raise KeyError(f"Unknown agent setting '{key}'")
    expected = type(DEFAULTS[key]["value"])
    if expected is float and isinstance(value, int) and not isinstance(value, bool):
        value = float(value)
    if not isinstance(value, expected) or (expected is int and isinstance(value, bool)):
        raise ValueError(f"Setting '{key}' expects {expected.__name__}, got {type(value).__name__}")
    if key == "triage_rules":
        from app.agents.intake.triage import validate_rules

        value = validate_rules(value)
    if key in SHARED_ONLY_KEYS:
        user = None
    if key == "outbound_allowed_email_suffixes":
        value = normalize_email_suffixes(value)
        if not value:
            raise ValueError("outbound_allowed_email_suffixes needs at least one suffix, for example .maxhealth.ae")
    if key == "portal_actions":
        if not isinstance(value, dict):
            raise ValueError("portal_actions must be an object")
        merged = default_action_settings()
        for action_id, cfg in value.items():
            if action_id not in merged or not isinstance(cfg, dict):
                continue
            mode = cfg.get("mode", merged[action_id]["mode"])
            if mode not in ("off", "auto", "require_approval"):
                raise ValueError(f"portal_actions.{action_id}.mode must be off|auto|require_approval")
            merged[action_id] = {
                "mode": mode,
                "allow_email": bool(cfg.get("allow_email", True)),
                "allow_ask_max": bool(cfg.get("allow_ask_max", True)),
            }
        value = merged
    store_key = _user_key(user, key) if user else key
    row = db.get(AgentSetting, store_key)
    if row is None:
        row = AgentSetting(key=store_key)
        db.add(row)
    row.value = value
    row.updated_by = updated_by
    return row
