import hashlib
import json
import math
import re
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from bson import ObjectId
from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel
from pymongo.collation import Collation
from pymongo.database import Database
from pymongo.errors import PyMongoError

from app.core.config import settings
from app.core.database import _ordered_master_document
from app.modules.intake.document_files import (
    IntakeError,
    document_page_count,
    validate_upload,
)
from app.services.extraction_pipeline import (
    _document_detail_code,
    _filter_duplicate_unverified_fields,
    _normalized,
    _split_legacy_document_details,
    _unverified_source_field_code,
    process_extraction_job,
)
from app.services.document_file_store import DocumentFileStore
from app.services.jobs import get_job, list_jobs, save_job
from app.services.users import (
    InvalidUserName,
    UserNotFound,
    ensure_user_exists,
    find_user_entity_id,
)
from app.services.reference_range import (
    field_is_out_of_range,
    field_range_direction,
)
from app.services.pdf_annotator import (
    ANNOTATION_CACHE_VERSION,
    annotate_ai_fields_bytes,
)

router = APIRouter()


class FieldEditRequest(BaseModel):
    value: Any
    unit: str = ""
    updated_by: str
    updated_at: datetime | None = None


class ReviewRequest(BaseModel):
    status: str
    notes: str = ""
    updated_by: str
    updated_at: datetime | None = None


class MasterFieldsUpdateRequest(BaseModel):
    fields: list[dict[str, Any]]
    updated_by: str
    document_name: str | None = None


class MasterCreateRequest(BaseModel):
    organization_id: str
    document_name: str
    document_type_category: str
    fields: list[dict[str, Any]]
    created_by: str
    organization_name: str | None = None
    prompt_id: str | None = None
    additional_extraction_hints: dict[str, list[str]] | None = None


DEFAULT_PROMPT_ID = "66f100000000000000000009"
MAX_MASTER_NAME_LENGTH = 100
DEFAULT_EXTRACTION_HINTS: dict[str, list[str]] = {
    "investigationHeadingHints": [
        "Investigation",
        "Investigations",
        "Test",
        "Test Name",
        "Parameter",
        "Parameters",
        "Analyte",
        "Examination",
        "Observations",
    ],
    "resultHeadingHints": [
        "Result",
        "Results",
        "Value",
        "Observed Value",
        "Reported Value",
        "Reading",
        "Measured Value",
    ],
    "referenceRangeHeadingHints": [
        "Reference Range",
        "Reference Interval",
        "Reference Values",
        "Biological Reference Interval",
        "Normal Range",
        "Normal Reference Range",
        "Interpretation",
        "Desirable Level",
        "Expected Range",
        "Range",
    ],
}


class AddUnverifiedFieldRequest(BaseModel):
    updated_by: str
    field: dict[str, Any] | None = None


def _object_id(value: str, field_name: str) -> ObjectId:
    if not ObjectId.is_valid(value):
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_ID", "message": f"{field_name} is not valid."},
        )
    return ObjectId(value)


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    fields = (
        "job_id",
        "status",
        "file_name",
        "created_at",
        "updated_at",
        "pages_completed",
        "page_count",
        "extraction_id",
        "error_message",
    )
    return {key: job[key] for key in fields if key in job}


def _inline_content_disposition(filename: str) -> str:
    safe_name = Path(filename).name.replace('"', "_").replace("\r", "").replace("\n", "")
    return f"inline; filename*=UTF-8''{quote(safe_name, safe='')}"


def _normalize_master_fields(fields: list[dict[str, Any]]) -> list[dict[str, Any]]:
    data_types = {"STRING", "NUMBER", "BOOLEAN", "DATE", "DATETIME", "ARRAY", "OBJECT"}
    code_pattern = re.compile(r"^[A-Z0-9]+(?:_[A-Z0-9]+)*$")
    normalized_fields: list[dict[str, Any]] = []
    seen_codes: set[str] = set()

    for definition in fields:
        code = str(definition.get("fieldCode") or "").strip().upper()
        name = str(definition.get("fieldName") or "").strip()
        data_type = str(definition.get("dataType") or "").strip().upper()
        if not code_pattern.fullmatch(code):
            raise HTTPException(
                status_code=422,
                detail={"code": "INVALID_FIELD_CODE", "message": f"Invalid field code: {code or '(empty)' }."},
            )
        if code in seen_codes:
            raise HTTPException(
                status_code=422,
                detail={"code": "DUPLICATE_FIELD_CODE", "message": f"Field code {code} appears more than once."},
            )
        if not name or data_type not in data_types:
            raise HTTPException(
                status_code=422,
                detail={"code": "INVALID_MASTER_FIELD", "message": f"{code} requires a field name and valid data type."},
            )
        seen_codes.add(code)

        recognized_names = definition.get("recognizedNames", [])
        if not isinstance(recognized_names, list) or any(
            not isinstance(item, str) for item in recognized_names
        ):
            raise HTTPException(
                status_code=422,
                detail={"code": "INVALID_RECOGNIZED_NAMES", "message": f"recognizedNames for {code} must be a list of strings."},
            )
        field: dict[str, Any] = {
            "fieldCode": code,
            "fieldName": name,
            "dataType": data_type,
            "recognizedNames": list(dict.fromkeys(
                item.strip() for item in recognized_names if item.strip()
            )),
        }
        unit = definition.get("unit")
        if isinstance(unit, str):
            unit = {"standardUnit": unit.strip(), "acceptedUnits": []}
        if unit is not None:
            if not isinstance(unit, dict):
                raise HTTPException(
                    status_code=422,
                    detail={"code": "INVALID_UNIT", "message": f"Unit for {code} must be an object or string."},
                )
            standard_unit = str(unit.get("standardUnit") or "").strip()
            accepted_units = unit.get("acceptedUnits", [])
            if not isinstance(accepted_units, list) or any(
                not isinstance(item, str) for item in accepted_units
            ):
                raise HTTPException(
                    status_code=422,
                    detail={"code": "INVALID_UNIT", "message": f"acceptedUnits for {code} must be a list of strings."},
                )
            if standard_unit:
                field["unit"] = {
                    "standardUnit": standard_unit,
                    "acceptedUnits": list(dict.fromkeys(
                        item.strip() for item in accepted_units if item.strip()
                    )),
                }
            elif accepted_units:
                raise HTTPException(
                    status_code=422,
                    detail={"code": "INVALID_UNIT", "message": f"standardUnit is required when acceptedUnits are set for {code}."},
                )
        normalized_fields.append(field)
    if not normalized_fields:
        raise HTTPException(
            status_code=422,
            detail={"code": "EMPTY_MASTER", "message": "A document master must contain at least one field."},
        )
    return normalized_fields


