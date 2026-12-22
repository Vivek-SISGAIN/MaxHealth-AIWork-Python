"""
Portal write ledger.

Every Broker Portal write goes through ``run_write``. It:
  * snapshots the case before and after (overview read-back),
  * verifies the change where the portal state allows it (loadings, member count, lost / confirmed status,
    premium moved, names removed) and says plainly when it cannot verify,
  * stores an undo recipe for reversible changes (variations, member add, loadings),
  * writes a ``PortalActionRun`` row and an audit entry.

Approval previews (``preview_lines``) read the portal and say what an approval will change, without writing.
Bulk batches (``run_bulk``) run one action over many cases: auto actions run, approval actions queue one
review item per case, and a dry run returns the previews only.

Settings rule: an action set to ``auto`` runs without a confirmation step. Previews and approvals only
apply to actions set to ``require_approval``.
"""
from __future__ import annotations

import re
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.agents.audit import audit
from app.agents.intake.portal_actions.catalog import get_action
from app.agents.intake.portal_actions.handlers import (
    PortalActionError,
    _as_name_list,
    _overview_members,
    get_case_overview,
    get_plan_variations,
    match_variations_by_name,
    pick_members_and_plan,
    resolve_portal_ids,
)
from app.agents.intake.portal_actions.resolve_case import resolve_intake_case
from app.agents.intake.portal_actions.slots import missing_required
from app.agents.models import IntakeCase, PortalActionRun, ReviewItem, ReviewReason, ReviewStatus

# Portal case status ids used by the Broker Portal (DRAFT=1, OFFERED=2, SOLD=3, LOST=4, EMAILED=5 ...).
STATUS_SOLD = 3
STATUS_LOST = 4

_LOADING_KEYS = (("maxMedical", "MaxHealth"), ("broker", "Broker"), ("tpa", "TPA"), ("dic", "DIC"))


# ---------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------
def _num(value: Any) -> Optional[float]:
    try:
        if value is None or value == "":
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _int(value: Any) -> Optional[int]:
    try:
        if value is None or value == "":
            return None
        return int(value)
    except (TypeError, ValueError):
        return None


def _norm(name: Any) -> str:
    return re.sub(r"\s+", " ", str(name or "")).strip().lower()


def _has_name(snapshot: Optional[Dict[str, Any]], name: str) -> bool:
    return any(_norm(n) == _norm(name) for n in (snapshot or {}).get("member_names") or [])


def _is_stub() -> bool:
    from app.integrations.broker_portal_client import get_broker_portal_client

    return getattr(get_broker_portal_client(), "mode", None) == "stub"


def _actor_for_ask(requested_by: Optional[str]) -> str:
    return f"user:{requested_by}" if requested_by else "user:ask_max"


# ---------------------------------------------------------------------------------------------
# snapshot / verify / undo
# ---------------------------------------------------------------------------------------------
def snapshot_case(numeric_id: str) -> Optional[Dict[str, Any]]:
    """Compact state of a case from the portal overview. None when unavailable (never blocks a write)."""
    if not numeric_id or not str(numeric_id).isdigit() or _is_stub():
        return None
    try:
        # Short timeout: a lagging new version must not stall the whole Ask Max plan.
        ov = get_case_overview(str(numeric_id), timeout=15.0)
    except Exception:
        return None
    if not isinstance(ov, dict):
        return None
    info = ov.get("loadingInfo") if isinstance(ov.get("loadingInfo"), dict) else {}
    members = _overview_members(ov)
    total = ov.get("totalPremium")
    if total in (None, ""):
        total = info.get("netPremium")
    return {
        "status_id": _int(ov.get("caseStatusID")),
        "status_name": ov.get("caseStatusName"),
        "member_count": len(members),
        "member_names": [str(m.get("name")) for m in members if m.get("name")],
        "loadings": {key: _num(info.get(key)) for key, _label in _LOADING_KEYS},
        "total_premium": _num(total),
    }


