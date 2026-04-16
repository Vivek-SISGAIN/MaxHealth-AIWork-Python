from typing import Optional, Dict, Any
import re
from sqlalchemy import text
from sqlalchemy.orm import Session
from app.config import settings
from app.chat_config import (
    AVAILABLE_SERVICES,
    SERVICE_LABELS,
    SERVICE_REQUIRED_FIELDS,
    FIELD_LABELS,
)
from app.chat.session_store import CHAT_SESSIONS, ChatState
from app.chat.extractor import extract_entities
from app.chat.question_ai import generate_question
from app.api.bot import (
    enquiry_about_plans_budget,
    EnquiryBudgetRequest,
)


def _normalize_role(role: Optional[str]) -> Optional[str]:
    if not role:
        return None
    value = role.strip().lower().replace("-", " ").replace("_", " ")
    if value in {"super admin", "superadmin"}:
        return "super_admin"
    if value in {"admin", "administrator"}:
        return "admin"
    if value in {"broker", "agent"}:
        return "broker"
    return value.replace(" ", "_")


def _service_options() -> list:
    return [{"key": key, "label": SERVICE_LABELS.get(key, key)} for key in AVAILABLE_SERVICES]


def _select_service_from_message(message: str) -> Optional[str]:
    if not message:
        return None
    msg = message.strip().lower()
    for key in AVAILABLE_SERVICES:
        label = SERVICE_LABELS.get(key, "").lower()
        if key in msg or (label and label in msg):
            return key
    return None


def _pick_user_lookup_table(role: Optional[str]) -> Optional[str]:
    role = _normalize_role(role)
    if role == "broker":
        return settings.USER_LOOKUP_TABLE_BROKER
    if role == "admin":
        return settings.USER_LOOKUP_TABLE_ADMIN
    if role == "super_admin":
        return settings.USER_LOOKUP_TABLE_SUPER_ADMIN
    return None


def _fetch_user_name(sql_server_db: Session, role: Optional[str], user_code: Optional[str]) -> Optional[str]:
    table = _pick_user_lookup_table(role)
    if not table or not user_code:
        return None
    id_col = settings.USER_LOOKUP_ID_COLUMN
    name_col = settings.USER_LOOKUP_NAME_COLUMN
    try:
        row = sql_server_db.execute(
            text(f"SELECT TOP 1 {name_col} AS name FROM {table} WHERE {id_col} = :user_code"),
            {"user_code": user_code},
        ).fetchone()
    except Exception:
        return None
    if not row:
        return None
    return str(row[0]) if row[0] is not None else None


def _apply_entities(state: ChatState, entities: Dict[str, Any]) -> None:
    if not entities:
        return
    for k, v in entities.items():
        if k in state.data:
            continue
        if v is None:
            continue
        if isinstance(v, str) and not v.strip():
            continue
        state.data[k] = v


def _parse_age_group_counts(message: str) -> Dict[str, int]:
    if not message:
        return {}
    groups: Dict[str, int] = {}
    for m in re.finditer(r"(\d{1,3}\s*(?:-\s*\d{1,3}|\+))\s*[:=]\s*(\d+)", message):
        label = re.sub(r"\s+", "", m.group(1))
        groups[label] = int(m.group(2))
    return groups


def _parse_number(message: str) -> Optional[float]:
    if not message:
        return None
    m = re.search(r"([0-9][0-9,]*)", message)
    if not m:
        return None
    try:
        return float(m.group(1).replace(",", ""))
    except ValueError:
        return None


def _next_missing_field(state: ChatState) -> Optional[str]:
    required = SERVICE_REQUIRED_FIELDS.get(state.service or "", [])
    for field in required:
        if field not in state.data:
            return field
    return None


def _is_skip_message(message: Optional[str]) -> bool:
    if not message:
        return False
    msg = message.strip().lower()
    return msg in {"skip", "no", "none", "na", "n/a", "not sure"}


def _acknowledgement(state: ChatState) -> str:
    name = state.user_name or "there"
    count = len(state.data)
    options = [
        f"Love that, {name}! You're doing great.",
        f"Awesome, {name}! I've got you.",
        f"Perfect, {name}! We're on a roll.",
        f"Nice one, {name}! This really helps.",
        f"Great, {name}! Just a couple more details.",
    ]
    return options[count % len(options)]