@router.get("/masters")
def list_masters(request: Request) -> list[dict[str, str]]:
    database: Database = request.app.state.database
    masters = database.document_masters.find(
        {"isActive": True, "isDeleted": False},
        {"documentName": 1, "documentTypeCategory": 1, "organization_id": 1},
    ).sort("documentName", 1)
    return [
        {
            "id": str(master["_id"]),
            "documentName": master.get("documentName", ""),
            "documentTypeCategory": master.get("documentTypeCategory", ""),
            **(
                {"organization_id": str(master["organization_id"])}
                if master.get("organization_id") is not None
                else {}
            ),
        }
        for master in masters
    ]


@router.post("/masters", status_code=201)
def create_master(
    request: Request,
    create: MasterCreateRequest,
) -> dict[str, Any]:
    database: Database = request.app.state.database
    organization_object_id = _object_id(create.organization_id, "organization_id")
    actor_id = _object_id(create.created_by, "created_by")
    prompt_id = (create.prompt_id or DEFAULT_PROMPT_ID).strip()

    document_name = re.sub(r"\s+", " ", create.document_name).strip()
    if not document_name or len(document_name) > MAX_MASTER_NAME_LENGTH:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_MASTER",
                "message": (
                    "document_name is required and must be at most "
                    f"{MAX_MASTER_NAME_LENGTH} characters."
                ),
            },
        )
    category = re.sub(
        r"[^A-Za-z0-9]+", "_", create.document_type_category.strip()
    ).strip("_").upper()
    if not category:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_MASTER",
                "message": "document_type_category is required.",
            },
        )

    fields = _normalize_master_fields(create.fields)

    hints = (
        {
            key: list(dict.fromkeys(item.strip() for item in values if item.strip()))
            for key, values in create.additional_extraction_hints.items()
        }
        if create.additional_extraction_hints is not None
        else {key: list(values) for key, values in DEFAULT_EXTRACTION_HINTS.items()}
    )

    duplicate = database.document_masters.find_one(
        {
            "organization_id": organization_object_id,
            "isDeleted": False,
            "documentName": document_name,
        },
        collation=Collation(locale="en", strength=2),
    )
    if duplicate is not None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "DUPLICATE_MASTER",
                "message": f"A document master named '{document_name}' already exists for this organization.",
            },
        )

    organization_name = (create.organization_name or "").strip()
    if not organization_name:
        sibling = database.document_masters.find_one(
            {
                "organization_id": organization_object_id,
                "organization_name": {"$type": "string", "$ne": ""},
            },
            {"organization_name": 1},
        )
        organization_name = sibling["organization_name"] if sibling else ""

    now = datetime.now(timezone.utc)
    master = {
        "_id": ObjectId(),
        "organization_id": organization_object_id,
        "promptId": prompt_id,
        "documentTypeCategory": category,
        "documentName": document_name,
        "fields": fields,
        "additionalExtractionHints": hints,
        "isActive": True,
        "isDeleted": False,
        "createdBy": actor_id,
        "createdAt": now,
        "updatedBy": actor_id,
        "updatedAt": now,
    }
    if organization_name:
        master["organization_name"] = organization_name

    created = _ordered_master_document(master)
    database.document_masters.insert_one(created)
    response = _json_safe(created)
    response["id"] = str(created["_id"])
    return response


@router.get("/masters/{master_id}")
def get_master(master_id: str, request: Request) -> dict[str, Any]:
    database: Database = request.app.state.database
    master = database.document_masters.find_one(
        {
            "_id": _object_id(master_id, "master_id"),
            "isActive": True,
            "isDeleted": False,
        }
    )
    if master is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "MASTER_NOT_FOUND", "message": "The active document master was not found."},
        )
    response = _json_safe(master)
    response["id"] = str(master["_id"])
    return response


