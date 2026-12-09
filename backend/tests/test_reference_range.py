from datetime import datetime, timezone

import pytest
from bson import ObjectId
from fastapi.testclient import TestClient

from app.main import app
from app.services.reference_range import field_is_out_of_range, field_range_direction


def _field(value, reference, **extra) -> dict:
    return {
        "field_code": "HB",
        "extracted_value": value,
        "reference_interval": reference,
        "validation": {"current_status": "VALID", "history": []},
        **extra,
    }


@pytest.mark.parametrize(
    ("value", "reference", "expected"),
    [
        (13.2, "13.0 - 17.0", False),
        (12.1, "13.0 - 17.0", True),
        (17.5, "13.0 - 17.0", True),
        (13.0, "13.0 - 17.0", False),
        (210, "<200 mg/dL", True),
        (199, "<200 mg/dL", False),
        (45, "> 40", False),
        (30, ">= 40", True),
        (4.32, "Normal : 0.38 -5.33, 0-4 days -1.6 - 24.3, 2 -20 weeks : 0.58-5.57", False),
        (6.0, "Normal : 0.38 -5.33", True),
        ("1,250", "1,000 - 2,000", False),
        (5, "", False),
        (5, None, False),
        (None, "1 - 2", False),
        ("not a number", "1 - 2", False),
        (True, "1 - 2", False),
    ],
)
def test_field_is_out_of_range(value, reference, expected) -> None:
    assert field_is_out_of_range(_field(value, reference)) is expected


@pytest.mark.parametrize(
    ("value", "reference", "expected"),
    [
        (12.1, "13.0 - 17.0", "LOW"),
        (17.5, "13.0 - 17.0", "HIGH"),
        (210, "<200 mg/dL", "HIGH"),
        (30, ">= 40", "LOW"),
        (13.2, "13.0 - 17.0", None),
        (5, "", None),
        (50, "Normal: 10 - 20; Alt: 30 - 40", "HIGH"),
        (25, "Normal: 10 - 20; Alt: 30 - 40", None),
    ],
)
def test_range_direction(value, reference, expected) -> None:
    assert field_range_direction(_field(value, reference)) == expected


def test_reviewer_edit_overrides_the_extracted_value() -> None:
    field = _field(
        20,
        "10 - 15",
        validation={
            "current_status": "INVALID",
            "updated_value": {"updated_value": "12", "updated_unit": "g/dL"},
            "history": [],
        },
    )

    assert field_is_out_of_range(field) is False
    assert field_is_out_of_range({**field, "validation": {"history": []}}) is True


def test_record_api_flags_fields_outside_their_reference_range() -> None:
    organization_id = ObjectId()
    record_id = ObjectId()
    now = datetime.now(timezone.utc)
    with TestClient(app) as client:
        database = client.app.state.database
        database.document_records.insert_one(
            {
                "_id": record_id,
                "organization_id": organization_id,
                "entity_type": "PATIENT",
                "entity_id": ObjectId(),
                "master_id": ObjectId(),
                "document_file": {"file_name": "range-test.pdf", "file_type": "application/pdf"},
                "extracted_field": [
                    _field(12.1, "13.0 - 17.0", field_code="LOW"),
                    _field(14.0, "13.0 - 17.0", field_code="OK"),
                    _field(5, "", field_code="NO_RANGE"),
                    _field(
                        20,
                        "10 - 15",
                        field_code="EDITED_INTO_RANGE",
                        validation={
                            "current_status": "INVALID",
                            "updated_value": {"updated_value": 12},
                            "history": [],
                        },
                    ),
                ],
                "others": [],
                "review": {"current_status": "IN_REVIEW", "history": []},
                "is_deleted": False,
                "created_at": now,
                "updated_at": now,
            }
        )
        try:
            response = client.get(
                f"/api/v1/extractions/{record_id}",
                params={"organization_id": str(organization_id)},
            )
            stored = database.document_records.find_one({"_id": record_id})
        finally:
            database.document_records.delete_one({"_id": record_id})

    assert response.status_code == 200
    flags = {
        field["field_code"]: field["out_of_range"]
        for field in response.json()["extracted_field"]
    }
    assert flags == {
        "LOW": True,
        "OK": False,
        "NO_RANGE": False,
        "EDITED_INTO_RANGE": False,
    }
    directions = {
        field["field_code"]: field["range_direction"]
        for field in response.json()["extracted_field"]
    }
    assert directions == {
        "LOW": "LOW",
        "OK": None,
        "NO_RANGE": None,
        "EDITED_INTO_RANGE": None,
    }
    assert all(
        "out_of_range" not in field and "range_direction" not in field
        for field in stored["extracted_field"]
    )
