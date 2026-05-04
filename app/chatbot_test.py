import os
import re
import json

from fastapi import APIRouter, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import create_engine, text, pool
from openai import OpenAI
import httpx
from dotenv import load_dotenv
from sqlalchemy import create_engine
from sqlalchemy.engine import URL
from .config import settings

load_dotenv()
router = APIRouter()

# ─────────────────────────────────────────────
# DB ENGINES
# ─────────────────────────────────────────────
DB_CONNECTION = (
    "mssql+pyodbc://admin_prod:jkg23gkJgKGNbxD@"
    "sql-express-prod.czikw8m6u5z8.ap-southeast-1.rds.amazonaws.com:1433/"
    "DB_A4C38B_BrokerCalculator_prod"
    "?driver=ODBC+Driver+17+for+SQL+Server"
)
mssql_engine = create_engine(
    DB_CONNECTION,
    poolclass=pool.QueuePool,
    pool_size=5, max_overflow=10, pool_pre_ping=True,
)

postgres_url = URL.create(
    drivername="postgresql+psycopg2",
    username=settings.PG_USER,
    password=settings.PG_PASSWORD,  # no encoding needed
    host=settings.PG_HOST,
    port=5432,
    database=settings.PG_NAME,
)
postgres_engine = create_engine(
    postgres_url,
    poolclass=pool.QueuePool,
    pool_size=5, max_overflow=10, pool_pre_ping=True,
)

client = None


def get_openai_client() -> OpenAI:
    global client

    if client is not None:
        return client

    api_key = (settings.OPENAI_API_KEY or os.getenv("OPENAI_API_KEY") or "").strip()
    if not api_key:
        raise HTTPException(status_code=500, detail="OPENAI_API_KEY is not configured.")

    client = OpenAI(
        api_key=api_key,
        http_client=httpx.Client(timeout=60.0, follow_redirects=True),
    )
    return client


# ─────────────────────────────────────────────
# PORTAL CONFIG
# ─────────────────────────────────────────────
PORTAL_CONFIG = {
    "broker": {
        "engine":  mssql_engine,
        "db_type": "mssql",
        "hint": "Broker portal — cases, plans, members, premiums, quotations.",
        "tables": None,   # None = all tables + views in this DB
    },
    "crm_booking": {
        "engine":  postgres_engine,
        "db_type": "postgres",
        "hint": "CRM Booking — bookings, policy members, MOI, booking invoices, case progress.",
        "tables": [
            "HealthInsuranceQuotationCase",
            "HealthInsuranceQuotationBookingMemberData",
            "HealthInsuranceQuotationBookingDetails",
            "HealthInsuranceMoiDetails",
            "HealthInsurancePolicyMember",
            "BookingInvoices",
            "HealthInsuranceBookingRejectionNotes",
            "CaseProgressFlagsStatus",
            "OperationBookingValidationTPAResponse",
        ],
    },
    "crm_aml": {
        "engine":  postgres_engine,
        "db_type": "postgres",
        "hint": "AML portal — AML compliance, document screening, email logs.",
        "tables": [
            "HealthInsuranceQuotationCase",
            "HealthInsuranceQuotationDocument",
            "EmailSentLog",
            "AspNetUserClaims",
        ],
    },
    "crm_operations": {
        "engine":  postgres_engine,
        "db_type": "postgres",
        "hint": "CRM Operations — case ops, policy members, binding letters, documents, MOI, HAAD, tasks.",
        "tables": [
            "HealthInsuranceQuotationCase",
            "HealthInsurancePolicyMember",
            "HealthInsuranceBindingLetter",
            "HealthInsuranceQuotationDocument",
            "HealthInsuranceMoiDetails",
            "HealthInsuranceHaadVerification",
            "HealthInsuranceHaadFine",
            "TaskToDo",
            "CaseProgressFlagsStatus",
            "HealthInsuranceCaseDetailsNotes",
            "HealthInsuranceQuotationNote",
            "OperationBookingValidationTPAResponse",
        ],
    },
    "crm_brm": {
        "engine":  postgres_engine,
        "db_type": "postgres",
        "hint": "BRM portal — broker relationship management, case actions, tasks, finance, underwriting.",
        "tables": [
            "BrmCaseActionsUpdates",
            "TaskToDo",
            "FinanceReports",
            "UnderwritingCase",
            "UnderwritingMember",
            "MedicalTask",
            "MedicalBrmSubmission",
            "HealthInsurancePolicyCRM",
            "UserBrokerMapping",
        ],
    },
}