def verify_change(
    action_id: str,
    slots: Dict[str, Any],
    before: Optional[Dict[str, Any]],
    after: Optional[Dict[str, Any]],
) -> Dict[str, Any]:
    """Read-back checks. ``verified`` is None when the portal state cannot show the change."""
    if after is None:
        return {"verified": None, "checks": [], "text": "Re-read after the change was unavailable, so it is not verified."}
    checks: List[Dict[str, Any]] = []

    def check(label: str, ok: bool) -> None:
        checks.append({"label": label, "ok": bool(ok)})

    if action_id == "update_loading" and isinstance(slots.get("loading"), dict):
        for key, label in _LOADING_KEYS:
            want = _num(slots["loading"].get(key))
            got = (after.get("loadings") or {}).get(key)
            if want is not None and got is not None:
                check(f"{label} loading {got:g}%", abs(got - want) < 0.01)
    elif action_id == "add_member" and before:
        check("member added", after["member_count"] == before["member_count"] + 1)
    elif action_id == "delete_members":
        for name in _as_name_list(slots.get("member_names")):
            check(f"{name} removed", not _has_name(after, name))
    elif action_id == "mark_as_lost":
        check("status Lost", after.get("status_id") == STATUS_LOST)
    elif action_id == "confirm_case":
        check("status Sold (confirmed)", after.get("status_id") == STATUS_SOLD)
    elif action_id in ("apply_discount", "apply_raise") and before:
        if before.get("total_premium") is not None and after.get("total_premium") is not None:
            check("premium changed", before["total_premium"] != after["total_premium"])

    return summarize_checks(checks)


