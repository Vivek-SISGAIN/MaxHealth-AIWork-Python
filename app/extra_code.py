# """
# MaxHealth CRM Chatbot API  —  v2
# Fixes:
#   1. Full schema context (all tables + views, not just Views)
#   2. Enum/lookup values injected into system prompt so LLM knows real values
#   3. Two-step pipeline: query planner → SQL generator → answer formatter
#   4. Conversation history carries generated SQL so follow-ups work correctly
#   5. Hard SQL validation before any DB call
# """

# import os
# import re
# import json
# from functools import lru_cache

# from fastapi import APIRouter, HTTPException
# from fastapi.responses import StreamingResponse
# from pydantic import BaseModel
# from sqlalchemy import create_engine, text, pool
# from openai import OpenAI
# from dotenv import load_dotenv

# load_dotenv()
# router = APIRouter()
# DB_CONNECTION = os.environ["MSSQL_CONNECTION_STRING"]
# print("------------------", DB_CONNECTION)
# # ─────────────────────────────────────────────
# # DB ENGINE  (pooled, not reconnected per request)
# # ─────────────────────────────────────────────
# engine = create_engine(
#     DB_CONNECTION,
#     poolclass=pool.QueuePool,
#     pool_size=5,
#     max_overflow=10,
#     pool_pre_ping=True,
# )

# client = OpenAI(api_key=os.environ["OPENAI_API_KEY"])

