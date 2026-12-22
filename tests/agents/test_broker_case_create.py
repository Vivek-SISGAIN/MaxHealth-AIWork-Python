"""Unit tests for census synth + live case-create orchestrator (mocked HTTP)."""
from datetime import date

import httpx
import pytest

from app.integrations.census_xlsx import build_census_xlsx_bytes
from app.integrations.broker_case_create import BrokerCaseCreator, BrokerCaseCreateError


def test_build_census_xlsx_bytes_has_expected_headers_and_row():
    raw = build_census_xlsx_bytes(
        [
            {
                "full_name": "Anurag Test",
                "dob": date(1992, 5, 10),
                "gender": "Male",
                "relation": "Principal",
                "nationality": "Indian",
                "emirate": "Dubai",
                "category": "A",
            },
            {
                "full_name": "Spouse Test",
                "dob": date(1994, 1, 2),
                "gender": "Female",
                "relation": "Spouse",
                # marital_status intentionally omitted — portal requires Married for Spouse
                "nationality": "Indian",
                "emirate": "Dubai",
                "category": "A",
            },
        ]
    )
    assert raw[:2] == b"PK"  # zip/xlsx
    from openpyxl import load_workbook
    import io

    wb = load_workbook(io.BytesIO(raw))
    rows = list(wb.active.iter_rows(values_only=True))
    # Official template: No. | Full Name | DOB | Marital Status | Gender | Relation | ...
    assert rows[1][1] == "Anurag Test"
    assert rows[1][2] == "10/05/1992"
    assert rows[1][4] == "Male"
    assert rows[1][5] == "Employee"
    assert rows[2][1] == "Spouse Test"
    assert rows[2][3] == "Married"
    assert rows[2][5] == "Spouse"


def _mock_transport(handlers):
    def handler(request: httpx.Request) -> httpx.Response:
        key = (request.method, request.url.path)
        # also match AI host paths
        for (method, path_suffix), factory in handlers.items():
            if request.method == method and str(request.url).endswith(path_suffix) or (
                request.method == method and path_suffix in str(request.url)
            ):
                return factory(request)
        return httpx.Response(404, json={"message": f"unhandled {request.method} {request.url}"})

    return httpx.MockTransport(handler)


def test_live_create_case_calls_wizard_chain():
    calls = []

    def login(_req):
        calls.append("login")
        return httpx.Response(200, json={"isSuccess": True, "data": {"accessToken": "tok"}})

    def lookups(_req):
        calls.append("lookups")
        return httpx.Response(
            200,
            json={
                "isSuccess": True,
                "data": {
                    "products": [{"value": 18, "title": "MAXWELL"}],
                    "networks": [{"value": 5, "title": "Neuron"}],
                    "insurers": [{"value": 9, "title": "Orient"}],
                    "targetGroups": [{"value": 1, "title": "Individual"}],
                    "states": [{"value": 3, "title": "Dubai"}],
                    "currencies": [{"value": 2, "title": "AED"}],
                    "premiumFrequencies": [{"value": 1, "title": "Annual"}],
                    "references": [{"value": 1, "title": "Broker"}],
                    "clientStatuses": [{"value": 1, "title": "New client"}],
                },
            },
        )

    def analyze(_req):
        calls.append("analyze")
        return httpx.Response(
            200,
            json={
                "results": {
                    "data": [
                        {
                            "product_id": 18,
                            "product": "MAXWELL",
                            "claim_handler_id": 5,
                            "claim_handler": "Neuron",
                            "insurer_id": 9,
                            "insurer": "Orient",
                            "policy_holder_type_id": 1,
                            "policy_holder_type": "Individual",
                            "category": "A",
                            "plan_recommendation": {
                                "plan_id": 101,
                                "plan_name": "Gold",
                                "category": "A",
                            },
                        }
                    ]
                }
            },
        )

    def census(_req):
        calls.append("census")
        return httpx.Response(
            200,
            json={
                "isSuccess": True,
                "data": {
                    "censusFilePath": "/tmp/c.xlsx",
                    "members": [
                        {
                            "name": "Anurag Test",
                            "dateOfBirth": "1992-05-10T00:00:00",
                            "gender": 1,
                            "genderName": "Male",
                            "relation": 1,
                            "relationName": "Principal",
                            "nationality": "Indian",
                            "stateID": 3,
                            "stateName": "Dubai",
                            "planLevel": "A",
                            "planLevelCategory": 1,
                        }
                    ],
                    "categories": [
                        {
                            "categoryLevel": "A",
                            "planCategory": 1,
                            "members": [
                                {
                                    "name": "Anurag Test",
                                    "dateOfBirth": "1992-05-10T00:00:00",
                                    "gender": 1,
                                    "relation": 1,
                                    "planLevel": "A",
                                    "planLevelCategory": 1,
                                }
                            ],
                            "variations": [],
                        }
                    ],
                    "plansByGroup": {},
                },
            },
        )

    def plan_detail(_req):
        calls.append("plan_detail")
        return httpx.Response(
            200,
            json={
                "isSuccess": True,
                "data": {
                    "planID": 101,
                    "basePremium": 1200,
                    "variations": [
                        {
                            "variationID": 55,
                            "name": "IP",
                            "description": "Inpatient",
                            "isSelected": True,
                            "categoryID": 1,
                        }
                    ],
                },
            },
        )

    def add_case(req):
        calls.append("add")
        body = req.read()
        import json

        payload = json.loads(body.decode())
        assert payload["clientInfo"]["productID"] == 18
        assert payload["clientInfo"]["networkID"] == 5
        assert payload["plans"][0]["planID"] == 101
        assert payload["plans"][0]["variations"][0]["variationID"] == 55
        return httpx.Response(200, json={"isSuccess": True, "data": 4242})

    transport = httpx.MockTransport(
        lambda req: (
            login(req)
            if "/api/auth/login" in str(req.url)
            else lookups(req)
            if "/api/case/case-lookups" in str(req.url)
            else analyze(req)
            if "analyze-tob" in str(req.url)
            else census(req)
            if "/api/case/upload-census" in str(req.url)
            else plan_detail(req)
            if "/api/variation/get-plan-detail" in str(req.url)
            else add_case(req)
            if "/api/case/add" in str(req.url)
            else httpx.Response(404, json={"url": str(req.url)})
        )
    )
    http = httpx.Client(transport=transport)
    creator = BrokerCaseCreator(
        broker_base="https://broker-uat.maxhealth.ae",
        ai_base="https://ai-uat.maxhealth.ae",
        email="agent@test.ae",
        password="secret",
        http=http,
    )
    case_id = creator.create_case(
        {
            "case_ref": "MH-000099",
            "emirate": "Dubai",
            "broker": {"name": "Test Broker", "email": "broker@test.ae"},
            "client": {"name": "Anurag Test", "email": "anurag@test.ae"},
            "members": [
                {
                    "full_name": "Anurag Test",
                    "dob": "1992-05-10",
                    "gender": "Male",
                    "relation": "Principal",
                    "nationality": "Indian",
                    "emirate": "Dubai",
                    "category": "A",
                }
            ],
            "attachments": [],
        }
    )
    assert case_id == "4242"
    assert calls == ["login", "analyze", "login", "lookups", "census", "plan_detail", "add"] or (
        "analyze" in calls and "census" in calls and "plan_detail" in calls and "add" in calls
    )


