import json
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pymongo.database import Database

from app.core.config import settings
from app.services.jobs import get_job

_ledger_lock = threading.Lock()
_USAGE_COLLECTION = "model_usage"


def _ledger_path() -> Path:
    return settings.local_data_dir / "usage" / "openrouter_calls.jsonl"


def append_usage(database: Database, entry: dict[str, Any]) -> None:
    generation_id = entry.get("generation_id")
    if not isinstance(generation_id, str) or not generation_id:
        raise ValueError("Usage entries require a model generation ID.")
    database[_USAGE_COLLECTION].update_one(
        {"_id": generation_id},
        {"$setOnInsert": {**entry, "_id": generation_id}},
        upsert=True,
    )


def initialize_usage_ledger(database: Database) -> None:
    if _USAGE_COLLECTION not in database.list_collection_names():
        database.create_collection(_USAGE_COLLECTION)
    collection = database[_USAGE_COLLECTION]
    collection.create_index(
        [("timestamp", 1)],
        name="idx_model_usage_timestamp",
    )

    path = _ledger_path()
    if not path.exists():
        return

    with _ledger_lock, path.open("r", encoding="utf-8") as ledger:
        entries = [json.loads(line) for line in ledger if line.strip()]
    for entry in entries:
        append_usage(database, entry)


def read_usage_entries(database: Database) -> list[dict[str, Any]]:
    return list(
        database[_USAGE_COLLECTION]
        .find({"generation_id": {"$exists": True}}, {"_id": 0})
        .sort("timestamp", 1)
    )


def _summarize_usage_entries(
    entries: list[dict[str, Any]], database: Database
) -> dict[str, Any]:
    files: dict[str, dict[str, Any]] = {}
    job_cache: dict[str, dict[str, Any] | None] = {}
    for entry in entries:
        job_id = entry.get("job_id")
        if not isinstance(job_id, str) or not job_id:
            continue

        if job_id not in job_cache:
            job_cache[job_id] = get_job(database, job_id)
        job = job_cache[job_id] or {}
        file_usage = files.setdefault(
            job_id,
            {
                "job_id": job_id,
                "file_name": entry.get("file_name")
                or job.get("file_name")
                or job_id,
                "uploaded_at": job.get("created_at") or entry["timestamp"],
                "page_count": int(job.get("page_count") or 0),
                "calls": 0,
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
                "cost_usd": 0.0,
                "estimated_cost_calls": 0,
                "last_call_at": entry["timestamp"],
            },
        )
        file_usage["file_name"] = entry.get("file_name") or file_usage["file_name"]
        file_usage["page_count"] = max(
            file_usage["page_count"],
            int(
                entry.get("page_count")
                or max(entry.get("page_numbers") or [entry.get("page_number") or 0])
            ),
        )
        file_usage["calls"] += 1
        file_usage["input_tokens"] += entry["input_tokens"]
        file_usage["output_tokens"] += entry["output_tokens"]
        file_usage["total_tokens"] += entry["input_tokens"] + entry["output_tokens"]
        file_usage["cost_usd"] += entry["cost_usd"]
        file_usage["estimated_cost_calls"] += entry["cost_source"] == "estimated"
        file_usage["last_call_at"] = max(
            file_usage["last_call_at"], entry["timestamp"]
        )

    per_file = sorted(
        files.values(), key=lambda file_usage: file_usage["last_call_at"], reverse=True
    )
    for file_usage in per_file:
        file_usage["cost_usd"] = round(file_usage["cost_usd"], 10)

    return {
        "calls": len(entries),
        "input_tokens": sum(entry["input_tokens"] for entry in entries),
        "output_tokens": sum(entry["output_tokens"] for entry in entries),
        "total_tokens": sum(
            entry["input_tokens"] + entry["output_tokens"] for entry in entries
        ),
        "cost_usd": round(sum(entry["cost_usd"] for entry in entries), 10),
        "estimated_cost_calls": sum(
            entry["cost_source"] == "estimated" for entry in entries
        ),
        "per_file": per_file,
        "recent_calls": list(reversed(entries[-50:])),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }


def usage_summary(database: Database) -> dict[str, Any]:
    return _summarize_usage_entries(read_usage_entries(database), database)