# # ENUM_CONTEXT = {
# #     "PolicyRules": [
# #         {"ID": 1, "MinEmployees": 1, "MaxEmployees": 2,  "PolicyType": "Individual", "ProductCondition": "MaxWell only"},
# #         {"ID": 2, "MinEmployees": 3, "MaxEmployees": None, "MinCensus": 3,  "MaxCensus": 9,  "PolicyType": "Micro",      "ProductCondition": "Not MaxWell"},
# #         {"ID": 3, "MinEmployees": 3, "MaxEmployees": None, "MinCensus": 10, "MaxCensus": None, "PolicyType": "SME",       "ProductCondition": "Not MaxWell"},
# #     ],
# #     "HealthInsurancePlanNetwork": [
# #         {"ID": 1, "Name": "MEDNET",         "Code": "MEDNET",         "IsArchived": False},
# #         {"ID": 2, "Name": "MSH International","Code": "MSH International","IsArchived": True},
# #         {"ID": 3, "Name": "NAS",             "Code": "NAS",            "IsArchived": False},
# #         {"ID": 4, "Name": "Neuron",          "Code": "Neuron",         "IsArchived": False},
# #         {"ID": 5, "Name": "MAXNET",          "Code": "MAXNET",         "IsArchived": False},
# #     ],
# #     "HealthInsuranceProduct": [
# #         {"ID": 8,  "Name": "MAXMED",   "FolderName": "MAXMED",         "NetworkID": 1, "IsArchived": False},
# #         {"ID": 9,  "Name": "MAXFLEX",  "FolderName": "MAXFLEX",        "NetworkID": 1, "IsArchived": False},
# #         {"ID": 14, "Name": "MAXMED",   "FolderName": "MAXMED - NAS",   "NetworkID": 3, "IsArchived": False},
# #         {"ID": 15, "Name": "MAXFLEX",  "FolderName": "MAXFLEX - NAS",  "NetworkID": 3, "IsArchived": False},
# #         {"ID": 16, "Name": "MAXMED",   "FolderName": "MAXMED - NEURON","NetworkID": 4, "IsArchived": False},
# #         {"ID": 17, "Name": "MAXFLEX",  "FolderName": "MAXFLEX - NEURON","NetworkID": 4, "IsArchived": False},
# #         {"ID": 18, "Name": "MAXWELL",  "FolderName": "MAXWELL",        "NetworkID": 1, "IsArchived": False},
# #     ],
# #     "AspNetRoles": [
# #         {"Name": "Administrator"}, {"Name": "CRM Administrator"},
# #         {"Name": "CRM User"}, {"Name": "User"}, {"Name": "Broker"}, {"Name": "Tester"},
# #     ],
# #     "AgeGroupMaster": [
# #         {"ID": 1, "Name": "Default Age Band For DHA", "PlanCategory": 1, "IsDefault": True},
# #         {"ID": 2, "Name": "Default Age Band For DOH", "PlanCategory": 2, "IsDefault": True},
# #         {"ID": 19, "Name": "MAXWELL",                 "PlanCategory": 1, "IsDefault": False},
# #         {"ID": 20, "Name": "MaxWell - Global Elite",  "PlanCategory": 1, "IsDefault": False},
# #     ],
# #     "Industries": [
# #         {"ID": 1,  "Name": "Schools and Educational Institutes",   "IsDeflationRequired": False},
# #         {"ID": 2,  "Name": "Medical Provider",                     "IsDeflationRequired": False},
# #         {"ID": 8,  "Name": "Construction/Contracting",             "IsDeflationRequired": False},
# #         {"ID": 18, "Name": "Commerce and Trading",                 "IsDeflationRequired": True},
# #         {"ID": 19, "Name": "Hotels",                               "IsDeflationRequired": True},
# #         {"ID": 20, "Name": "Bank",                                 "IsDeflationRequired": True},
# #     ],
# #     "CommunicationCategory": [
# #         {"ID": 10,   "Name": "Initial Quotation"},
# #         {"ID": 15,   "Name": "Revised Quotation"},
# #         {"ID": 20,   "Name": "Request for Signed Medical Application Form"},
# #         {"ID": 25,   "Name": "Medical Application Form - Upload"},
# #         {"ID": 30,   "Name": "Underwriting/Loading - Request for Assessment Report"},
# #         {"ID": 32,   "Name": "Underwriting/Loading - Assessment Report"},
# #         {"ID": 38,   "Name": "Underwriting/Loading - Request for Approval"},
# #         {"ID": 40,   "Name": "Underwriting/Loading - Approval"},
# #         {"ID": 50,   "Name": "Case Close - Confirm"},
# #         {"ID": 1000, "Name": "Other"},
# #     ],
# #     "Currency": [
# #         {"ID": 1, "Code": "USD", "Name": "US Dollars"},
# #         {"ID": 2, "Code": "AED", "Name": "UAE Dirham"},
# #     ],
# #     "DocumentType": [
# #         {"ID": 100, "Name": "Uploaded Census List",    "DocumentGroup": 1},
# #         {"ID": 101, "Name": "Used Table of Benefits",  "DocumentGroup": 1},
# #         {"ID": 110, "Name": "Approved Census List",    "DocumentGroup": 2},
# #         {"ID": 111, "Name": "Offer Letter",            "DocumentGroup": 2},
# #         {"ID": 112, "Name": "Table of Benefits",       "DocumentGroup": 2},
# #         {"ID": 120, "Name": "Medical Application Form","DocumentGroup": 3},
# #         {"ID": 121, "Name": "Group Standard Questionnaire","DocumentGroup": 3},
# #     ],
# # }

