import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from app.main import app

ACTOR_ID = "66f100000000000000000002"


def _payload(organization_id: ObjectId, **overrides) -> dict:
    return {
        "organization_id": str(organization_id),
        "document_name": "Lipid Profile",
        "document_type_category": "medical lipid report",
        "created_by": ACTOR_ID,
        "fields": [
            {
                "fieldCode": "total_cholesterol",
                "fieldName": " Total Cholesterol ",
                "dataType": "number",
                "recognizedNames": ["Total Cholesterol", "Cholesterol", "Cholesterol"],
                "unit": {"standardUnit": "mg/dL", "acceptedUnits": ["mg/dl", ""]},
            },
            {"fieldCode": "LAB_NAME", "fieldName": "Lab Name", "dataType": "STRING"},
        ],
        **overrides,
    }


@pytest.fixture
def api():
    organization_id = ObjectId()
    with TestClient(app) as client:
        database = client.app.state.database
        try:
            yield client, database, organization_id
        finally:
            database.document_masters.delete_many({"organization_id": organization_id})


def test_create_master_stores_a_complete_active_master(api) -> None:
    client, database, organization_id = api

    response = client.post("/api/v1/masters", json=_payload(organization_id))

    assert response.status_code == 201
    body = response.json()
    stored = database.document_masters.find_one({"_id": ObjectId(body["id"])})
    assert stored is not None
    assert list(stored) == [
        "_id",
        "organization_id",
        "promptId",
        "documentTypeCategory",
        "documentName",
        "fields",
        "additionalExtractionHints",
        "isActive",
        "isDeleted",
        "createdBy",
        "createdAt",
        "updatedBy",
        "updatedAt",
    ]
    assert stored["organization_id"] == organization_id
    assert stored["documentName"] == "Lipid Profile"
    assert stored["documentTypeCategory"] == "MEDICAL_LIPID_REPORT"
    assert stored["isActive"] is True and stored["isDeleted"] is False
    assert stored["createdBy"] == ObjectId(ACTOR_ID) == stored["updatedBy"]
    assert stored["fields"] == [
        {
            "fieldCode": "TOTAL_CHOLESTEROL",
            "fieldName": "Total Cholesterol",
            "dataType": "NUMBER",
            "recognizedNames": ["Total Cholesterol", "Cholesterol"],
            "unit": {"standardUnit": "mg/dL", "acceptedUnits": ["mg/dl"]},
        },
        {
            "fieldCode": "LAB_NAME",
            "fieldName": "Lab Name",
            "dataType": "STRING",
            "recognizedNames": [],
        },
    ]
    assert stored["additionalExtractionHints"]["resultHeadingHints"]

    masters = client.get("/api/v1/masters").json()
    assert any(master["id"] == body["id"] for master in masters)
    assert client.get(f"/api/v1/masters/{body['id']}").status_code == 200


def test_create_master_copies_organization_name_from_existing_master(api) -> None:
    client, database, organization_id = api
    database.document_masters.insert_one(
        {
            "organization_id": organization_id,
            "organization_name": "Acme Health",
            "documentName": "Existing",
            "documentTypeCategory": "OTHER",
            "fields": [],
            "isActive": True,
            "isDeleted": False,
        }
    )

    body = client.post("/api/v1/masters", json=_payload(organization_id)).json()

    stored = database.document_masters.find_one({"_id": ObjectId(body["id"])})
    assert stored["organization_name"] == "Acme Health"


def test_create_master_accepts_custom_hints(api) -> None:
    client, database, organization_id = api

    body = client.post(
        "/api/v1/masters",
        json=_payload(
            organization_id,
            additional_extraction_hints={"resultHeadingHints": [" Result ", "Value", ""]},
        ),
    ).json()

    stored = database.document_masters.find_one({"_id": ObjectId(body["id"])})
    assert stored["additionalExtractionHints"] == {
        "resultHeadingHints": ["Result", "Value"]
    }


def test_duplicate_master_name_is_rejected_per_organization(api) -> None:
    client, database, organization_id = api
    assert client.post("/api/v1/masters", json=_payload(organization_id)).status_code == 201

    duplicate = client.post(
        "/api/v1/masters",
        json=_payload(organization_id, document_name="  lipid   PROFILE "),
    )
    other_org = client.post("/api/v1/masters", json=_payload(ObjectId()))

    assert duplicate.status_code == 409
    assert duplicate.json()["detail"]["code"] == "DUPLICATE_MASTER"
    assert other_org.status_code == 201
    database.document_masters.delete_one({"_id": ObjectId(other_org.json()["id"])})
    assert database.document_masters.count_documents({"organization_id": organization_id}) == 1


@pytest.mark.parametrize(
    ("overrides", "status", "code"),
    [
        ({"document_name": "   "}, 422, "INVALID_MASTER"),
        ({"document_name": "x" * 101}, 422, "INVALID_MASTER"),
        ({"document_type_category": " -- "}, 422, "INVALID_MASTER"),
        ({"fields": []}, 422, "EMPTY_MASTER"),
        (
            {"fields": [{"fieldCode": "bad code!", "fieldName": "X", "dataType": "STRING"}]},
            422,
            "INVALID_FIELD_CODE",
        ),
        (
            {
                "fields": [
                    {"fieldCode": "A", "fieldName": "A", "dataType": "STRING"},
                    {"fieldCode": "a", "fieldName": "A2", "dataType": "STRING"},
                ]
            },
            422,
            "DUPLICATE_FIELD_CODE",
        ),
        (
            {"fields": [{"fieldCode": "A", "fieldName": "A", "dataType": "WRONG"}]},
            422,
            "INVALID_MASTER_FIELD",
        ),
        ({"created_by": "not-an-id"}, 400, "INVALID_ID"),
        ({"organization_id": "not-an-id"}, 400, "INVALID_ID"),
    ],
)
def test_invalid_master_is_rejected_and_nothing_is_stored(
    api, overrides, status, code
) -> None:
    client, database, organization_id = api
    payload = _payload(organization_id)
    payload.update(overrides)

    response = client.post("/api/v1/masters", json=payload)

    assert response.status_code == status
    assert response.json()["detail"]["code"] == code
    assert database.document_masters.count_documents({"organization_id": organization_id}) == 0