@router.get("/masters/{master_id}/unverified-fields")
def list_master_unverified_fields(
    master_id: str,
    request: Request,
    organization_id: str,
) -> list[dict[str, Any]]:
    database: Database = request.app.state.database
    master_object_id = _object_id(master_id, "master_id")
    organization_object_id = _object_id(organization_id, "organization_id")
    master = database.document_masters.find_one(
        {
            "_id": master_object_id,
            "isActive": True,
            "isDeleted": False,
        },
        {"fields": 1},
    )
    if master is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "MASTER_NOT_FOUND",
                "message": "The active document master was not found.",
            },
        )

    records = database.document_records.find(
        {
            "master_id": master_object_id,
            "organization_id": organization_object_id,
            "is_deleted": False,
            "others.0": {"$exists": True},
        },
        {
            "document_file.file_name": 1,
            "document_file.file_type": 1,
            "extracted_field": 1,
            "others": 1,
            "created_at": 1,
        },
    ).sort("created_at", -1)
    unverified_fields: list[dict[str, Any]] = []
    seen_unverified_fields: set[str] = set()
    for record in records:
        others = _filter_duplicate_unverified_fields(
            record.get("extracted_field") or [],
            record.get("others") or [],
            master,
        )
        file_info = record.get("document_file", {})
        for index, other in enumerate(others):
            if _document_detail_code(other) is not None:
                continue
            if other.get("added_to_master"):
                continue
            field_name = str(other.get("field_name") or "Unverified field")
            value = other.get("value")
            unit = other.get("unit")
            display_value = other.get("field_value")
            if not isinstance(display_value, str):
                display_value = str(value) if value is not None else ""
                if isinstance(unit, str) and unit:
                    display_value = f"{display_value} {unit}".strip()
            source_code = _unverified_source_field_code(
                other.get("field_code"), field_name
            )
            field_identities = {
                _normalized(field_name),
                _normalized(source_code),
            } - {"", _normalized("Unverified field")}
            if not field_identities:
                field_identities = {_normalized(source_code)}
            if field_identities.intersection(seen_unverified_fields):
                continue
            seen_unverified_fields.update(field_identities)
            unverified_fields.append(
                {
                    "id": f"{record['_id']}:{index}",
                    "record_id": str(record["_id"]),
                    "field_code": source_code,
                    "field_name": field_name,
                    "field_value": display_value,
                    "value": value,
                    "data_type": str(other.get("data_type") or "STRING").upper(),
                    "recognized_names": other.get("recognized_names") or [],
                    "suggested_names": other.get("suggested_names") or [],
                    "suggested_units": other.get("suggested_units") or [],
                    "unit": unit if isinstance(unit, str) else "",
                    "reference_interval": other.get("reference_interval", ""),
                    "page_number": other.get("page_number", 1),
                    "confidence": other.get("confidence"),
                    "file_name": file_info.get("file_name", "Document"),
                    "file_type": file_info.get("file_type", ""),
                    "created_at": record.get("created_at"),
                }
            )
    return _json_safe(unverified_fields)


@router.put("/masters/{master_id}")
def update_master_fields(
    master_id: str,
    request: Request,
    update: MasterFieldsUpdateRequest,
) -> dict[str, Any]:
    database: Database = request.app.state.database
    master_object_id = _object_id(master_id, "master_id")
    actor_id = _object_id(update.updated_by, "updated_by")
    master = database.document_masters.find_one(
        {
            "_id": master_object_id,
            "isActive": True,
            "isDeleted": False,
        }
    )
    if master is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "MASTER_NOT_FOUND", "message": "The active document master was not found."},
        )

    fields = _normalize_master_fields(update.fields)
    set_values: dict[str, Any] = {
        "fields": fields,
        "updatedBy": actor_id,
        "updatedAt": datetime.now(timezone.utc),
    }
    if update.document_name is not None:
        document_name = update.document_name.strip()
        if not document_name:
            raise HTTPException(
                status_code=422,
                detail={"code": "INVALID_MASTER", "message": "document_name cannot be empty."},
            )
        set_values["documentName"] = document_name

    database.document_masters.update_one(
        {"_id": master_object_id}, {"$set": set_values}
    )
    saved = database.document_masters.find_one({"_id": master_object_id})
    if saved is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "MASTER_NOT_FOUND", "message": "The active document master was not found."},
        )
    response = _json_safe(saved)
    response["id"] = str(saved["_id"])
    return response