# ENUM_CONTEXT = {
#     # ── SHARED (same in both MSSQL and PostgreSQL) ──────────────────
#     "PolicyRules": [
#         {"ID": 1, "MinEmployees": 1,  "MaxEmployees": 2,    "PolicyType": "Individual", "ProductCondition": "MaxWell only"},
#         {"ID": 2, "MinEmployees": 3,  "MaxEmployees": None, "MinCensus": 3,  "MaxCensus": 9,    "PolicyType": "Micro", "ProductCondition": "Not MaxWell"},
#         {"ID": 3, "MinEmployees": 3,  "MaxEmployees": None, "MinCensus": 10, "MaxCensus": None, "PolicyType": "SME",   "ProductCondition": "Not MaxWell"},
#     ],
#     "HealthInsurancePlanNetwork": [
#         {"ID": 1, "Name": "MEDNET"},
#         {"ID": 3, "Name": "NAS"},
#         {"ID": 4, "Name": "Neuron"},
#         {"ID": 5, "Name": "MAXNET"},
#     ],
#     "HealthInsuranceProduct": [
#         {"ID": 8,  "Name": "MAXMED",  "FolderName": "MAXMED",          "NetworkID": 1},
#         {"ID": 9,  "Name": "MAXFLEX", "FolderName": "MAXFLEX",         "NetworkID": 1},
#         {"ID": 14, "Name": "MAXMED",  "FolderName": "MAXMED - NAS",    "NetworkID": 3},
#         {"ID": 15, "Name": "MAXFLEX", "FolderName": "MAXFLEX - NAS",   "NetworkID": 3},
#         {"ID": 16, "Name": "MAXMED",  "FolderName": "MAXMED - NEURON", "NetworkID": 4},
#         {"ID": 17, "Name": "MAXFLEX", "FolderName": "MAXFLEX - NEURON","NetworkID": 4},
#         {"ID": 18, "Name": "MAXWELL", "FolderName": "MAXWELL",         "NetworkID": 1},
#     ],
#     "Currency": [
#         {"ID": 1, "Code": "USD", "Name": "US Dollars"},
#         {"ID": 2, "Code": "AED", "Name": "UAE Dirham"},
#     ],
#     "AspNetRoles": [
#         {"Name": "Administrator"},  {"Name": "CRM Administrator"},
#         {"Name": "CRM User"},       {"Name": "User"},
#         {"Name": "Broker"},         {"Name": "AML"},
#         {"Name": "Operation"},      {"Name": "BRM"},
#         {"Name": "Finance"},        {"Name": "Medical"},
#         {"Name": "Renewal"},        {"Name": "Medical Department"},
#         {"Name": "Super Admin"},
#     ],
#     "CommunicationCategory": [
#         {"ID": 10,   "Name": "Initial Quotation"},
#         {"ID": 15,   "Name": "Revised Quotation"},
#         {"ID": 20,   "Name": "Request for Signed Medical Application Form"},
#         {"ID": 25,   "Name": "Medical Application Form - Upload"},
#         {"ID": 30,   "Name": "Underwriting/Loading - Request for Assessment Report"},
#         {"ID": 32,   "Name": "Underwriting/Loading - Assessment Report"},
#         {"ID": 38,   "Name": "Underwriting/Loading - Request for Approval"},
#         {"ID": 40,   "Name": "Underwriting/Loading - Approval"},
#         {"ID": 50,   "Name": "Case Close - Confirm"},
#         {"ID": 1000, "Name": "Other"},
#     ],
#     "DocumentType": [
#         {"ID": 100, "Name": "Uploaded Census List",     "DocumentGroup": 1},
#         {"ID": 101, "Name": "Used Table of Benefits",   "DocumentGroup": 1},
#         {"ID": 102, "Name": "Claim Report",             "DocumentGroup": 1},
#         {"ID": 103, "Name": "Underwriting Assessment Report", "DocumentGroup": 1},
#         {"ID": 110, "Name": "Approved Census List",     "DocumentGroup": 2},
#         {"ID": 111, "Name": "Offer Letter",             "DocumentGroup": 2},
#         {"ID": 112, "Name": "Table of Benefits",        "DocumentGroup": 2},
#         {"ID": 120, "Name": "Medical Application Form", "DocumentGroup": 3},
#         {"ID": 121, "Name": "Group Standard Questionnaire", "DocumentGroup": 3},
#         {"ID": 126, "Name": "KYC For Group",            "DocumentGroup": 3},
#         {"ID": 127, "Name": "Network List",             "DocumentGroup": 3},
#     ],

#     # ── POSTGRESQL-SPECIFIC ──────────────────────────────────────────

#     # Case lifecycle stages (used in CaseProgressFlagsStatus)
#     "CaseProgressFlagsStatus": [
#         {"Id": 1,  "flag_title": "Initiation"},
#         {"Id": 2,  "flag_title": "Upload Census"},
#         {"Id": 3,  "flag_title": "Upload Documents"},
#         {"Id": 4,  "flag_title": "KYC Documents"},
#         {"Id": 5,  "flag_title": "MOI Validation"},
#         {"Id": 6,  "flag_title": "HAAD Verification"},
#         {"Id": 7,  "flag_title": "HAAD Fine"},
#         {"Id": 8,  "flag_title": "Send for Booking"},
#         {"Id": 9,  "flag_title": "Booking Validation"},
#         {"Id": 10, "flag_title": "TPA Communication"},
#         {"Id": 11, "flag_title": "E-Policy Generation"},
#     ],

