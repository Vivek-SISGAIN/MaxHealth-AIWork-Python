import logging
import re
import urllib.parse
from typing import Any

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, text

from app.chatbot_test import PORTAL_CONFIG, Message, _schema_cache, generate_sql, plan_query, stream_answer, validate_sql
from app.config import settings

router = APIRouter()
logger = logging.getLogger(__name__)

CASE_VIEW_PORTAL_ID = "case_views"
CASE_VIEW_ALLOWLIST = [
    "ViewCase",
    "ViewCaseActive",
    "ViewCaseArchived",
    "ViewCaseArchivedIndexed",
    "ViewCaseMember",
    "ViewCaseMemberVariation",
    "ViewCaseOverview",
    "ViewCasePlanAndLoading",
    "ViewCasePremium",
    "ViewCommunication",
    "ViewCrmTaskToDo",
    "ViewDeal",
    "ViewDealOverview",
    "ViewMedicalUnderwriting",
    "ViewPolicyForRenewal",
    "ViewPolicyList",
    "ViewPolicyOverview",
]
CASE_CONTEXT_COLUMNS = ("ID", "ParentID", "CaseNumber", "ReferenceNumber")
GENDER_COLUMN_CANDIDATES = ("Gender", "MemberGender", "GenderName")
MEMBER_CATEGORY_COLUMN_CANDIDATES = (
    "Category",
    "CategoryName",
    "CategoryType",
    "MemberCategoryID",
    "MemberCategory",
    "MemberCategoryName",
    "Relationship",
    "RelationshipName",
    "RelationshipType",
    "MemberType",
    "MemberTypeName",
    "Type",
    "TypeName",
    "Class",
    "ClassName",
    "TargetGroupCategory",
)
PLAN_VIEW_CANDIDATE = "ViewCasePlanAndLoading"
PLAN_COLUMN_CANDIDATES = (
    "Plan",
    "PlanName",
    "HealthInsurancePlanName",
    "HealthInsuranceProductName",
    "Product",
    "ProductName",
    "Loading",
    "LoadingValue",
    "LoadingPercentage",
    "HealthInsurancePlanNetworkName",
    "Network",
    "NetworkName",
)


def _build_case_views_engine():
    server_host = (settings.SQL_SERVER_HOST or "").strip()
    database_name = (settings.SQL_SERVER_DATABASE or "").strip()

    if not server_host or not database_name:
        if settings.MSSQL_CONNECTION_STRING:
            return create_engine(settings.MSSQL_CONNECTION_STRING, pool_pre_ping=True)
        raise ValueError("SQL Server host/database must be configured for case views.")

    if settings.SQL_SERVER_USE_WINDOWS_AUTH:
        params = urllib.parse.quote_plus(
            f"DRIVER={{ODBC Driver 17 for SQL Server}};"
            f"SERVER={server_host};"
            f"DATABASE={database_name};"
            f"Trusted_Connection=yes;"
        )
    else:
        params = urllib.parse.quote_plus(
            f"DRIVER={{ODBC Driver 17 for SQL Server}};"
            f"SERVER={server_host};"
            f"DATABASE={database_name};"
            f"UID={settings.SQL_SERVER_USERNAME};"
            f"PWD={settings.SQL_SERVER_PASSWORD};"
        )

    return create_engine(
        f"mssql+pyodbc:///?odbc_connect={params}",
        pool_pre_ping=True,
        pool_recycle=3600,
        pool_size=5,
        max_overflow=10,
        echo=settings.DEBUG,
    )


CASE_VIEWS_ENGINE = _build_case_views_engine()
_case_view_schema_cache: dict[tuple[str, tuple[str, ...]], dict[str, dict[str, Any]]] = {}

PORTAL_CONFIG[CASE_VIEW_PORTAL_ID] = {
    "engine": CASE_VIEWS_ENGINE,
    "db_type": "mssql",
    "hint": (
        "SQL Server case analytics views for case summary, members, premiums, plans, "
        "communications, tasks, underwriting, policies, and deals."
    ),
    "tables": CASE_VIEW_ALLOWLIST,
}