@router.post("/extractions", status_code=202)
async def upload_extraction(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    organization_id: str = Form(...),
    entity_type: str = Form(...),
    master_id: str = Form(...),
    user_name: str | None = Form(default=None),
    entity_id: str | None = Form(default=None),
) -> dict[str, str]:
    if not settings.openrouter_api_key or settings.openrouter_api_key.startswith(
        "replace-with-"
    ):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "MODEL_NOT_CONFIGURED",
                "message": "Configure OPENROUTER_API_KEY in backend/.env.",
            },
        )
    if not settings.openrouter_data_processing_approved:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "EXTERNAL_PROCESSING_NOT_APPROVED",
                "message": "OpenRouter processing is disabled until data processing is approved.",
            },
        )

    database: Database = request.app.state.database
    organization_object_id = _object_id(organization_id, "organization_id")
    master_object_id = _object_id(master_id, "master_id")
    normalized_entity_type = entity_type.strip().upper()
    has_user_name = user_name is not None and bool(user_name.strip())
    if not has_user_name and entity_id is None:
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_USER_NAME", "message": "Enter a username."},
        )
    given_entity_object_id = (
        None if has_user_name else _object_id(entity_id or "", "entity_id")
    )
    master = database.document_masters.find_one(
        {"_id": master_object_id, "isActive": True, "isDeleted": False},
        {"documentTypeCategory": 1},
    )
    if master is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "MASTER_NOT_FOUND",
                "message": "The selected active document master was not found.",
            },
        )

    try:
        if has_user_name:
            entity_object_id = find_user_entity_id(
                database,
                organization_object_id,
                normalized_entity_type,
                user_name or "",
            )
        else:
            entity_object_id = ensure_user_exists(
                database,
                organization_object_id,
                normalized_entity_type,
                given_entity_object_id,
            )
    except InvalidUserName as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_USER_NAME", "message": str(exc)},
        ) from exc
    except UserNotFound as exc:
        raise HTTPException(
            status_code=404,
            detail={"code": "USER_NOT_FOUND", "message": str(exc)},
        ) from exc
    except PyMongoError as exc:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "USER_LOOKUP_FAILED",
                "message": "The user could not be looked up.",
            },
        ) from exc

    content = await file.read(settings.max_upload_size_bytes + 1)
    try:
        content_type = validate_upload(content, file.filename or "", file.content_type)
    except IntakeError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"code": exc.code, "message": str(exc)},
        ) from exc

    extensions = {
        "application/pdf": ".pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
        "image/png": ".png",
        "image/jpeg": ".jpg",
    }
    job_id = str(uuid.uuid4())
    with tempfile.TemporaryDirectory(prefix="profserv-upload-") as directory:
        page_path = Path(directory) / f"document{extensions[content_type]}"
        try:
            page_path.write_bytes(content)
            page_count = document_page_count(page_path, content_type)
        except IntakeError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"code": exc.code, "message": str(exc)},
            ) from exc
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail={
                    "code": "UPLOAD_VALIDATION_FAILED",
                    "message": "The validated file could not be prepared for processing.",
                },
            ) from exc

    file_name = Path(file.filename or "document").name
    try:
        gridfs_id = DocumentFileStore(database).put(
            content,
            file_name,
            metadata={"kind": "original", "jobId": job_id},
        )
    except PyMongoError as exc:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "UPLOAD_STORAGE_FAILED",
                "message": "The validated file could not be stored in MongoDB GridFS.",
            },
        ) from exc

    now = datetime.now(timezone.utc).isoformat()
    save_job(
        database,
        {
            "job_id": job_id,
            "status": "queued",
            "file_name": file_name,
            "gridfs_id": str(gridfs_id),
            "content_type": content_type,
            "file_size": len(content),
            "page_count": page_count,
            "pages_completed": 0,
            "organization_id": str(organization_object_id),
            "entity_type": normalized_entity_type,
            "entity_id": str(entity_object_id),
            "master_id": str(master_object_id),
            "created_at": now,
            "updated_at": now,
        }
    )
    background_tasks.add_task(process_extraction_job, job_id, database)
    return {"job_id": job_id, "status": "queued"}


@router.get("/jobs")
def recent_jobs(
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
) -> list[dict[str, Any]]:
    database: Database = request.app.state.database
    return [_public_job(job) for job in list_jobs(database, limit)]


@router.get("/jobs/{job_id}")
def get_extraction_job(job_id: str, request: Request) -> dict[str, Any]:
    database: Database = request.app.state.database
    job = get_job(database, job_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "JOB_NOT_FOUND", "message": "The extraction job was not found."},
        )
    return _public_job(job)


@router.get("/jobs/{job_id}/file")
def get_job_file(job_id: str, request: Request) -> Response:
    database: Database = request.app.state.database
    job = get_job(database, job_id)
    if job is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "JOB_NOT_FOUND", "message": "The extraction job was not found."},
        )
    if job.get("gridfs_id"):
        stored = DocumentFileStore(database).read(job["gridfs_id"])
        if stored is None:
            raise HTTPException(
                status_code=404,
                detail={"code": "FILE_NOT_FOUND", "message": "The GridFS document file was not found."},
            )
        return Response(
            content=stored[0],
            media_type=job["content_type"],
            headers={"Content-Disposition": _inline_content_disposition(job["file_name"])},
        )

    legacy_path = Path(job.get("stored_path", ""))
    if not legacy_path.is_file():
        raise HTTPException(
            status_code=404,
            detail={"code": "FILE_NOT_FOUND", "message": "The document file was not found."},
        )
    return FileResponse(
        legacy_path,
        media_type=job["content_type"],
        filename=job["file_name"],
        content_disposition_type="inline",
    )


def _json_safe(value: Any) -> Any:
    if isinstance(value, ObjectId):
        return str(value)
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_json_safe(item) for item in value]
    return value


