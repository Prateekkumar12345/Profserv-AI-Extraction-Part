from pymongo import MongoClient
from pymongo.database import Database

from app.core.config import settings
from app.services.jobs import initialize_job_store
from app.services.usage_ledger import initialize_usage_ledger

_MASTER_ID_FIELDS = ("_id", "organization_id", "promptId")
_MASTER_CONTENT_FIELDS = (
    "documentTypeCategory",
    "documentName",
    "fields",
    "additionalExtractionHints",
)
_MASTER_STATUS_FIELDS = ("isActive", "isDeleted")
_MASTER_AUDIT_FIELDS = ("createdBy", "createdAt", "updatedBy", "updatedAt")


def _ordered_master_document(master: dict) -> dict:
    known_fields = (
        *_MASTER_ID_FIELDS,
        *_MASTER_CONTENT_FIELDS,
        *_MASTER_STATUS_FIELDS,
        *_MASTER_AUDIT_FIELDS,
    )
    ids = [key for key in _MASTER_ID_FIELDS if key in master]
    ids.extend(
        key
        for key in master
        if key not in _MASTER_ID_FIELDS
        and key not in _MASTER_AUDIT_FIELDS
        and (key.endswith("_id") or key.lower().endswith("id"))
    )
    ordered_keys = ids
    ordered_keys.extend(
        key for key in _MASTER_CONTENT_FIELDS if key in master and key not in ids
    )
    ordered_keys.extend(
        key
        for key in master
        if key not in known_fields and key not in ordered_keys
    )
    ordered_keys.extend(
        key for key in _MASTER_STATUS_FIELDS if key in master and key not in ordered_keys
    )
    ordered_keys.extend(
        key for key in _MASTER_AUDIT_FIELDS if key in master and key not in ordered_keys
    )
    return {key: master[key] for key in ordered_keys}


def normalize_document_master_order(database: Database) -> None:
    collection = database["document_masters"]
    for master in collection.find():
        ordered_master = _ordered_master_document(master)
        if list(master) != list(ordered_master):
            collection.replace_one({"_id": master["_id"]}, ordered_master)


def initialize_database(client: MongoClient) -> Database:
    client.admin.command("ping")

    database = client[settings.mongodb_database]
    existing_collections = set(database.list_collection_names())

    if "document_extractions" in existing_collections:
        if "document_records" in existing_collections:
            raise RuntimeError(
                "Both document_extractions and document_records exist. "
                "Resolve the collections before starting the API."
            )
        database["document_extractions"].rename("document_records")
        existing_collections.remove("document_extractions")
        existing_collections.add("document_records")

    for collection_name in ("document_masters", "document_records"):
        if collection_name not in existing_collections:
            database.create_collection(collection_name)

    records = database["document_records"]
    records.create_index(
        [("organization_id", 1), ("entity_type", 1), ("entity_id", 1)],
        name="idx_organization_entity",
    )
    records.create_index(
        [
            ("organization_id", 1),
            ("review.current_status", 1),
            ("created_at", -1),
        ],
        name="idx_organization_review_created",
    )
    initialize_job_store(database)
    initialize_usage_ledger(database)
    normalize_document_master_order(database)

    return database
