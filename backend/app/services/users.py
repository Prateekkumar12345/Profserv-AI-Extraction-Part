import re

from bson import ObjectId
from pymongo.collation import Collation
from pymongo.database import Database

from app.core.database import USERS_COLLECTION

MAX_USER_NAME_LENGTH = 100
CASE_INSENSITIVE = Collation(locale="en", strength=2)


class InvalidUserName(ValueError):
    pass


class UserNotFound(LookupError):
    pass


def normalize_user_name(name: str) -> str:
    cleaned = re.sub(r"\s+", " ", name or "").strip()
    if not cleaned:
        raise InvalidUserName("Enter a username.")
    if len(cleaned) > MAX_USER_NAME_LENGTH:
        raise InvalidUserName(
            f"The username must be at most {MAX_USER_NAME_LENGTH} characters."
        )
    return cleaned


def find_user_entity_id(
    database: Database,
    organization_id: ObjectId,
    entity_type: str,
    name: str,
) -> ObjectId:
    """Return the entity ID of an existing, active user with this name.

    Names are matched case-insensitively within an organization and entity type.
    Nothing is created: an unknown name raises ``UserNotFound``.
    """
    cleaned_name = normalize_user_name(name)
    user = database[USERS_COLLECTION].find_one(
        {
            "organization_id": organization_id,
            "entity_type": entity_type,
            "name": cleaned_name,
            "isActive": True,
            "isDeleted": False,
        },
        collation=CASE_INSENSITIVE,
    )
    if user is None:
        raise UserNotFound(
            f"No user named '{cleaned_name}' was found for {entity_type} in this "
            "organization. Enter the name of an existing user."
        )
    return user["entity_id"]


def ensure_user_exists(
    database: Database,
    organization_id: ObjectId,
    entity_type: str,
    entity_id: ObjectId,
) -> ObjectId:
    user = database[USERS_COLLECTION].find_one(
        {
            "organization_id": organization_id,
            "entity_type": entity_type,
            "entity_id": entity_id,
            "isActive": True,
            "isDeleted": False,
        }
    )
    if user is None:
        raise UserNotFound(
            f"The entity ID does not belong to an existing {entity_type} user in "
            "this organization."
        )
    return user["entity_id"]