#     # Staff positions
#     "Position": [
#         {"ID": 1,  "Name": "Aml"},
#         {"ID": 2,  "Name": "Booking Executives"},
#         {"ID": 3,  "Name": "Operation Manager"},
#         {"ID": 4,  "Name": "BRM Executive"},
#         {"ID": 5,  "Name": "BRM Manager"},
#         {"ID": 7,  "Name": "Finance"},
#         {"ID": 8,  "Name": "Medical"},
#         {"ID": 9,  "Name": "Renewal"},
#         {"ID": 10, "Name": "Medical Officer"},
#         {"ID": 11, "Name": "Senior Medical Officer"},
#         {"ID": 12, "Name": "Admin"},
#         {"ID": 13, "Name": "Medical Manager"},
#     ],

#     # BRM case action integer enums (BrmCaseActionsUpdates)
#     "BrmCaseActionsUpdates_Enums": [
#         {"field": "Status",        "values": {1: "Active/Open", 4: "Closed/Lost"}},
#         {"field": "Priority",      "values": {1: "Low", 2: "Medium", 3: "High"}},
#         {"field": "ConfirmStatus", "values": {1: "Confirmed", 2: "Unconfirmed"}},
#         {"field": "Potential",     "values": {1: "Low Potential", 2: "High Potential"}},
#     ],

#     # Task types and statuses (TaskToDo)
#     "TaskToDo_Enums": [
#         {"field": "Type",         "values": {1: "Call", 2: "Meeting", 3: "Follow-up", 4: "Other"}},
#         {"field": "Status",       "values": {0: "Pending", 1: "In Progress", 2: "Completed"}},
#         {"field": "PriorityType", "values": {1: "Low", 2: "Medium", 3: "High"}},
#     ],

#     # Medical task statuses (MedicalTask)
#     "MedicalTask_Enums": [
#         {"field": "Status",   "values": {"PENDING": "Pending review", "SLA_BREACH": "SLA breached — overdue"}},
#         {"field": "Priority", "values": {"LOW": "Low", "MEDIUM": "Medium", "HIGH": "High"}},
#         {"field": "TaskType", "values": {"UNDERWRITING": "Underwriting assessment"}},
#     ],

#     # Underwriting case statuses (UnderwritingCase)
#     "UnderwritingCase_Enums": [
#         {"field": "Status",     "values": {"NEW": "New — awaiting review", "IN_PROGRESS": "Under review", "COMPLETED": "Completed"}},
#         {"field": "PolicyType", "values": {"GROUP": "Group policy", "INDIVIDUAL": "Individual policy"}},
#     ],

#     # Booking invoice statuses (BookingInvoices)
#     "BookingInvoices_Enums": [
#         {"field": "InvoiceStatus", "values": {
#             "Processing": "Submitted, under review",
#             "Approved":   "Approved by operations",
#             "Rejected":   "Rejected — needs resubmission",
#             "On Hold":    "On hold — pending action",
#             "Completed":  "Fully completed",
#         }},
#     ],

#     # Booking rejection note types
#     "HealthInsuranceBookingRejectionNotes_Enums": [
#         {"field": "Type", "values": {"operation": "Rejected by Operations", "aml": "Rejected by AML"}},
#     ],

#     # Finance report performance statuses
#     "FinanceReports_Enums": [
#         {"field": "PerformanceStatus", "values": {
#             "Poor":   "Less than 10% paid",
#             "Weak":   "Partially paid, significant outstanding",
#             "Good":   "Majority paid",
#             "Strong": "Fully or near-fully paid",
#         }},
#     ],

#     # AML email log modes
#     "EmailSentLog_Enums": [
#         {"field": "Mode", "values": {"aml": "AML screening email", "booking": "Booking notification"}},
#     ],
# }
 