class CaseChatRequest(BaseModel):
    case_id: int | str
    question: str
    portal_id: str | None = None
    history: list[Message] = Field(default_factory=list)


class CaseChatResponse(BaseModel):
    case_id: int | str
    resolved_case_id: int
    resolved_case_number: str
    requested_portal: str
    target_portal: str
    generated_sql: str
    planned_tables: list[str]
    row_count: int
    answer: str
    rows: list[dict[str, Any]]


def _normalize_identifier(value: str) -> str:
    return re.sub(r"[^a-z0-9_]", "", value.lower())


def _extract_column_name(column_spec: str) -> str:
    return column_spec.split(" (", 1)[0]


def _sql_literal(value: int | str) -> str:
    if isinstance(value, int):
        return str(value)
    escaped = str(value).replace("'", "''")
    return f"'{escaped}'"


def _is_numeric_case_input(value: int | str) -> bool:
    return isinstance(value, int) or str(value).isdigit()


def _build_llm_history(history: list[Message]) -> list[dict[str, str]]:
    llm_history: list[dict[str, str]] = []
    for message in history:
        if message.role == "assistant" and message.sql:
            llm_history.append(
                {
                    "role": "assistant",
                    "content": f"[SQL used: {message.sql}]\n{message.content}",
                }
            )
        else:
            llm_history.append({"role": message.role, "content": message.content})
    return llm_history


def _get_case_view_schema(table_filter: list[str] | None = None) -> dict[str, dict[str, Any]]:
    normalized_filter = tuple(table_filter or CASE_VIEW_ALLOWLIST)
    cache_key = ("mssql", normalized_filter)
    if cache_key not in _case_view_schema_cache:
        query = """
            SELECT c.TABLE_NAME, c.COLUMN_NAME, c.DATA_TYPE, t.TABLE_TYPE
            FROM INFORMATION_SCHEMA.COLUMNS c
            JOIN INFORMATION_SCHEMA.TABLES t ON c.TABLE_NAME = t.TABLE_NAME
            ORDER BY t.TABLE_TYPE DESC, c.TABLE_NAME, c.ORDINAL_POSITION
        """
        schema: dict[str, dict[str, Any]] = {}
        with CASE_VIEWS_ENGINE.connect() as conn:
            for row in conn.execute(text(query)):
                table_name = row[0]
                if table_name not in normalized_filter:
                    continue
                if table_name not in schema:
                    schema[table_name] = {"type": row[3], "columns": []}
                schema[table_name]["columns"].append(f"{row[1]} ({row[2]})")
        _case_view_schema_cache[cache_key] = schema
    return _case_view_schema_cache[cache_key]


def _preferred_views_for_question(question: str) -> list[str]:
    q_lower = question.lower()
    ordered: list[str] = ["ViewCaseOverview"]

    if any(word in q_lower for word in ("male", "female", "member", "members", "dependent", "employee", "gender")):
        ordered.append("ViewCaseMember")
    if any(word in q_lower for word in ("variation", "changed", "change", "added", "removed")):
        ordered.append("ViewCaseMemberVariation")
    if any(word in q_lower for word in ("premium", "price", "pricing", "target premium", "renewal premium", "census volume")):
        ordered.append("ViewCasePremium")
    if any(word in q_lower for word in ("plan", "network", "loading", "product", "benefit")):
        ordered.append("ViewCasePlanAndLoading")
    if any(word in q_lower for word in ("email", "communication", "sent", "mail", "message")):
        ordered.append("ViewCommunication")
    if any(word in q_lower for word in ("task", "todo", "follow up", "follow-up", "pending")):
        ordered.append("ViewCrmTaskToDo")
    if any(word in q_lower for word in ("underwriting", "medical", "condition", "loading reason")):
        ordered.append("ViewMedicalUnderwriting")
    if any(word in q_lower for word in ("policy", "renewal")):
        ordered.extend(["ViewPolicyOverview", "ViewPolicyForRenewal", "ViewPolicyList"])
    if any(word in q_lower for word in ("deal", "opportunity")):
        ordered.extend(["ViewDealOverview", "ViewDeal"])

    return list(dict.fromkeys(view for view in ordered if view in CASE_VIEW_ALLOWLIST))