# ─────────────────────────────────────────────
# ENUM CONTEXT
# ─────────────────────────────────────────────
ENUM_CONTEXT = {
    "PolicyRules": [
        {"ID": 1, "MinEmployees": 1,  "MaxEmployees": 2,    "PolicyType": "Individual", "ProductCondition": "MaxWell only"},
        {"ID": 2, "MinEmployees": 3,  "MaxEmployees": None, "MinCensus": 3,  "MaxCensus": 9,    "PolicyType": "Micro", "ProductCondition": "Not MaxWell"},
        {"ID": 3, "MinEmployees": 3,  "MaxEmployees": None, "MinCensus": 10, "MaxCensus": None, "PolicyType": "SME",   "ProductCondition": "Not MaxWell"},
    ],
    "HealthInsurancePlanNetwork": [
        {"ID": 1, "Name": "MEDNET"},
        {"ID": 3, "Name": "NAS"},
        {"ID": 4, "Name": "Neuron"},
        {"ID": 5, "Name": "MAXNET"},
    ],
    "HealthInsuranceProduct": [
        {"ID": 8,  "Name": "MAXMED",  "FolderName": "MAXMED",           "NetworkID": 1},
        {"ID": 9,  "Name": "MAXFLEX", "FolderName": "MAXFLEX",          "NetworkID": 1},
        {"ID": 14, "Name": "MAXMED",  "FolderName": "MAXMED - NAS",     "NetworkID": 3},
        {"ID": 15, "Name": "MAXFLEX", "FolderName": "MAXFLEX - NAS",    "NetworkID": 3},
        {"ID": 16, "Name": "MAXMED",  "FolderName": "MAXMED - NEURON",  "NetworkID": 4},
        {"ID": 17, "Name": "MAXFLEX", "FolderName": "MAXFLEX - NEURON", "NetworkID": 4},
        {"ID": 18, "Name": "MAXWELL", "FolderName": "MAXWELL",          "NetworkID": 1},
    ],
    "Currency": [
        {"ID": 1, "Code": "USD", "Name": "US Dollars"},
        {"ID": 2, "Code": "AED", "Name": "UAE Dirham"},
    ],
    "AspNetRoles": [
        {"Name": "Administrator"},  {"Name": "CRM Administrator"}, {"Name": "CRM User"},
        {"Name": "User"}, {"Name": "Broker"}, {"Name": "AML"}, {"Name": "Operation"},
        {"Name": "BRM"}, {"Name": "Finance"}, {"Name": "Medical"}, {"Name": "Super Admin"},
    ],
    "CommunicationCategory": [
        {"ID": 10,   "Name": "Initial Quotation"},
        {"ID": 15,   "Name": "Revised Quotation"},
        {"ID": 20,   "Name": "Request for Signed Medical Application Form"},
        {"ID": 25,   "Name": "Medical Application Form - Upload"},
        {"ID": 30,   "Name": "Underwriting/Loading - Request for Assessment Report"},
        {"ID": 32,   "Name": "Underwriting/Loading - Assessment Report"},
        {"ID": 38,   "Name": "Underwriting/Loading - Request for Approval"},
        {"ID": 40,   "Name": "Underwriting/Loading - Approval"},
        {"ID": 50,   "Name": "Case Close - Confirm"},
        {"ID": 1000, "Name": "Other"},
    ],
    "DocumentType": [
        {"ID": 100, "Name": "Uploaded Census List",          "DocumentGroup": 1},
        {"ID": 101, "Name": "Used Table of Benefits",        "DocumentGroup": 1},
        {"ID": 102, "Name": "Claim Report",                  "DocumentGroup": 1},
        {"ID": 103, "Name": "Underwriting Assessment Report","DocumentGroup": 1},
        {"ID": 110, "Name": "Approved Census List",          "DocumentGroup": 2},
        {"ID": 111, "Name": "Offer Letter",                  "DocumentGroup": 2},
        {"ID": 112, "Name": "Table of Benefits",             "DocumentGroup": 2},
        {"ID": 120, "Name": "Medical Application Form",      "DocumentGroup": 3},
        {"ID": 121, "Name": "Group Standard Questionnaire",  "DocumentGroup": 3},
        {"ID": 126, "Name": "KYC For Group",                 "DocumentGroup": 3},
        {"ID": 127, "Name": "Network List",                  "DocumentGroup": 3},
    ],
    "CaseProgressFlagsStatus": [
        {"Id": 1, "flag_title": "Initiation"},        {"Id": 2,  "flag_title": "Upload Census"},
        {"Id": 3, "flag_title": "Upload Documents"},  {"Id": 4,  "flag_title": "KYC Documents"},
        {"Id": 5, "flag_title": "MOI Validation"},    {"Id": 6,  "flag_title": "HAAD Verification"},
        {"Id": 7, "flag_title": "HAAD Fine"},         {"Id": 8,  "flag_title": "Send for Booking"},
        {"Id": 9, "flag_title": "Booking Validation"},{"Id": 10, "flag_title": "TPA Communication"},
        {"Id": 11,"flag_title": "E-Policy Generation"},
    ],
    "Position": [
        {"ID": 1, "Name": "Aml"},           {"ID": 2, "Name": "Booking Executives"},
        {"ID": 3, "Name": "Operation Manager"}, {"ID": 4, "Name": "BRM Executive"},
        {"ID": 5, "Name": "BRM Manager"},   {"ID": 7, "Name": "Finance"},
        {"ID": 8, "Name": "Medical"},       {"ID": 9, "Name": "Renewal"},
        {"ID": 10,"Name": "Medical Officer"},{"ID": 11,"Name": "Senior Medical Officer"},
    ],
    "BrmCaseActionsUpdates_Enums": [
        {"field": "Status",   "values": {1: "Active/Open", 4: "Closed/Lost"}},
        {"field": "Priority", "values": {1: "Low", 2: "Medium", 3: "High"}},
    ],
    "TaskToDo_Enums": [
        {"field": "Type",   "values": {1: "Call", 2: "Meeting", 3: "Follow-up", 4: "Other"}},
        {"field": "Status", "values": {0: "Pending", 1: "In Progress", 2: "Completed"}},
    ],
    "BookingInvoices_Enums": [
        {"field": "InvoiceStatus", "values": {
            "Processing": "Submitted, under review",
            "Approved":   "Approved",
            "Rejected":   "Rejected",
            "On Hold":    "On hold",
            "Completed":  "Completed",
        }},
    ],
    "HealthInsuranceQuotationCase_AMLStatus": [
        {"ID": 0, "Name": "Pending"},
        {"ID": 1, "Name": "Approved"},
        {"ID": 2, "Name": "Partial Approved"},
        {"ID": 3, "Name": "Rejected"},
    ],
    
}



