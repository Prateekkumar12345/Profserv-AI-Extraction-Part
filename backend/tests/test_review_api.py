import hashlib
import json
from datetime import datetime, timezone

from bson import ObjectId
from fastapi.testclient import TestClient
import pymupdf as fitz

from app.api.v1.endpoints import extractions
from app.core.config import settings
from app.core.database import normalize_document_master_order
from app.main import app
from app.services.document_file_store import DocumentFileStore
from app.services.jobs import get_job
from app.services import usage_ledger


def test_usage_ledger_migrates_to_mongo_and_is_idempotent(
    tmp_path, monkeypatch
) -> None:
    generation_id = f"legacy-{ObjectId()}"
    job_id = f"legacy-job-{ObjectId()}"
    ledger_path = tmp_path / "usage" / "openrouter_calls.jsonl"
    ledger_path.parent.mkdir(parents=True)
    ledger_path.write_text(
        json.dumps(
            {
                "timestamp": "2026-12-07T04:00:00+00:00",
                "job_id": job_id,
                "file_name": "legacy-report.pdf",
                "page_count": 1,
                "page_numbers": [1],
                "read_type": "full_page",
                "model": "test/model",
                "generation_id": generation_id,
                "input_tokens": 10,
                "output_tokens": 5,
                "cost_usd": 0.00001,
                "cost_source": "openrouter",
                "latency_ms": 100,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(usage_ledger, "_ledger_path", lambda: ledger_path)

    with TestClient(app) as client:
        database = client.app.state.database
        try:
            migrated = database["model_usage"].find_one({"_id": generation_id})
            assert migrated["file_name"] == "legacy-report.pdf"

            usage_ledger.initialize_usage_ledger(database)
            assert database["model_usage"].count_documents(
                {"_id": generation_id}
            ) == 1

            response = client.get("/api/v1/usage")
            assert response.status_code == 200
            assert any(
                item["job_id"] == job_id
                and item["file_name"] == "legacy-report.pdf"
                for item in response.json()["per_file"]
            )
        finally:
            database["model_usage"].delete_one({"_id": generation_id})


def test_document_master_order_places_ids_first_and_audit_fields_last() -> None:
    master_id = ObjectId()
    document = {
        "documentName": "Order test",
        "updatedAt": datetime.now(timezone.utc),
        "fields": [],
        "updatedBy": ObjectId(),
        "promptId": "prompt-order-test",
        "organization_id": ObjectId(),
        "_id": master_id,
        "isDeleted": False,
        "createdBy": ObjectId(),
        "documentTypeCategory": "TEST",
        "isActive": True,
        "createdAt": datetime.now(timezone.utc),
        "additionalExtractionHints": {},
    }

    with TestClient(app) as client:
        collection = client.app.state.database.document_masters
        collection.insert_one(document)
        try:
            normalize_document_master_order(client.app.state.database)
            saved = collection.find_one({"_id": master_id})
            assert list(saved) == [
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
        finally:
            collection.delete_one({"_id": master_id})


def test_field_edits_and_review_decisions_preserve_history() -> None:
    record_id = ObjectId()
    organization_id = ObjectId("66f100000000000000000001")
    actor_id = "66f100000000000000000003"

    with TestClient(app) as client:
        database = client.app.state.database
        database.document_records.insert_one(
            {
                "_id": record_id,
                "organization_id": organization_id,
                "entity_type": "PATIENT",
                "entity_id": ObjectId("66f100000000000000000004"),
                "master_id": ObjectId("66f100000000000000000005"),
                "document_file": {
                    "file_name": "review-test.pdf",
                    "file_url": "local://uploads/review-test.pdf",
                    "file_type": "application/pdf",
                    "file_size": 1,
                },
                "extracted_field": [
                    {
                        "field_code": "HAEMOGLOBIN",
                        "extracted_value": 13.2,
                        "unit": "g/dL",
                        "page_number": 1,
                        "confidence": 0.9,
                        "validation": {"current_status": "VALID", "history": []},
                    }
                ],
                "review": {"current_status": "IN_REVIEW", "history": []},
                "others": [],
                "is_deleted": False,
                "created_by": ObjectId(actor_id),
                "created_at": datetime.now(timezone.utc),
                "updated_by": ObjectId(actor_id),
                "updated_at": datetime.now(timezone.utc),
            }
        )

        base_url = (
            f"/api/v1/extractions/{record_id}"
            f"?organization_id={organization_id}"
        )
        field_url = f"/api/v1/extractions/{record_id}/fields/HAEMOGLOBIN"
        try:
            first_edit = client.patch(
                f"{field_url}?organization_id={organization_id}",
                json={
                    "value": "13.5",
                    "unit": "g/dL",
                    "updated_by": actor_id,
                    "updated_at": None,
                },
            )
            assert first_edit.status_code == 200

            edited_record = client.get(base_url).json()
            first_timestamp = edited_record["extracted_field"][0]["validation"][
                "updated_at"
            ]
            second_edit = client.patch(
                f"{field_url}?organization_id={organization_id}",
                json={
                    "value": "13.7",
                    "unit": "g/dL",
                    "updated_by": actor_id,
                    "updated_at": first_timestamp,
                },
            )
            assert second_edit.status_code == 200

            edited_record = client.get(base_url).json()
            validation = edited_record["extracted_field"][0]["validation"]
            assert validation["updated_value"]["current_value"] == 13.5
            assert validation["updated_value"]["updated_value"] == 13.7
            assert len(validation["history"]) == 1

            first_review = client.post(
                f"/api/v1/extractions/{record_id}/review"
                f"?organization_id={organization_id}",
                json={
                    "status": "APPROVED",
                    "notes": "Checked",
                    "updated_by": actor_id,
                    "updated_at": None,
                },
            )
            assert first_review.status_code == 200

            reviewed_record = client.get(base_url).json()
            review_timestamp = reviewed_record["review"]["updated_at"]
            second_review = client.post(
                f"/api/v1/extractions/{record_id}/review"
                f"?organization_id={organization_id}",
                json={
                    "status": "REJECTED",
                    "notes": "Reopened",
                    "updated_by": actor_id,
                    "updated_at": review_timestamp,
                },
            )
            assert second_review.status_code == 200

            reviewed_record = client.get(base_url).json()
            assert reviewed_record["review"]["updated_status"] == "REJECTED"
            assert len(reviewed_record["review"]["history"]) == 1
        finally:
            database.document_records.delete_one({"_id": record_id})


def test_master_fields_can_be_edited_and_unverified_field_promoted() -> None:
    record_id = ObjectId()
    master_id = ObjectId()
    organization_id = ObjectId("66f100000000000000000001")
    actor_id = "66f100000000000000000003"

    with TestClient(app) as client:
        database = client.app.state.database
        database.document_masters.insert_one(
            {
                "_id": master_id,
                "organization_id": organization_id,
                "documentName": "Master UI test",
                "documentTypeCategory": "MEDICAL_BLOOD_REPORT",
                "fields": [],
                "isActive": True,
                "isDeleted": False,
            }
        )
        database.document_records.insert_one(
            {
                "_id": record_id,
                "organization_id": organization_id,
                "master_id": master_id,
                "document_file": {
                    "file_name": "master-ui-test.pdf",
                    "file_url": "local://uploads/master-ui-test.pdf",
                    "file_type": "application/pdf",
                    "file_size": 1,
                },
                "extracted_field": [],
                "others": [
                    {
                        "field_code": "SERUM_IRON",
                        "field_name": "Serum Iron",
                        "field_value": "92 ug/dL",
                        "value": 92,
                        "data_type": "NUMBER",
                        "recognized_names": ["Serum Iron", "Iron"],
                        "unit": "ug/dL",
                        "page_number": 2,
                        "confidence": 0.94,
                        "added_to_master": False,
                    }
                ],
                "is_deleted": False,
            }
        )

        try:
            detail = client.get(f"/api/v1/masters/{master_id}")
            assert detail.status_code == 200
            assert detail.json()["id"] == str(master_id)
            listed_masters = client.get("/api/v1/masters")
            assert listed_masters.status_code == 200
            assert next(
                item for item in listed_masters.json()
                if item["id"] == str(master_id)
            )["organization_id"] == str(organization_id)

            updated = client.put(
                f"/api/v1/masters/{master_id}",
                json={
                    "updated_by": actor_id,
                    "document_name": "Updated blood master",
                    "fields": [
                        {
                            "fieldCode": "HAEMOGLOBIN",
                            "fieldName": "Haemoglobin",
                            "dataType": "NUMBER",
                            "recognizedNames": ["Hb", "Haemoglobin"],
                            "unit": {
                                "standardUnit": "g/dL",
                                "acceptedUnits": ["g/dl"],
                            },
                        }
                    ],
                },
            )
            assert updated.status_code == 200
            assert updated.json()["fields"][0]["fieldCode"] == "HAEMOGLOBIN"

            promoted = client.post(
                f"/api/v1/extractions/{record_id}/others/SERUM_IRON/add-to-master"
                f"?organization_id={organization_id}",
                json={
                    "updated_by": actor_id,
                    "field": {
                        "fieldCode": "SERUM_IRON_RENAMED",
                        "fieldName": "Serum iron",
                        "dataType": "NUMBER",
                        "recognizedNames": ["Iron, serum"],
                        "unit": {
                            "standardUnit": "mg/dL",
                            "acceptedUnits": ["mg/dL"],
                        },
                    },
                },
            )
            assert promoted.status_code == 200
            assert promoted.json()["field_code"] == "SERUM_IRON_RENAMED"

            saved_master = database.document_masters.find_one({"_id": master_id})
            saved_record = database.document_records.find_one({"_id": record_id})
            assert saved_master["organization_id"] == organization_id
            assert [field["fieldCode"] for field in saved_master["fields"]] == [
                "HAEMOGLOBIN",
                "SERUM_IRON_RENAMED",
            ]
            assert saved_master["fields"][1]["recognizedNames"] == ["Iron, serum"]
            assert saved_master["fields"][1]["unit"] == {
                "standardUnit": "mg/dL",
                "acceptedUnits": ["mg/dL"],
            }
            assert saved_record["others"] == []
            assert (
                saved_record["extracted_field"][0]["field_code"]
                == "SERUM_IRON_RENAMED"
            )
            assert (
                saved_record["extracted_field"][0]["validation"]["updated_value"][
                    "updated_value"
                ]
                == 92
            )
        finally:
            database.document_records.delete_one({"_id": record_id})
            database.document_masters.delete_one({"_id": master_id})


def test_master_unverified_inventory_and_code_less_field_promotion() -> None:
    record_id = ObjectId()
    duplicate_record_id = ObjectId()
    master_id = ObjectId()
    organization_id = ObjectId("66f100000000000000000001")
    actor_id = "66f100000000000000000003"

    with TestClient(app) as client:
        database = client.app.state.database
        database.document_masters.insert_one(
            {
                "_id": master_id,
                "documentName": "Unverified inventory test",
                "documentTypeCategory": "MEDICAL_BLOOD_REPORT",
                "fields": [],
                "isActive": True,
                "isDeleted": False,
            }
        )
        database.document_records.insert_one(
            {
                "_id": record_id,
                "organization_id": organization_id,
                "master_id": master_id,
                "document_file": {
                    "file_name": "legacy-unverified.pdf",
                    "file_type": "application/pdf",
                },
                "extracted_field": [],
                "others": [
                    {
                        "field_name": "RDW-CV",
                        "field_value": "13.2 %",
                        "value": 13.2,
                        "data_type": "NUMBER",
                        "recognized_names": ["RDW-CV", "Red Cell Distribution Width"],
                        "unit": "%",
                        "page_number": 2,
                        "added_to_master": False,
                    },
                    {
                        "field_code": "PATIENT_NAME",
                        "field_name": "Patient Name",
                        "field_value": "Alex Patient",
                        "value": "Alex Patient",
                        "page_number": 1,
                    }
                ],
                "is_deleted": False,
                "created_at": datetime(2026, 12, 1, tzinfo=timezone.utc),
            }
        )
        database.document_records.insert_one(
            {
                "_id": duplicate_record_id,
                "organization_id": organization_id,
                "master_id": master_id,
                "document_file": {
                    "file_name": "legacy-unverified-repeat.pdf",
                    "file_type": "application/pdf",
                },
                "extracted_field": [],
                "others": [
                    {
                        "field_code": "RDW_CV",
                        "field_name": "RDW-CV",
                        "field_value": "13.3 %",
                        "value": 13.3,
                        "data_type": "NUMBER",
                        "recognized_names": ["RDW-CV", "Red Cell Distribution Width"],
                        "unit": "%",
                        "page_number": 2,
                        "added_to_master": False,
                    }
                ],
                "is_deleted": False,
                "created_at": datetime(2026, 12, 2, tzinfo=timezone.utc),
            }
        )

        try:
            inventory = client.get(
                f"/api/v1/masters/{master_id}/unverified-fields"
                f"?organization_id={organization_id}"
            )
            assert inventory.status_code == 200
            assert len(inventory.json()) == 1
            assert inventory.json()[0]["field_code"] == "RDW_CV"
            assert inventory.json()[0]["record_id"] == str(duplicate_record_id)
            assert inventory.json()[0]["field_value"] == "13.3 %"
            assert inventory.json()[0]["page_number"] == 2
            assert inventory.json()[0]["file_name"] == "legacy-unverified-repeat.pdf"

            promoted = client.post(
                f"/api/v1/extractions/{record_id}/others/RDW_CV/add-to-master"
                f"?organization_id={organization_id}",
                json={
                    "updated_by": actor_id,
                    "field": {
                        "fieldCode": "RDW_CV",
                        "fieldName": "RDW-CV",
                        "dataType": "NUMBER",
                        "recognizedNames": [
                            "RDW-CV",
                            "Red Cell Distribution Width",
                        ],
                        "unit": {"standardUnit": "%", "acceptedUnits": []},
                    },
                },
            )
            assert promoted.status_code == 200
            assert promoted.json()["field_code"] == "RDW_CV"

            saved_master = database.document_masters.find_one({"_id": master_id})
            saved_record = database.document_records.find_one({"_id": record_id})
            assert saved_master["fields"][0]["fieldCode"] == "RDW_CV"
            assert [item["field_name"] for item in saved_record["others"]] == [
                "Patient Name"
            ]
            assert saved_record["extracted_field"][0]["field_code"] == "RDW_CV"

            reviewed_record = client.get(
                f"/api/v1/extractions/{record_id}"
                f"?organization_id={organization_id}"
            ).json()
            assert reviewed_record["document_details"][0]["value"] == "Alex Patient"
            assert reviewed_record["others"] == []
            assert client.get(
                f"/api/v1/masters/{master_id}/unverified-fields"
                f"?organization_id={organization_id}"
            ).json() == []
        finally:
            database.document_records.delete_one({"_id": record_id})
            database.document_records.delete_one({"_id": duplicate_record_id})
            database.document_masters.delete_one({"_id": master_id})


def test_extraction_details_hide_unverified_duplicates_and_keep_reference_text() -> None:
    record_id = ObjectId()
    master_id = ObjectId()
    organization_id = ObjectId("66f100000000000000000001")

    with TestClient(app) as client:
        database = client.app.state.database
        database.document_masters.insert_one(
            {
                "_id": master_id,
                "fields": [
                    {
                        "fieldCode": "HBA1C",
                        "fieldName": "Hemoglobin A1c",
                        "dataType": "NUMBER",
                        "recognizedNames": ["HbA1c/GHB", "HB_A1C"],
                    }
                ],
                "isActive": True,
                "isDeleted": False,
            }
        )
        database.document_records.insert_one(
            {
                "_id": record_id,
                "organization_id": organization_id,
                "master_id": master_id,
                "extracted_field": [
                    {
                        "field_code": "HB_A1C",
                        "extracted_value": 7.6,
                        "unit": "%",
                        "page_number": 1,
                        "reference_interval": "Normal: 4.0 - 5.6 %",
                    }
                ],
                "others": [
                    {
                        "field_code": "HBA1C",
                        "field_name": "HbA1c",
                        "field_value": "7.6 %",
                        "value": 7.6,
                        "recognized_names": ["HbA1c"],
                        "page_number": 1,
                    },
                    {
                        "field_code": "FASTING_PLASMA_GLUCOSE",
                        "field_name": "Fasting Plasma Glucose",
                        "field_value": "124 mg/dL",
                        "value": 124,
                        "recognized_names": ["Fasting Plasma Glucose"],
                        "page_number": 2,
                    },
                    {
                        "field_code": "PATIENT_NAME",
                        "field_name": "Patient Name",
                        "field_value": "Alex Patient",
                        "value": "Alex Patient",
                        "page_number": 1,
                    },
                ],
            }
        )
        try:
            response = client.get(
                f"/api/v1/extractions/{record_id}"
                f"?organization_id={organization_id}"
            )

            assert response.status_code == 200
            body = response.json()
            assert body["extracted_field"][0]["reference_interval"] == (
                "Normal: 4.0 - 5.6 %"
            )
            assert body["extracted_field"][0]["data_type"] == "NUMBER"
            assert body["extracted_field"][0]["field_name"] == "HbA1c/GHB"
            assert [item["field_code"] for item in body["others"]] == [
                "FASTING_PLASMA_GLUCOSE"
            ]
            assert body["document_details"][0]["field_name"] == "Patient Name"
            assert body["document_details"][0]["value"] == "Alex Patient"
        finally:
            database.document_records.delete_one({"_id": record_id})
            database.document_masters.delete_one({"_id": master_id})


def test_annotated_pdf_is_served_and_cached_in_gridfs() -> None:
    record_id = ObjectId()
    organization_id = ObjectId("66f100000000000000000001")
    document = fitz.open()
    page = document.new_page()
    page.insert_text((60, 50), "Investigation")
    page.insert_text((280, 50), "Result")
    page.insert_text((390, 50), "Reference Range")
    page.insert_text((60, 90), "Haemoglobin")
    page.insert_text((280, 90), "13.2")
    page.insert_text((390, 90), "12.0 - 16.0")
    pdf_bytes = document.tobytes()
    document.close()

    with TestClient(app) as client:
        database = client.app.state.database
        store = DocumentFileStore(database)
        original_id = store.put(
            pdf_bytes, "annotated-review-test.pdf", metadata={"kind": "original"}
        )
        database.document_records.insert_one(
            {
                "_id": record_id,
                "organization_id": organization_id,
                "document_file": {
                    "file_name": "annotated-review-test.pdf",
                    "file_url": store.make_url(original_id),
                    "file_type": "application/pdf",
                    "file_size": len(pdf_bytes),
                    "gridfs_id": original_id,
                },
                "extracted_field": [
                    {
                        "field_code": "HAEMOGLOBIN",
                        "extracted_value": 13.2,
                        "reference_interval": "12.0 - 13.0 g/dL",
                        "page_number": 1,
                    }
                ],
            }
        )
        stale_cache_payload = json.dumps(
            {
                "source": str(original_id),
                "fields": [
                    {
                        "field_code": "HAEMOGLOBIN",
                        "extracted_value": 13.2,
                        "reference_interval": "12.0 - 13.0 g/dL",
                        "page_number": 1,
                    }
                ],
            },
            sort_keys=True,
            default=str,
            separators=(",", ":"),
        )
        stale_cache_key = hashlib.sha256(
            stale_cache_payload.encode("utf-8")
        ).hexdigest()
        store.put(
            pdf_bytes,
            "stale-annotated-review-test.pdf",
            metadata={
                "kind": "annotated",
                "record_id": str(record_id),
                "cache_key": stale_cache_key,
                "marked_fields": 0,
                "marks": 0,
            },
        )
        try:
            url = (
                f"/api/v1/extractions/{record_id}/annotated-pdf"
                f"?organization_id={organization_id}"
            )
            response = client.get(url)
            assert response.status_code == 200
            assert response.headers["x-annotated-fields"] == "1"
            assert response.headers["x-annotation-marks"] == "1"
            assert response.headers["cache-control"] == "no-store"
            with fitz.open(stream=response.content, filetype="pdf") as annotated:
                assert len(annotated[0].get_drawings()) == 1

            cached_response = client.get(url)
            assert cached_response.status_code == 200
            assert cached_response.content == response.content
        finally:
            database.document_records.delete_one({"_id": record_id})
            store.delete_many(
                {
                    "metadata.kind": "annotated",
                    "metadata.record_id": str(record_id),
                }
            )
            store.delete(original_id)


def test_upload_stores_original_in_gridfs(monkeypatch) -> None:
    uploaded_job_id = None
    with TestClient(app) as client:
        database = client.app.state.database
        master_id = ObjectId()
        organization_id = ObjectId()
        entity_id = ObjectId()
        database["Users"].insert_one(
            {
                "organization_id": organization_id,
                "entity_type": "PATIENT",
                "entity_id": entity_id,
                "name": "GridFS Upload Test User",
                "isActive": True,
                "isDeleted": False,
            }
        )
        database.document_masters.insert_one(
            {
                "_id": master_id,
                "documentName": "GridFS upload test",
                "documentTypeCategory": "MEDICAL_BLOOD_REPORT",
                "fields": [
                    {
                        "fieldCode": "HAEMOGLOBIN",
                        "fieldName": "Haemoglobin",
                        "dataType": "NUMBER",
                        "recognizedNames": ["Hb"],
                    }
                ],
                "isActive": True,
                "isDeleted": False,
            }
        )
        document = fitz.open()
        document.new_page()
        pdf_bytes = document.tobytes()
        document.close()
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

        try:
            response = client.post(
                "/api/v1/extractions",
                data={
                    "organization_id": str(organization_id),
                    "entity_type": "PATIENT",
                    "entity_id": str(entity_id),
                    "master_id": str(master_id),
                },
                files={"file": ("gridfs-upload-test.pdf", pdf_bytes, "application/pdf")},
            )
            assert response.status_code == 202
            job_id = response.json()["job_id"]
            job = get_job(database, job_id)
            assert job is not None
            assert job["gridfs_id"]

            store = DocumentFileStore(database)
            stored = store.read(job["gridfs_id"])
            assert stored is not None
            assert stored[0] == pdf_bytes
            file_response = client.get(f"/api/v1/jobs/{job_id}/file")
            assert file_response.status_code == 200
            assert file_response.content == pdf_bytes

            uploaded_job_id = job_id
        finally:
            if uploaded_job_id is not None:
                job = get_job(database, uploaded_job_id)
                if job and job.get("gridfs_id"):
                    DocumentFileStore(database).delete(job["gridfs_id"])
                database["extraction_jobs"].delete_one(
                    {"job_id": uploaded_job_id}
                )
                (settings.local_data_dir / "jobs" / f"{uploaded_job_id}.json").unlink(
                    missing_ok=True
                )
            database.document_masters.delete_one({"_id": master_id})
            database["Users"].delete_many({"organization_id": organization_id})