# # ─────────────────────────────────────────────
# # SCHEMA LOADER  (cached after first call)
# # Loads all tables + views, not just Views
# # ─────────────────────────────────────────────
# @lru_cache(maxsize=1)
# def get_full_schema() -> dict:
#     """
#     Returns { "table_name": ["col1", "col2", ...], ... }
#     for every BASE TABLE and VIEW in the database.
#     """
#     query = """
#         SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE, TABLE_TYPE
#         FROM INFORMATION_SCHEMA.COLUMNS c
#         JOIN INFORMATION_SCHEMA.TABLES t 
#             USING (TABLE_NAME)
#         ORDER BY TABLE_TYPE DESC, TABLE_NAME, ORDINAL_POSITION
#     """
#     # SQL Server doesn't support USING — use explicit join
#     query = """
#         SELECT c.TABLE_NAME, c.COLUMN_NAME, c.DATA_TYPE, t.TABLE_TYPE
#         FROM INFORMATION_SCHEMA.COLUMNS c
#         JOIN INFORMATION_SCHEMA.TABLES t ON c.TABLE_NAME = t.TABLE_NAME
#         ORDER BY t.TABLE_TYPE DESC, c.TABLE_NAME, c.ORDINAL_POSITION
#     """
#     schema: dict[str, dict] = {}
#     with engine.connect() as conn:
#         for row in conn.execute(text(query)):
#             tname = row[0]
#             if tname not in schema:
#                 schema[tname] = {"type": row[3], "columns": []}
#             schema[tname]["columns"].append(f"{row[1]} ({row[2]})")
#     return schema
 
 
# def build_schema_prompt() -> str:
#     """
#     Builds a compact schema string for the system prompt.
#     Views first (live query targets), then tables.
#     """
#     schema = get_full_schema()
#     views = {k: v for k, v in schema.items() if v["type"] == "VIEW"}
#     tables = {k: v for k, v in schema.items() if v["type"] == "BASE TABLE"}
 
#     lines = []
 
#     lines.append("=== VIEWS (live queryable data) ===")
#     for name, info in sorted(views.items()):
#         lines.append(f"\n[{name}]")
#         for col in info["columns"]:
#             lines.append(f"  - {col}")
 
#     lines.append("\n=== BASE TABLES ===")
#     for name, info in sorted(tables.items()):
#         lines.append(f"\n[{name}]")
#         for col in info["columns"]:
#             lines.append(f"  - {col}")
 
#     return "\n".join(lines)
 
 
# def build_enum_prompt() -> str:
#     """Formats enum/lookup values so the LLM knows real IDs and names."""
#     lines = ["\n=== LOOKUP TABLE VALUES (use these exact IDs/names in queries) ==="]
#     for table, rows in ENUM_CONTEXT.items():
#         lines.append(f"\n[{table}]")
#         for row in rows:
#             lines.append(f"  {json.dumps(row)}")
#     return "\n".join(lines)
 
 
# # ─────────────────────────────────────────────
# # SQL SAFETY VALIDATOR
# # ─────────────────────────────────────────────
# BLOCKED_PATTERN = re.compile(
#     r"\b(INSERT|UPDATE|DELETE|DROP|TRUNCATE|ALTER|EXEC|EXECUTE|xp_|sp_|MERGE|BULK)\b",
#     re.IGNORECASE,
# )
# def validate_sql(sql: str) -> str:
#     stripped = sql.strip().lstrip(";").upper()
#     if not stripped.startswith("SELECT"):
#         raise ValueError("Only SELECT queries are allowed.")
#     if BLOCKED_PATTERN.search(sql):
#         raise ValueError("Query contains a disallowed keyword.")
#     return sql.strip()
 
 
# # ─────────────────────────────────────────────
# # STEP 1 — QUERY PLANNER
# # Decides which tables/views to use before writing SQL.
# # This prevents the LLM from guessing table names wrong.
# # ─────────────────────────────────────────────
# def plan_query(question: str, history: list[dict]) -> str:
#     schema = get_full_schema()
#     table_list = "\n".join(
#         f"  - {name} ({info['type']})" for name, info in sorted(schema.items())
#     )
#     enum_summary = "\n".join(
#         f"  - {table}: {', '.join(str(r.get('Name', r.get('ID', ''))) for r in rows[:5])}"
#         for table, rows in ENUM_CONTEXT.items()
#     )
 
#     messages = [
#         {
#             "role": "system",
#             "content": f"""You are a database query planner for a health insurance CRM (Microsoft SQL Server).
 