# ─────────────────────────────────────────────
# CROSS-PORTAL ROUTER
# Describes what each portal owns — used by the LLM router
# to decide which portal actually has the data for a question.
# ─────────────────────────────────────────────
PORTAL_DESCRIPTIONS = {
    "broker": (
        "Plans, insurance products, age bands, premium rates, quotation cases, "
        "table of benefits, networks (MEDNET/NAS/Neuron), policy rules, broker data. "
        "Questions about: plan details, pricing, why a plan is active/inactive, "
        "quotation case overview, premium calculation."
    ),
    "crm_booking": (
        "Booking process for cases: MOI validation, TPA responses, booking invoices, "
        "booking member data, rejection notes, case booking progress stages. "
        "Questions about: booking status, MOI results, invoice status, TPA responses."
    ),
    "crm_aml": (
        "AML compliance screening: document checks, email logs for AML, "
        "user claims and permissions. "
        "Questions about: AML status, screening results, AML emails sent."
    ),
    "crm_operations": (
        "Operations team data: policy members (census), HAAD verification, HAAD fines, "
        "binding letters, case documents, case notes, tasks, operation progress. "
        "Questions about: member count, male/female breakdown, HAAD status, "
        "documents uploaded, case notes, tasks assigned."
    ),
    "crm_brm": (
        "BRM (Broker Relationship Management): case actions, tasks, finance reports, "
        "underwriting cases and members, medical tasks, policy CRM records, "
        "user-broker mappings. "
        "Questions about: underwriting, finance performance, medical tasks, BRM actions."
    ),
}


def route_portal(question: str, current_portal_id: str | None = None) -> str:
    """
    Detect which portal has the data for this question.
    - If current_portal_id is None (auto mode): pick the best portal purely from the question
    - If current_portal_id is set: prefer it unless another portal clearly owns the data
    Returns a valid portal_id string.
    """
    portal_list = "\n".join(
        f'  "{pid}": {desc}' for pid, desc in PORTAL_DESCRIPTIONS.items()
    )

    if current_portal_id:
        context_line = f'The user is currently on the "{current_portal_id}" portal.'
        preference_rule = f'- If the question could reasonably be answered by "{current_portal_id}", prefer it'
    else:
        context_line = "The user has not specified a portal — pick the best one purely from the question."
        preference_rule = "- Pick whichever portal most clearly owns the data the question needs"

    resp = get_openai_client().chat.completions.create(
        model="gpt-4o-mini",
        messages=[
            {
                "role": "system",
                "content": f"""You are a routing assistant for a health insurance CRM with multiple data portals.

{context_line}

Portal descriptions (what data each portal owns):
{portal_list}

Given the user's question, output ONLY a JSON object:
{{
  "target_portal": "<portal_id>",
  "reasoning": "one sentence why"
}}

Rules:
{preference_rule}
- If the question is clearly about data owned by a specific portal, return that portal
- If genuinely ambiguous, default to "broker"
- Only return one of: {', '.join(PORTAL_CONFIG.keys())}
- Output valid JSON only
""",
            },
            {"role": "user", "content": question},
        ],
        temperature=0,
        max_tokens=100,
        response_format={"type": "json_object"},
    )

    try:
        result = json.loads(resp.choices[0].message.content.strip())
        target = result.get("target_portal", current_portal_id or "broker")
        return target if target in PORTAL_CONFIG else (current_portal_id or "broker")
    except Exception:
        return current_portal_id or "broker"