def _resolve_case_context(case_id: int | str) -> dict[str, Any]:
    engine = PORTAL_CONFIG[CASE_VIEW_PORTAL_ID]["engine"]

    if _is_numeric_case_input(case_id):
        numeric_value = int(case_id)
        query = text(
            """
            SELECT TOP 1
                [ID],
                [CaseNumber],
                [ReferenceNumber]
            FROM [ViewCaseOverview]
            WHERE [ID] = :numeric_value
               OR [CaseNumber] LIKE :like_value
               OR [ReferenceNumber] LIKE :like_value
            ORDER BY CASE WHEN [ID] = :numeric_value THEN 0 ELSE 1 END, [ID] DESC
            """
        )
        params = {"numeric_value": numeric_value, "like_value": f"%{numeric_value}%"}
    else:
        raw_value = str(case_id).strip()
        query = text(
            """
            SELECT TOP 1
                [ID],
                [CaseNumber],
                [ReferenceNumber]
            FROM [ViewCaseOverview]
            WHERE [CaseNumber] = :raw_value
               OR [ReferenceNumber] = :raw_value
            ORDER BY [ID] DESC
            """
        )
        params = {"raw_value": raw_value}

    with engine.connect() as conn:
        row = conn.execute(query, params).mappings().first()

    if not row:
        raise ValueError(f"Case '{case_id}' was not found in ViewCaseOverview.")

    return {
        "id": int(row["ID"]),
        "case_number": row["CaseNumber"],
        "reference_number": row.get("ReferenceNumber"),
    }


def _discover_case_columns(
    schema: dict[str, dict[str, Any]],
    table_names: list[str],
) -> dict[str, list[str]]:
    discovered: dict[str, list[str]] = {}

    for table_name in table_names:
        if table_name not in schema:
            continue

        columns = [_extract_column_name(column) for column in schema[table_name]["columns"]]
        matching = [column for column in columns if column in CASE_CONTEXT_COLUMNS]
        if matching:
            discovered[table_name] = matching

    return discovered


def _build_case_scope_rules(case_context: dict[str, Any], case_columns: dict[str, list[str]]) -> str:
    available_filters = "\n".join(
        f'- {table_name}: {", ".join(columns)}'
        for table_name, columns in case_columns.items()
    )

    return f"""
MANDATORY CASE SCOPE:
- Answer ONLY for this resolved case:
  - Internal ID = {case_context["id"]}
  - CaseNumber = {_sql_literal(case_context["case_number"])}
- Use ONLY the allowed views in the schema
- For overview/base case views, prefer [ID] = {case_context["id"]} or [CaseNumber] = {_sql_literal(case_context["case_number"])}
- For child/member/premium/task/communication views, prefer [ParentID] = {case_context["id"]} when that column exists
- If a view has [CaseNumber], use an exact equality filter, never a broad LIKE, unless no exact case column exists
- Never return data for multiple cases
- Only use one of these case filter columns:
{available_filters}
"""


def _is_member_gender_count_question(question: str) -> bool:
    q_lower = question.lower()
    has_member_context = any(word in q_lower for word in ("member", "members", "male", "female", "gender"))
    has_count_intent = any(word in q_lower for word in ("count", "how many", "total"))
    return has_member_context and has_count_intent


def _is_member_category_count_question(question: str) -> bool:
    q_lower = question.lower()
    has_member_context = any(word in q_lower for word in ("member", "members"))
    has_category_context = any(
        phrase in q_lower
        for phrase in ("category", "categories", "each category", "by category", "per category")
    )
    has_count_intent = any(word in q_lower for word in ("count", "how many", "total"))
    return has_member_context and has_category_context and has_count_intent


