from fastapi import APIRouter

from app.api.v1.endpoints import extractions, health, usage

api_router = APIRouter()
api_router.include_router(health.router, tags=["health"])
api_router.include_router(extractions.router, tags=["extractions"])
api_router.include_router(usage.router, tags=["usage"])