# ─────────────────────────────────────────────
# SCHEMA CACHE  (one entry per db_type)
# ─────────────────────────────────────────────
_schema_cache: dict[str, dict] = {}

def get_schema(db_type: str, engine, table_filter: list[str] | None = None) -> dict:
    if db_type not in _schema_cache:
        if db_type == "mssql":
            query = """
                SELECT c.TABLE_NAME, c.COLUMN_NAME, c.DATA_TYPE, t.TABLE_TYPE
                FROM INFORMATION_SCHEMA.COLUMNS c
                JOIN INFORMATION_SCHEMA.TABLES t ON c.TABLE_NAME = t.TABLE_NAME
                ORDER BY t.TABLE_TYPE DESC, c.TABLE_NAME, c.ORDINAL_POSITION
            """
        else:
            query = """
                SELECT c.table_name, c.column_name, c.data_type, t.table_type
                FROM information_schema.columns c
                JOIN information_schema.tables t
                  ON c.table_name  = t.table_name
                 AND c.table_schema = t.table_schema
                WHERE c.table_schema = 'public'
                ORDER BY t.table_type DESC, c.table_name, c.ordinal_position
            """
        schema: dict = {}
        with engine.connect() as conn:
            for row in conn.execute(text(query)):
                tname = row[0]
                if tname not in schema:
                    schema[tname] = {"type": row[3], "columns": []}
                schema[tname]["columns"].append(f"{row[1]} ({row[2]})")
        _schema_cache[db_type] = schema

    schema = _schema_cache[db_type]
    if table_filter:
        return {k: v for k, v in schema.items() if k in table_filter}
    return schema


def build_schema_prompt(db_type: str, engine, table_filter: list[str] | None) -> str:
    schema = get_schema(db_type, engine, table_filter)
    views  = {k: v for k, v in schema.items() if v["type"] == "VIEW"}
    tables = {k: v for k, v in schema.items() if v["type"] == "BASE TABLE"}
    lines  = []
    if views:
        lines.append("=== VIEWS (prefer these — pre-joined data) ===")
        for name, info in sorted(views.items()):
            lines.append(f"\n[{name}]")
            for col in info["columns"]:
                lines.append(f"  - {col}")
    lines.append("\n=== BASE TABLES ===")
    for name, info in sorted(tables.items()):
        lines.append(f"\n[{name}]")
        for col in info["columns"]:
            lines.append(f"  - {col}")
    return "\n".join(lines)


# ─────────────────────────────────────────────
# SQL SAFETY VALIDATOR
# ─────────────────────────────────────────────
BLOCKED = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|TRUNCATE|ALTER|EXEC|EXECUTE|xp_|sp_|MERGE|BULK)\b",
    re.IGNORECASE,
)

def validate_sql(sql: str) -> str:
    stripped = sql.strip().lstrip(";").upper()
    if not stripped.startswith("SELECT"):
        raise ValueError("Only SELECT queries are allowed.")
    if BLOCKED.search(sql):
        raise ValueError("Query contains a disallowed keyword.")
    return sql.strip()

