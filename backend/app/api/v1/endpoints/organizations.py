from fastapi import APIRouter, Request
from pymongo.database import Database

router = APIRouter()


@router.get("/organizations")
def list_organizations(request: Request) -> list[dict[str, str]]:
    database: Database = request.app.state.database
    masters = database.document_masters.find(
        {
            "isActive": True,
            "isDeleted": False,
            "organization_id": {"$exists": True, "$ne": None},
        },
        {"organization_id": 1, "organization_name": 1},
    ).sort("_id", 1)

    organizations: dict[str, str] = {}
    for master in masters:
        organization_id = str(master["organization_id"])
        name = master.get("organization_name")
        name = name.strip() if isinstance(name, str) else ""
        if not organizations.get(organization_id):
            organizations[organization_id] = name

    return sorted(
        (
            {
                "organization_id": organization_id,
                "organization_name": name or "Unnamed organization",
            }
            for organization_id, name in organizations.items()
        ),
        key=lambda organization: organization["organization_name"].casefold(),
    )