def _bson_timestamp(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


def _edited_value(value: Any, data_type: str) -> Any:
    if data_type == "NUMBER":
        if isinstance(value, bool):
            raise HTTPException(
                status_code=422,
                detail={"code": "INVALID_VALUE", "message": "A numeric value is required."},
            )
        try:
            numeric_value = float(value)
        except (TypeError, ValueError) as exc:
            raise HTTPException(
                status_code=422,
                detail={"code": "INVALID_VALUE", "message": "A numeric value is required."},
            ) from exc
        if not math.isfinite(numeric_value):
            raise HTTPException(
                status_code=422,
                detail={"code": "INVALID_VALUE", "message": "A finite numeric value is required."},
            )
        if numeric_value.is_integer():
            return int(numeric_value)
        return numeric_value
    if data_type == "STRING" and not isinstance(value, str):
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_VALUE", "message": "A text value is required."},
        )
    return value


def _value_matches_type(value: Any, data_type: str) -> bool:
    if data_type == "NUMBER":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        )
    if data_type == "STRING":
        return isinstance(value, str)
    if data_type == "BOOLEAN":
        return isinstance(value, bool)
    if data_type == "ARRAY":
        return isinstance(value, list)
    if data_type == "OBJECT":
        return isinstance(value, dict)
    return isinstance(value, str)


@router.post("/extractions/{record_id}/others/{field_code}/add-to-master")
def add_unverified_field_to_master(
    record_id: str,
    field_code: str,
    request: Request,
    organization_id: str,
    add_request: AddUnverifiedFieldRequest,
) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Z0-9]+(?:_[A-Z0-9]+)*", field_code):
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_FIELD_CODE", "message": "The field code is invalid."},
        )

    database: Database = request.app.state.database
    record_object_id = _object_id(record_id, "record_id")
    organization_object_id = _object_id(organization_id, "organization_id")
    actor_id = _object_id(add_request.updated_by, "updated_by")
    record = database.document_records.find_one(
        {
            "_id": record_object_id,
            "organization_id": organization_object_id,
            "is_deleted": False,
        }
    )
    if record is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "EXTRACTION_NOT_FOUND", "message": "The extraction record was not found."},
        )

    others = record.get("others") or []
    matching = [
        other
        for other in others
        if _unverified_source_field_code(
            other.get("field_code"), other.get("field_name")
        )
        == field_code
    ]
    if not matching:
        raise HTTPException(
            status_code=404,
            detail={"code": "UNVERIFIED_FIELD_NOT_FOUND", "message": "The unverified field was not found."},
        )

    master_id = record.get("master_id")
    master = database.document_masters.find_one(
        {
            "_id": master_id,
            "isActive": True,
            "isDeleted": False,
        }
    )
    if master is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "MASTER_NOT_FOUND", "message": "The active document master was not found."},
        )

    source = matching[0]
    proposed_field = add_request.field or {
        "fieldCode": field_code,
        "fieldName": source.get("field_name"),
        "dataType": source.get("data_type"),
        "recognizedNames": source.get("recognized_names", []),
    }
    if add_request.field is None and source.get("unit"):
        proposed_field["unit"] = {
            "standardUnit": source["unit"],
            "acceptedUnits": [],
        }
    normalized_field = _normalize_master_fields([proposed_field])[0]
    target_field_code = normalized_field["fieldCode"]
    current_fields = master.get("fields", [])
    existing_field = next(
        (
            item
            for item in current_fields
            if item.get("fieldCode") == target_field_code
        ),
        None,
    )
    if existing_field is not None and any(
        existing_field.get(key) != normalized_field.get(key)
        for key in ("fieldName", "dataType", "recognizedNames", "unit")
        if key in normalized_field or key in existing_field
    ):
        raise HTTPException(
            status_code=409,
            detail={"code": "FIELD_CODE_EXISTS", "message": "That field code already belongs to a different master field."},
        )
    now = datetime.now(timezone.utc)
    if existing_field is None:
        result = database.document_masters.update_one(
            {
                "_id": master_id,
                "isActive": True,
                "isDeleted": False,
                "fields.fieldCode": {"$ne": target_field_code},
            },
            {
                "$push": {"fields": normalized_field},
                "$set": {"updatedBy": actor_id, "updatedAt": now},
            },
        )
        if result.matched_count == 0:
            latest_master = database.document_masters.find_one({"_id": master_id})
            latest_field = next(
                (
                    item
                    for item in (latest_master or {}).get("fields", [])
                    if item.get("fieldCode") == target_field_code
                ),
                None,
            )
            if latest_field is None:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "MASTER_CHANGED", "message": "The master changed. Refresh and retry."},
                )
            if latest_field.get("fieldName") != normalized_field["fieldName"]:
                raise HTTPException(
                    status_code=409,
                    detail={"code": "FIELD_CODE_EXISTS", "message": "That field code already belongs to another master field."},
                )

    extracted_fields = list(record.get("extracted_field", []))
    for other in matching:
        value = other.get("value")
        page_number = other.get("page_number", 1)
        if value is None:
            continue
        if any(
            field.get("field_code") == target_field_code
            and field.get("page_number", 1) == page_number
            and field.get("extracted_value") == value
            for field in extracted_fields
        ):
            continue
        extracted_fields.append(
            {
                "field_code": target_field_code,
                "extracted_value": None,
                "unit": "",
                "reference_interval": other.get("reference_interval", ""),
                "page_number": page_number,
                "confidence": 0,
                "validation": {
                    "current_status": "INVALID",
                    "updated_status": (
                        "VALID"
                        if _value_matches_type(
                            value, normalized_field["dataType"]
                        )
                        else "INVALID"
                    ),
                    "updated_value": {
                        "current_value": None,
                        "current_unit": "",
                        "updated_value": value,
                        "updated_unit": other.get("unit") or "",
                    },
                    "updated_by": actor_id,
                    "updated_at": now,
                    "history": [],
                },
            }
        )

    updated_others = [
        other
        for other in others
        if _unverified_source_field_code(
            other.get("field_code"), other.get("field_name")
        )
        != field_code
    ]
    source_conditions = []
    raw_codes = list(
        dict.fromkeys(
            other["field_code"]
            for other in matching
            if isinstance(other.get("field_code"), str)
            and other["field_code"].strip()
        )
    )
    source_names = list(
        dict.fromkeys(
            other["field_name"]
            for other in matching
            if not (
                isinstance(other.get("field_code"), str)
                and other["field_code"].strip()
            )
            and isinstance(other.get("field_name"), str)
        )
    )
    if raw_codes:
        source_conditions.append({"others.field_code": {"$in": raw_codes}})
    if source_names:
        source_conditions.append(
            {
                "others": {
                    "$elemMatch": {
                        "field_code": {"$in": [None, ""]},
                        "field_name": {"$in": source_names},
                    }
                }
            }
        )
    try:
        record_update = database.document_records.update_one(
            {
                "_id": record_object_id,
                "organization_id": organization_object_id,
                "$or": source_conditions,
            },
            {
                "$set": {
                    "others": updated_others,
                    "extracted_field": extracted_fields,
                    "updated_by": actor_id,
                    "updated_at": now,
                }
            },
        )
    except PyMongoError as exc:
        raise HTTPException(
            status_code=500,
            detail={
                "code": "MASTER_FIELD_PARTIALLY_ADDED",
                "message": "The field was added to the master, but the extraction record could not be updated. Reload the record and retry.",
            },
        ) from exc
    if record_update.matched_count == 0:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "RECORD_CHANGED",
                "message": "The master field was added, but the extraction record changed. Reload the record.",
            },
        )
    return {"field_code": target_field_code, "added_to_master": True}


