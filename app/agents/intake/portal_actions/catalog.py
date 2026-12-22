"""Catalog of Broker Portal actions the intake agent can perform."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Literal, Optional, Tuple

Risk = Literal["read", "write", "destructive"]
ActionMode = Literal["off", "auto", "require_approval"]


@dataclass(frozen=True)
class PortalAction:
    id: str
    label: str
    risk: Risk
    required_slots: List[str]
    optional_slots: List[str] = field(default_factory=list)
    group: str = "general"
    description: str = ""
    # If True, intake pipeline owns execution; catalog is for settings visibility only.
    pipeline_owned: bool = False


def _a(
    id: str,
    label: str,
    risk: Risk,
    required: List[str],
    group: str,
    description: str,
    optional: Optional[List[str]] = None,
    pipeline_owned: bool = False,
) -> PortalAction:
    return PortalAction(
        id=id,
        label=label,
        risk=risk,
        required_slots=required,
        optional_slots=optional or [],
        group=group,
        description=description,
        pipeline_owned=pipeline_owned,
    )


# Full Broker Portal surface (Phases A–C). Settings UI shows every entry.
ACTIONS: Dict[str, PortalAction] = {
    # --- Create / intake (pipeline-owned) ---
    "create_case": _a(
        "create_case", "Create portal case", "write", [], "create",
        "New quote → Broker Portal case/add (intake create pipeline).", pipeline_owned=True,
    ),
    "attach_maf": _a(
        "attach_maf", "Attach / confirm MAF", "write", [], "create",
        "Save filled MAF on the case (intake MAF path).", pipeline_owned=True,
    ),
    "merge_duplicate_census": _a(
        "merge_duplicate_census", "Merge duplicate census", "write", [], "create",
        "Same members → attach to existing open case (dedupe).", pipeline_owned=True,
    ),
    # --- Quote / status ---
    "case_status": _a(
        "case_status", "Case status / overview", "read", ["case_ref_or_portal_id"], "quote",
        "Read case overview and summarise status.",
    ),
    "get_quotation_summary": _a(
        "get_quotation_summary", "Quotation summary", "read", ["case_ref_or_portal_id"], "quote",
        "GET quotation summary for a case.",
    ),
    "send_quotation": _a(
        "send_quotation", "Email quotation", "write", ["case_ref_or_portal_id"], "quote",
        "GET /api/case/send-quotation/{caseID}.",
    ),
    "send_offer_letter": _a(
        "send_offer_letter", "Send offer letter", "write", ["case_ref_or_portal_id"], "quote",
        "Generate and send/store offer letter PDF.",
        optional=["offer_options"],
    ),
    "send_email_to_review": _a(
        "send_email_to_review", "Send case for review email", "write", ["case_ref_or_portal_id"], "quote",
        "POST /api/case/send-email-2-review/{caseID}.",
    ),
    "get_rate_sheet": _a(
        "get_rate_sheet", "Get rate sheet", "read", ["case_ref_or_portal_id"], "quote",
        "GET rate sheet for the case.",
    ),
    # --- Case updates ---
    "update_case": _a(
        "update_case", "Update case fields", "write", ["case_ref_or_portal_id", "case_fields"], "case_update",
        "POST /api/case/update with field patch.",
    ),
    "set_case_status": _a(
        "set_case_status", "Set deal priority", "write", ["case_ref_or_portal_id", "status"], "case_update",
        "Deal priority (High, Medium or Low) shown on the case. NOT the lifecycle status: for Sold use "
        "confirm_case, for Lost mark_as_lost, for Active move_to_active. If the user asks to 'change the status' "
        "without saying which, ask: priority (High/Medium/Low) or lifecycle (sold / lost / active).",
    ),
    "mark_as_lost": _a(
        "mark_as_lost", "Mark case as lost", "destructive", ["case_ref_or_portal_id"], "case_update",
        "POST /api/case/mark-as-lost.",
        optional=["lost_reason"],
    ),
    "move_to_active": _a(
        "move_to_active", "Move case to active", "write", ["case_ref_or_portal_id"], "case_update",
        "POST /api/case/move-2-active/{caseID}.",
    ),
    "change_currency": _a(
        "change_currency", "Change currency", "write", ["case_ref_or_portal_id", "currency_id"], "case_update",
        "POST /api/case/change-currency/{caseID}/{currencyID}.",
    ),
    "change_bor": _a(
        "change_bor", "Change BOR flag", "write", ["case_ref_or_portal_id", "bor_enabled"], "case_update",
        "POST /api/case/change-bor/{caseID}/{isEnable}.",
    ),
    "update_loading": _a(
        "update_loading", "Update loadings %", "write", ["case_ref_or_portal_id", "loading"], "case_update",
        "Set loading %. loading = {maxMedical, broker, tpa, dic}: include ONLY the parts the user is changing; "
        "the others keep their current portal values automatically.",
    ),
    "update_product": _a(
        "update_product", "Update product", "write", ["case_ref_or_portal_id", "product_id"], "case_update",
        "POST /api/case/update-product (or complete-product-change when plan_assignments are given).",
        optional=["plan_assignments"],
    ),
    # --- Versions ---
    "clone_version": _a(
        "clone_version", "Clone case version", "write", ["case_ref_or_portal_id"], "versions",
        "POST /api/case/clone/{caseID} (regenerate version).",
    ),
    "compare_versions": _a(
        "compare_versions", "Compare case versions", "read",
        ["case_ref_or_portal_id"], "versions",
        "POST /api/case/case-compare — accepts V1/V2 or absolute version case ids.",
        optional=["case_first_version_id", "case_second_version_id", "version_a", "version_b", "version_pair"],
    ),
    # --- Variations ---
    "list_assigned_variations": _a(
        "list_assigned_variations", "List assigned variations", "read",
        ["case_ref_or_portal_id"], "variations",
        "POST /api/variation/get-assigned-variations — which plan variations are on the case/members.",
        optional=["member_names", "plan_category_id"],
    ),
    "list_plan_variations": _a(
        "list_plan_variations", "Browse plan variation catalog", "read",
        ["case_ref_or_portal_id"], "variations",
        "POST /api/variation/get-plan-variations — all options available to assign (not only currently selected).",
        optional=["member_names", "plan_category_id"],
    ),
    "assign_variations": _a(
        "assign_variations", "Assign plan variations", "write",
        ["case_ref_or_portal_id", "variation_names"], "variations",
        "POST /api/case/assign-variations.",
        optional=["member_names", "plan_category_id", "email_for_wish"],
    ),
    "remove_variations": _a(
        "remove_variations", "Remove variations", "write",
        ["case_ref_or_portal_id", "variation_names"], "variations",
        "POST /api/case/remove-variations.",
        optional=["member_names", "plan_category_id"],
    ),
    "add_custom_variation": _a(
        "add_custom_variation", "Add custom variation", "write",
        ["case_ref_or_portal_id", "custom_variation"], "variations",
        "POST /api/case/add-custom-variation.",
        optional=["member_names", "plan_category_id"],
    ),
    # --- Members / census ---
    "reupload_census": _a(
        "reupload_census", "Re-upload census", "write", ["case_ref_or_portal_id"], "members",
        "POST /api/case/reupload-census (needs census file on the email).",
        optional=["policy_start_date"],
    ),
    "update_census": _a(
        "update_census", "Update census members", "write", ["case_ref_or_portal_id", "members"], "members",
        "POST /api/case/update-census.",
    ),
    "add_member": _a(
        "add_member", "Add member", "write", ["case_ref_or_portal_id", "member"], "members",
        "Add a member (portal Add Member form). member = {name, dob, gender, relation (principal/spouse/child/"
        "parent), marital_status (single/married/…), nationality, emirate (optional: defaults to the case's), "
        "principal_name (for a spouse/child: which employee they belong to), plan_category_id (A/B/C or 1/2/3)}. "
        "Ask the user for anything missing; never guess nationality, marital status or the principal.",
    ),
    "update_member": _a(
        "update_member", "Update member", "write", ["case_ref_or_portal_id", "member"], "members",
        "Change a member's details. member = {name (who to change), plus only the fields to change: new_name, dob, "
        "gender, relation, marital_status, nationality, emirate}.",
    ),
    "delete_members": _a(
        "delete_members", "Delete members", "destructive",
        ["case_ref_or_portal_id", "member_names"], "members",
        "Delete members from the case. member_names = list of full names as on the case, or [\"all\"] for every "
        "member. Use the exact names (look them up with show_members if unsure).",
    ),
    "change_member_category": _a(
        "change_member_category", "Change member category", "write",
        ["case_ref_or_portal_id", "member_names", "plan_category_id"], "members",
        "Move members to another plan category (A/B/C = 1/2/3). member_names = full names as on the case, or "
        "[\"all\"] for every member.",
    ),
    "apply_discount": _a(
        "apply_discount", "Apply discount", "write",
        ["case_ref_or_portal_id", "discount"], "members",
        "Apply a % discount to a plan category (POST /api/case-member/apply-discount).",
        optional=["plan_category_id"],
    ),
    "apply_raise": _a(
        "apply_raise", "Apply raise", "write",
        ["case_ref_or_portal_id", "raise"], "members",
        "Apply a % raise to a plan category (POST /api/case-member/apply-raise).",
        optional=["plan_category_id"],
    ),
    "add_member_category": _a(
        "add_member_category", "Add plan category", "write", ["case_ref_or_portal_id"], "members",
        "Add a new plan category tab to the case.",
    ),
    "assign_plan_to_category": _a(
        "assign_plan_to_category", "Assign plan to category", "write",
        ["case_ref_or_portal_id", "plan_id", "plan_category_id"], "members",
        "Assign a plan to a plan category's members (POST /api/plan/assign-2-members).",
    ),
    "apply_matching_premium": _a(
        "apply_matching_premium", "Apply matching premium", "write",
        ["case_ref_or_portal_id", "matching_premium"], "members",
        "Match the case premium to a target premium (calculate + apply).",
    ),
    "get_matching_premium": _a(
        "get_matching_premium", "Matching premium", "read", ["case_ref_or_portal_id"], "members",
        "Show the matching-premium calculation for the case.",
    ),
    # --- More reads (portal case screen) ---
    "get_case_versions": _a(
        "get_case_versions", "List case versions", "read", ["case_ref_or_portal_id"], "versions",
        "All versions (V1, V2, …) of the case with status, members and premium.",
    ),
    "get_case_summary": _a(
        "get_case_summary", "Premium & loading summary", "read", ["case_ref_or_portal_id"], "quote",
        "Total premium, target premium, member count and loadings.",
    ),
    "get_census": _a(
        "get_census", "Download census list", "read", ["case_ref_or_portal_id"], "documents",
        "Generate/download the case census Excel (also saved to Documents).",
    ),
    "get_detail_rate_sheet": _a(
        "get_detail_rate_sheet", "Detailed rate sheet", "read", ["case_ref_or_portal_id"], "quote",
        "Download the detailed rate sheet Excel.",
    ),
    "get_renewal_offer": _a(
        "get_renewal_offer", "Renewal offer letter", "read", ["case_ref_or_portal_id"], "renewals",
        "Download the renewal offer letter PDF (also saved to Documents).",
    ),
    "get_case_activity": _a(
        "get_case_activity", "Case activity log", "read", ["case_ref_or_portal_id"], "documents",
        "Recent portal activity on the case (who did what, when). Optional activity_topic / activity_query filters "
        "(variations, compliance, loadings, members, notes, premium, …).",
        optional=["activity_topic", "activity_query", "limit"],
    ),
    "compare_tob": _a(
        "compare_tob", "Compare TOB", "read", ["case_ref_or_portal_id"], "quote",
        "Table-of-benefits comparison for the selected plans.",
    ),
    "get_underwriting_summary": _a(
        "get_underwriting_summary", "Underwriting summary", "read", ["case_ref_or_portal_id"], "underwriting",
        "Medical underwriting summary for the case.",
    ),
    "list_brokers": _a(
        "list_brokers", "List broker companies", "read", ["case_ref_or_portal_id"], "case_update",
        "Broker companies available for assignment.",
    ),
    # --- More writes (portal case screen) ---
    "assign_broker_agent": _a(
        "assign_broker_agent", "Assign broker / agent", "write",
        ["case_ref_or_portal_id", "broker_name"], "case_update",
        "Assign the case to a broker company and agent.",
        optional=["agent_name"],
    ),
    "confirm_case": _a(
        "confirm_case", "Confirm case (mark as sold)", "write", ["case_ref_or_portal_id"], "case_update",
        "The portal's CONFIRM flow: marks the case Confirmed and notifies MaxHealth.",
        optional=["note_text"],
    ),
    "delete_case": _a(
        "delete_case", "Delete case", "destructive", ["case_ref_or_portal_id"], "case_update",
        "POST /api/case/delete — removes the case from the portal.",
    ),
    "delete_case_note": _a(
        "delete_case_note", "Delete case note", "destructive", ["case_ref_or_portal_id", "note_id"], "documents",
        "Delete a note from the case (use the note number from the notes list).",
    ),
    "reset_premium": _a(
        "reset_premium", "Reset case premium", "write", ["case_ref_or_portal_id"], "members",
        "GET /api/case/resetpremium/{caseID}.",
    ),
    # --- Notes / documents ---
    "add_case_note": _a(
        "add_case_note", "Add case note", "write", ["case_ref_or_portal_id", "note_text"], "documents",
        "POST /api/case-note/add.",
    ),
    "list_case_notes": _a(
        "list_case_notes", "List case notes", "read", ["case_ref_or_portal_id"], "documents",
        "GET /api/case-note/get/{caseID}.",
    ),
    # --- Medical UW ---
    "submit_underwriting": _a(
        "submit_underwriting", "Send to underwriting", "write",
        ["case_ref_or_portal_id", "member_names"], "underwriting",
        "POST /api/medical/underwriting-required-from-case/{caseId}.",
        optional=["remarks", "tpa", "send_email"],
    ),
    "list_underwriting": _a(
        "list_underwriting", "List underwriting requests", "read", ["case_ref_or_portal_id"], "underwriting",
        "GET /api/medical/underwriting-list/{caseId}.",
    ),
    # --- Renewals / claims / payment ---
    "renewal": _a(
        "renewal", "Renew case", "write",
        ["case_ref_or_portal_id", "policy_start_date", "issuance_date", "percentage"], "renewals",
        "Create the renewal quotation (portal Renew Case dialog): renewal census file + policy start date + "
        "issuance date + renewal premium change % (0 = no change), with broker company and account handling "
        "person name / mobile / email (default: the case's current ones).",
        optional=[
            "use_existing_census", "broker_company_name", "account_handling_person_name",
            "broker_mobile", "broker_secondary_email",
        ],
    ),
    "get_claim_info": _a(
        "get_claim_info", "Get claim info", "read", ["case_ref_or_portal_id"], "renewals",
        "GET /api/case/claim-info/{caseID}.",
    ),
    "update_claim_info": _a(
        "update_claim_info", "Update claim info", "write",
        ["case_ref_or_portal_id", "claim_info"], "renewals",
        "POST /api/case/update-claim-info.",
    ),
    "send_payment_link": _a(
        "send_payment_link", "Send payment link", "write", ["case_ref_or_portal_id"], "renewals",
        "GET /api/payment/send-payment-link/{caseID}. MaxWell only on the portal.",
    ),
    # --- Compliance / readiness / TOB / categories (Individual + MaxWell ops) ---
    "get_compliance_issues": _a(
        "get_compliance_issues", "Compliance issues", "read", ["case_ref_or_portal_id"], "quote",
        "Validate and list DHA/DOH minimum-premium compliance issues. "
        "On MaxWell the agent reports issues as informational (not a hard stop for offer).",
        optional=["include_resolved"],
    ),
    "fix_compliance": _a(
        "fix_compliance", "Fix compliance (raise to minimum)", "write", ["case_ref_or_portal_id"], "members",
        "Raise premiums on affected plan categories so every member meets DHA/DOH minimum premium, then re-check.",
    ),
    "get_offer_readiness": _a(
        "get_offer_readiness", "Offer letter readiness", "read", ["case_ref_or_portal_id"], "quote",
        "Check whether GENERATE OFFER would succeed (Draft, wanted variation, compliance, MaxWell rules).",
    ),
    "get_tob": _a(
        "get_tob", "Download TOB", "read", ["case_ref_or_portal_id"], "documents",
        "Download the table of benefits for the case (saved to Documents when possible).",
        optional=["is_renewal"],
    ),
    "apply_female_premium_floor": _a(
        "apply_female_premium_floor", "Apply female premium floor", "write", ["case_ref_or_portal_id"], "members",
        "POST /api/female-premium-floor/apply/{caseId}.",
    ),
    "delete_member_category": _a(
        "delete_member_category", "Delete member category", "destructive",
        ["case_ref_or_portal_id", "plan_category_id"], "members",
        "DELETE /api/case-member-category/delete/{caseID}/{category}.",
    ),
    # --- TOB editor ---
    "edit_tob": _a(
        "edit_tob", "Load editable TOB", "read",
        ["case_ref_or_portal_id", "plan_category_id"], "documents",
        "GET /api/tob/edit-tob-case/{caseID}/{categoryID} — HTML editor payload.",
    ),
    "save_tob": _a(
        "save_tob", "Save TOB HTML", "write",
        ["case_ref_or_portal_id", "plan_category_id", "tob_payload"], "documents",
        "POST /api/tob/save-tob-case with category + HTML content.",
    ),
    # --- Medical UW workflow ---
    "get_underwriting_detail": _a(
        "get_underwriting_detail", "Underwriting request detail", "read", ["uw_reference"], "underwriting",
        "GET /api/medical/underwriting/{referenceNumber}.",
        optional=["case_ref_or_portal_id"],
    ),
    "download_underwriting_document": _a(
        "download_underwriting_document", "Download UW document", "read",
        ["uw_reference", "document_id"], "underwriting",
        "GET /api/medical/underwriting/{ref}/documents/{id}/download.",
    ),
    "respond_underwriting": _a(
        "respond_underwriting", "Respond to underwriting", "write", ["uw_reference"], "underwriting",
        "POST /api/medical/underwriting/{ref}/respond (remarks + member responses).",
        optional=["remarks", "member_responses", "file_path", "member_id"],
    ),
    # --- Staging uploads (then patch case / notes / claims) ---
    "upload_case_note_attachment": _a(
        "upload_case_note_attachment", "Upload note attachment", "write", ["file_path"], "documents",
        "POST /api/case-note/upload-attachment — returns temp filename for add_case_note.",
        optional=["case_ref_or_portal_id"],
    ),
    "upload_claim_report": _a(
        "upload_claim_report", "Upload claim report PDF", "write", ["file_path"], "renewals",
        "POST /api/case/upload-claim-report.",
        optional=["case_ref_or_portal_id", "file_paths"],
    ),
    "upload_claim_run_off": _a(
        "upload_claim_run_off", "Upload claim run-off PDF", "write", ["file_path"], "renewals",
        "POST /api/case/upload-claim-run-off.",
        optional=["case_ref_or_portal_id", "file_paths"],
    ),
    "upload_case_tobs": _a(
        "upload_case_tobs", "Upload case TOB PDFs", "write", ["file_path"], "documents",
        "POST /api/case/upload-tobs.",
        optional=["case_ref_or_portal_id", "file_paths"],
    ),
    "upload_other_tobs": _a(
        "upload_other_tobs", "Upload other TOB PDFs", "write", ["file_path"], "documents",
        "POST /api/case/upload-other-tobs.",
        optional=["case_ref_or_portal_id", "file_paths"],
    ),
    # --- Compliance preview / portal documents / payments ---
    "preview_compliance": _a(
        "preview_compliance", "Preview compliance (members)", "read", ["compliance_preview_members"], "quote",
        "POST /api/compliance-premium/preview.",
    ),
    "list_case_documents": _a(
        "list_case_documents", "List portal documents", "read", [], "documents",
        "POST /api/document/gets.",
        optional=["keyword", "page_no", "page_size"],
    ),
    "add_case_document": _a(
        "add_case_document", "Add portal document", "write",
        ["document_title", "document_category_id", "file_path"], "documents",
        "Upload via /api/upload/get-upload-url then POST /api/document/add.",
        optional=["network_id"],
    ),
    "archive_case_document": _a(
        "archive_case_document", "Archive portal document", "destructive", ["document_id"], "documents",
        "POST /api/document/archive/{id}.",
    ),
    "list_payments": _a(
        "list_payments", "List payments", "read", ["case_ref_or_portal_id"], "renewals",
        "POST /api/payment/list.",
        optional=["keyword", "is_paid_order", "is_installment_order"],
    ),
    "get_members_by_category": _a(
        "get_members_by_category", "Members by category view", "read",
        ["case_ref_or_portal_id", "plan_category_id"], "members",
        "GET get-members-detailview-by-category / ratesheetview / by-category.",
        optional=["view_type"],
    ),
    "list_product_change_plans": _a(
        "list_product_change_plans", "Product change plans", "read",
        ["case_ref_or_portal_id", "product_id"], "case_update",
        "GET /api/case/product-change-plans/{caseID}/{productID}.",
        optional=["network_id", "policy_start_date", "target_group_id"],
    ),
    "calculate_matching_premium": _a(
        "calculate_matching_premium", "Calculate matching premium", "read", ["case_ref_or_portal_id"], "members",
        "POST /api/case/calculate-matching-premium (preview before apply).",
        optional=["matching_premium", "matching_plans"],
    ),
    "list_document_types": _a(
        "list_document_types", "Document categories", "read", [], "documents",
        "GET /api/document/document-types.",
    ),
    "list_all_underwriting": _a(
        "list_all_underwriting", "All underwriting requests", "read", [], "underwriting",
        "GET /api/medical/underwriting-list-all (optional filters).",
        optional=["status", "keyword", "case_type", "page_no", "page_size"],
    ),
    "list_case_tobs": _a(
        "list_case_tobs", "List case TOB files", "read", ["case_ref_or_portal_id"], "documents",
        "GET /api/case/get-tobs/{caseID}.",
    ),
    "get_tob_benefits_cache": _a(
        "get_tob_benefits_cache", "TOB benefits cache", "read",
        ["case_ref_or_portal_id", "plan_category_id"], "documents",
        "GET /api/case/tob-benefits-cache/{caseID}/{category}.",
    ),
    "save_tob_benefits_cache": _a(
        "save_tob_benefits_cache", "Save TOB benefits cache", "write",
        ["case_ref_or_portal_id", "plan_category_id", "benefits_json"], "documents",
        "POST /api/case/tob-benefits-cache/save.",
        optional=["current_tob_file_path", "other_tob_file_path"],
    ),
    "get_member_plan_benefits": _a(
        "get_member_plan_benefits", "Member plan benefits", "read",
        ["case_ref_or_portal_id", "plan_id", "date_of_birth", "gender_id"], "members",
        "GET /api/case-member/plan-benefits.",
        optional=["plan_category_id"],
    ),
    "get_offer_letter": _a(
        "get_offer_letter", "Get offer letter", "read", ["case_ref_or_portal_id"], "quote",
        "Fetch existing or generate offer letter PDF link.",
    ),
    # --- Parity gaps (manual portal tasks → Max AI / email) ---
    "create_portal_task": _a(
        "create_portal_task", "Create portal task", "write",
        ["case_ref_or_portal_id", "task_title"], "documents",
        "Add a to-do on the case. The portal has no task list for cases, so it is saved as a [TASK] case note.",
        optional=["task_description", "task_items", "due_date", "priority", "task_type", "assignee"],
    ),
    "list_portal_tasks": _a(
        "list_portal_tasks", "List portal tasks", "read", ["case_ref_or_portal_id"], "documents",
        "List the case's to-dos (its [TASK] case notes).",
    ),
    "confirm_maf": _a(
        "confirm_maf", "Confirm MAF on case", "write", ["case_ref_or_portal_id"], "create",
        "Confirm the extracted MAF prefill (optional field corrections) and advance the intake case.",
        optional=["confirmed_by", "corrections"],
    ),
    "send_maf_link": _a(
        "send_maf_link", "Send MAF link to client", "write", ["case_ref_or_portal_id"], "create",
        "Email the client the signed MAF form link (or draft for approval in shadow mode).",
        optional=["confirmed_by"],
    ),
    "remap_tob": _a(
        "remap_tob", "Re-analyze / remap TOB", "write", ["case_ref_or_portal_id"], "documents",
        "Re-run analyze-tob on an attached TOB, upload to the case, and refresh benefits cache.",
        optional=["file_path", "file_paths", "tob_file_path", "plan_category_id", "location"],
    ),
    "patch_tob_text": _a(
        "patch_tob_text", "Patch TOB text (find/replace)", "write",
        ["case_ref_or_portal_id", "plan_category_id", "find_text", "replace_text"], "documents",
        "Constrained TOB HTML edit: find/replace text then save-tob-case.",
        optional=["replace_all"],
    ),
    "edit_tob_nl": _a(
        "edit_tob_nl", "Edit TOB (natural language)", "write",
        ["case_ref_or_portal_id", "plan_category_id", "tob_instruction"], "documents",
        "Heavy TOB content edit from Max AI / email: apply a natural-language instruction "
        "(limits, clauses, benefits wording) via structured find/replace or full HTML update, then save.",
        optional=["find_text", "replace_text", "replace_all"],
    ),
    "bulk_portal_action": _a(
        "bulk_portal_action", "Bulk action on many cases", "write",
        ["case_refs", "bulk_action_id"], "case_update",
        "Run the same portal write across multiple CS numbers (e.g. update loading on a list of cases).",
        optional=["loading", "status", "variation_names", "note_text", "discount", "raise"],
    ),
}


GROUP_LABELS: Dict[str, str] = {
    "create": "Create & intake",
    "quote": "Quote & offer",
    "case_update": "Case updates",
    "versions": "Versions",
    "variations": "Plan variations",
    "members": "Members & premium",
    "documents": "Notes & documents",
    "underwriting": "Medical underwriting",
    "renewals": "Renewals, claims & payment",
}


def routable_action_ids() -> List[str]:
    """Actions the LLM router may choose (excludes pipeline-owned)."""
    return [a.id for a in ACTIONS.values() if not a.pipeline_owned]


def actions_by_group() -> List[Tuple[str, str, List[PortalAction]]]:
    order = list(GROUP_LABELS.keys())
    grouped: Dict[str, List[PortalAction]] = {g: [] for g in order}
    for action in ACTIONS.values():
        grouped.setdefault(action.group, []).append(action)
    return [(g, GROUP_LABELS.get(g, g), grouped[g]) for g in order if grouped.get(g)]


def default_action_settings() -> Dict[str, Dict[str, object]]:
    """Per-action defaults: write → require_approval, read → auto, destructive → require_approval."""
    out: Dict[str, Dict[str, object]] = {}
    for action in ACTIONS.values():
        mode: ActionMode = "auto" if action.risk == "read" else "require_approval"
        if action.id in (
            "create_case",
            "send_offer_letter",
            "attach_maf",
            "merge_duplicate_census",
            "fix_compliance",
            "confirm_maf",
            "list_plan_variations",
            "list_portal_tasks",
        ):
            mode = "auto"
        if action.risk == "destructive":
            mode = "require_approval"
        out[action.id] = {
            "mode": mode,
            "allow_email": True,
            "allow_ask_max": True,
        }
    return out


def get_action(action_id: str) -> Optional[PortalAction]:
    return ACTIONS.get(action_id)
