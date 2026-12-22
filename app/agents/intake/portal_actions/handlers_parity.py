"""
Parity handlers that close remaining Broker Portal manual-task gaps for Max AI / email.

Covers: plan variation catalog, portal tasks, MAF confirm/link, TOB remap + constrained
edits, claim-info NL parsing, version compare by V1/V2, renewal census auto-find,
and multi-case bulk runs.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple  # noqa: F401 — Tuple used by helpers

from app.agents.intake.portal_actions.handlers import (
    PortalActionError,
    _as_name_list,
    _creator,
    _headers,
    _ok,
    get_case_overview,
    get_plan_variations,
    pick_members_and_plan,
    _variation_category,
    _variation_title,
)


def execute_list_plan_variations(
    nid: str,
    member_names: Optional[List[str]] = None,
    plan_category_id: Optional[Any] = None,
) -> Dict[str, Any]:
    """Browse the full plan variation catalog (not only assigned options)."""
    overview = get_case_overview(nid)
    member_ids, plan_id, category_id = pick_members_and_plan(overview, member_names, plan_category_id)
    catalog = get_plan_variations(int(nid), int(plan_id), int(category_id), member_ids)
    by_cat: Dict[str, List[str]] = {}
    flat: List[Dict[str, Any]] = []
    for row in catalog or []:
        if not isinstance(row, dict):
            continue
        title = _variation_title(row)
        cat = _variation_category(row) or "Other"
        selected = row.get("isSelected") is True
        if not title:
            continue
        label = f"{title}{' ✓' if selected else ''}"
        by_cat.setdefault(cat, []).append(label)
        flat.append(
            {
                "variationID": row.get("variationID") or row.get("id") or row.get("variationId"),
                "description": title,
                "category": cat,
                "isSelected": selected,
                "additionalPremium": row.get("additionalPremium") or row.get("premium"),
            }
        )
    lines = [f"Plan variation catalog for case {nid} (plan {plan_id}, category {category_id}):"]
    for cat, opts in by_cat.items():
        lines.append(f"• {cat}: " + "; ".join(opts[:12]) + ("…" if len(opts) > 12 else ""))
    if not flat:
        lines.append("No catalog options returned for this plan/category.")
    return {
        "variations": flat,
        "by_category": by_cat,
        "plan_id": plan_id,
        "category_id": category_id,
        "member_ids": member_ids,
        "summary": "\n".join(lines),
    }


def _resolve_version_id(nid: str, token: Any) -> int:
    """Accept numeric portal case id, or V1 / version 2 / 1 relative to get-case-versions."""
    from app.agents.intake.portal_actions.handlers_ext import execute_get_case_versions, _data, _get

    if token is None or token == "":
        raise PortalActionError("Tell me which versions to compare (for example V1 and V2).")
    raw = str(token).strip()
    if raw.isdigit() and int(raw) > 20:
        # Likely an absolute case version id
        return int(raw)
    m = re.search(r"v?\s*(\d+)$", raw, re.I)
    if not m and raw.isdigit():
        m = re.match(r"(\d+)$", raw)
    if not m:
        raise PortalActionError(f"I couldn't read version “{token}”. Use V1, V2, or the portal version id.")
    want = int(m.group(1))
    rows = _data(_get(f"/api/case/get-case-versions/{nid}", "get-case-versions")) or []
    if not isinstance(rows, list) or not rows:
        # Fallback: treat as absolute id
        if raw.isdigit():
            return int(raw)
        raise PortalActionError("This case has no version list to resolve V1/V2 against.")
    for r in rows:
        try:
            if int(r.get("versionNo") or 0) == want:
                cid = r.get("caseID") or r.get("id") or r.get("caseId")
                return int(cid)
        except (TypeError, ValueError):
            continue
    raise PortalActionError(
        f"Version V{want} was not found. Available: "
        + ", ".join(f"V{r.get('versionNo')}" for r in rows if r.get("versionNo") is not None)
    )


def execute_compare_versions_smart(nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    from app.agents.intake.portal_actions.handlers import execute_compare_versions

    first = slots.get("case_first_version_id") or slots.get("version_a") or slots.get("first_version")
    second = slots.get("case_second_version_id") or slots.get("version_b") or slots.get("second_version")
    # Allow "compare V1 and V2" packed into version_pair
    pair = slots.get("version_pair") or slots.get("versions")
    if (not first or not second) and isinstance(pair, (list, tuple)) and len(pair) >= 2:
        first, second = pair[0], pair[1]
    if (not first or not second) and isinstance(pair, str):
        bits = re.findall(r"v?\d+", pair, flags=re.I)
        if len(bits) >= 2:
            first, second = bits[0], bits[1]
    a = _resolve_version_id(nid, first)
    b = _resolve_version_id(nid, second)
    body = execute_compare_versions(a, b)
    return {
        "response": body,
        "case_first_version_id": a,
        "case_second_version_id": b,
        "summary": body.get("message")
        or f"Compared version ids {a} and {b}."
        + (f" Diff keys: {', '.join(list((body.get('data') or body).keys())[:8])}." if isinstance(body, dict) else ""),
    }


# The Broker Portal has no task list for cases (.NET CRM tasks belong to CRM accounts and the portal UI has no
# task screen), so a case "task" is kept as a case note starting with [TASK]: visible on the case's Notes tab.
_TASK_PREFIX = "[TASK]"


def execute_create_portal_task(nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    """Add a work item to the case as a [TASK] case note."""
    title = str(slots.get("task_title") or slots.get("title") or slots.get("subject") or "").strip()
    if not title:
        raise PortalActionError("Give me a task title (for example “Missing Emirates ID”).")
    items = slots.get("task_items") or slots.get("items") or []
    if isinstance(items, str):
        items = [items]
    description = str(slots.get("task_description") or slots.get("description") or "").strip()
    if items and not description:
        description = "\n".join(f"- {x}" for x in items)
    due = str(slots.get("due_date") or slots.get("task_due_date") or "").strip()
    who = str(slots.get("assignee") or slots.get("assigned_to") or "").strip()
    note = f"{_TASK_PREFIX} {title}"
    if due:
        note += f" (due {due})"
    if who:
        note += f" — for {who}"
    if description:
        note += f"\n{description}"
    from app.agents.intake.portal_actions.handlers_ext import execute_add_case_note

    note_out = execute_add_case_note(nid, note, {})
    return {
        "note": note_out,
        "summary": f"Added the task “{title}” to the case's Notes (the portal keeps case tasks as notes).",
    }


def execute_list_portal_tasks(nid: str, slots: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """Case tasks = the case's [TASK] notes."""
    from app.agents.intake.portal_actions.handlers_ext import execute_list_case_notes

    notes = execute_list_case_notes(nid).get("notes") or []
    rows = [r for r in notes if isinstance(r, dict) and str(r.get("note") or r.get("text") or "").startswith(_TASK_PREFIX)]
    lines = []
    for r in rows[:30]:
        text = str(r.get("note") or r.get("text") or "")[len(_TASK_PREFIX):].strip().split("\n")[0]
        when = r.get("createDateDisplay") or r.get("createdOn") or ""
        lines.append(f"- [{r.get('id')}] {text}" + (f" (added {when})" if when else ""))
    return {
        "tasks": rows,
        "summary": ("Tasks on this case:\n" + "\n".join(lines)) if lines else "There are no tasks (task notes) on this case.",
    }