def _is_plan_question(question: str) -> bool:
    q_lower = question.lower()
    return any(word in q_lower for word in ("plan", "plans", "loading", "product", "network"))


def _find_case_gender_view(schema: dict[str, dict[str, Any]]) -> tuple[str, str, str] | None:
    if "ViewCaseMember" not in schema:
        return None

    columns = [_extract_column_name(column) for column in schema["ViewCaseMember"]["columns"]]
    gender_column = next((column for column in columns if column in GENDER_COLUMN_CANDIDATES), None)
    if not gender_column:
        return None

    for case_column in ("ParentID", "CaseNumber"):
        if case_column in columns:
            return "ViewCaseMember", case_column, gender_column

    return None


def _find_case_member_category_view(schema: dict[str, dict[str, Any]]) -> tuple[str, str, str] | None:
    if "ViewCaseMember" not in schema:
        return None

    columns = [_extract_column_name(column) for column in schema["ViewCaseMember"]["columns"]]
    category_column = next((column for column in MEMBER_CATEGORY_COLUMN_CANDIDATES if column in columns), None)
    if not category_column:
        preferred_contains = (
            "membercategory",
            "relationship",
            "relation",
            "category",
            "membertype",
            "typename",
            "type",
            "class",
            "group",
            "dependent",
            "dependant",
        )
        ranked_columns: list[tuple[int, str]] = []
        for column in columns:
            normalized = _normalize_identifier(column)
            if normalized in {"id", "parentid", "casenumber", "referencenumber", "gender"}:
                continue
            score = 0
            for idx, token in enumerate(preferred_contains):
                if token in normalized:
                    score = max(score, len(preferred_contains) - idx)
            if score:
                ranked_columns.append((score, column))
        if ranked_columns:
            ranked_columns.sort(key=lambda item: (-item[0], item[1]))
            category_column = ranked_columns[0][1]
    if not category_column:
        return None

    for case_column in ("ParentID", "CaseNumber"):
        if case_column in columns:
            return "ViewCaseMember", case_column, category_column

    return None


def _find_case_plan_view(schema: dict[str, dict[str, Any]]) -> tuple[str, str, list[str]] | None:
    if PLAN_VIEW_CANDIDATE not in schema:
        return None

    columns = [_extract_column_name(column) for column in schema[PLAN_VIEW_CANDIDATE]["columns"]]
    selected_columns = [column for column in PLAN_COLUMN_CANDIDATES if column in columns]

    for case_column in ("ParentID", "CaseNumber", "ID"):
        if case_column in columns:
            return PLAN_VIEW_CANDIDATE, case_column, list(dict.fromkeys(selected_columns))

    return None


def _build_member_gender_count_sql(
    case_context: dict[str, Any],
    view_name: str,
    case_column: str,
    gender_column: str,
) -> str:
    if case_column == "ParentID":
        where_clause = (
            f"[ParentID] = {case_context['id']}"
            f" OR [CaseNumber] = {_sql_literal(case_context['case_number'])}"
        )
    elif case_column == "CaseNumber":
        where_clause = f"[CaseNumber] = {_sql_literal(case_context['case_number'])}"
    else:
        where_clause = f"[{case_column}] = {case_context['id']}"

    return f"""SELECT
    COUNT(*) AS TotalMembers,
    COALESCE(SUM(CASE WHEN LOWER(CAST([{gender_column}] AS VARCHAR(20))) IN ('m', 'male', '1') THEN 1 ELSE 0 END), 0) AS MaleCount,
    COALESCE(SUM(CASE WHEN LOWER(CAST([{gender_column}] AS VARCHAR(20))) IN ('f', 'female', '2') THEN 1 ELSE 0 END), 0) AS FemaleCount
FROM [{view_name}]
WHERE {where_clause}"""