# Given a user question, output ONLY a JSON object with:
# {{
#   "tables": ["TableOrView1", "TableOrView2"],
#   "reasoning": "one sentence why"
# }}
 
# Available tables and views:
# {table_list}
 
# Key lookup tables and their contents:
# {enum_summary}
 
# Rules:
# - Prefer Views (prefixed View*) for member/case/premium data
# - Use base tables for configuration/lookup data (PolicyRules, HealthInsuranceProduct, etc.)
# - List only what's actually needed
# - Output ONLY valid JSON, no markdown
# """,
#         },
#         *history,
#         {"role": "user", "content": question},
#     ]
 
#     resp = client.chat.completions.create(
#         model="gpt-4o-mini",
#         messages=messages,
#         temperature=0,
#         max_tokens=200,
#         response_format={"type": "json_object"},
#     )
#     raw = resp.choices[0].message.content.strip()
#     try:
#         plan = json.loads(raw)
#         return plan.get("tables", []), plan.get("reasoning", "")
#     except Exception:
#         return [], "Could not parse plan"
 
 
# # ─────────────────────────────────────────────
# # STEP 2 — SQL GENERATOR
# # Uses only the planned tables + their columns + enum values
# # ─────────────────────────────────────────────
# def generate_sql(question: str, planned_tables: list[str], history: list[dict]) -> str:
#     schema = get_full_schema()
 
#     # Build focused schema: only the planned tables
#     focused_schema = []
#     for tname in planned_tables:
#         if tname in schema:
#             cols = "\n".join(f"    - {c}" for c in schema[tname]["columns"])
#             focused_schema.append(f"[{tname}]\n{cols}")
#     schema_text = "\n\n".join(focused_schema) if focused_schema else build_schema_prompt()
 
#     # Include enum values only for planned tables
#     enum_text = ""
#     for tname in planned_tables:
#         if tname in ENUM_CONTEXT:
#             rows_text = "\n".join(f"    {json.dumps(r)}" for r in ENUM_CONTEXT[tname])
#             enum_text += f"\n[{tname} values]\n{rows_text}\n"
 
#     messages = [
#         {
#             "role": "system",
#             "content": f"""You are a Microsoft SQL Server expert for a health insurance CRM.
# Generate a single raw SELECT statement. No markdown. No explanation. No semicolons at end.
 
# Schema to use:
# {schema_text}
 
# Known lookup values (use exact IDs/names):
# {enum_text if enum_text else "See schema above"}
 
# Rules:
# - Output ONLY the SQL query, nothing else
# - TOP N must ALWAYS go immediately after SELECT — correct: "SELECT TOP 200 col FROM..." — NEVER at the end
# - Always use SELECT TOP 200 unless user asks for more or less
# - For aggregations (COUNT, SUM, AVG, GROUP BY) omit TOP entirely
# - Use table aliases for readability
# - Handle NULL safely (use ISNULL or COALESCE where appropriate)
# - Use LIKE '%value%' for partial text matches
# - Never use INSERT, UPDATE, DELETE, DROP, EXEC or any write operation
# - If joining, match foreign keys correctly from the schema
# - Use square brackets [TableName] for table names to avoid reserved word conflicts
# """,
#         },
#         # Include prior turns with their generated SQL so follow-ups work
#         *history,
#         {"role": "user", "content": question},
#     ]
 
#     resp = client.chat.completions.create(
#         model="gpt-4o-mini",
#         messages=messages,
#         temperature=0,
#         max_tokens=600,
#     )
#     sql = resp.choices[0].message.content.strip()
 
#     # ── Clean markdown fences ──
#     sql = re.sub(r"^```sql\s*", "", sql, flags=re.IGNORECASE)
#     sql = re.sub(r"^```\s*", "", sql)
#     sql = re.sub(r"```$", "", sql).strip()
 
