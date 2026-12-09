import uuid

import pymupdf as fitz
import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from app.api.v1.endpoints import extractions
from app.core.config import settings
from app.core.database import USERS_COLLECTION
from app.main import app
from app.modules.intake.document_files import (
    IntakeError,
    ensure_within_page_limit,
    validate_upload,
)
from app.services import extraction_pipeline
from app.services.jobs import get_job, save_job


def _pdf(pages: int) -> bytes:
    document = fitz.open()
    for _ in range(pages):
        document.new_page()
    data = document.tobytes()
    document.close()
    return data


def test_default_limit_is_75_pages() -> None:
    assert settings.max_document_pages == 75


def test_document_at_the_limit_is_accepted() -> None:
    limit = settings.max_document_pages

    assert validate_upload(_pdf(limit), "full.pdf", "application/pdf") == "application/pdf"
    ensure_within_page_limit(limit)


def test_document_over_the_limit_is_rejected_with_its_page_count() -> None:
    over = settings.max_document_pages + 1

    with pytest.raises(IntakeError) as error:
        validate_upload(_pdf(over), "long.pdf", "application/pdf")

    assert error.value.code == "TOO_MANY_PAGES"
    assert error.value.status_code == 422
    assert f"{over} pages" in str(error.value)
    assert f"at most {settings.max_document_pages} pages" in str(error.value)


def test_upload_endpoint_rejects_long_documents_before_storing_anything(monkeypatch) -> None:
    organization_id = ObjectId()
    master_id = ObjectId()
    entity_id = ObjectId()
    with TestClient(app) as client:
        database = client.app.state.database
        database[USERS_COLLECTION].insert_one(
            {
                "organization_id": organization_id,
                "entity_type": "PATIENT",
                "entity_id": entity_id,
                "name": "Page Limit User",
                "isActive": True,
                "isDeleted": False,
            }
        )
        database.document_masters.insert_one(
            {
                "_id": master_id,
                "organization_id": organization_id,
                "documentName": "Page limit test",
                "documentTypeCategory": "TEST",
                "fields": [],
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
                    "max_upload_size_bytes": 50 * 1024 * 1024,
                },
            )(),
        )
        monkeypatch.setattr(extractions, "process_extraction_job", lambda *_args: None)
        files_before = database["document_files.files"].count_documents({})
        jobs_before = database["extraction_jobs"].count_documents({})
        try:
            response = client.post(
                "/api/v1/extractions",
                data={
                    "organization_id": str(organization_id),
                    "entity_type": "PATIENT",
                    "entity_id": str(entity_id),
                    "master_id": str(master_id),
                },
                files={
                    "file": (
                        "too-long.pdf",
                        _pdf(settings.max_document_pages + 1),
                        "application/pdf",
                    )
                },
            )
            files_after = database["document_files.files"].count_documents({})
            jobs_after = database["extraction_jobs"].count_documents({})
        finally:
            database.document_masters.delete_one({"_id": master_id})
            database[USERS_COLLECTION].delete_many({"organization_id": organization_id})

    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "TOO_MANY_PAGES"
    assert files_after == files_before
    assert jobs_after == jobs_before


def test_worker_checkpoint_stops_before_reading_the_file_or_calling_a_model(monkeypatch) -> None:
    job_id = str(uuid.uuid4())
    called = []
    monkeypatch.setattr(
        extraction_pipeline,
        "_process_extraction_file",
        lambda *args: called.append(args),
    )
    with TestClient(app) as client:
        database = client.app.state.database
        save_job(
            database,
            {
                "job_id": job_id,
                "status": "queued",
                "file_name": "legacy-long.pdf",
                "content_type": "application/pdf",
                "file_size": 1,
                "page_count": settings.max_document_pages + 1,
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
            },
        )
        try:
            extraction_pipeline.process_extraction_job(job_id, database)
            job = get_job(database, job_id)
        finally:
            database["extraction_jobs"].delete_one({"job_id": job_id})

    assert called == []
    assert job["status"] == "failed"
    assert f"{settings.max_document_pages + 1} pages" in job["error_message"]


def test_limits_endpoint_reports_the_configured_limits() -> None:
    with TestClient(app) as client:
        response = client.get("/api/v1/limits")

    assert response.status_code == 200
    assert response.json() == {
        "max_upload_mb": settings.max_upload_size_bytes // (1024 * 1024),
        "max_document_pages": settings.max_document_pages,
    }
