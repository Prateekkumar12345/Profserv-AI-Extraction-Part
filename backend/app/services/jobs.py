import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from bson import ObjectId
from bson.errors import InvalidId
from pymongo import ReturnDocument
from pymongo.database import Database

from app.core.config import settings
from app.services.document_file_store import DocumentFileStore

_jobs_lock = threading.Lock()
_JOBS_COLLECTION = "extraction_jobs"


def _legacy_jobs_dir() -> Path:
    return settings.local_data_dir / "jobs"


def initialize_job_store(database: Database) -> None:
    if _JOBS_COLLECTION not in database.list_collection_names():
        database.create_collection(_JOBS_COLLECTION)

    collection = database[_JOBS_COLLECTION]
    collection.create_index(
        [("job_id", 1)],
        unique=True,
        name="idx_extraction_jobs_job_id",
    )
    collection.create_index(
        [("created_at", -1)],
        name="idx_extraction_jobs_created_at",
    )

    jobs_dir = _legacy_jobs_dir()
    if not jobs_dir.exists():
        return

    with _jobs_lock:
        for path in jobs_dir.glob("*.json"):
            job = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(job, dict) or not isinstance(job.get("job_id"), str):
                raise ValueError(f"Legacy job file {path} has no valid job_id.")
            collection.update_one(
                {"job_id": job["job_id"]},
                {"$setOnInsert": job},
                upsert=True,
            )

    file_store = DocumentFileStore(database)
    for job in collection.find({"stored_path": {"$exists": True}}):
        stored_path = job.get("stored_path")
        try:
            gridfs_id = (
                ObjectId(str(job["gridfs_id"]))
                if job.get("gridfs_id")
                else None
            )
        except (InvalidId, TypeError, ValueError):
            gridfs_id = None
        if gridfs_id is not None and file_store.find_one({"_id": gridfs_id}):
            collection.update_one(
                {"job_id": job["job_id"]},
                {"$unset": {"stored_path": ""}},
            )
            continue

        source_path = Path(stored_path) if isinstance(stored_path, str) else None
        if source_path is None or not source_path.is_file():
            if job.get("status") in {"queued", "running"}:
                raise FileNotFoundError(
                    "An active legacy extraction job is missing its source file."
                )
            collection.update_one(
                {"job_id": job["job_id"]},
                {"$unset": {"stored_path": ""}},
            )
            continue

        file_id = file_store.find_one(
            {"metadata.jobId": job["job_id"], "metadata.kind": "original"}
        )
        if file_id is None:
            file_id = file_store.put(
                source_path.read_bytes(),
                str(job.get("file_name") or source_path.name),
                metadata={"kind": "original", "jobId": job["job_id"]},
            )
        collection.update_one(
            {"job_id": job["job_id"], "stored_path": stored_path},
            {
                "$set": {"gridfs_id": str(file_id)},
                "$unset": {"stored_path": ""},
            },
        )


def _without_mongo_id(job: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in job.items() if key != "_id"}


def save_job(database: Database, job: dict[str, Any]) -> None:
    if "stored_path" in job:
        raise ValueError("Extraction jobs must not persist a stored_path.")
    database[_JOBS_COLLECTION].replace_one(
        {"job_id": job["job_id"]},
        job,
        upsert=True,
    )


def update_job(database: Database, job_id: str, **updates: Any) -> dict[str, Any]:
    if "stored_path" in updates:
        raise ValueError("Extraction jobs must not persist a stored_path.")
    updates["updated_at"] = datetime.now(timezone.utc).isoformat()
    job = database[_JOBS_COLLECTION].find_one_and_update(
        {"job_id": job_id},
        {"$set": updates},
        return_document=ReturnDocument.AFTER,
    )
    if job is None:
        raise FileNotFoundError("Extraction job was not found.")
    return _without_mongo_id(job)


def get_job(database: Database, job_id: str) -> dict[str, Any] | None:
    job = database[_JOBS_COLLECTION].find_one({"job_id": job_id})
    return _without_mongo_id(job) if job is not None else None


def list_jobs(database: Database, limit: int = 20) -> list[dict[str, Any]]:
    jobs = (
        database[_JOBS_COLLECTION]
        .find()
        .sort("created_at", -1)
        .limit(limit)
    )
    return [_without_mongo_id(job) for job in jobs]
