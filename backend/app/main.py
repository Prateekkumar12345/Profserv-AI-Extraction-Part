from contextlib import asynccontextmanager

from fastapi import FastAPI
from pymongo import MongoClient
from starlette.middleware.cors import CORSMiddleware

from app.api.v1.api import api_router
from app.core.config import settings
from app.core.database import initialize_database


@asynccontextmanager
async def lifespan(app: FastAPI):
    client = MongoClient(settings.mongodb_uri)
    try:
        app.state.mongo_client = client
        app.state.database = initialize_database(client)
        yield
    finally:
        client.close()


app = FastAPI(
    title=settings.api_title,
    version=settings.api_version,
    lifespan=lifespan,
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "PUT", "PATCH"],
    allow_headers=["Content-Type"],
)
app.include_router(api_router, prefix="/api/v1")