def summarize_checks(checks: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not checks:
        return {"verified": None, "checks": [], "text": "Accepted by the portal (no read-back check exists for this change)."}
    verified = all(c["ok"] for c in checks)
    failed = [c["label"] for c in checks if not c["ok"]]
    if verified:
        text = "Verified on the portal: " + "; ".join(c["label"] for c in checks) + "."
    else:
        text = ("Warning: the portal accepted the request, but reading the case back does not show this: "
                + "; ".join(failed) + ". Please check the case on the portal.")
    return {"verified": verified, "checks": checks, "text": text}


_VARIATION_WRITES = ("assign_variations", "remove_variations", "add_custom_variation")


def variation_readback(
    action_id: str, slots: Dict[str, Any], result: Any, numeric_id: str
) -> List[Dict[str, Any]]:
    """Re-list the case's assigned variations and check the ones just added / removed."""
    from app.agents.intake.portal_actions.handlers import execute_list_assigned_variations

    if action_id == "upload_case_tobs" and isinstance(result, dict):
        return _tob_readback(str(result.get("file_names") or ""), numeric_id)
    if action_id not in _VARIATION_WRITES or not isinstance(result, dict):
        return []
    adding = action_id != "remove_variations"
    if action_id == "add_custom_variation":
        name = ((result.get("request") or {}).get("name") or "").strip()
        rows = [{"description": name}] if name else []
    else:
        rows = result.get("assigned" if adding else "removed") or []
    rows = [r for r in rows if isinstance(r, dict)]
    if not rows:
        return []
    category = result.get("category_id") or slots.get("plan_category_id")
    try:
        listed = execute_list_assigned_variations(str(numeric_id), plan_category_id=category)
    except Exception:
        return []
    listed_rows = listed.get("variations") or []
    ids = {str(v.get("variationID")) for v in listed_rows if v.get("variationID") is not None}
    names = {_norm(n) for n in listed.get("variation_names") or []}
    # The portal shows custom options as "<name> (+250)".
    names |= {_norm(re.sub(r"\s*\([^)]*\)\s*$", "", str(v.get("variationName") or ""))) for v in listed_rows}
    wanted_on_case: Optional[bool] = None
    checks: List[Dict[str, Any]] = []
    for row in rows:
        vid = row.get("variationID") if row.get("variationID") is not None else row.get("id")
        name = str(row.get("description") or row.get("variationName") or row.get("name") or vid or "variation")
        if _int(vid) is not None and _int(vid) < 0:
            # A wanted variation is a request to underwriting; the portal flags the case instead of listing it.
            if wanted_on_case is None:
                try:
                    wanted_on_case = bool(get_case_overview(str(numeric_id), timeout=15.0).get("hasWantedVariation"))
                except Exception:
                    return []
            label = f"{name} {'recorded as a wanted variation' if adding else 'request withdrawn'}"
            checks.append({"label": label, "ok": wanted_on_case if adding else not wanted_on_case})
            continue
        present = (vid is not None and str(vid) in ids) or _norm(name) in names
        checks.append({"label": f"{name} {'on the case' if adding else 'removed'}", "ok": present if adding else not present})
    return checks


def _tob_readback(file_name: str, numeric_id: str) -> List[Dict[str, Any]]:
    """Re-read the case and check the uploaded file is its Current TOB."""
    from app.agents.intake.portal_actions.handlers import _creator, _headers, _ok

    if not file_name:
        return []
    try:
        creator = _creator()
        creator.ensure_auth()
        body = _ok(creator.http.get(f"{creator.broker_base}/api/case/get/{numeric_id}", headers=_headers(creator)), "case/get")
    except Exception:
        return []
    data = body.get("data") if isinstance(body.get("data"), dict) else body
    current = [_norm(n) for n in re.split(r"[,;]+", str((data or {}).get("tobFileNames") or "")) if n.strip()]
    return [{"label": f"Current TOB is {file_name}", "ok": _norm(file_name) in current}]


def undo_for(
    action_id: str,
    slots: Dict[str, Any],
    before: Optional[Dict[str, Any]],
    after: Optional[Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    """Reverse recipe for changes that have an exact inverse. None when the change cannot be reversed."""
    if action_id == "assign_variations":
        return {
            "action_id": "remove_variations",
            "slots": _pick(slots, "variation_names", "member_names", "plan_category_id"),
            "label": "Remove the variations that were added",
        }
    if action_id == "remove_variations":
        return {
            "action_id": "assign_variations",
            "slots": _pick(slots, "variation_names", "member_names", "plan_category_id"),
            "label": "Add back the variations that were removed",
        }
    if action_id == "add_member" and before and after and after["member_count"] == before["member_count"] + 1:
        member = slots.get("member") or {}
        name = member.get("name") or member.get("full_name")
        if name:
            return {"action_id": "delete_members", "slots": {"member_names": [name]}, "label": f"Remove {name}"}
    if action_id == "update_loading" and before:
        loadings = before.get("loadings") or {}
        if all(loadings.get(key) is not None for key, _l in _LOADING_KEYS):
            return {
                "action_id": "update_loading",
                "slots": {"loading": {key: loadings[key] for key, _l in _LOADING_KEYS}},
                "label": "Restore the previous loadings",
            }
    return None


def _pick(d: Dict[str, Any], *keys: str) -> Dict[str, Any]:
    return {k: d[k] for k in keys if d.get(k) not in (None, "", [])}


def verification_sentence(run: Optional[PortalActionRun]) -> str:
    if run is None or not run.verification:
        return ""
    return str((run.verification or {}).get("text") or "")


# ---------------------------------------------------------------------------------------------
# approval previews (read-only)
# ---------------------------------------------------------------------------------------------
def preview_lines(action_id: str, numeric_id: str, slots: Dict[str, Any]) -> List[str]:
    """What an approval would change, read from the portal. Best effort: never raises, never writes."""
    try:
        return _preview(action_id, str(numeric_id), slots)
    except Exception:
        return []


def _preview(action_id: str, nid: str, slots: Dict[str, Any]) -> List[str]:
    if _is_stub():
        return []
    snap = snapshot_case(nid)
    lines: List[str] = []
    if action_id == "update_loading" and isinstance(slots.get("loading"), dict) and snap:
        cur = snap.get("loadings") or {}
        parts = []
        for key, label in _LOADING_KEYS:
            new = _num(slots["loading"].get(key))
            old = cur.get(key)
            if new is not None:
                parts.append(f"{label} {('%g' % old) if old is not None else '?'}% → {'%g' % new}%")
        lines.append("Loadings: " + ", ".join(parts))
    elif action_id in ("assign_variations", "remove_variations"):
        ov = get_case_overview(nid)
        names = _as_name_list(slots.get("member_names")) or None
        member_ids, plan_id, cat = pick_members_and_plan(ov, names, slots.get("plan_category_id"))
        wanted = _as_name_list(slots.get("variation_names"))
        lines.append(f"Category {cat}, {len(member_ids)} member(s) in scope")
        if wanted:
            catalog = get_plan_variations(int(nid), plan_id, cat, member_ids)
            from app.agents.intake.portal_actions.handlers import mark_assigned

            # Custom / private variations aren't in the plan catalog: merge the portal's assigned list in.
            catalog = mark_assigned(catalog, str(nid), member_ids, int(plan_id), int(cat))
            _matched, unmatched = match_variations_by_name(
                catalog, wanted, prefer_selected=(action_id == "remove_variations")
            )
            lines.append(("Variations to " + ("add: " if action_id == "assign_variations" else "remove: ")) + ", ".join(wanted))
            if unmatched:
                lines.append("Not matched (nothing will change for these): " + ", ".join(unmatched))
            if action_id == "assign_variations" and _matched:
                selected = [r for r in catalog if isinstance(r, dict) and r.get("isSelected") is True]
                if selected:
                    lines.append(
                        f"Keeps the {len(selected)} variation(s) already on the case "
                        "(assign replaces the full list on the portal, so existing ones are sent again)."
                    )
    elif action_id == "delete_members" and snap:
        names = _as_name_list(slots.get("member_names"))
        found = [n for n in names if _has_name(snap, n)]
        missing = [n for n in names if not _has_name(snap, n)]
        if found:
            lines.append(f"Will remove {len(found)} member(s): " + ", ".join(found))
        if missing:
            lines.append("Not found on the case: " + ", ".join(missing))
    elif action_id == "add_member":
        m = slots.get("member") or {}
        bits = [str(m.get("name") or m.get("full_name") or "member")]
        if m.get("dob"):
            bits.append(f"DOB {m['dob']}")
        if m.get("relation"):
            bits.append(str(m["relation"]))
        lines.append("Adds " + ", ".join(bits) + f"; case has {snap['member_count'] if snap else '?'} member(s) now")
    elif action_id in ("apply_discount", "apply_raise") and snap:
        pct = slots.get("discount" if action_id == "apply_discount" else "raise")
        total = snap.get("total_premium")
        kind = "discount" if action_id == "apply_discount" else "raise"
        if total is not None:
            lines.append(f"Current total premium AED {total:,.2f}; {kind} of {pct}")
    elif action_id == "mark_as_lost" and snap:
        lines.append(f"Status {snap.get('status_name') or '?'} → Lost")
    elif action_id == "confirm_case" and snap:
        lines.append(f"Status {snap.get('status_name') or '?'} → Sold (confirmed)")
        docs = [d for d in (slots.get("documents") or []) if isinstance(d, dict)]
        if docs:
            lines.append(f"Uploads {len(docs)} verified document(s): " + ", ".join(f"{d.get('label') or d.get('portal_document_id')} ({d.get('filename')})" for d in docs[:10]))
    elif action_id == "reset_premium" and snap and snap.get("total_premium") is not None:
        lines.append(f"Current total premium AED {snap['total_premium']:,.2f} will be recalculated")
    return lines


# ---------------------------------------------------------------------------------------------
# the one way to write
# ---------------------------------------------------------------------------------------------
def run_write(
    db: Session,
    *,
    action_id: str,
    numeric_id: str,
    display: Optional[str],
    slots: Dict[str, Any],
    case: Optional[IntakeCase],
    actor: str,
    channel: str,
    undo_of_run_id: Optional[int] = None,
    summary: Optional[str] = None,
) -> Tuple[Dict[str, Any], PortalActionRun]:
    """Run a portal write with snapshots, verification, undo recipe and ledger row. Raises PortalActionError."""
    from app.agents.intake.portal_actions.executor import _run_handler

    from app.agents.intake import choices as _choices

    before = snapshot_case(str(numeric_id))
    offered_before = _choices.count()
    try:
        result = _run_handler(action_id, str(numeric_id), slots)
    except PortalActionError as exc:
        if _choices.count() > offered_before:
            # Max stopped to ask the user to pick (cards): nothing was sent to the portal, so it is not a run.
            raise
        db.add(
            PortalActionRun(
                case_id=case.id if case else None,
                action_id=action_id,
                channel=channel,
                actor=actor,
                portal_numeric_id=str(numeric_id),
                portal_display_id=display,
                slots=slots,
                status="failed",
                error=str(exc)[:2000],
                summary=summary,
                before=before,
                undo_of_run_id=undo_of_run_id,
            )
        )
        db.flush()
        raise

    nv = result.get("new_version") if isinstance(result, dict) else None
    # A new version is a clone: the original's "before" does not describe it, so compare nothing against it.
    edited = (result.get("edit_target") or {}).get("case_id") if isinstance(result, dict) else None
    target_id = str(nv.get("case_id")) if nv and nv.get("case_id") else str(edited or numeric_id)
    after = snapshot_case(target_id)
    # Only a write on the same case can be compared with the earlier snapshot.
    compare_before = before if target_id == str(numeric_id) else None
    verification = verify_change(action_id, slots, compare_before, after)
    if verification.get("verified") is None and after is not None:
        checks = variation_readback(action_id, slots, result, target_id)
        if checks:
            verification = summarize_checks(checks)
    # An undo is not undoable: reversing an undo would silently re-apply the original change.
    undo = None if (nv or undo_of_run_id) else undo_for(action_id, slots, compare_before, after)

    run = PortalActionRun(
        case_id=case.id if case else None,
        action_id=action_id,
        channel=channel,
        actor=actor,
        portal_numeric_id=str(numeric_id),
        portal_display_id=display,
        slots=slots,
        status="executed",
        summary=summary,
        before=before,
        after=after,
        verification=verification,
        new_version=nv,
        undo=undo,
        undo_of_run_id=undo_of_run_id,
    )
    db.add(run)
    db.flush()
    audit(
        db,
        "portal_action_run",
        "case",
        display or str(numeric_id),
        case_id=case.id if case else None,
        actor=actor,
        details={
            "run_id": run.id,
            "action_id": action_id,
            "channel": channel,
            "verified": verification.get("verified"),
            "undoable": bool(undo),
            "undo_of_run_id": undo_of_run_id,
        },
    )
    return result, run


def mark_undone(run: PortalActionRun, actor: str) -> None:
    run.status = "undone"
    run.undone_at = datetime.now(timezone.utc)
    run.undone_by = actor


def forget_idempotency(case: Optional[IntakeCase], action_id: str, numeric_id: Optional[str], slots: Dict[str, Any]) -> None:
    """After an undo, the same request may be made again, so drop its duplicate-guard entry."""
    if case is None or not numeric_id:
        return
    from app.agents.intake.portal_actions.executor import _idempotency_key

    details = dict(case.details or {})
    done = dict(details.get("portal_action_idempotency") or {})
    done.pop(_idempotency_key(action_id, str(numeric_id), slots), None)
    details["portal_action_idempotency"] = done
    case.details = details


def _undo_text(run: PortalActionRun, undo_label: str, verified_text: str) -> str:
    what = str(run.summary or run.action_id).rstrip(".")
    where = str(run.portal_display_id or run.portal_numeric_id or "")
    base = f"Undone: {what}." if where and where in what else f"Undone: {what} on {where}."
    return f"{base} {verified_text}".strip()


def request_undo(db: Session, run_id: int, *, actor: str) -> Dict[str, Any]:
    """Reverse a recorded change. Auto → runs now; require_approval → queued for approval (same rule as any write)."""
    from app.agents.intake.portal_actions.executor import _action_config

    run = db.get(PortalActionRun, run_id)
    if run is None:
        raise PortalActionError("I can't find that change in the ledger.")
    if run.status == "undone":
        raise PortalActionError("That change was already undone.")
    if run.status != "executed" or not run.undo:
        raise PortalActionError(
            "This change can't be undone automatically. Please revert it on the Broker Portal."
        )
    undo_action_id = str(run.undo.get("action_id"))
    undo_action = get_action(undo_action_id)
    if undo_action is None:
        raise PortalActionError("The undo step is not in the action catalog any more.")
    cfg = _action_config(db, undo_action_id)
    mode = str(cfg.get("mode") or "require_approval")
    if mode == "off":
        raise PortalActionError(f"Undo is turned off: “{undo_action.label}” is off in agent settings.")
    case = db.get(IntakeCase, run.case_id) if run.case_id else None
    undo_slots = dict(run.undo.get("slots") or {})
    display = run.portal_display_id or run.portal_numeric_id

    if mode == "auto":
        result, undo_run = run_write(
            db,
            action_id=undo_action_id,
            numeric_id=str(run.portal_numeric_id),
            display=display,
            slots=undo_slots,
            case=case,
            actor=actor,
            channel="undo",
            undo_of_run_id=run.id,
            summary=f"Undo: {run.summary or run.action_id}",
        )
        mark_undone(run, actor)
        forget_idempotency(case, run.action_id, run.portal_numeric_id, dict(run.slots or {}))
        audit(
            db,
            "portal_action_undone",
            "case",
            display,
            case_id=case.id if case else None,
            actor=actor,
            details={"run_id": run.id, "undo_run_id": undo_run.id, "undo_action_id": undo_action_id},
        )
        return {
            "outcome": "undone",
            "run_id": run.id,
            "undo_run_id": undo_run.id,
            "text": _undo_text(run, str(run.undo.get("label") or ""), verification_sentence(undo_run)),
            "result": result,
        }

    original = get_action(run.action_id)
    original_label = original.label if original else run.action_id
    review = ReviewItem(
        case_id=run.case_id,
        message_id=None,
        reason=ReviewReason.PORTAL_ACTION,
        summary=f"Undo: {original_label} on {display}"[:2000],
        payload={
            "action_id": undo_action_id,
            "slots": undo_slots,
            "portal_numeric_id": str(run.portal_numeric_id),
            "portal_display_id": display,
            "intake_case_id": run.case_id,
            "plan_summary": f"Undo: {original_label} on {display}",
            "undo_of_run_id": run.id,
            "via": "undo",
            "requested_by": actor,
            "dry_run": True,
        },
        status=ReviewStatus.OPEN,
    )
    db.add(review)
    db.flush()
    audit(
        db,
        "portal_action_undo_pending",
        "case",
        display,
        case_id=case.id if case else None,
        actor=actor,
        details={"run_id": run.id, "review_id": review.id},
    )
    return {"outcome": "undo_pending_approval", "run_id": run.id, "review_id": review.id}


def undo_last_for_case(db: Session, case: IntakeCase, *, actor: str) -> Dict[str, Any]:
    """Chat shortcut: 'undo that' reverses the most recent undoable change on this case."""
    runs = (
        db.query(PortalActionRun)
        .filter(PortalActionRun.case_id == case.id, PortalActionRun.status == "executed")
        .order_by(PortalActionRun.id.desc())
        .limit(20)
        .all()
    )
    target = next((r for r in runs if r.undo), None)
    if target is None:
        return {"outcome": "nothing_to_undo", "text": f"There is no recent change on {case.case_ref} that I can undo automatically."}
    return request_undo(db, target.id, actor=actor)


# ---------------------------------------------------------------------------------------------
# bulk batches
# ---------------------------------------------------------------------------------------------
def _resolve_for_batch(db: Session, ref: str) -> Tuple[IntakeCase, str, str]:
    from app.integrations.portal_case_context import ensure_intake_case

    resolution = resolve_intake_case(db, ref)
    if resolution.ambiguous:
        raise PortalActionError("more than one case matches; use the exact CS number")
    numeric = resolution.portal_numeric_id
    display = resolution.portal_display_id or ref
    if not numeric or not str(numeric).isdigit():
        if resolution.error and not resolution.portal_display_id:
            raise PortalActionError(resolution.error)
        numeric, display = resolve_portal_ids(str(display))
    try:
        case = ensure_intake_case(db, str(display))
    except Exception as exc:
        raise PortalActionError(f"could not open {display} in the intake list: {exc}") from exc
    return case, str(numeric), str(display)


def run_bulk(
    db: Session,
    *,
    action_id: str,
    slots: Dict[str, Any],
    case_refs: List[str],
    actor: str,
    dry_run: bool = True,
    max_cases: int = 50,
) -> Dict[str, Any]:
    from app.agents.intake.portal_actions.executor import _action_config, precheck_action
    from app.agents.intake.portal_actions.handlers_ext import format_result

    action = get_action(action_id)
    if action is None:
        raise PortalActionError(f"Unknown action “{action_id}”.")
    if action.risk == "read":
        raise PortalActionError("Batches are for changes. Reads do not need a batch.")
    cfg = _action_config(db, action_id)
    mode = str(cfg.get("mode") or "require_approval")
    if mode == "off":
        raise PortalActionError(f"“{action.label}” is turned off in agent settings.")

    refs = [r.strip() for r in dict.fromkeys(case_refs or []) if str(r).strip()][:max_cases]
    batch_id = uuid.uuid4().hex[:12]
    rows: List[Dict[str, Any]] = []
    for ref in refs:
        row: Dict[str, Any] = {"case_ref": ref}
        rows.append(row)
        try:
            case, numeric, display = _resolve_for_batch(db, ref)
        except PortalActionError as exc:
            row.update(status="skipped", error=str(exc))
            continue
        row.update(case_ref=case.case_ref, display_id=display, numeric_id=numeric)
        row_slots = {**slots, "case_ref_or_portal_id": display}
        missing = missing_required(action, row_slots)
        if missing:
            row.update(status="skipped", error=f"missing details: {', '.join(missing)}")
            continue
        try:
            pre = precheck_action(action_id, numeric)
        except Exception:
            pre = None
        if pre and pre.get("mode") == "blocked":
            row.update(status="skipped", error=pre.get("reason"))
            continue
        row["preview"] = preview_lines(action_id, numeric, row_slots)
        if dry_run:
            row["status"] = "preview"
            continue
        if mode == "auto":
            try:
                result, run = run_write(
                    db,
                    action_id=action_id,
                    numeric_id=numeric,
                    display=display,
                    slots=row_slots,
                    case=case,
                    actor=actor,
                    channel="bulk",
                    summary=f"{action.label} on {display}",
                )
            except PortalActionError as exc:
                row.update(status="failed", error=str(exc))
                continue
            from app.agents.intake.portal_actions.executor import after_portal_action

            after_portal_action(db, case, action_id, numeric, result, actor=actor)
            row.update(
                status="executed",
                run_id=run.id,
                verified=(run.verification or {}).get("verified"),
                text=format_result(action_id, result),
            )
        else:
            review = ReviewItem(
                case_id=case.id,
                message_id=None,
                reason=ReviewReason.PORTAL_ACTION,
                summary=f"{action.label} on {display} (batch {batch_id})"[:2000],
                payload={
                    "action_id": action_id,
                    "slots": row_slots,
                    "portal_numeric_id": numeric,
                    "portal_display_id": display,
                    "intake_case_id": case.id,
                    "plan_summary": f"{action.label} on {display}",
                    "preview": row["preview"],
                    "batch_id": batch_id,
                    "via": "bulk",
                    "requested_by": actor,
                    "dry_run": True,
                },
                status=ReviewStatus.OPEN,
            )
            db.add(review)
            db.flush()
            row.update(status="pending_approval", review_id=review.id)

    audit(
        db,
        "portal_action_bulk",
        "batch",
        batch_id,
        actor=actor,
        details={
            "action_id": action_id,
            "dry_run": dry_run,
            "requested": len(refs),
            "statuses": {s: sum(1 for r in rows if r.get("status") == s) for s in {r.get("status") for r in rows}},
        },
    )
    return {"batch_id": batch_id, "action_id": action_id, "dry_run": dry_run, "mode": mode, "rows": rows}


def serialize_run(run: PortalActionRun) -> Dict[str, Any]:
    undoable = bool(run.undo) and run.status == "executed"
    return {
        "id": run.id,
        "action_id": run.action_id,
        "summary": run.summary,
        "channel": run.channel,
        "actor": run.actor,
        "status": run.status,
        "error": run.error,
        "portal_display_id": run.portal_display_id,
        "portal_numeric_id": run.portal_numeric_id,
        "verified": (run.verification or {}).get("verified"),
        "verification_text": verification_sentence(run),
        "checks": (run.verification or {}).get("checks") or [],
        "new_version": run.new_version,
        "undoable": undoable,
        "undo_label": (run.undo or {}).get("label") if undoable else None,
        "undo_of_run_id": run.undo_of_run_id,
        "undone_at": run.undone_at.isoformat() if run.undone_at else None,
        "created_at": run.created_at.isoformat() if run.created_at else None,
    }