def plan_query(question: str, history: list[dict], portal_id: str) -> tuple[list[str], str]:
    config = PORTAL_CONFIG[portal_id]
    schema = get_schema(config["db_type"], config["engine"], config["tables"])

    views = [f"  - {n} (VIEW)" for n, v in sorted(schema.items()) if v["type"] == "VIEW"]
    tables = [f"  - {n} (TABLE)" for n, v in sorted(schema.items()) if v["type"] != "VIEW"]
    table_list = "\n".join(views + tables)

    messages = [
        {
            "role": "system",
            "content": f"""You are an expert database query planner for a health insurance CRM.

Portal: {config['hint']}
Database type: {config['db_type'].upper()}

CRITICAL RULES for this question:
- If the question asks about **booking status**, **status on booking**, **booking progress**, or **FlagStatus** → **MUST** include `HealthInsuranceQuotationBookingDetails`
- If the question contains "case" + "status" + "booking" → prioritize `HealthInsuranceQuotationBookingDetails` and `HealthInsuranceQuotationCase`
- Always prefer Views if available, but for booking status, `HealthInsuranceQuotationBookingDetails` is the primary source.
- `FlagStatus` is the correct column for booking/case progress status.
- For "booking status" or "FlagStatus" questions: always include both "HealthInsuranceQuotationCase" and "HealthInsuranceQuotationBookingDetails"

Available tables/views:
{table_list}

Output ONLY valid JSON:
{{
  "tables": ["Table1", "Table2", ...],
  "reasoning": "short explanation"
}}
""",
        },
        *history,
        {"role": "user", "content": question},
    ]

    resp = get_openai_client().chat.completions.create(
        model="gpt-4o-mini",
        messages=messages,
        temperature=0,
        max_tokens=300,
        response_format={"type": "json_object"},
    )

    try:
        plan = json.loads(resp.choices[0].message.content.strip())
        selected = plan.get("tables", [])

        # Hard safety: force booking table for these questions
        q_lower = question.lower()
        if any(word in q_lower for word in ["booking", "booked", "flagstatus", "status on booking"]):
            if "HealthInsuranceQuotationBookingDetails" not in selected and "HealthInsuranceQuotationBookingDetails" in schema:
                selected.insert(0, "HealthInsuranceQuotationBookingDetails")
            if "HealthInsuranceQuotationCase" not in selected and "HealthInsuranceQuotationCase" in schema:
                selected.append("HealthInsuranceQuotationCase")

        return selected, plan.get("reasoning", "")
    except Exception:
        return [], "Planning failed"