def _find_intake_case(db, case_ref: str):
    from app.agents.models import IntakeCase

    ref = str(case_ref or "").strip().upper()
    case = db.query(IntakeCase).filter(IntakeCase.case_ref == ref).first()
    if case is None:
        case = (
            db.query(IntakeCase)
            .filter(IntakeCase.portal_case_id == str(case_ref))
            .order_by(IntakeCase.id.desc())
            .first()
        )
    return case


def execute_confirm_maf_action(case_ref: str, slots: Dict[str, Any], db=None) -> Dict[str, Any]:
    from app.agents.db import agent_session
    from app.agents.intake.pipeline import confirm_maf

    def _run(session) -> Dict[str, Any]:
        case = _find_intake_case(session, case_ref)
        if case is None:
            raise PortalActionError(f"No intake case found for {case_ref}.")
        if not (case.details or {}).get("maf_prefill"):
            raise PortalActionError(f"No MAF prefill to confirm on {case.case_ref}.")
        confirmed_by = str(slots.get("confirmed_by") or slots.get("requested_by") or "max_ai").strip()
        corrections = slots.get("corrections") or {}
        if not isinstance(corrections, dict):
            corrections = {}
        confirm_maf(session, case, confirmed_by, corrections)
        return {
            "case_ref": case.case_ref,
            "status": case.status,
            "summary": f"MAF confirmed on {case.case_ref} by {confirmed_by}. Case status is now {case.status}.",
        }

    if db is not None:
        return _run(db)
    with agent_session() as session:
        return _run(session)


