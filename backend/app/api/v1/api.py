from fastapi import APIRouter

from app.api.v1.endpoints import (
    extractions,
    health,
    limits,
    organizations,
    usage,
    users,
)

api_router = APIRouter()
api_router.include_router(health.router, tags=["health"])
api_router.include_router(limits.router, tags=["limits"])
api_router.include_router(organizations.router, tags=["organizations"])
api_router.include_router(users.router, tags=["users"])
api_router.include_router(extractions.router, tags=["extractions"])
api_router.include_router(usage.router, tags=["usage"])