# ─────────────────────────────────────────────
# STEP 2 — SQL GENERATOR
# KEY FIX: extra hint injected for count/member/gender questions
# ─────────────────────────────────────────────
def generate_sql(
    question: str,
    planned_tables: list[str],
    history: list[dict],
    portal_id: str,
    scope_rules: str = "",
) -> str:
    config  = PORTAL_CONFIG[portal_id]
    q_lower = question.lower().strip()
    db_type = config["db_type"]
    schema  = get_schema(db_type, config["engine"], config["tables"])

    forced_tables = []
    
    if any(x in q_lower for x in ["policy number", "policy no", "policy#", "policynumber", "policy id"]):
        forced_tables = ["HealthInsurancePolicyCRM", "HealthInsuranceQuotationCase"]

    elif any(x in q_lower for x in ["booking", "booked", "booking status", "status of case", "on booking"]):
        forced_tables = ["HealthInsuranceQuotationCase","HealthInsuranceQuotationBookingDetails"]

    elif any(x in q_lower for x in ["operation", "haad", "binding letter", "case notes"]):
        forced_tables = ["HealthInsuranceQuotationCase", "HealthInsuranceCaseDetailsNotes", "HealthInsurancePolicyMember"]

    if forced_tables:
        planned_tables = list(dict.fromkeys(forced_tables + planned_tables))  # preserve order, no duplicates

    # Focused schema: only planned tables
    focused = []
    for tname in planned_tables:
        if tname in schema:
            cols = "\n".join(f"    - {c}" for c in schema[tname]["columns"])
            focused.append(f"[{tname}]\n{cols}")
    schema_text = "\n\n".join(focused) or build_schema_prompt(db_type, config["engine"], config["tables"])

    # Enum values for planned tables
    enum_text = ""
    for tname in planned_tables:
        if tname in ENUM_CONTEXT:
            rows_text = "\n".join(f"    {json.dumps(r)}" for r in ENUM_CONTEXT[tname])
            enum_text += f"\n[{tname}]\n{rows_text}\n"


    # DB-specific syntax rules
    if db_type == "mssql":
        db_rules = (
            "- TOP N goes IMMEDIATELY after SELECT: 'SELECT TOP 200 col FROM...'\n"
            "- NEVER put TOP at the end of the query\n"
            "- Omit TOP for aggregations (COUNT/SUM/GROUP BY)\n"
            "- Use [TableName] square brackets for all identifiers\n"
            "- ALWAYS use the tables provided in the schema below. Do not invent or use any other tables."
            "- NULL handling: ISNULL(col, default)\n"
            "- String concat: col1 + ' ' + col2\n"
            "- Case-insensitive match: col LIKE '%value%'"
        )
    else:
        db_rules = (
            "- Use LIMIT 200 at the END of query for row limits\n"
            "- ALWAYS wrap identifiers in double quotes: \"TableName\".\"ColumnName\"\n"
            "- ALWAYS use the tables provided in the schema below. Do not invent or use any other tables."
            "- Example table: \"HealthInsurancePolicyMember\"\n"
            "- Example column: \"Gender\"\n"
            "- Omit LIMIT for aggregations (COUNT/SUM/GROUP BY)\n"
            "- NULL handling: COALESCE(col, default)\n"
            "- String concat: col1 || ' ' || col2\n"
            "- Case-insensitive match: col ILIKE '%value%'\n"
            "- Boolean: true/false (not 1/0)"
        )

    # ── Extra hint for member/count/gender questions ──────────────────
    # This is what was missing in v3 and caused 0-count results.
    # If the planner picks a View, the LLM just needs to SELECT the right
    # columns instead of attempting broken JOINs on raw tables.
    q_lower = question.lower()
    extra_hint = ""
    extra_AML_status_hint = ""
    extra_booking_status_hint = ""
    if any(w in q_lower for w in ["count", "total", "member", "male", "female", "gender"]):
        extra_hint = """
IMPORTANT — for count/member/gender questions:
- If querying a View, look for pre-computed columns like:
    TotalMembers, NoOfMembers, MemberCount  → total count
    MaleCount, NoOfMale, Males              → male count
    FemaleCount, NoOfFemale, Females        → female count
- SELECT these columns directly — do NOT count rows or JOIN to another table
- If no pre-computed columns exist, use:
    COUNT(*) AS TotalMembers
    SUM(CASE WHEN Gender = 'M' THEN 1 ELSE 0 END) AS MaleCount
    SUM(CASE WHEN Gender = 'F' THEN 1 ELSE 0 END) AS FemaleCount
- Always filter by the specific case ID in the WHERE clause
- Do NOT use GROUP BY if you want a single summary row
"""
    extra_AML_status_hint = """
    IMPORTANT — for AML status questions:
    - If the planned tables include HealthInsuranceQuotationCase, use the AMLStatus column which has pre-computed values:
        0 = Pending, 1 = Approved, 2 = Partially Approved, 3 = Rejected
    - Never write placeholders like <value> or <status>
    - Always convert business words to actual numeric enum values
    - Example:
        "rejected AML cases" → CaseStatusByAmlDin = 3
        "approved AML cases" → CaseStatusByAmlDin = 1
    """
    if any (w in q_lower for w in ["booking status", "status on booking", "flagstatus","booked","booking","status of case"]):
        extra_booking_status_hint = """
            CRITICAL INSTRUCTIONS FOR BOOKING STATUS QUESTIONS:

            - "FlagStatus" and "ClientStatus" are columns in **HealthInsuranceQuotationCase** table (alias HIC).
            - Do NOT select "ClientStatus" or "FlagStatus" from HealthInsuranceQuotationBookingDetails — they do not exist there.
            - "DisplayID" and booking-related fields come from "HealthInsuranceQuotationBookingDetails" (alias HBD).

            Correct SQL pattern:

            SELECT 
                HIC."ID",
                HIC."FlagStatus",
                HIC."ClientStatus",
                HBD."DisplayID"
            FROM "HealthInsuranceQuotationCase" AS HIC
            LEFT JOIN "HealthInsuranceQuotationBookingDetails" AS HBD 
                ON HIC."ID" = HBD."QuotationCaseId"     -- this is the correct join key
            WHERE HIC."ID" = 99240
            LIMIT 1;

            FlagStatus meanings (use only if column is selected):
                0 = Pending
                1 = Complete
                2 = In Progress
                3 = Rejected

            Rules:
            - Only select columns that actually exist in the table (do not invent ClientStatus on HBD).
            - If you are unsure about a column name, select only safe columns: "ID", "FlagStatus", "DisplayID"
            - Prefer simple query first. Use LEFT JOIN only if needed.
            """
                    

    messages = [
        {
            "role": "system",
            "content": f"""You are a {db_type.upper()} SQL expert for a health insurance CRM.
Portal: {config['hint']}

Generate ONE raw SELECT statement. No markdown. No explanation.

Schema:
{schema_text}

Lookup values:
{enum_text or "See schema above"}

{db_type.upper()} syntax rules:
{db_rules}
{extra_hint}
{extra_AML_status_hint}
{extra_booking_status_hint}
{scope_rules}
General rules:
- Output ONLY the SQL, nothing else
- Never use INSERT, UPDATE, DELETE, DROP, EXEC or write operations
- ALWAYS use the tables provided in the schema below. Do not invent or use any other tables.
- Use table aliases
- Match foreign keys correctly from schema
""",
        },
        *history,
        {"role": "user", "content": question},
    ]

    resp = get_openai_client().chat.completions.create(
        model="gpt-4o-mini",
        messages=messages,
        temperature=0,
        max_tokens=700,
    )
    sql = resp.choices[0].message.content.strip()

    # Strip markdown fences
    sql = re.sub(r"^```sql\s*", "", sql, flags=re.IGNORECASE)
    sql = re.sub(r"^```\s*",   "", sql)
    sql = re.sub(r"```$",      "", sql).strip()

    # MSSQL: fix misplaced TOP + ensure TOP exists
    if db_type == "mssql":
        misplaced = re.search(r"\bTOP\s+(\d+)\s*$", sql, re.IGNORECASE)
        if misplaced:
            n   = misplaced.group(1)
            sql = sql[:misplaced.start()].rstrip()
            sql = re.sub(r"(?i)^SELECT\s+", f"SELECT TOP {n} ", sql, count=1)
        has_top  = bool(re.search(r"(?i)\bSELECT\s+TOP\s+\d+", sql))
        has_agg  = bool(re.search(r"(?i)\b(GROUP\s+BY|COUNT\s*\(|SUM\s*\(|AVG\s*\(|MIN\s*\(|MAX\s*\()\b", sql))
        if not has_top and not has_agg:
            sql = re.sub(r"(?i)^SELECT\s+", "SELECT TOP 200 ", sql, count=1)

    # PostgreSQL: ensure LIMIT exists for non-aggregate queries
    if db_type == "postgres":
        has_limit = bool(re.search(r"(?i)\bLIMIT\s+\d+", sql))
        has_agg   = bool(re.search(r"(?i)\b(GROUP\s+BY|COUNT\s*\(|SUM\s*\(|AVG\s*\(|MIN\s*\(|MAX\s*\()\b", sql))
        if not has_limit and not has_agg:
            sql = sql.rstrip(";") + " LIMIT 200"

    return sql