def execute_send_maf_link_action(case_ref: str, slots: Dict[str, Any], db=None) -> Dict[str, Any]:
    from app.agents.db import agent_session
    from app.agents.intake.pipeline import IntakeConfig
    from app.config import settings
    from app.services import broker_comms

    if not settings.MAF_LINK_SECRET:
        raise PortalActionError("MAF link secret is not configured on the agent.")

    def _run(session) -> Dict[str, Any]:
        case = _find_intake_case(session, case_ref)
        if case is None:
            raise PortalActionError(f"No intake case found for {case_ref}.")
        recipient = broker_comms.outbound_contact(case.broker_email, case.client_email)
        if not recipient:
            # Without an address nothing can be delivered; never record it as "sent".
            raise PortalActionError(
                f"There's no client or broker email on {case.case_ref}, so I can't send the MAF link. "
                "Which email address should get it?"
            )
        req = broker_comms.send_maf_link(session, case, IntakeConfig.load(session))
        status = str(getattr(req, "status", "") or "").lower()
        if "review" in status or "pending" in status:
            text = f"The MAF link email for {case.case_ref} is drafted and waiting for approval (to {recipient})."
        elif "sent" in status:
            text = f"MAF link sent to {recipient} for {case.case_ref}."
        else:
            text = f"The MAF link email for {case.case_ref} is queued to {recipient}."
        return {"request_id": getattr(req, "id", None), "summary": text}

    if db is not None:
        return _run(db)
    with agent_session() as session:
        return _run(session)


def _dedupe_paths(paths: List[str]) -> List[str]:
    seen: set = set()
    out: List[str] = []
    for p in paths:
        key = str(p).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out


def _unique_tob_names(raw: Any) -> str:
    """Collapse 'file.pdf, file.pdf' → 'file.pdf' so Current TOB does not show duplicates."""
    if isinstance(raw, list):
        parts = [str(x).strip() for x in raw if str(x).strip()]
    else:
        parts = [p.strip() for p in re.split(r"[,;]+", str(raw or "")) if p.strip()]
    seen: set = set()
    out: List[str] = []
    for p in parts:
        key = p.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return ", ".join(out)