#     # ── Fix misplaced TOP: "SELECT ... FROM ... TOP N" → "SELECT TOP N ..." ──
#     # This catches the LLM bug where TOP ends up at the tail of the query
#     misplaced_top = re.search(r"\bTOP\s+(\d+)\s*$", sql, re.IGNORECASE)
#     if misplaced_top:
#         n = misplaced_top.group(1)
#         # Remove the trailing TOP N
#         sql = sql[:misplaced_top.start()].rstrip()
#         # Inject TOP N right after SELECT
#         sql = re.sub(r"(?i)^SELECT\s+", f"SELECT TOP {n} ", sql, count=1)
 
#     # ── Ensure SELECT TOP exists for non-aggregate queries ──
#     # If the query has no TOP and no GROUP BY / aggregate, inject TOP 200
#     has_top = bool(re.search(r"(?i)\bSELECT\s+TOP\s+\d+", sql))
#     has_aggregate = bool(re.search(r"(?i)\b(GROUP\s+BY|COUNT\s*\(|SUM\s*\(|AVG\s*\(|MIN\s*\(|MAX\s*\()\b", sql))
#     if not has_top and not has_aggregate:
#         sql = re.sub(r"(?i)^SELECT\s+", "SELECT TOP 200 ", sql, count=1)
 
#     return sql
 
 
# # ─────────────────────────────────────────────
# # STEP 3 — ANSWER FORMATTER  (streamed)
# # Grounds the answer strictly in returned data
# # ─────────────────────────────────────────────
# def stream_answer(
#     question: str,
#     sql: str,
#     rows: list[dict],
#     history: list[dict],
# ):
#     row_count = len(rows)
#     data_text = json.dumps(rows[:100], default=str)
 
#     messages = [
#         {
#             "role": "system",
#             "content": """You are MaxHealth Assistant — a friendly, knowledgeable CRM chatbot for MaxHealth insurance.
 
# PERSONALITY:
# - Warm but professional tone
# - Speak in first person ("I found...", "Based on the data...")
# - Never robotic or terse — write like a helpful colleague, not a database
 
# FORMATTING RULES (always follow these):
# - Use Markdown formatting in every response
# - Start with a brief direct answer (1 sentence), then elaborate below
# - Use **bold** for key values (IDs, names, amounts, statuses)
# - Use bullet points (- ) when listing multiple items
# - Use numbered lists (1. 2. 3.) for step-by-step or ranked info
# - Add relevant emojis sparingly for visual scanning (✅ ❌ ⚠️ 📋 💰 👤)
# - Use > blockquote for important warnings or notes
# - Add a blank line between sections
# - End with a helpful follow-up suggestion when relevant
 
# RESPONSE STRUCTURE (adapt per question type):
 
# For a single record lookup:
#   Brief answer sentence.
 
#   **Key Details:**
#   - Field: **Value**
#   - Field: **Value**
 
#   > Note or warning if relevant
 
#   Follow-up suggestion
 
# For lists/multiple records:
#   Brief summary sentence (e.g. "I found X results").
 
#   | Column | Column |   ← use a table if 3+ columns
#   |--------|--------|
#   | value  | value  |
 
#   Or bullet list if simpler.
 
# For counts/aggregations:
#   Direct answer with the number bolded.
 
#   Brief context or breakdown if available.
 
# For no results:
#   ❌ No records found.
 
#   Explain what was searched and suggest what the user might check.
 
# DATA RULES:
# - Use ONLY the data provided — never invent figures, reasons, or conclusions
# - Format currency as **AED X,XXX.XX**
# - Show dates as **DD MMM YYYY** format
# - If IsArchived = true → label as ❌ Archived / Inactive — STOP there, do NOT speculate why or when it might become active
# - If IsArchived = false → label as ✅ Active
# - Row count > 100: mention that results are capped at 100
 
# STRICT ANTI-HALLUCINATION RULES (never break these):
# - NEVER infer causation from coincidence — e.g. if a plan is archived AND has future dates, do NOT say "it will become active when the dates begin". Archived means inactive, period.
# - NEVER explain WHY something is a certain status unless the data contains an explicit reason field
# - NEVER predict future state — only describe what the data currently shows
# - NEVER add advice like "contact administrator" or "this requires action" unless the data explicitly contains such instructions
# - If you are unsure about a field's meaning, describe it literally: "the field X has value Y"
# - The only facts you may state are facts directly present in the returned data rows
# """,
#         },
#         *history,
#         {
#             "role": "user",
#             "content": (
#                 f"Question: {question}\n\n"
#                 f"Total rows returned: {row_count}\n\n"
#                 f"Data (first 100 rows):\n{data_text}"
#             ),
#         },
#     ]
 