@router.patch("/extractions/{record_id}/fields/{field_code}")
def edit_extraction_field(
    record_id: str,
    field_code: str,
    request: Request,
    organization_id: str,
    edit: FieldEditRequest,
) -> dict[str, Any]:
    if not field_code.replace("_", "").isalnum() or not field_code.isupper():
        raise HTTPException(
            status_code=400,
            detail={"code": "INVALID_FIELD_CODE", "message": "The field code is invalid."},
        )
    database: Database = request.app.state.database
    record_object_id = _object_id(record_id, "record_id")
    organization_object_id = _object_id(organization_id, "organization_id")
    reviewer_id = _object_id(edit.updated_by, "updated_by")
    record = database.document_records.find_one(
        {"_id": record_object_id, "organization_id": organization_object_id}
    )
    if record is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "EXTRACTION_NOT_FOUND", "message": "The extraction record was not found."},
        )
    target_field = next(
        (
            field
            for field in record.get("extracted_field", [])
            if field.get("field_code") == field_code
        ),
        None,
    )
    if target_field is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "FIELD_NOT_FOUND", "message": "The extracted field was not found."},
        )
    master = database.document_masters.find_one(
        {"_id": record["master_id"]}, {"fields": 1}
    )
    master_field = next(
        (
            field
            for field in (master or {}).get("fields", [])
            if field.get("fieldCode") == field_code
        ),
        None,
    )
    if master_field is None:
        raise HTTPException(
            status_code=409,
            detail={"code": "MASTER_FIELD_NOT_FOUND", "message": "The field is no longer in its document master."},
        )

    updated_value = _edited_value(edit.value, master_field.get("dataType", ""))
    validation = target_field.get("validation", {})
    old_updated_value = validation.get("updated_value")
    current_value = (
        old_updated_value.get("updated_value")
        if old_updated_value
        else target_field.get("extracted_value")
    )
    current_unit = (
        old_updated_value.get("updated_unit")
        if old_updated_value
        else target_field.get("unit", "")
    )
    now = datetime.now(timezone.utc)
    history_entry = {
        "updated_status": "VALID",
        "updated_value": {
            "current_value": current_value,
            "current_unit": current_unit,
            "updated_value": updated_value,
            "updated_unit": edit.unit,
        },
        "updated_by": reviewer_id,
        "updated_at": now,
    }

    field_filter: dict[str, Any] = {"field_code": field_code}
    seen_timestamp = _bson_timestamp(edit.updated_at)
    field_filter["validation.updated_at"] = (
        seen_timestamp if seen_timestamp is not None else {"$exists": False}
    )
    query = {
        "_id": record_object_id,
        "organization_id": organization_object_id,
        "extracted_field": {"$elemMatch": field_filter},
    }
    update: dict[str, Any] = {
        "$set": {
            "extracted_field.$.validation.updated_status": "VALID",
            "extracted_field.$.validation.updated_value": history_entry["updated_value"],
            "extracted_field.$.validation.updated_by": reviewer_id,
            "extracted_field.$.validation.updated_at": now,
            "updated_by": reviewer_id,
            "updated_at": now,
        }
    }
    if old_updated_value is not None:
        update["$push"] = {
            "extracted_field.$.validation.history": {
                "updated_status": validation.get("updated_status", "VALID"),
                "updated_value": old_updated_value,
                "updated_by": validation.get("updated_by"),
                "updated_at": validation.get("updated_at"),
            }
        }
    result = database.document_records.update_one(query, update)
    if result.matched_count == 0:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "RECORD_CHANGED",
                "message": "This field changed since you opened it. Refresh and retry.",
            },
        )
    return {"field_code": field_code, "updated_at": now.isoformat()}


