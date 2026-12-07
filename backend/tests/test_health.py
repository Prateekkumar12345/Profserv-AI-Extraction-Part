from fastapi.testclient import TestClient

from app.main import app


def test_health_check() -> None:
    with TestClient(app) as client:
        response = client.get("/api/v1/health")
        collections = set(client.app.state.database.list_collection_names())

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert {"document_masters", "document_records"} <= collections