def _build_member_category_count_sql(
    case_context: dict[str, Any],
    view_name: str,
    case_column: str,
    category_column: str,
) -> str:
    if case_column == "ParentID":
        where_clause = (
            f"[ParentID] = {case_context['id']}"
            f" OR [CaseNumber] = {_sql_literal(case_context['case_number'])}"
        )
    else:
        where_clause = f"[CaseNumber] = {_sql_literal(case_context['case_number'])}"

    return f"""SELECT
    COALESCE(CAST([{category_column}] AS VARCHAR(255)), 'Unspecified') AS MemberCategory,
    COUNT(*) AS MemberCount
FROM [{view_name}]
WHERE {where_clause}
GROUP BY COALESCE(CAST([{category_column}] AS VARCHAR(255)), 'Unspecified')
ORDER BY MemberCount DESC, MemberCategory ASC"""


def _build_case_plan_sql(
    case_context: dict[str, Any],
    view_name: str,
    case_column: str,
    selected_columns: list[str],
) -> str:
    if case_column == "ParentID":
        where_clause = (
            f"[ParentID] = {case_context['id']}"
            f" OR [CaseNumber] = {_sql_literal(case_context['case_number'])}"
        )
    elif case_column == "CaseNumber":
        where_clause = f"[CaseNumber] = {_sql_literal(case_context['case_number'])}"
    else:
        where_clause = f"[{case_column}] = {case_context['id']}"

    if selected_columns:
        column_list = ", ".join(f"p.[{column}]" for column in selected_columns)
    else:
        column_list = "p.*"
    return f"""SELECT DISTINCT TOP 200
    {column_list}
FROM [{view_name}] AS p
WHERE {where_clause}"""


def _extract_sql_sources(sql: str) -> list[str]:
    matches = re.findall(
        r'(?i)\b(?:FROM|JOIN)\s+(?:\[(?:dbo)\]\.)?\[?([A-Za-z0-9_]+)\]?',
        sql,
    )
    return list(dict.fromkeys(matches))


def _ensure_sql_sources_are_allowed(sql: str) -> None:
    allowed = {_normalize_identifier(view) for view in CASE_VIEW_ALLOWLIST}
    sources = _extract_sql_sources(sql)
    if not sources:
        raise ValueError("Generated SQL did not reference any allowed view.")

    disallowed = [source for source in sources if _normalize_identifier(source) not in allowed]
    if disallowed:
        raise ValueError(f"Generated SQL referenced disallowed sources: {', '.join(disallowed)}")


def _ensure_sql_is_case_scoped(
    sql: str,
    case_context: dict[str, Any],
    case_columns: dict[str, list[str]],
) -> None:
    numeric_pattern = re.escape(str(case_context["id"]))
    case_number_pattern = re.escape(case_context["case_number"])
    if case_context.get("reference_number"):
        reference_pattern = re.escape(str(case_context["reference_number"]))
    else:
        reference_pattern = None

    for columns in case_columns.values():
        for column_name in columns:
            identifier_pattern = rf'(?:\b\w+\b\s*\.\s*)?(?:\[{re.escape(column_name)}\]|{re.escape(column_name)})'
            numeric_match = re.search(rf'(?i){identifier_pattern}\s*=\s*{numeric_pattern}', sql)
            case_number_match = re.search(rf"(?i){identifier_pattern}\s*=\s*N?'{case_number_pattern}'", sql)
            reference_match = (
                reference_pattern
                and re.search(rf"(?i){identifier_pattern}\s*=\s*N?'{reference_pattern}'", sql)
            )

            if numeric_match or case_number_match or reference_match:
                return

    raise ValueError("Generated SQL is missing the required exact case filter.")


