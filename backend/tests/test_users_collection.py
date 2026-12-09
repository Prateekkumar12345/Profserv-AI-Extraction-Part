from datetime import datetime, timezone

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient
from pymongo.errors import DuplicateKeyError

from app.core.database import USERS_COLLECTION
from app.main import app


def _user(organization_id: ObjectId, entity_id: ObjectId, **overrides) -> dict:
    now = datetime.now(timezone.utc)
    return {
        "organization_id": organization_id,
        "entity_type": "PATIENT",
        "entity_id": entity_id,
        "name": "Test User",
        "isActive": True,
        "isDeleted": False,
        "createdBy": ObjectId("000000000000000000000000"),
        "createdAt": now,
        "updatedBy": ObjectId("000000000000000000000000"),
        "updatedAt": now,
        **overrides,
    }


def test_users_collection_is_created_with_indexes() -> None:
    with TestClient(app) as client:
        database = client.app.state.database
        indexes = database[USERS_COLLECTION].index_information()
        collections = database.list_collection_names()

    assert USERS_COLLECTION in collections
    unique_index = indexes["idx_users_organization_entity_unique"]
    assert unique_index["unique"] is True
    assert unique_index["key"] == [
        ("organization_id", 1),
        ("entity_type", 1),
        ("entity_id", 1),
    ]
    assert "idx_users_organization_name" in indexes


def test_one_active_user_per_organization_entity() -> None:
    organization_id, entity_id = ObjectId(), ObjectId()
    with TestClient(app) as client:
        users = client.app.state.database[USERS_COLLECTION]
        inserted = [users.insert_one(_user(organization_id, entity_id)).inserted_id]
        try:
            with pytest.raises(DuplicateKeyError):
                users.insert_one(_user(organization_id, entity_id))

            users.update_one({"_id": inserted[0]}, {"$set": {"isDeleted": True}})
            inserted.append(
                users.insert_one(_user(organization_id, entity_id)).inserted_id
            )
            other_type = users.insert_one(
                _user(organization_id, entity_id, entity_type="DOCTOR")
            ).inserted_id
            inserted.append(other_type)
        finally:
            users.delete_many({"_id": {"$in": inserted}})