@router.post("/extractions/{record_id}/review")
def update_extraction_review(
    record_id: str,
    request: Request,
    organization_id: str,
    review: ReviewRequest,
) -> dict[str, str]:
    status = review.status.upper()
    if status not in {"APPROVED", "REJECTED"}:
        raise HTTPException(
            status_code=422,
            detail={"code": "INVALID_REVIEW_STATUS", "message": "Choose APPROVED or REJECTED."},
        )
    database: Database = request.app.state.database
    record_object_id = _object_id(record_id, "record_id")
    organization_object_id = _object_id(organization_id, "organization_id")
    reviewer_id = _object_id(review.updated_by, "updated_by")
    record = database.document_records.find_one(
        {"_id": record_object_id, "organization_id": organization_object_id}
    )
    if record is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "EXTRACTION_NOT_FOUND", "message": "The extraction record was not found."},
        )
    if status == "APPROVED" and any(
        field.get("validation", {}).get("current_status") == "INVALID"
        and field.get("validation", {}).get("updated_status") != "VALID"
        for field in record.get("extracted_field", [])
    ):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "UNRESOLVED_FIELDS",
                "message": "Resolve invalid fields before approving this document.",
            },
        )

    current_review = record.get("review", {})
    now = datetime.now(timezone.utc)
    seen_timestamp = _bson_timestamp(review.updated_at)
    query: dict[str, Any] = {
        "_id": record_object_id,
        "organization_id": organization_object_id,
    }
    query["review.updated_at"] = (
        seen_timestamp if seen_timestamp is not None else {"$exists": False}
    )
    update: dict[str, Any] = {
        "$set": {
            "review.updated_status": status,
            "review.updated_by": reviewer_id,
            "review.updated_at": now,
            "review.notes": review.notes,
            "updated_by": reviewer_id,
            "updated_at": now,
        }
    }
    if current_review.get("updated_at") is not None:
        update["$push"] = {
            "review.history": {
                "updated_status": current_review.get("updated_status"),
                "updated_by": current_review.get("updated_by"),
                "updated_at": current_review.get("updated_at"),
                "notes": current_review.get("notes"),
            }
        }
    result = database.document_records.update_one(query, update)
    if result.matched_count == 0:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "RECORD_CHANGED",
                "message": "The review changed since you opened it. Refresh and retry.",
            },
        )
    return {"status": status, "updated_at": now.isoformat()}


@router.get("/extractions")
def list_extractions(
    request: Request,
    organization_id: str,
    status: str | None = None,
    limit: int = Query(default=50, ge=1, le=200),
) -> list[dict[str, Any]]:
    database: Database = request.app.state.database
    query: dict[str, Any] = {
        "organization_id": _object_id(organization_id, "organization_id"),
        "is_deleted": False,
    }
    if status:
        query["review.current_status"] = status.upper()
    records = database.document_records.find(query).sort("created_at", -1).limit(limit)
    return [_json_safe(record) for record in records]


def _read_record_file(record: dict[str, Any], database: Database) -> tuple[bytes, str]:
    file_info = record.get("document_file", {})
    file_store = DocumentFileStore(database)
    gridfs_id = file_store.file_id(file_info)
    if gridfs_id is not None:
        stored = file_store.read(gridfs_id)
        if stored is not None:
            return stored[0], str(gridfs_id)
        raise HTTPException(
            status_code=404,
            detail={"code": "FILE_NOT_FOUND", "message": "The GridFS document file was not found."},
        )

    file_url = file_info.get("file_url", "")
    prefix = "local://uploads/"
    if not isinstance(file_url, str) or not file_url.startswith(prefix):
        raise HTTPException(
            status_code=404,
            detail={"code": "FILE_NOT_FOUND", "message": "The document file was not found."},
        )
    filename = Path(file_url[len(prefix) :]).name
    upload_dir = (settings.local_data_dir / "uploads").resolve()
    path = (upload_dir / filename).resolve()
    if path.parent != upload_dir or not path.is_file():
        raise HTTPException(
            status_code=404,
            detail={"code": "FILE_NOT_FOUND", "message": "The document file was not found."},
        )
    return path.read_bytes(), str(file_url)


@router.get("/extractions/{record_id}/file")
def get_extraction_file(
    record_id: str, request: Request, organization_id: str
) -> Response:
    database: Database = request.app.state.database
    record = database.document_records.find_one(
        {
            "_id": _object_id(record_id, "record_id"),
            "organization_id": _object_id(organization_id, "organization_id"),
        },
        {"document_file": 1},
    )
    if record is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "EXTRACTION_NOT_FOUND",
                "message": "The extraction record was not found.",
            },
        )
    content, _ = _read_record_file(record, database)
    return Response(
        content=content,
        media_type=record["document_file"]["file_type"],
        headers={
            "Content-Disposition": _inline_content_disposition(
                record["document_file"]["file_name"]
            )
        },
    )


