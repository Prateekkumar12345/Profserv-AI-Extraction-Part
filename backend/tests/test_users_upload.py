from datetime import datetime, timezone

import pymupdf as fitz
import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from app.api.v1.endpoints import extractions
from app.core.database import USERS_COLLECTION
from app.main import app
from app.services.document_file_store import DocumentFileStore
from app.services.jobs import get_job


def _pdf() -> bytes:
    document = fitz.open()
    document.new_page()
    data = document.tobytes()
    document.close()
    return data


@pytest.fixture
def workspace(monkeypatch):
    organization_id = ObjectId()
    master_id = ObjectId()
    job_ids: list[str] = []
    with TestClient(app) as client:
        database = client.app.state.database
        database.document_masters.insert_one(
            {
                "_id": master_id,
                "organization_id": organization_id,
                "organization_name": "Acme Health",
                "documentName": "Users upload test",
                "documentTypeCategory": "MEDICAL_BLOOD_REPORT",
                "fields": [{"fieldCode": "HB", "fieldName": "Hb", "dataType": "NUMBER"}],
                "isActive": True,
                "isDeleted": False,
            }
        )
        monkeypatch.setattr(
            extractions,
            "settings",
            type(
                "TestSettings",
                (),
                {
                    "openrouter_api_key": "test-key",
                    "openrouter_data_processing_approved": True,
                    "max_upload_size_bytes": 20 * 1024 * 1024,
                },
            )(),
        )
        monkeypatch.setattr(extractions, "process_extraction_job", lambda *_args: None)

        def add_user(name, entity_type="PATIENT", organization=None, **overrides):
            entity_id = ObjectId()
            now = datetime.now(timezone.utc)
            database[USERS_COLLECTION].insert_one(
                {
                    "organization_id": organization or organization_id,
                    "entity_type": entity_type,
                    "entity_id": entity_id,
                    "name": name,
                    "isActive": True,
                    "isDeleted": False,
                    "createdAt": now,
                    "updatedAt": now,
                    **overrides,
                }
            )
            return entity_id

        def upload(user_name=None, entity_id=None, content=None, name="report.pdf"):
            data = {
                "organization_id": str(organization_id),
                "entity_type": "patient",
                "master_id": str(master_id),
            }
            if user_name is not None:
                data["user_name"] = user_name
            if entity_id is not None:
                data["entity_id"] = entity_id
            response = client.post(
                "/api/v1/extractions",
                data=data,
                files={"file": (name, _pdf() if content is None else content, "application/pdf")},
            )
            if response.status_code == 202:
                job_ids.append(response.json()["job_id"])
            return response

        def stored_counts():
            return (
                database["extraction_jobs"].count_documents({}),
                database["document_files.files"].count_documents({}),
                database[USERS_COLLECTION].count_documents({"organization_id": organization_id}),
            )

        try:
            yield client, database, organization_id, upload, add_user, stored_counts
        finally:
            for job_id in job_ids:
                job = get_job(database, job_id)
                if job and job.get("gridfs_id"):
                    DocumentFileStore(database).delete(job["gridfs_id"])
                database["extraction_jobs"].delete_one({"job_id": job_id})
            database[USERS_COLLECTION].delete_many(
                {"$or": [{"organization_id": organization_id}, {"name": "Other Org User"}]}
            )
            database.document_masters.delete_one({"_id": master_id})


def test_upload_matches_an_existing_user_ignoring_case_and_spacing(workspace) -> None:
    _, database, _, upload, add_user, stored_counts = workspace
    entity_id = add_user("Asha Rao")

    response = upload(user_name="  asha   RAO ")

    assert response.status_code == 202
    assert get_job(database, response.json()["job_id"])["entity_id"] == str(entity_id)
    assert stored_counts()[2] == 1


def test_unknown_username_is_rejected_and_no_user_is_created(workspace) -> None:
    _, _, _, upload, add_user, stored_counts = workspace
    add_user("Asha Rao")
    before = stored_counts()

    response = upload(user_name="Nobody Here")

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "USER_NOT_FOUND"
    assert "Nobody Here" in response.json()["detail"]["message"]
    assert stored_counts() == before


def test_unknown_user_is_rejected_before_the_file_is_read(workspace) -> None:
    _, _, _, upload, _, stored_counts = workspace
    before = stored_counts()

    response = upload(user_name="Nobody Here", content=b"not a pdf")

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "USER_NOT_FOUND"
    assert stored_counts() == before


def test_users_of_other_organizations_entity_types_or_states_are_not_matched(workspace) -> None:
    _, database, _, upload, add_user, stored_counts = workspace
    add_user("Other Org User", organization=ObjectId())
    add_user("Dr Mehta", entity_type="DOCTOR")
    add_user("Inactive Person", isActive=False)
    add_user("Removed Person", isDeleted=True)
    before = stored_counts()

    for name in ("Other Org User", "Dr Mehta", "Inactive Person", "Removed Person"):
        response = upload(user_name=name)
        assert response.status_code == 404, name
        assert response.json()["detail"]["code"] == "USER_NOT_FOUND"

    assert stored_counts() == before


def test_blank_or_overlong_usernames_are_invalid(workspace) -> None:
    _, _, _, upload, _, stored_counts = workspace
    before = stored_counts()

    assert upload().status_code == 422
    blank = upload(user_name="   ")
    assert blank.status_code == 422
    assert blank.json()["detail"]["code"] == "INVALID_USER_NAME"
    assert upload(user_name="x" * 101).status_code == 422
    assert stored_counts() == before


def test_entity_id_upload_also_requires_an_existing_user(workspace) -> None:
    _, database, _, upload, add_user, stored_counts = workspace
    entity_id = add_user("Asha Rao")
    unknown = ObjectId()

    accepted = upload(entity_id=str(entity_id))
    rejected = upload(entity_id=str(unknown))

    assert accepted.status_code == 202
    assert get_job(database, accepted.json()["job_id"])["entity_id"] == str(entity_id)
    assert rejected.status_code == 404
    assert rejected.json()["detail"]["code"] == "USER_NOT_FOUND"


def test_valid_user_with_a_rejected_file_creates_no_job(workspace) -> None:
    _, _, _, upload, add_user, stored_counts = workspace
    add_user("Asha Rao")
    before = stored_counts()

    response = upload(user_name="Asha Rao", content=b"not a pdf")

    assert response.status_code >= 400
    assert response.json()["detail"]["code"] != "USER_NOT_FOUND"
    assert stored_counts() == before


def test_organizations_endpoint_returns_names_without_requiring_ids_in_ui(workspace) -> None:
    client, _, organization_id, _, _, _ = workspace

    organizations = client.get("/api/v1/organizations").json()

    ours = [o for o in organizations if o["organization_id"] == str(organization_id)]
    assert ours == [
        {"organization_id": str(organization_id), "organization_name": "Acme Health"}
    ]


def test_users_endpoint_lists_names_for_the_organization(workspace) -> None:
    client, _, organization_id, _, add_user, _ = workspace
    add_user("Ravi Kumar")
    add_user("Asha Rao")

    response = client.get(
        "/api/v1/users",
        params={"organization_id": str(organization_id), "entity_type": "patient"},
    )

    assert response.status_code == 200
    assert [user["name"] for user in response.json()] == ["Asha Rao", "Ravi Kumar"]
    assert client.get("/api/v1/users", params={"organization_id": "nope"}).status_code == 422