def test_create_case_requires_members():
    creator = BrokerCaseCreator(
        broker_base="https://broker-uat.maxhealth.ae",
        ai_base="https://ai-uat.maxhealth.ae",
        token="tok",
        http=httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500))),
    )
    with pytest.raises(BrokerCaseCreateError, match="without members"):
        creator.create_case({"case_ref": "MH-1", "members": []})


def test_upload_census_forces_xlsx_filename():
    """Portal rejects non-.xlsx names; upload_census must normalize the multipart filename."""
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        if "/api/auth/login" in str(req.url):
            return httpx.Response(200, json={"isSuccess": True, "data": {"accessToken": "tok"}})
        if "/api/case/upload-census" in str(req.url):
            # Multipart: filename=... lives in the body as Content-Disposition
            body = req.content.decode("latin-1", errors="ignore")
            seen["body"] = body
            assert 'filename="member-list.xlsx"' in body or "filename=member-list.xlsx" in body
            assert ".csv" not in body.split("Content-Disposition")[1].split("\r\n")[0]
            return httpx.Response(
                200,
                json={"isSuccess": True, "data": {"censusFilePath": "/tmp/c.xlsx", "members": [], "categories": []}},
            )
        return httpx.Response(404)

    creator = BrokerCaseCreator(
        broker_base="https://broker-uat.maxhealth.ae",
        ai_base="https://ai-uat.maxhealth.ae",
        email="a@b.c",
        password="x",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    creator.upload_census(
        census_bytes=b"PK\x03\x04fake",
        filename="member-list.csv",
        network_id=1,
        product_id=2,
        target_group_id=3,
        policy_start="2026-01-01T00:00:00.000Z",
    )
    assert "body" in seen


def test_create_case_synthesizes_xlsx_when_census_is_csv(tmp_path):
    """Attached .csv census must be rebuilt to official .xlsx before upload-census."""
    csv_path = tmp_path / "census.csv"
    csv_path.write_text("name,dob\nAnurag Test,1992-05-10\n", encoding="utf-8")
    uploaded_names = []

    def login(_req):
        return httpx.Response(200, json={"isSuccess": True, "data": {"accessToken": "tok"}})

    def lookups(_req):
        return httpx.Response(
            200,
            json={
                "isSuccess": True,
                "data": {
                    "products": [{"value": 18, "title": "MAXWELL"}],
                    "networks": [{"value": 5, "title": "Neuron"}],
                    "insurers": [{"value": 9, "title": "Orient"}],
                    "targetGroups": [{"value": 1, "title": "Individual"}],
                    "states": [{"value": 3, "title": "Dubai"}],
                    "currencies": [{"value": 2, "title": "AED"}],
                    "premiumFrequencies": [{"value": 1, "title": "Annual"}],
                    "references": [{"value": 1, "title": "Broker"}],
                    "clientStatuses": [{"value": 1, "title": "New client"}],
                },
            },
        )

    def analyze(_req):
        return httpx.Response(
            200,
            json={
                "results": {
                    "data": [
                        {
                            "product_id": 18,
                            "claim_handler_id": 5,
                            "insurer_id": 9,
                            "policy_holder_type_id": 1,
                            "category": "A",
                            "plan_recommendation": {"plan_id": 101, "plan_name": "Gold", "category": "A"},
                        }
                    ]
                }
            },
        )

    def census(req):
        body = req.content.decode("latin-1", errors="ignore")
        # Extract filename from Content-Disposition
        for part in body.split("filename="):
            if part.startswith('"') or part[:1].isalnum():
                name = part.split("\r\n", 1)[0].strip().strip('"')
                if name.endswith((".xlsx", ".csv", ".xls")):
                    uploaded_names.append(name)
                    break
        assert any(n.lower().endswith(".xlsx") for n in uploaded_names)
        assert not any(n.lower().endswith(".csv") for n in uploaded_names)
        # Synthesized workbook is a real zip/xlsx, not the raw CSV bytes
        assert b"PK" in req.content
        return httpx.Response(
            200,
            json={
                "isSuccess": True,
                "data": {
                    "censusFilePath": "/tmp/c.xlsx",
                    "members": [
                        {
                            "name": "Anurag Test",
                            "dateOfBirth": "1992-05-10T00:00:00",
                            "gender": 1,
                            "relation": 1,
                            "nationality": "Indian",
                            "stateID": 3,
                            "stateName": "Dubai",
                            "planLevel": "A",
                            "planLevelCategory": 1,
                        }
                    ],
                    "categories": [
                        {
                            "categoryLevel": "A",
                            "planCategory": 1,
                            "members": [
                                {
                                    "name": "Anurag Test",
                                    "dateOfBirth": "1992-05-10T00:00:00",
                                    "gender": 1,
                                    "relation": 1,
                                    "planLevel": "A",
                                    "planLevelCategory": 1,
                                }
                            ],
                            "variations": [],
                        }
                    ],
                    "plansByGroup": {},
                },
            },
        )

    def plan_detail(_req):
        return httpx.Response(
            200,
            json={
                "isSuccess": True,
                "data": {
                    "planID": 101,
                    "basePremium": 1200,
                    "variations": [
                        {
                            "variationID": 55,
                            "name": "IP",
                            "description": "Inpatient",
                            "isSelected": True,
                            "categoryID": 1,
                        }
                    ],
                },
            },
        )

    def add_case(_req):
        return httpx.Response(200, json={"isSuccess": True, "data": 777})

    transport = httpx.MockTransport(
        lambda req: (
            login(req)
            if "/api/auth/login" in str(req.url)
            else lookups(req)
            if "/api/case/case-lookups" in str(req.url)
            else analyze(req)
            if "analyze-tob" in str(req.url)
            else census(req)
            if "/api/case/upload-census" in str(req.url)
            else plan_detail(req)
            if "/api/variation/get-plan-detail" in str(req.url)
            else add_case(req)
            if "/api/case/add" in str(req.url)
            else httpx.Response(404, json={"url": str(req.url)})
        )
    )
    creator = BrokerCaseCreator(
        broker_base="https://broker-uat.maxhealth.ae",
        ai_base="https://ai-uat.maxhealth.ae",
        email="agent@test.ae",
        password="secret",
        http=httpx.Client(transport=transport),
    )
    case_id = creator.create_case(
        {
            "case_ref": "MH-CSV-01",
            "emirate": "Dubai",
            "broker": {"name": "Test Broker", "email": "broker@test.ae"},
            "client": {"name": "Anurag Test", "email": "anurag@test.ae"},
            "members": [
                {
                    "full_name": "Anurag Test",
                    "dob": "1992-05-10",
                    "gender": "Male",
                    "relation": "Principal",
                    "nationality": "Indian",
                    "emirate": "Dubai",
                    "category": "A",
                }
            ],
            "attachments": [
                {
                    "filename": "census.csv",
                    "doc_type": "census",
                    "storage_path": str(csv_path),
                }
            ],
        }
    )
    assert case_id == "777"
    assert uploaded_names
    assert all(n.lower().endswith(".xlsx") for n in uploaded_names)