@router.get("/extractions/{record_id}/annotated-pdf")
def get_annotated_pdf(
    record_id: str, request: Request, organization_id: str
) -> Response:
    database: Database = request.app.state.database
    record = database.document_records.find_one(
        {
            "_id": _object_id(record_id, "record_id"),
            "organization_id": _object_id(organization_id, "organization_id"),
        }
    )
    if record is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "EXTRACTION_NOT_FOUND", "message": "The extraction record was not found."},
        )
    filename = record.get("document_file", {}).get("file_name", "document.pdf")
    if Path(filename).suffix.lower() != ".pdf":
        raise HTTPException(
            status_code=400,
            detail={"code": "PDF_REQUIRED", "message": "Only PDF documents can be annotated."},
        )

    file_store = DocumentFileStore(database)
    source_bytes, source_key = _read_record_file(record, database)
    fields = record.get("extracted_field", [])
    cache_payload = json.dumps(
        {
            "version": ANNOTATION_CACHE_VERSION,
            "source": source_key,
            "fields": fields,
        },
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )
    cache_key = hashlib.sha256(cache_payload.encode("utf-8")).hexdigest()
    cache_query = {
        "metadata.kind": "annotated",
        "metadata.record_id": str(record["_id"]),
        "metadata.cache_key": cache_key,
    }
    cached_id = file_store.find_one(cache_query)
    if cached_id is not None:
        cached = file_store.read(cached_id)
        if cached is not None:
            return Response(
                content=cached[0],
                media_type="application/pdf",
                headers={
                    "Content-Disposition": _inline_content_disposition(
                        f"{Path(filename).stem}_ai_review.pdf"
                    ),
                    "Cache-Control": "no-store",
                    "X-Annotated-Fields": str(cached[1].get("marked_fields", 0)),
                    "X-Annotation-Marks": str(cached[1].get("marks", 0)),
                },
            )

    try:
        annotated, marked_fields, marks = annotate_ai_fields_bytes(
            source_bytes, fields
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(
            status_code=422,
            detail={"code": "ANNOTATION_FAILED", "message": "The PDF could not be annotated."},
        ) from exc

    metadata = {
        "kind": "annotated",
        "record_id": str(record["_id"]),
        "cache_key": cache_key,
        "marked_fields": marked_fields,
        "marks": marks,
    }
    try:
        annotated_id = file_store.put(
            annotated,
            f"{Path(filename).stem}_ai_review.pdf",
            metadata=metadata,
        )
        file_store.delete_many(
            {
                "metadata.kind": "annotated",
                "metadata.record_id": str(record["_id"]),
                "_id": {"$ne": annotated_id},
            }
        )
    except PyMongoError as exc:
        raise HTTPException(
            status_code=500,
            detail={"code": "ANNOTATED_FILE_STORAGE_FAILED", "message": "The annotated PDF could not be saved to GridFS."},
        ) from exc

    return Response(
        content=annotated,
        media_type="application/pdf",
        headers={
            "Content-Disposition": _inline_content_disposition(
                f"{Path(filename).stem}_ai_review.pdf"
            ),
            "Cache-Control": "no-store",
            "X-Annotated-Fields": str(marked_fields),
            "X-Annotation-Marks": str(marks),
        },
    )


@router.get("/extractions/{record_id}")
def get_extraction(
    record_id: str,
    request: Request,
    organization_id: str,
) -> dict[str, Any]:
    database: Database = request.app.state.database
    record = database.document_records.find_one(
        {
            "_id": _object_id(record_id, "record_id"),
            "organization_id": _object_id(organization_id, "organization_id"),
        }
    )
    if record is None:
        raise HTTPException(
            status_code=404,
            detail={
                "code": "EXTRACTION_NOT_FOUND",
                "message": "The extraction record was not found.",
            },
        )
    document_details, remaining_others = _split_legacy_document_details(
        record.get("others") or [],
        record.get("document_details") or [],
    )
    record["document_details"] = document_details
    record["others"] = remaining_others
    master = database.document_masters.find_one(
        {"_id": record.get("master_id")},
        {"fields": 1},
    )
    if master is not None:
        master_fields = {
            field["fieldCode"]: field
            for field in master.get("fields", [])
            if isinstance(field, dict) and isinstance(field.get("fieldCode"), str)
        }
        master_fields_by_normalized_code = {
            _normalized(code): field for code, field in master_fields.items()
        }
        for field in record.get("extracted_field") or []:
            field_code = field.get("field_code")
            master_field = master_fields.get(field_code)
            if master_field is None and isinstance(field_code, str):
                master_field = master_fields_by_normalized_code.get(
                    _normalized(field_code)
                )
            if master_field:
                data_type = master_field.get("dataType")
                if data_type and "data_type" not in field:
                    field["data_type"] = data_type
                if not field.get("field_name"):
                    recognized_names = master_field.get("recognizedNames") or []
                    field["field_name"] = (
                        recognized_names[0]
                        if recognized_names
                        else master_field.get("fieldName", field["field_code"])
                    )
        record["others"] = _filter_duplicate_unverified_fields(
            record.get("extracted_field") or [],
            record.get("others") or [],
            master,
        )
    for field in record.get("extracted_field") or []:
        field["out_of_range"] = field_is_out_of_range(field)
        field["range_direction"] = field_range_direction(field)
    return _json_safe(record)