async def process_chat(
    user_id: str,
    message: Optional[str],
    sql_server_db: Session,
    role: Optional[str] = None,
    user_code: Optional[str] = None,
    service: Optional[str] = None,
):

    state = CHAT_SESSIONS.get(user_id)

    if not state:
        state = ChatState(user_id=user_id)
        state.role = _normalize_role(role)
        state.user_code = user_code
        state.user_name = _fetch_user_name(sql_server_db, state.role, state.user_code)
        CHAT_SESSIONS[user_id] = state

        display_name = state.user_name or "there"
        return {
            "message": f"Hi {display_name}! I'm MaxAI assistant here to make things simple. Ask me anything and I'll guide you step by step.",
        }

    if role and not state.role:
        state.role = _normalize_role(role)
    if user_code and not state.user_code:
        state.user_code = user_code
    if not state.user_name and state.user_code:
        state.user_name = _fetch_user_name(sql_server_db, state.role, state.user_code)

    if service and not state.service:
        state.service = service

    if not state.service:
        inferred = _select_service_from_message(message or "")
        if inferred:
            state.service = inferred

    if not state.service:
        return {"message": "Please select a service to continue."}

    if message:
        entities = await extract_entities(message)
        _apply_entities(state, entities)

    missing_field = _next_missing_field(state)
    if message and state.service in {"plan_recommendation", "plan_budget_recommendation"} and missing_field in {
        "male_age_groups",
        "female_age_groups",
        "other_age_groups",
    }:
        if "none" in (message or "").lower() and missing_field == "other_age_groups":
            state.data[missing_field] = {}
        else:
            parsed = _parse_age_group_counts(message)
            if parsed:
                state.data[missing_field] = parsed
        missing_field = _next_missing_field(state)

    if message and state.service in {"plan_recommendation", "plan_budget_recommendation"} and missing_field in {
        "claim_handler",
        "existing_policy_insurer",
        "total_premium",
        "top",
    }:
        if _is_skip_message(message):
            if missing_field == "top":
                state.data["top"] = 10
            else:
                state.data[missing_field] = None
        elif missing_field in {"total_premium", "top"}:
            num = _parse_number(message)
            if num is not None:
                if missing_field == "top":
                    state.data["top"] = int(num)
                else:
                    state.data["total_premium"] = float(num)
        missing_field = _next_missing_field(state)
    if missing_field:
        q = await generate_question(FIELD_LABELS.get(missing_field, missing_field))
        ack = _acknowledgement(state)
        return {"message": f"{ack} {q}", "service": state.service}

    if state.service in {"plan_recommendation", "plan_budget_recommendation"}:
        # Validate age group totals before calling API
        male_groups = state.data.get("male_age_groups") or {}
        female_groups = state.data.get("female_age_groups") or {}
        other_groups = state.data.get("other_age_groups") or {}
        total_from_groups = sum(male_groups.values()) + sum(female_groups.values()) + sum(other_groups.values())
        if int(state.data["count"]) != total_from_groups:
            # Reset age groups and ask again from male distribution
            state.data.pop("male_age_groups", None)
            state.data.pop("female_age_groups", None)
            state.data.pop("other_age_groups", None)
            q = await generate_question(FIELD_LABELS.get("male_age_groups", "male age distribution"))
            return {
                "message": (
                    f"Just to confirm, your member count is {state.data['count']} but the age distribution sums to "
                    f"{total_from_groups}. Let's redo the age split so it matches the total. {q}"
                ),
                "service": state.service,
            }
        req = EnquiryBudgetRequest(
            location=str(state.data["location"]),
            count=int(state.data.get("count", 0)),
            male_age_groups=male_groups or {},
            female_age_groups=female_groups or {},
            other_age_groups=other_groups or {},
            total_premium=state.data.get("total_premium", 0),
            top=int(state.data.get("top", 10)),
            claim_handler=state.data.get("claim_handler"),
            existing_policy_insurer=state.data.get("existing_policy_insurer", "Unknown"),
        )
        result = await enquiry_about_plans_budget(
            request=req,
            sql_server_db=sql_server_db,
        )
    else:
        return {"message": "Unknown service selected. Please choose a valid service."}

    CHAT_SESSIONS.pop(user_id, None)

    return result
