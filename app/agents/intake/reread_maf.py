"""
Read a case's MAF attachment again with the current extractor (signature check included) and, with --apply,
store it the way the email pipeline does, re-run green/critical triage and refresh the document checklist.

    docker exec -it -e PYTHONPATH=/app <ai container> python -m app.agents.intake.reread_maf CS-241226-D111529-V1           # report only
    docker exec -it -e PYTHONPATH=/app <ai container> python -m app.agents.intake.reread_maf CS-241226-D111529-V1 --apply

Nothing is emailed by this script. With --apply the worker's next confirmation sweep picks the case up like
any other: a complete, green MAF that is the only required document lets it confirm the case.
"""
from __future__ import annotations

import sys

from app.agents.db import agent_session
from app.agents.intake import confirmation
from app.agents.intake.pipeline import IntakeConfig, ProcessOptions, _DocResults, _maf_missing_items, _store_maf_prefill, advance_case
from app.agents.models import DocType, IntakeAttachment, IntakeCase
from app.services.document_intelligence.maf_extractor import extract_maf
from app.services.document_intelligence.text import extract_text


def main(ref: str, apply: bool) -> None:
    with agent_session() as db:
        case = db.query(IntakeCase).filter(IntakeCase.case_ref == ref).with_for_update().first()
        if case is None:
            raise SystemExit(f"{ref}: case not found")
        att = (
            db.query(IntakeAttachment)
            .filter(IntakeAttachment.case_id == case.id, IntakeAttachment.doc_type == DocType.MAF)
            .order_by(IntakeAttachment.id.desc())
            .first()
        )
        if att is None or not att.storage_path:
            raise SystemExit(f"{ref}: no MAF attachment on the case")
        cfg = IntakeConfig.load(db)
        prefill = extract_maf(att.storage_path, cfg.extraction_threshold, text=extract_text(att.storage_path) or "",
                              max_chars=cfg.max_llm_input_chars).model_dump(mode="json")
        print(f"{ref}: MAF attachment #{att.id} {att.filename}")
        for i, m in enumerate(prefill.get("members") or []):
            sig = {k.split(".", 1)[1]: (v or {}).get("value") for k, v in (m.get("fields") or {}).items() if k.startswith("signature.")}
            print(f"  member {i}: signature={sig} missing={m.get('missing_required')}")
        print("  still missing:", _maf_missing_items(prefill) or "nothing")
        if not apply:
            print("report only; run again with --apply to store it")
            return
        message_id = att.message_id
        _store_maf_prefill(db, case, _DocResults(maf_prefill=prefill, maf_attachment_id=att.id), cfg,
                           source="attachment", message_id=message_id, context={"reread_by": "app.agents.intake.reread_maf"})
        outcome = advance_case(db, case, cfg, ProcessOptions())
        if confirmation.is_active(case):
            block = confirmation.block_of(case)
            confirmation.refresh_from_case(db, case, block)
            confirmation.save_block(case, block)
        triage = (case.details or {}).get("triage") or {}
        maf_item = next((i for i in confirmation.block_of(case).get("items") or [] if i.get("key") == "maf"), {})
        print(f"  stored · advance={outcome} · triage={triage.get('level')} · MAF item={maf_item.get('status')} ({maf_item.get('reason')})")


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        raise SystemExit(__doc__)
    main(args[0].strip().upper(), "--apply" in sys.argv)
