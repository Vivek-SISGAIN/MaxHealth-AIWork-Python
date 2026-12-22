"""
Routing regression set for Ask Max.

Each case is (what a user types, the action Max should pick). ``None`` means "no portal action"
(a view, a greeting, or a question answered without a write). Run it after any prompt or catalog change:

    python -m app.agents.intake.routing_eval            # full run, prints accuracy and misses
    python -m app.agents.intake.routing_eval --limit 20 # quick smoke run

Only the routing decision is scored (the LLM call); nothing is sent to the Broker Portal.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

CASE_REF = "CS-160926-R110142-V7"

# expected = the action id, None (no portal action), or a tuple of acceptable answers where two
# readings are both correct (e.g. a virtual read and a catalog read).
CASES: List[Tuple[str, Any]] = [
    # notes
    ("add a note: client called, wants a revised quote", "add_case_note"),
    ("leave a note saying the broker will send the census tomorrow", "add_case_note"),
    ("show me the notes on this case", "list_case_notes"),
    ("what notes are on this case?", "list_case_notes"),
    ("delete note 12", "delete_case_note"),
    ("remove the note with id 7", "delete_case_note"),
    # history / versions / summary / census / sheets
    ("who changed this case recently?", "get_case_activity"),
    ("show the activity log", "get_case_activity"),
    ("give me the history of this case", "get_case_activity"),
    ("show me case activity for this case", "get_case_activity"),
    ("case activity for this case", "get_case_activity"),
    ("can you tell me case activity related to variations only", "get_case_activity"),
    ("show variation activity only", "get_case_activity"),
    ("compliance activity on this case", "get_case_activity"),
    ("show compliance issues on this case", "get_compliance_issues"),
    ("fix compliance on this case", "fix_compliance"),
    ("can u fix it", "fix_compliance"),
    ("can you fix it", "fix_compliance"),
    ("please fix this", "fix_compliance"),
    ("fix the DOH minimum premium", "fix_compliance"),
    ("raise premiums to DOH minimum", "fix_compliance"),
    ("clear the compliance errors", "fix_compliance"),
    ("check compliance on this case", "get_compliance_issues"),
    # Topic switches mid-case (must not stick to a prior offer/compliance intent)
    ("now show me case activity for this case", "get_case_activity"),
    ("instead show the members on this case", "show_members"),
    ("forget that, list the notes on this case", "list_case_notes"),
    ("by the way what are the loadings", "show_loadings"),
    ("actually check compliance on this case", "get_compliance_issues"),
    ("rather give me the offer letter", ("get_offer_letter", None)),
    ("why can't I generate the offer letter", "get_offer_readiness"),
    ("is the offer letter ready", "get_offer_readiness"),
    ("download the TOB for this case", "get_tob"),
    ("list all versions of this case", "get_case_versions"),
    ("which versions does this case have?", "get_case_versions"),
    ("give me the premium and loading summary", "get_case_summary"),
    ("what is the total premium on this case?", "get_case_summary"),
    ("give me the census file", "get_census"),
    ("send me the census list", "get_census"),
    ("get the rate sheet", "get_rate_sheet"),
    ("send the rate sheet pdf", "get_rate_sheet"),
    ("give me the detailed rate sheet", "get_detail_rate_sheet"),
    ("I need the detail ratesheet excel", "get_detail_rate_sheet"),
    ("show me the renewal offer", "get_renewal_offer"),
    ("compare the table of benefits", "compare_tob"),
    ("compare TOB for this case", "compare_tob"),
    ("show the underwriting summary", "get_underwriting_summary"),
    ("is there any medical underwriting on this case?", ("get_underwriting_summary", "list_underwriting")),
    ("show the quotation summary", "get_quotation_summary"),
    ("what does the quotation summary say?", "get_quotation_summary"),
    ("compare version 2 with version 3", "compare_versions"),
    ("list the brokers", "list_brokers"),
    ("which agents can I assign?", "list_brokers"),
    ("check the matching premium", "get_matching_premium"),
    # status / deal / lifecycle
    ("mark this case as lost, the client went with a competitor", "mark_as_lost"),
    ("this is lost, client said no", "mark_as_lost"),
    ("confirm this case, the client accepted", "confirm_case"),
    ("the client accepted the offer, mark it as sold", "confirm_case"),
    ("set the deal status to hot", "set_case_status"),
    ("make the deal warm", "set_case_status"),
    ("change the currency to USD", "change_currency"),
    ("switch this case to AED", "change_currency"),
    ("turn BOR on", "change_bor"),
    ("disable the BOR flag", "change_bor"),
    ("move this case back to active", "move_to_active"),
    ("restore the archived case to active", "move_to_active"),
    ("change the product to the gold plan", "update_product"),
    ("update the product on this case", "update_product"),
    ("delete this case from the portal", "delete_case"),
    ("assign this case to broker Alpha Insurance", "assign_broker_agent"),
    ("change the broker to Gulf Care and the agent to Sara", "assign_broker_agent"),
    ("update case fields: set the emirate to Dubai", "update_case"),
    ("create a new version of this case", "clone_version"),
    ("regenerate this case", "clone_version"),
    ("renew this case", "renewal"),
    # variations and loadings
    ("add Maternity variation", "assign_variations"),
    ("assign dental to this case", "assign_variations"),
    ("remove alternative medicine variation", "remove_variations"),
    ("take the Maternity variation off", "remove_variations"),
    ("add a custom variation called Physio top-up", "add_custom_variation"),
    ("set broker loading to 20%", "update_loading"),
    ("change the TPA loading to 4", "update_loading"),
    ("set MaxHealth loading to 15 and DIC to 3.75", "update_loading"),
    ("show the loadings on this case", (None, "show_loadings")),
    ("what loadings are on this case?", (None, "show_loadings")),
    ("show the variations on this case", "list_assigned_variations"),
    ("which plan variations are assigned?", "list_assigned_variations"),
    ("what variations can I add on this plan?", "list_plan_variations"),
    ("browse the plan variation catalog", "list_plan_variations"),
    ("confirm the maf for this case", "confirm_maf"),
    ("send maf link to the client", "send_maf_link"),
    ("create a task for missing eid", "create_portal_task"),
    ("reanalyze the tob on this case", "remap_tob"),
    ("edit the tob set dental to AED 3000", "edit_tob_nl"),
    ("in the tob change maternity wording", "edit_tob_nl"),
    ("compare version 1 with version 2", "compare_versions"),
    ("add a plan category", "add_member_category"),
    ("assign plan 4 to category 2", "assign_plan_to_category"),
    ("apply the matching premium of 120000", "apply_matching_premium"),
    # members
    ("add member John Doe born 01/02/1990 male spouse", "add_member"),
    ("add a new member Sara Khan, female, daughter, born 12/03/2015", "add_member"),
    ("change Sara's date of birth to 05/06/1988", "update_member"),
    ("update the nationality of Ali Hassan to Emirati", "update_member"),
    ("delete member John Doe", "delete_members"),
    ("remove Ann Lee and Bob Ray from the census", "delete_members"),
    ("move Ann Lee to category 2", "change_member_category"),
    ("apply a 10% discount", "apply_discount"),
    ("give everyone a 5% discount", "apply_discount"),
    ("apply a 7% raise", "apply_raise"),
    ("increase the premium by 3%", "apply_raise"),
    ("reset the premium", "reset_premium"),
    ("recalculate the premiums", "reset_premium"),
    ("reupload the census file", "reupload_census"),
    ("replace the census with the attached file", "reupload_census"),
    # communications / offers / underwriting / payments
    ("send the offer letter to the broker", "send_offer_letter"),
    ("generate and email the offer letter", "send_offer_letter"),
    ("email the quotation to the broker", "send_quotation"),
    ("send the quote to the client", "send_quotation"),
    ("send this case for review", "send_email_to_review"),
    ("email the review request", "send_email_to_review"),
    ("send the case to underwriting for Ali and Sara", "submit_underwriting"),
    ("list underwriting requests on this case", "list_underwriting"),
    ("send the payment link", "send_payment_link"),
    ("what claims does this case have?", "get_claim_info"),
    ("show me the claim info", "get_claim_info"),
    ("update the claim info with 5 claims totalling 20000", "update_claim_info"),
    ("apply the matching premium", "apply_matching_premium"),
    ("calculate matching premium for this case", "calculate_matching_premium"),
    ("load the TOB editor for category A", "edit_tob"),
    ("save the TOB HTML for category B", "save_tob"),
    ("show underwriting detail for UW-2024-001", "get_underwriting_detail"),
    ("list portal documents", "list_case_documents"),
    ("list payments on this case", "list_payments"),
    ("show members in category A detail view", "get_members_by_category"),
    ("what plans for product change to product 3", "list_product_change_plans"),
    ("upload the claim report PDF", "upload_claim_report"),
    ("preview compliance for these members", "preview_compliance"),
    ("delete the note on the case", "delete_case_note"),
    ("delete this case", "delete_case"),
    # views and chat that must not trigger a write
    ("give me the offer letter", (None, "get_offer_letter")),
    ("show the offer letter", (None, "get_offer_letter")),
    ("thanks, that's all", None),
    ("hello", None),
    ("what can you do?", None),
    ("is this case ready to send?", (None, "case_status", "case_overview")),
]


def run_eval(cases: Optional[List[Tuple[str, Optional[str]]]] = None, case_ref: str = CASE_REF) -> Dict[str, Any]:
    from app.agents.intake.ask_understand import understand_ask_max

    cases = list(cases or CASES)
    rows: List[Dict[str, Any]] = []
    started = time.time()
    for text, expected in cases:
        try:
            routed = understand_ask_max(text, known_case_ref=case_ref)
            got = routed.get("action_id")
            err = None
        except Exception as exc:  # keep scoring the rest of the set
            got, err = None, str(exc)[:200]
        accepted = expected if isinstance(expected, tuple) else (expected,)
        rows.append({"text": text, "expected": expected, "got": got, "ok": got in accepted, "error": err})
    correct = sum(1 for r in rows if r["ok"])
    misses = [r for r in rows if not r["ok"]]
    return {
        "total": len(rows),
        "correct": correct,
        "accuracy": round(correct / len(rows), 3) if rows else 0.0,
        "seconds": round(time.time() - started, 1),
        "misses": misses,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Ask Max routing regression run")
    parser.add_argument("--limit", type=int, default=0, help="only the first N cases")
    parser.add_argument("--min-accuracy", type=float, default=0.0, help="exit non-zero below this accuracy")
    args = parser.parse_args(argv)
    cases = CASES[: args.limit] if args.limit else CASES
    report = run_eval(cases)
    print(json.dumps({k: v for k, v in report.items() if k != "misses"}, indent=2))
    for m in report["misses"]:
        print(f"MISS  {m['text']!r}  expected={m['expected']}  got={m['got']}" + (f"  error={m['error']}" if m["error"] else ""))
    return 0 if report["accuracy"] >= args.min_accuracy else 1


if __name__ == "__main__":
    sys.exit(main())