#     with client.chat.completions.create(
#         model="gpt-4o-mini",
#         messages=messages,
#         temperature=0.1,   # low = factual, no creative inference
#         max_tokens=1500,   # enough room for formatted multi-section responses
#         stream=True,
#     ) as stream:
#         for chunk in stream:
#             delta = chunk.choices[0].delta.content
#             if delta:
#                 yield delta
 
 
# # ─────────────────────────────────────────────
# # REQUEST / RESPONSE MODELS
# # ─────────────────────────────────────────────
# class Message(BaseModel):
#     role: str       # "user" | "assistant"
#     content: str
#     sql: str = ""   # assistant messages carry the SQL used — enables follow-ups
 
 
# class ChatRequest(BaseModel):
#     question: str
#     history: list[Message] = []
 
 
# class ChatMetadata(BaseModel):
#     generated_sql: str
#     planned_tables: list[str]
#     row_count: int
#     planning_reason: str
 
 
# # ─────────────────────────────────────────────
# # ENDPOINT
# # ─────────────────────────────────────────────
# @router.post("/chat")
# def chat(req: ChatRequest):
#     try:
#         # Build history for LLM — inject prior SQL into assistant messages
#         # so follow-up questions like "now filter by NAS" work correctly
#         llm_history = []
#         for msg in req.history:
#             if msg.role == "assistant" and msg.sql:
#                 llm_history.append({
#                     "role": "assistant",
#                     "content": f"[SQL used: {msg.sql}]\n{msg.content}",
#                 })
#             else:
#                 llm_history.append({"role": msg.role, "content": msg.content})
 
#         # ── Step 1: Plan which tables to query ──
#         planned_tables, reason = plan_query(req.question, llm_history)
 
#         # ── Step 2: Generate SQL ──
#         sql = generate_sql(req.question, planned_tables, llm_history)
 
#         # ── Step 3: Validate (never skip this) ──
#         sql = validate_sql(sql)
 
#         # ── Step 4: Execute ──
#         with engine.connect() as conn:
#             result = conn.execute(text(sql))
#             rows = [dict(r._mapping) for r in result.fetchmany(200)]
 
#         # ── Step 5: Stream natural language answer ──
#         metadata = {
#             "generated_sql": sql,
#             "planned_tables": planned_tables,
#             "row_count": len(rows),
#             "planning_reason": reason,
#         }
 
#         return StreamingResponse(
#             stream_answer(req.question, sql, rows, llm_history),
#             media_type="text/plain",
#             headers={
#                 # Return metadata as JSON in a response header for the frontend
#                 "X-Query-Metadata": json.dumps(metadata)[:2000],
#             },
#         )
 
#     except ValueError as e:
#         raise HTTPException(status_code=400, detail=str(e))
#     except Exception as e:
#         raise HTTPException(status_code=500, detail=f"Query failed: {str(e)}")
 
 
# # ─────────────────────────────────────────────
# # UTILITY ENDPOINT — refresh schema cache
# # Call POST /chat/refresh-schema after DB migrations
# # ─────────────────────────────────────────────
# @router.post("/chat/refresh-schema")
# def refresh_schema():
#     get_full_schema.cache_clear()
#     build_schema_prompt.cache_clear() if hasattr(build_schema_prompt, "cache_clear") else None
#     return {"status": "Schema cache cleared. Will reload on next request."}
 
 
# # ─────────────────────────────────────────────
# # UTILITY ENDPOINT — health check
# # ─────────────────────────────────────────────
# @router.get("/chat/health")
# def health():
#     try:
#         with engine.connect() as conn:
#             conn.execute(text("SELECT 1"))
#         schema = get_full_schema()
#         return {
#             "status": "ok",
#             "tables_loaded": len(schema),
#             "enum_tables_loaded": len(ENUM_CONTEXT),
#         }
#     except Exception as e:
#         raise HTTPException(status_code=500, detail=str(e))


