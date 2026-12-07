import json
import uuid
from types import SimpleNamespace

from bson import ObjectId
from fastapi.testclient import TestClient

from app.main import app
from app.services.document_file_store import DocumentFileStore
from app.services import extraction_pipeline
from app.services import jobs
from app.services.jobs import (
    get_job,
    initialize_job_store,
    list_jobs,
    save_job,
    update_job,
)


def test_job_store_migrates_legacy_files_without_overwriting_mongo(
    tmp_path, monkeypatch
) -> None:
    job_id = str(uuid.uuid4())
    legacy_job = {
        "job_id": job_id,
        "status": "queued",
        "file_name": "legacy-job.pdf",
        "created_at": "2026-12-07T04:00:00+00:00",
        "updated_at": "2026-12-07T04:00:00+00:00",
        "stored_path": str(tmp_path / "legacy-job.pdf"),
    }
    source_path = tmp_path / "legacy-job.pdf"
    source_path.write_bytes(b"legacy job file")
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir()
    (jobs_dir / f"{job_id}.json").write_text(
        json.dumps(legacy_job), encoding="utf-8"
    )
    monkeypatch.setattr(
        jobs, "settings", SimpleNamespace(local_data_dir=tmp_path)
    )

    with TestClient(app) as client:
        database = client.app.state.database
        try:
            initialize_job_store(database)
            migrated = get_job(database, job_id)
            assert migrated is not None
            assert "stored_path" not in migrated
            assert migrated["gridfs_id"]
            assert DocumentFileStore(database).read(migrated["gridfs_id"])[0] == (
                b"legacy job file"
            )

            save_job(
                database,
                {**migrated, "status": "running"},
            )
            updated = update_job(database, job_id, pages_completed=1)
            assert updated["status"] == "running"
            assert updated["pages_completed"] == 1

            initialize_job_store(database)
            assert get_job(database, job_id)["status"] == "running"
            assert any(
                job["job_id"] == job_id for job in list_jobs(database, 1000)
            )
            assert client.get(f"/api/v1/jobs/{job_id}").json()["status"] == "running"
            recent = client.get("/api/v1/jobs?limit=100")
            assert recent.status_code == 200
            assert any(job["job_id"] == job_id for job in recent.json())
        finally:
            migrated = get_job(database, job_id)
            if migrated and migrated.get("gridfs_id"):
                DocumentFileStore(database).delete(migrated["gridfs_id"])
            database["extraction_jobs"].delete_one({"job_id": job_id})


def test_gridfs_file_store_round_trip() -> None:
    with TestClient(app) as client:
        store = DocumentFileStore(client.app.state.database)
        file_id = store.put(
            b"gridfs test payload",
            "gridfs-store-test.bin",
            metadata={"kind": "test"},
        )
        try:
            assert isinstance(file_id, ObjectId)
            stored = store.read(file_id)
            assert stored == (b"gridfs test payload", {"kind": "test"})
            assert store.file_id(
                {
                    "gridfs_id": str(file_id),
                    "file_url": store.make_url(file_id),
                }
            ) == file_id
        finally:
            store.delete(file_id)


def test_extraction_worker_reads_source_from_gridfs(monkeypatch) -> None:
    job_id = str(uuid.uuid4())
    payload = b"temporary gridfs extraction source"
    captured: dict[str, bytes] = {}

    def inspect_source(_job_id, _job, _database, path):
        assert path.is_file()
        captured["content"] = path.read_bytes()

    monkeypatch.setattr(
        extraction_pipeline, "_process_extraction_file", inspect_source
    )
    with TestClient(app) as client:
        database = client.app.state.database
        store = DocumentFileStore(database)
        file_id = store.put(payload, "gridfs-worker-test.pdf")
        save_job(
            database,
            {
                "job_id": job_id,
                "status": "queued",
                "file_name": "gridfs-worker-test.pdf",
                "gridfs_id": str(file_id),
                "content_type": "application/pdf",
                "file_size": len(payload),
                "page_count": 1,
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
            }
        )
        try:
            extraction_pipeline.process_extraction_job(job_id, database)

            assert captured["content"] == payload
            assert get_job(database, job_id)["status"] == "running"
        finally:
            store.delete(file_id)
            database["extraction_jobs"].delete_one({"job_id": job_id})