@router.post("/case", response_model=CaseChatResponse)
async def chat_about_case(request: CaseChatRequest):
    try:
        llm_history = _build_llm_history(request.history)
        case_context = _resolve_case_context(request.case_id)
        logger.info(
            "case_chat request received case_id=%s resolved_id=%s resolved_case_number=%s question=%s",
            request.case_id,
            case_context["id"],
            case_context["case_number"],
            request.question,
        )

        config = PORTAL_CONFIG[CASE_VIEW_PORTAL_ID]
        schema = _get_case_view_schema(config["tables"])
        preferred_views = _preferred_views_for_question(request.question)
        logger.info("case_chat preferred_views=%s", preferred_views)
        previous_mssql_schema = _schema_cache.get(config["db_type"])
        try:
            _schema_cache[config["db_type"]] = schema
            planned_tables, _ = plan_query(request.question, llm_history, CASE_VIEW_PORTAL_ID)
            planned_tables = list(dict.fromkeys(preferred_views + planned_tables + ["ViewCaseOverview"]))
            logger.info("case_chat planned_tables=%s", planned_tables)

            case_columns = _discover_case_columns(schema, planned_tables)
            if not case_columns:
                case_columns = _discover_case_columns(schema, CASE_VIEW_ALLOWLIST)
            if not case_columns:
                raise ValueError("Could not find case-scoped columns in the configured case views.")
            logger.info("case_chat discovered_case_columns=%s", case_columns)

            view_case_member_columns = []
            if "ViewCaseMember" in schema:
                view_case_member_columns = [
                    _extract_column_name(column) for column in schema["ViewCaseMember"]["columns"]
                ]
            logger.info("case_chat view_case_member_columns=%s", view_case_member_columns)

            if _is_member_category_count_question(request.question):
                direct_view = _find_case_member_category_view(schema)
                logger.info("case_chat branch=member_category direct_view=%s", direct_view)
            elif _is_member_gender_count_question(request.question):
                direct_view = _find_case_gender_view(schema)
                logger.info("case_chat branch=member_gender direct_view=%s", direct_view)
            elif _is_plan_question(request.question):
                direct_view = _find_case_plan_view(schema)
                logger.info("case_chat branch=plan direct_view=%s", direct_view)
            else:
                direct_view = None
                logger.info("case_chat branch=llm_only")

            if direct_view:
                view_name, case_column, direct_columns = direct_view
                if _is_member_category_count_question(request.question):
                    sql = _build_member_category_count_sql(case_context, view_name, case_column, direct_columns)
                elif _is_member_gender_count_question(request.question):
                    sql = _build_member_gender_count_sql(case_context, view_name, case_column, direct_columns)
                else:
                    sql = _build_case_plan_sql(case_context, view_name, case_column, direct_columns)
                planned_tables = list(dict.fromkeys([view_name] + planned_tables))
            else:
                scope_rules = _build_case_scope_rules(case_context, case_columns)
                sql = generate_sql(
                    request.question,
                    planned_tables,
                    llm_history,
                    CASE_VIEW_PORTAL_ID,
                    scope_rules=scope_rules,
                )
            logger.info("case_chat generated_sql=%s", sql)
        finally:
            if previous_mssql_schema is None:
                _schema_cache.pop(config["db_type"], None)
            else:
                _schema_cache[config["db_type"]] = previous_mssql_schema

        sql = validate_sql(sql)
        _ensure_sql_sources_are_allowed(sql)
        _ensure_sql_is_case_scoped(sql, case_context, case_columns)

        with config["engine"].connect() as conn:
            result = conn.execute(text(sql))
            rows = [dict(row._mapping) for row in result.fetchmany(200)]

        answer = "".join(
            stream_answer(
                f"{request.question} (Case ID: {case_context['id']}, CaseNumber: {case_context['case_number']})",
                sql,
                rows,
                llm_history,
                CASE_VIEW_PORTAL_ID,
                CASE_VIEW_PORTAL_ID,
            )
        )

        return CaseChatResponse(
            case_id=request.case_id,
            resolved_case_id=case_context["id"],
            resolved_case_number=case_context["case_number"],
            requested_portal=request.portal_id or CASE_VIEW_PORTAL_ID,
            target_portal=CASE_VIEW_PORTAL_ID,
            generated_sql=sql,
            planned_tables=planned_tables,
            row_count=len(rows),
            answer=answer,
            rows=rows[:100],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Case chat query failed: {str(exc)}")