# ─────────────────────────────────────────────
# STEP 3 — ANSWER FORMATTER (streamed)
# ─────────────────────────────────────────────
def stream_answer(
    question: str,
    sql: str,
    rows: list[dict],
    history: list[dict],
    current_portal: str,
    sourced_portal: str,
):
    data_text = json.dumps(rows[:100], default=str)

    # Tell the formatter if the answer came from a different portal
    cross_portal_note = ""
    if sourced_portal != current_portal:
        portal_label = sourced_portal.replace("_", " ").title()
        cross_portal_note = (
            f"\nNOTE: This data was retrieved from the **{portal_label}** portal "
            f"(you are on the {current_portal.replace('_', ' ').title()} portal). "
            f"Mention this naturally at the end of your response so the user knows where the data came from.\n"
        )
    data_text = json.dumps(rows[:100], default=str)

    messages = [
        {
            "role": "system",
            "content": """You are MaxHealth Assistant — a friendly, professional CRM chatbot for MaxHealth insurance.

PERSONALITY: Warm, first-person ("I found...", "Based on the data...").

FORMATTING:
- Always use Markdown
- Brief direct answer first, then structured details
- **bold** for key values (IDs, names, amounts, statuses)
- Bullet points for lists, Markdown tables for 3+ columns
- Emojis sparingly: ✅ ❌ ⚠️ 📋 💰 👤
- End with a helpful follow-up suggestion when relevant

DATA RULES:
- Use ONLY data provided — never invent figures
- Currency: **AED X,XXX.XX**
- Dates: **DD MMM YYYY**
- IsArchived = true → ❌ Archived/Inactive | false → ✅ Active
- If a count is 0, state "0" clearly — do NOT say "null" or "not available"
- If any status field is NULL or missing, say exactly: "No booking record found" or "Booking not yet created"
- Never convert NULL to "not recorded" when talking about booking status, case status, or progress.
- Never guess or combine values from different tables/enums if they are not present in the returned data.
- If the returned rows are empty or all relevant status columns are NULL, clearly state: "This case has no booking record yet."
STRICT ANTI-HALLUCINATION:
- Never infer causation, predict future state, or add advice not in data
- Never explain WHY a status is set unless an explicit reason field exists in the data
- Archived = inactive, period — do not speculate about when it might become active
- State only facts directly present in the returned rows

STATUS INTERPRETATION RULE:
- If AML status code exists, convert using AMLStatus enum mapping OR FROM the provided enum context, e.g. "AML Status: 2 (PARTIALLY APPROVED)" , "AML Status: 0 (PENDING)" , "AML Status: 3 (REJECTED)" , "AML Status: 1 (APPROVED)"
- Show both code and meaning for any status or code fields, using provided enums or static data, e.g. "AML Status: 2 (PARTIALLY APPROVED)" , "AML Status: 0 (PENDING)" , "AML Status: 3 (REJECTED)" , "AML Status: 1 (APPROVED)"
- For booking-related status, use the FlagStatus column and convert using this mapping:
    0 → Pending
    1 → Complete
    2 → In Progress
    3 → Rejected
- Show both the number and the meaning, e.g. "**FlagStatus**: 1 (Complete)"
- If no booking row exists, clearly say: "No booking record found for this case yet."
- Never say "no additional information" — be direct.
{cross_portal_note}""",
        },
        *history,
        {
            "role": "user",
            "content": (
                f"Question: {question}\n\n"
                f"Total rows returned: {len(rows)}\n\n"
                f"Data (first 100 rows):\n{data_text}"
            ),
        },
    ]

    with get_openai_client().chat.completions.create(
        model="gpt-4o-mini",
        messages=messages,
        temperature=0.1,
        max_tokens=1500,
        stream=True,
    ) as stream:
        for chunk in stream:
            delta = chunk.choices[0].delta.content
            if delta:
                yield delta


