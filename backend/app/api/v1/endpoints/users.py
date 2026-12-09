from bson import ObjectId
from fastapi import APIRouter, HTTPException, Query, Request
from pymongo.database import Database

from app.core.database import USERS_COLLECTION

router = APIRouter()


@router.get("/users")
def list_users(
    request: Request,
    organization_id: str,
    entity_type: str | None = Query(default=None),
    limit: int = Query(default=200, ge=1, le=500),
) -> list[dict[str, str]]:
    if not ObjectId.is_valid(organization_id):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_ORGANIZATION_ID",
                "message": "organization_id must be a valid MongoDB ObjectId.",
            },
        )

    database: Database = request.app.state.database
    query: dict = {
        "organization_id": ObjectId(organization_id),
        "isActive": True,
        "isDeleted": False,
    }
    if entity_type and entity_type.strip():
        query["entity_type"] = entity_type.strip().upper()

    users = (
        database[USERS_COLLECTION]
        .find(query, {"name": 1, "entity_type": 1, "entity_id": 1})
        .sort("name", 1)
        .limit(limit)
    )
    return [
        {
            "name": user["name"],
            "entity_type": user["entity_type"],
            "entity_id": str(user["entity_id"]),
        }
        for user in users
    ]
