"""
Broker Portal / CRM case API used by the intake agent.

Agents never write to the Portal or CRM database directly.

BROKER_PORTAL_MODE:
  - "stub": nothing leaves this service; returns STUB-{case_ref}
  - "live": runs the same wizard API chain as the Broker Portal Frontend
            (analyze-tob → upload-census → extract-benefits → plan-variations →
             get-plan-detail → upload-tobs → /api/case/add + tob-benefits-cache)

See broker_case_create.py for the live orchestrator.
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Protocol

from app.config import settings


class BrokerPortalClient(Protocol):
    mode: str

    def create_case(self, case: Dict[str, Any]) -> str:
        """Create a broker portal case and return the portal case id."""

    def update_case(self, portal_case_id: str, fields: Dict[str, Any]) -> None:
        ...

    def add_documents(self, portal_case_id: str, documents: List[Dict[str, Any]]) -> None:
        ...

    def create_task(
        self, portal_case_id: str, title: str, items: List[str], assignee: Optional[str] = None
    ) -> Optional[str]:
        """Create a broker-facing task (e.g. missing documents) and return its id."""


class StubBrokerPortalClient:
    mode = "stub"

    def create_case(self, case: Dict[str, Any]) -> str:
        portal_case_id = f"STUB-{case.get('case_ref')}"
        print(
            f"DEBUG: [portal stub] create_case {portal_case_id} "
            f"({len(case.get('members') or [])} members)"
        )
        return portal_case_id

    def update_case(self, portal_case_id: str, fields: Dict[str, Any]) -> None:
        print(f"DEBUG: [portal stub] update_case {portal_case_id}: {sorted(fields)}")

    def add_documents(self, portal_case_id: str, documents: List[Dict[str, Any]]) -> None:
        print(
            f"DEBUG: [portal stub] add_documents {portal_case_id}: "
            f"{[d.get('filename') for d in documents]}"
        )

    def create_task(
        self, portal_case_id: str, title: str, items: List[str], assignee: Optional[str] = None
    ) -> Optional[str]:
        print(f"DEBUG: [portal stub] create_task {portal_case_id}: {title} ({len(items)} items)")
        return None

    def assign_variations(
        self,
        portal_case_id: str,
        variation_names: List[str],
        member_names: Optional[List[str]] = None,
        plan_category_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        print(
            f"DEBUG: [portal stub] assign_variations {portal_case_id}: "
            f"{variation_names} members={member_names} cat={plan_category_id}"
        )
        return {"stub": True, "assigned": variation_names}

    def clone_case(self, portal_case_id: str) -> Dict[str, Any]:
        print(f"DEBUG: [portal stub] clone_case {portal_case_id}")
        return {"stub": True, "new_case_id": f"STUB-CLONE-{portal_case_id}"}

    def case_status(self, portal_case_id: str) -> Dict[str, Any]:
        print(f"DEBUG: [portal stub] case_status {portal_case_id}")
        return {"stub": True, "summary": f"Stub status for {portal_case_id}"}

    def run_portal_action(self, action_id: str, portal_case_id: str, slots: Dict[str, Any]) -> Dict[str, Any]:
        print(f"DEBUG: [portal stub] {action_id} {portal_case_id} slots={sorted((slots or {}).keys())}")
        return {"stub": True, "action_id": action_id, "portal_case_id": portal_case_id, "slots": slots}


class HttpBrokerPortalClient:
    """Live client — creates real cases via BrokerCaseCreator wizard APIs."""

    mode = "live"

    def __init__(self, creator: Any = None):
        from app.integrations.broker_case_create import BrokerCaseCreator

        self._service_creator = creator or BrokerCaseCreator(service=True)

    @property
    def _creator(self) -> Any:
        """The acting Max user's portal client when one is acting, else the service account."""
        from app.integrations.broker_case_create import BrokerCaseCreator
        from app.integrations.portal_session import acting_user

        return BrokerCaseCreator() if acting_user() else self._service_creator

    def create_case(self, case: Dict[str, Any]) -> str:
        from app.integrations.broker_case_create import BrokerCaseCreator

        user_token = case.pop("_portal_token", None) if isinstance(case, dict) else None
        creator = BrokerCaseCreator(token=user_token, user_bound=True) if user_token else self._creator
        case_id = creator.create_case(case)
        display = self.get_display_id(case_id, creator)
        print(
            f"DEBUG: [portal live] create_case → id={case_id} display={display} "
            f"(ref={case.get('case_ref')})"
        )
        # Stash numeric id on the payload so callers can upload TOBs against /api/case/upload-tobs.
        if isinstance(case, dict):
            details = case.setdefault("_portal_meta", {})
            details["numeric_id"] = str(case_id)
            if display:
                details["display_id"] = str(display)
        # Prefer official DisplayID (CS-…) as the stored portal case id when available.
        return display or str(case_id)

    def get_display_id(self, portal_case_id: str, creator: Any = None) -> Optional[str]:
        creator = creator or self._creator
        try:
            resp = creator.http.get(
                f"{creator.broker_base}/api/case/get/{portal_case_id}",
                headers=creator._headers(),
            )
            body = resp.json() if resp.content else {}
            data = body.get("data") or body
            if not isinstance(data, dict):
                return None
            return (
                data.get("caseNumber")
                or data.get("CaseNumber")
                or data.get("displayID")
                or data.get("DisplayID")
                or data.get("caseDisplayID")
            )
        except Exception as exc:
            print(f"DEBUG: [portal live] get_display_id failed: {exc}")
            return None

    def update_case(self, portal_case_id: str, fields: Dict[str, Any]) -> None:
        # Wizard update path is POST /api/case/update; not required for intake push.
        print(f"DEBUG: [portal live] update_case skipped for {portal_case_id}: {sorted(fields)}")

    def add_documents(self, portal_case_id: str, documents: List[Dict[str, Any]]) -> None:
        """Upload TOB + MAF attachments to the live portal case after create / on follow-up."""
        from pathlib import Path

        from app.agents.models import DocType
        from app.integrations.broker_case_create import BrokerCaseCreator
        from app.integrations.tob_processing import _attachment_is_tob, _upload_tobs_to_portal

        tob_docs = [d for d in documents if _attachment_is_tob(d)]
        tob_paths = [
            d["storage_path"]
            for d in tob_docs
            if d.get("storage_path") and Path(d["storage_path"]).is_file()
        ]
        if tob_paths:
            try:
                creator = BrokerCaseCreator()
                result = _upload_tobs_to_portal(creator, tob_paths, portal_case_id=str(portal_case_id))
                print(f"DEBUG: [portal live] TOB upload for {portal_case_id}: {result}")
            except Exception as exc:
                print(f"DEBUG: [portal live] TOB upload failed for {portal_case_id}: {exc}")

        maf_docs = [
            d
            for d in documents
            if str(d.get("doc_type") or "").lower() in (DocType.MAF, "maf", "medical application form")
            and d.get("storage_path")
            and Path(str(d["storage_path"])).is_file()
        ]
        if maf_docs:
            try:
                creator = BrokerCaseCreator()
                creator.ensure_auth()
                files = []
                handles = []
                try:
                    for i, doc in enumerate(maf_docs):
                        path = Path(str(doc["storage_path"]))
                        fh = open(path, "rb")
                        handles.append(fh)
                        files.append(
                            (
                                "files",
                                (
                                    str(doc.get("filename") or path.name or f"maf_{i}.pdf"),
                                    fh,
                                    str(doc.get("content_type") or "application/pdf"),
                                ),
                            )
                        )
                    # Same multipart slot the portal uses for supplemental benefit docs.
                    data = {"caseID": str(portal_case_id)}
                    resp = creator.http.post(
                        f"{creator.broker_base}/api/case/upload-other-tobs",
                        data=data,
                        files=files,
                        headers={"Authorization": f"bearer {creator.ensure_auth()}"},
                        timeout=120.0,
                    )
                    print(
                        f"DEBUG: [portal live] MAF upload for {portal_case_id}: "
                        f"{resp.status_code} {(resp.text or '')[:200]}"
                    )
                finally:
                    for fh in handles:
                        try:
                            fh.close()
                        except Exception:
                            pass
            except Exception as exc:
                print(f"DEBUG: [portal live] MAF upload failed for {portal_case_id}: {exc}")

        other = [
            d.get("filename")
            for d in documents
            if d not in tob_docs and d not in maf_docs
        ]
        if other:
            print(f"DEBUG: [portal live] non-TOB/MAF docs noted for {portal_case_id}: {other}")

    def create_task(
        self, portal_case_id: str, title: str, items: List[str], assignee: Optional[str] = None
    ) -> Optional[str]:
        from app.agents.intake.portal_actions.handlers_parity import execute_create_portal_task
        from app.agents.intake.portal_actions.handlers import resolve_portal_ids

        try:
            numeric, _ = resolve_portal_ids(str(portal_case_id))
            out = execute_create_portal_task(
                str(numeric),
                {
                    "task_title": title,
                    "task_items": list(items or []),
                    "assignee": assignee,
                },
            )
            tid = out.get("task_id")
            print(f"DEBUG: [portal live] create_task for {portal_case_id}: {out.get('summary')}")
            return str(tid) if tid is not None else out.get("endpoint") or "created"
        except Exception as exc:
            print(f"DEBUG: [portal live] create_task failed for {portal_case_id}: {exc}")
            return None

    def assign_variations(
        self,
        portal_case_id: str,
        variation_names: List[str],
        member_names: Optional[List[str]] = None,
        plan_category_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        from app.agents.intake.portal_actions.handlers import execute_assign_variations, resolve_portal_ids

        numeric, _ = resolve_portal_ids(str(portal_case_id))
        return execute_assign_variations(numeric, variation_names, member_names, plan_category_id)

    def clone_case(self, portal_case_id: str) -> Dict[str, Any]:
        from app.agents.intake.portal_actions.handlers import execute_clone_version, resolve_portal_ids

        numeric, _ = resolve_portal_ids(str(portal_case_id))
        return execute_clone_version(numeric)

    def case_status(self, portal_case_id: str) -> Dict[str, Any]:
        from app.agents.intake.portal_actions.handlers import execute_case_status, resolve_portal_ids

        numeric, _ = resolve_portal_ids(str(portal_case_id))
        return execute_case_status(numeric)

    def run_portal_action(self, action_id: str, portal_case_id: str, slots: Dict[str, Any]) -> Dict[str, Any]:
        from app.agents.intake.portal_actions.handlers import dispatch_action, resolve_portal_ids

        numeric, _ = resolve_portal_ids(str(portal_case_id))
        return dispatch_action(action_id, numeric, slots or {})


_client: Optional[BrokerPortalClient] = None


def get_broker_portal_client() -> BrokerPortalClient:
    global _client
    if _client is None:
        mode = (settings.BROKER_PORTAL_MODE or "stub").lower()
        _client = HttpBrokerPortalClient() if mode == "live" else StubBrokerPortalClient()
    return _client


def set_broker_portal_client(client: Optional[BrokerPortalClient]) -> None:
    """Tests inject a fake client here."""
    global _client
    _client = client
