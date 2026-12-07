from fastapi import APIRouter, Request
from pymongo.database import Database

from app.services.usage_ledger import usage_summary

router = APIRouter()


@router.get("/usage")
def get_usage_summary(request: Request) -> dict[str, object]:
    database: Database = request.app.state.database
    return usage_summary(database)
