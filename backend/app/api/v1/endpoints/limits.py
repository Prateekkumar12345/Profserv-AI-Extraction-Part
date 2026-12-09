from fastapi import APIRouter

from app.core.config import settings

router = APIRouter()


@router.get("/limits")
def upload_limits() -> dict[str, int]:
    return {
        "max_upload_mb": settings.max_upload_size_bytes // (1024 * 1024),
        "max_document_pages": settings.max_document_pages,
    }