def execute_remap_tob(nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    """Re-analyze an attached TOB and refresh benefits cache for a plan category."""
    from app.integrations.broker_case_create import BrokerCaseCreator
    from app.integrations.tob_processing import _upload_tobs_to_portal

    paths: List[str] = []
    if isinstance(slots.get("file_paths"), list):
        paths.extend(str(p) for p in slots["file_paths"] if p)
    if slots.get("file_path"):
        paths.append(str(slots["file_path"]))
    if slots.get("tob_file_path"):
        paths.append(str(slots["tob_file_path"]))
    paths = _dedupe_paths([p for p in paths if Path(p).is_file()])
    if not paths:
        raise PortalActionError(
            "Attach the TOB PDF (or give tob_file_path) and ask me to re-analyze / remap benefits."
        )
    cat = slots.get("plan_category_id") or slots.get("category") or "A"
    try:
        cat_id = int(cat) if str(cat).isdigit() else 1
    except (TypeError, ValueError):
        cat_id = 1
    creator = BrokerCaseCreator()
    creator.ensure_auth()

    # When upload_case_tobs already ran in this plan, do NOT upload again — that duplicates
    # Current TOB rows (same PDF under category A and B).
    skip_upload = bool(
        slots.get("skip_tob_upload")
        or slots.get("tob_already_uploaded")
        or slots.get("already_uploaded")
    )
    upload_meta: Dict[str, Any] = {}
    uploaded_names = _unique_tob_names(
        slots.get("current_tob_file_path") or slots.get("tob_file_names") or slots.get("uploaded_tob_names") or ""
    )
    if not skip_upload:
        upload_meta = _upload_tobs_to_portal(creator, paths, portal_case_id=str(nid))
        status = int(upload_meta.get("status") or 0)
        portal_msg = str(upload_meta.get("message") or "").strip()
        uploaded_names = _unique_tob_names(upload_meta.get("file_names") or uploaded_names)
        if (
            status >= 400
            or upload_meta.get("is_success") is False
            or "not valid tob" in portal_msg.lower()
            or not uploaded_names
        ):
            raise PortalActionError(
                portal_msg
                or (
                    f"TOB upload to case {nid} failed"
                    + (f" ({status})" if status else "")
                    + ". Check the PDF is a valid Table of Benefits and try again."
                )
            )
        try:
            from app.agents.intake.portal_actions.handlers import execute_update_case

            execute_update_case(str(nid), {"tobFileNames": uploaded_names})
        except Exception as bind_exc:
            raise PortalActionError(
                f"TOB file uploaded but Current TOB was not updated on the case: {bind_exc}"
            ) from bind_exc
    elif not uploaded_names:
        # Remap-only: prefer the name already on the case.
        try:
            ov = get_case_overview(nid)
            uploaded_names = _unique_tob_names(
                ov.get("currentlyUsedTOBFilePath") or ov.get("tobFileNames") or Path(paths[0]).name
            )
        except Exception:
            uploaded_names = Path(paths[0]).name

    # analyze-tob counts families, not people: 1–2 families (principal + spouse + children …) is
    # Individual and always MaxWell, whatever the TOB looks like.
    members = 1
    try:
        from app.agents.intake.portal_actions.handlers import _overview_members
        from app.integrations.family_units import family_unit_summary

        people = _overview_members(get_case_overview(nid))
        members = max(1, int(family_unit_summary(people)["total_members_for_recommendation"] or 1))
    except Exception:
        pass
    analyze = creator.analyze_tob(total_members=members, tob_paths=paths, manual=False, category=str(cat))
    extract = None
    try:
        extract = creator.extract_benefits(paths, category=str(cat), location=str(slots.get("location") or "Dubai"))
    except Exception:
        extract = None
    # Persist benefits cache when we have structured benefits
    cache_saved = None
    benefits = None
    if isinstance(extract, dict):
        benefits = extract.get("benefits") or extract.get("current_tobs") or extract
    if benefits is not None:
        from app.agents.intake.portal_actions.handlers_ext import execute_save_tob_benefits_cache

        try:
            cache_saved = execute_save_tob_benefits_cache(
                nid,
                {
                    "plan_category_id": cat_id,
                    "benefits_json": benefits,
                    "current_tob_file_path": uploaded_names,
                },
            )
        except Exception as exc:
            cache_saved = {"error": str(exc)}
    product = None
    if isinstance(analyze, dict):
        product = analyze.get("product_name") or analyze.get("recommended_product") or analyze.get("product_id")
    return {
        "analyze": analyze,
        "extract": extract,
        "uploaded": uploaded_names,
        "upload_meta": upload_meta,
        "cache": cache_saved,
        "summary": (
            (f"Re-analyzed TOB on case {nid} ({uploaded_names}). " if skip_upload else f"Uploaded TOB onto case {nid} ({uploaded_names}). ")
            + f"Category {cat}. "
            + (f"Suggested product/network signal: {product}. " if product else "")
            + ("Benefits cache updated. " if cache_saved and not (cache_saved or {}).get("error") else "")
            + "Review assigned plan / variations next if the product should change."
        ),
    }


_ROW_RE = re.compile(r"(?is)<tr\b[^>]*>(.*?)</tr>")
_CELL_RE = re.compile(r"(?is)<t([dh])\b[^>]*>(.*?)</t\1>")


def _cell_text(inner: str) -> str:
    import html as _html

    text = re.sub(r"(?i)<br\s*/?>", " ", inner or "")
    text = _html.unescape(re.sub(r"<[^>]+>", " ", text))
    return re.sub(r"\s+", " ", text).strip()


def _norm_cell(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("\u00a0", " ")).strip().lower()


def _tob_rows(content: str) -> List[List[Tuple[int, int, str]]]:
    """Table rows as [(inner_start, inner_end, text)] per cell, offsets into content."""
    rows = []
    for row in _ROW_RE.finditer(content):
        cells = []
        for cell in _CELL_RE.finditer(row.group(1)):
            start = row.start(1) + cell.start(2)
            cells.append((start, start + len(cell.group(2)), _cell_text(cell.group(2))))
        if cells:
            rows.append(cells)
    return rows


def _set_cell(inner: str, old_text: str, new_text: str) -> str:
    """New inner HTML for a cell: keep its tags, change only the text."""
    import html as _html

    new_esc = _html.escape(new_text, quote=False)
    if "<" not in inner:
        return new_esc
    if old_text and old_text in inner:
        return inner.replace(old_text, new_esc, 1)
    pattern = re.compile(r"\s*".join(re.escape(w) for w in old_text.split()), re.I) if old_text else None
    if pattern and pattern.search(inner):
        return pattern.sub(lambda _m: new_esc, inner, count=1)
    return new_esc


def _apply_cell_op(content: str, find: str, replace: str, replace_all: bool) -> Tuple[str, int]:
    """Edit table cells: "label | value" → "label | new value" (or "label value" written as one phrase when
    the label and value sit in neighbouring cells). Only cells whose text changes are rewritten."""
    if "|" in find:
        f_parts = [p.strip() for p in find.split("|")]
        r_parts = [p.strip() for p in str(replace).split("|")]
        if len(f_parts) != len(r_parts):
            return content, 0
        splits = [(f_parts, r_parts)]
    else:
        splits = []
        f_words, r_text = find.split(), str(replace).strip()
        for k in range(1, len(f_words)):
            head, tail = " ".join(f_words[:k]), " ".join(f_words[k:])
            if r_text.lower().startswith(head.lower() + " "):
                splits.append(([head, tail], [head, r_text[len(head):].strip()]))
    edits: List[Tuple[int, int, str]] = []
    for f_parts, r_parts in splits:
        want = [_norm_cell(p) for p in f_parts]
        for cells in _tob_rows(content):
            texts = [_norm_cell(c[2]) for c in cells]
            for i in range(len(cells) - len(want) + 1):
                if texts[i:i + len(want)] != want:
                    continue
                for j, (old, new) in enumerate(zip(f_parts, r_parts)):
                    if _norm_cell(old) != _norm_cell(new):
                        s, e, text = cells[i + j]
                        edits.append((s, e, _set_cell(content[s:e], text, new)))
                if not replace_all:
                    break
            if edits and not replace_all:
                break
        if edits:
            break
    for s, e, new_inner in sorted(edits, key=lambda x: x[0], reverse=True):
        content = content[:s] + new_inner + content[e:]
    return content, len(edits)


def _cells_present(content: str, text: str) -> bool:
    """True when neighbouring table cells already read "a | b" (the value an edit would set)."""
    want = [_norm_cell(p) for p in str(text).split("|")]
    for cells in _tob_rows(content):
        texts = [_norm_cell(c[2]) for c in cells]
        for i in range(len(cells) - len(want) + 1):
            if texts[i:i + len(want)] == want:
                return True
    return False


def _apply_html_replacements(content: str, ops: List[Dict[str, Any]]) -> Tuple[str, List[str]]:
    """Apply find/replace ops; returns (new_html, notes)."""
    notes: List[str] = []
    out = content
    for op in ops or []:
        if not isinstance(op, dict):
            continue
        find = str(op.get("find") or op.get("old") or op.get("from") or "").strip()
        replace = op.get("replace")
        if replace is None:
            replace = op.get("new") or op.get("to")
        if not find or replace is None:
            continue
        replace = str(replace)
        replace_all = bool(op.get("replace_all") or op.get("all"))
        n = 0 if "|" in find else out.count(find)
        if n == 0:
            out2, n = _apply_cell_op(out, find, replace, replace_all)
            if n:
                out = out2
                notes.append(f"replaced “{find}” → “{replace}” (table cell, {n}×)")
                continue
            if "|" in find:
                # Already what was asked (a repeated or "all categories" run): not a miss.
                if replace != find and _cells_present(out, replace):
                    notes.append(f"already up to date: “{replace}”")
                else:
                    notes.append(f"missed: “{find}”")
                continue
            pattern = re.compile(re.escape(find), re.I)
            out2, n = pattern.subn(replace, out, count=0 if replace_all else 1)
            if n == 0:
                if replace and re.search(re.escape(replace), out, re.I):
                    notes.append(f"already up to date: “{replace}”")
                else:
                    notes.append(f"missed: “{find}”")
                continue
            out = out2
            notes.append(f"replaced “{find}” → “{replace}” ({n}×, case-insensitive)")
        else:
            out = out.replace(find, replace, n if replace_all else 1)
            notes.append(f"replaced “{find}” → “{replace}” ({n if replace_all else 1}×)")
    return out, notes


def _plain_tob_excerpt(html: str, max_chars: int = 14000) -> str:
    rows = _tob_rows(html or "")
    if len(rows) >= 5:
        # One table row per line, cells joined by " | " (the shape edit ops use for find/replace).
        lines = [" | ".join(c[2][:160] for c in cells) for cells in rows]
        text = "\n".join(l for l in lines if l.strip(" |"))
        return text if len(text) <= max_chars else text[:max_chars] + "\n…[truncated]"
    text = re.sub(r"(?is)<script[^>]*>.*?</script>", " ", html or "")
    text = re.sub(r"(?is)<style[^>]*>.*?</style>", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + " …[truncated]"


def execute_patch_tob_text(nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    """Constrained TOB edit: find/replace plain text inside the HTML editor content."""
    from app.agents.intake.portal_actions.handlers_ext import execute_edit_tob, execute_save_tob

    find = str(slots.get("find_text") or slots.get("tob_find") or "").strip()
    replace = slots.get("replace_text")
    if replace is None:
        replace = slots.get("tob_replace")
    if not find:
        raise PortalActionError("Tell me which TOB text to find (find_text).")
    if replace is None:
        raise PortalActionError("Tell me the replacement text (replace_text).")
    edited = execute_edit_tob(nid, slots.get("plan_category_id"))
    tob = edited.get("tob") or {}
    content = str(tob.get("content") or tob.get("Content") or "")
    if not content:
        raise PortalActionError("Editable TOB content was empty for that category.")
    content, notes = _apply_html_replacements(
        content, [{"find": find, "replace": str(replace), "replace_all": bool(slots.get("replace_all"))}]
    )
    if any(n.startswith("missed:") for n in notes):
        raise PortalActionError(f"I couldn't find “{find}” in the TOB HTML for that category.")
    saved = execute_save_tob(
        nid,
        {
            "plan_category_id": slots.get("plan_category_id"),
            "tob_payload": {
                "content": content,
                "name": tob.get("name") or tob.get("Name"),
                "planID": tob.get("planID") or tob.get("PlanID"),
                "filePath": tob.get("filePath") or tob.get("FilePath"),
                "fileUrl": tob.get("fileUrl") or tob.get("FileUrl"),
            },
        },
    )
    return {
        "replacements": notes,
        "save": saved,
        "summary": f"Updated TOB text: {'; '.join(notes)}.",
    }


def execute_edit_tob_nl(nid: str, slots: Dict[str, Any]) -> Dict[str, Any]:
    """
    Best-effort heavy TOB content editing from Max AI / email.

    Strategy (most reliable first):
      1. Explicit find/replace slots → apply directly
      2. LLM returns structured ops (find/replace list) from the instruction + plain-text excerpt
      3. For smaller HTML, LLM may return full updated HTML
    Then save via save-tob-case.
    """
    from app.agents.intake.portal_actions.handlers_ext import execute_edit_tob, execute_save_tob
    from app.agents.llm import complete_json, truncate

    instruction = str(
        slots.get("tob_instruction")
        or slots.get("instruction")
        or slots.get("edit_instruction")
        or slots.get("note_text")
        or ""
    ).strip()
    find = str(slots.get("find_text") or slots.get("tob_find") or "").strip()
    replace = slots.get("replace_text")
    if replace is None:
        replace = slots.get("tob_replace")

    if not instruction and not find:
        raise PortalActionError(
            "Tell me how to edit the TOB (for example: set Dental to AED 3,000, or replace “X” with “Y”)."
        )

    # Simple path when find/replace already provided
    if find and replace is not None and not instruction:
        return execute_patch_tob_text(nid, slots)

    edited = execute_edit_tob(nid, slots.get("plan_category_id"))
    tob = edited.get("tob") or {}
    content = str(tob.get("content") or tob.get("Content") or "")
    if not content:
        raise PortalActionError("Editable TOB content was empty for that category.")

    notes: List[str] = []
    # Combine explicit find/replace with NL instruction
    if find and replace is not None:
        content, notes = _apply_html_replacements(
            content, [{"find": find, "replace": str(replace), "replace_all": bool(slots.get("replace_all"))}]
        )

    if instruction:
        excerpt = _plain_tob_excerpt(content)
        system = (
            "You edit UAE health-insurance Table of Benefits (TOB) HTML for a broker portal. "
            "Return JSON only with this shape:\n"
            "{\n"
            '  "summary": "short description of what you changed",\n'
            '  "ops": [{"find": "exact existing text", "replace": "new text", "replace_all": false}],\n'
            '  "html": null\n'
            "}\n"
            "Rules:\n"
            "- Prefer ops. The excerpt shows each table row on one line with its cells joined by ' | ' "
            "(benefit | limit | notes). To change a table value, copy the row's leading cells exactly and change "
            "only the value, e.g. find 'Dental Limit | AED 4,000' and replace 'Dental Limit | AED 3,000'. "
            "For text inside one cell, find an exact substring of that cell.\n"
            "- Keep HTML structure/tags intact; only change benefit wording, limits, co-pays, "
            "network notes, or similar content the broker asked for.\n"
            "- Do not invent benefits that are not in the TOB.\n"
            "- If the document is small and ops are awkward, you may set html to the FULL updated HTML "
            "and leave ops empty — only when you can safely reproduce the whole document.\n"
            "- If you cannot apply the request safely, return ops=[] and summary explaining why."
        )
        user = (
            f"Broker instruction:\n{instruction}\n\n"
            f"Plain-text excerpt of current TOB:\n{excerpt}\n\n"
        )
        # Include a truncated HTML sample so values inside tags are visible
        if len(content) <= 60000:
            user += f"Current HTML (may be truncated):\n{truncate(content, 50000)}\n"
        else:
            user += f"Current HTML is large ({len(content)} chars); rely on the excerpt and precise find strings.\n"

        try:
            data = complete_json(system, user, temperature=0.0)
        except Exception as exc:
            raise PortalActionError(f"I couldn't plan the TOB edit: {exc}") from exc

        ops = data.get("ops") if isinstance(data, dict) else None
        html_out = data.get("html") if isinstance(data, dict) else None
        llm_summary = str((data or {}).get("summary") or "").strip()

        applied = False
        if isinstance(ops, list) and ops:
            content, op_notes = _apply_html_replacements(content, ops)
            notes.extend(op_notes)
            applied = any(not n.startswith("missed:") for n in op_notes)
        if not applied and isinstance(html_out, str) and html_out.strip():
            # Guard: don't accept tiny/garbage replacements of large docs
            if len(content) > 2000 and len(html_out) < max(500, int(len(content) * 0.35)):
                raise PortalActionError(
                    "The model returned HTML that looks too short to replace this TOB safely. "
                    "Try a more specific instruction (e.g. the exact current value to change)."
                )
            content = html_out
            notes.append("replaced full HTML from model")
            applied = True
        if not applied:
            detail = llm_summary or "no safe replacements were found"
            missed = [n for n in notes if n.startswith("missed:")]
            raise PortalActionError(
                f"I couldn't apply that TOB edit ({detail}). "
                + ("Missed: " + "; ".join(missed) if missed else "Try naming the exact current text/value to change.")
            )
        if llm_summary:
            notes.insert(0, llm_summary)

    saved = execute_save_tob(
        nid,
        {
            "plan_category_id": slots.get("plan_category_id"),
            "tob_payload": {
                "content": content,
                "name": tob.get("name") or tob.get("Name"),
                "planID": tob.get("planID") or tob.get("PlanID"),
                "filePath": tob.get("filePath") or tob.get("FilePath"),
                "fileUrl": tob.get("fileUrl") or tob.get("FileUrl"),
            },
        },
    )
    return {
        "notes": notes,
        "save": saved,
        "summary": "Updated the TOB. " + (" ".join(notes) if notes else "Saved."),
    }


def normalize_claim_info(raw: Any) -> Dict[str, Any]:
    """Accept dict or light NL key=value / JSON for update_claim_info."""
    if isinstance(raw, dict):
        return dict(raw)
    text = str(raw or "").strip()
    if not text:
        return {}
    if text.startswith("{"):
        try:
            data = json.loads(text)
            if isinstance(data, dict):
                return data
        except json.JSONDecodeError:
            pass
    out: Dict[str, Any] = {}
    # loss_ratio: 65% | incurred: 120000 | reported: 100000
    for key, pat in (
        ("lossRatio", r"loss\s*ratio\s*[:=]?\s*([\d.]+)\s*%?"),
        ("incurredClaims", r"incurred\s*(claims?)?\s*[:=]?\s*([\d,]+)"),
        ("reportedClaims", r"reported\s*(claims?)?\s*[:=]?\s*([\d,]+)"),
        ("claimCount", r"claim\s*count\s*[:=]?\s*(\d+)"),
    ):
        m = re.search(pat, text, re.I)
        if not m:
            continue
        val = m.group(m.lastindex or 1).replace(",", "")
        try:
            out[key] = float(val) if "." in val else int(val)
        except ValueError:
            out[key] = val
    return out


def find_census_path(slots: Dict[str, Any], case_attachments: Optional[List[Any]] = None) -> Optional[str]:
    for key in ("census_file_path", "file_path", "renewal_census_path"):
        p = slots.get(key)
        if p and Path(str(p)).is_file() and str(p).lower().endswith((".xlsx", ".xls", ".csv")):
            return str(p)
    for p in slots.get("file_paths") or []:
        if p and Path(str(p)).is_file() and str(p).lower().endswith((".xlsx", ".xls", ".csv")):
            return str(p)
    for att in case_attachments or []:
        path = getattr(att, "storage_path", None) or (att.get("storage_path") if isinstance(att, dict) else None)
        name = getattr(att, "filename", None) or (att.get("filename") if isinstance(att, dict) else "") or ""
        if path and Path(str(path)).is_file() and str(name).lower().endswith((".xlsx", ".xls", ".csv")):
            return str(path)
    return None


def portal_census_info(nid: str) -> Optional[Dict[str, Any]]:
    """The census the portal holds for a case (its 'download census' button): {fileName, fileUrl} or None."""
    from app.agents.intake.portal_actions.handlers_ext import _creator, _headers

    try:
        c = _creator()
        c.ensure_auth()
        r = c.http.get(f"{c.broker_base}/api/case/get-census/{nid}", headers=_headers(c), timeout=60.0)
        data = (r.json() or {}).get("data") or {}
    except Exception:
        return None
    if data.get("fileUrl") and data.get("fileName"):
        return {"fileName": str(data["fileName"]), "fileUrl": str(data["fileUrl"])}
    return None


def download_portal_census(nid: str) -> Optional[str]:
    """Download the case's census from the portal into a temp folder; returns the local path or None."""
    import tempfile

    info = portal_census_info(nid)
    if not info:
        return None
    from app.agents.intake.portal_actions.handlers_ext import _creator

    try:
        r = _creator().http.get(info["fileUrl"], timeout=120.0)
        r.raise_for_status()
    except Exception:
        return None
    name = Path(info["fileName"]).name or f"census_{nid}.xlsx"
    path = Path(tempfile.mkdtemp(prefix="max_census_")) / name
    path.write_bytes(r.content)
    return str(path)


def execute_renewal_smart(nid: str, slots: Dict[str, Any], case_attachments: Optional[List[Any]] = None) -> Dict[str, Any]:
    from app.agents.intake.portal_actions.handlers_ext import execute_renewal

    path = find_census_path(slots, case_attachments)
    if path:
        slots = {**slots, "census_file_path": path}
    return execute_renewal(nid, slots)


def run_bulk_cases(
    db,
    *,
    action_id: str,
    case_refs: List[str],
    slots: Dict[str, Any],
    actor: str,
    channel: str = "ask_max",
) -> Dict[str, Any]:
    """Run the same portal action across many CS numbers (sequential)."""
    from app.agents.intake.portal_actions.ledger import run_write
    from app.agents.intake.portal_actions.resolve_case import resolve_intake_case
    from app.agents.models import IntakeCase

    results = []
    for ref in case_refs:
        case = db.query(IntakeCase).filter(IntakeCase.case_ref == str(ref).upper()).first()
        if case is None:
            results.append({"case_ref": ref, "outcome": "missing", "text": f"Case {ref} not found."})
            continue
        slot = {**slots, "case_ref_or_portal_id": case.case_ref}
        try:
            resolution = resolve_intake_case(db, case.case_ref, fallback=case)
            numeric = resolution.portal_numeric_id
            if not numeric:
                results.append({"case_ref": case.case_ref, "outcome": "no_portal_id", "text": "No portal id."})
                continue
            out, _run = run_write(
                db,
                action_id=action_id,
                numeric_id=str(numeric),
                display=case.case_ref,
                slots=slot,
                case=case,
                actor=actor,
                channel=channel,
            )
            summary = out.get("summary") if isinstance(out, dict) else str(out)
            results.append({"case_ref": case.case_ref, "outcome": "executed", "text": summary})
        except Exception as exc:
            results.append({"case_ref": case.case_ref, "outcome": "failed", "text": str(exc)[:300]})
    ok = sum(1 for r in results if r["outcome"] == "executed")
    lines = [f"Bulk {action_id}: {ok}/{len(results)} succeeded."]
    for r in results:
        lines.append(f"• {r['case_ref']}: {r['outcome']} — {r.get('text')}")
    return {"results": results, "summary": "\n".join(lines)}