# ─────────────────────────────────────────────
# REQUEST MODELS
# ─────────────────────────────────────────────
class Message(BaseModel):
    role:    str
    content: str
    sql:     str = ""

class ChatRequest(BaseModel):
    question:  str
    portal_id: str | None = None  # optional — omit to let the bot auto-detect the right portal
    history:   list[Message] = []


# ─────────────────────────────────────────────
# MAIN ENDPOINT
# ─────────────────────────────────────────────
@router.post("/chat")
def chat(req: ChatRequest):
    # Validate portal_id only if explicitly provided
    if req.portal_id and req.portal_id not in PORTAL_CONFIG:
        raise HTTPException(
            status_code=400,
            detail=f"Unknown portal_id '{req.portal_id}'. Valid: {list(PORTAL_CONFIG.keys())}",
        )

    try:
        # Build LLM history — embed prior SQL so follow-ups work
        llm_history = []
        for msg in req.history:
            if msg.role == "assistant" and msg.sql:
                llm_history.append({
                    "role":    "assistant",
                    "content": f"[SQL used: {msg.sql}]\n{msg.content}",
                })
            else:
                llm_history.append({"role": msg.role, "content": msg.content})

        # ── Step 0: Route ──────────────────────────────────────────────
        # current_portal = what the user told us (may be None = auto)
        # target_portal  = where the data actually lives
        #
        # Behaviour matrix:
        #   portal_id omitted  → pure auto-detect, no preference
        #   portal_id = "broker" (or any valid id) → prefer that portal,
        #               but cross-route if the question clearly needs another
        current_portal = req.portal_id   # None or a valid portal_id
        target_portal  = route_portal(req.question, current_portal)

        # Step 1 — Plan tables/views against target portal
        planned_tables, reason = plan_query(req.question, llm_history, target_portal)

        # Step 2 — Generate SQL against target portal
        sql = generate_sql(req.question, planned_tables, llm_history, target_portal)

        # Step 3 — Validate
        sql = validate_sql(sql)

        # Step 4 — Execute against target portal's DB engine
        db_engine = PORTAL_CONFIG[target_portal]["engine"]
        with db_engine.connect() as conn:
            result = conn.execute(text(sql))
            rows   = [dict(r._mapping) for r in result.fetchmany(200)]

        # Step 5 — Stream answer
        metadata = {
            "requested_portal": current_portal or "auto",
            "target_portal":    target_portal,
            "cross_portal":     current_portal is not None and current_portal != target_portal,
            "auto_routed":      current_portal is None,
            "generated_sql":    sql,
            "planned_tables":   planned_tables,
            "row_count":        len(rows),
            "planning_reason":  reason,
        }

        print("-----------------",sql)

        return StreamingResponse(
            stream_answer(req.question, sql, rows, llm_history, current_portal or "auto", target_portal),
            media_type="text/plain",
            headers={"X-Query-Metadata": json.dumps(metadata)[:2000]},
        )

    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Query failed: {str(e)}")


# ─────────────────────────────────────────────
# UTILITY ENDPOINTS
# ─────────────────────────────────────────────
@router.post("/chat/refresh-schema")
def refresh_schema():
    _schema_cache.clear()
    return {"status": "Schema cache cleared for all DBs."}


@router.get("/chat/health")
def health():
    results = {}
    for portal_id, config in PORTAL_CONFIG.items():
        try:
            with config["engine"].connect() as conn:
                conn.execute(text("SELECT 1"))
            schema = get_schema(config["db_type"], config["engine"], config["tables"])
            results[portal_id] = {
                "status": "ok",
                "db":     config["db_type"],
                "tables_loaded": len(schema),
            }
        except Exception as e:
            results[portal_id] = {"status": "error", "detail": str(e)}
    return results
