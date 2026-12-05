from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import AuditLogRecord, EntryRequestRecord
from app.main import create_app

from .test_entry_requests import HEADERS, settings


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        yield client


def submit(client, name="GPT-6.3 Terra", url="https://developers.openai.com/api/docs/models/x"):
    body = {
        "requestId": str(uuid4()),
        "name": name,
        "entityType": "model",
        "sourceUrl": url,
    }
    assert client.post("/api/v2/entry-requests", json=body).status_code == 201
    return body["requestId"]


def test_the_draft_names_the_vendor_family_from_the_request_page(client):
    request_id = submit(client)
    draft = client.get(f"/api/v2/admin/entry-requests/{request_id}/model-draft", headers=HEADERS)
    assert draft.status_code == 200
    body = draft.json()
    assert (body["name"], body["familyId"], body["vendor"]) == ("GPT-6.3 Terra", "e-gpt", "OpenAI")
    assert body["entityId"] == "e-gpt-6-3-terra" and body["exists"] is False
    assert any(item["id"] == "e-claude" for item in body["families"])


def create(client, request_id, **overrides):
    version = next(
        row["version"]
        for row in client.get("/api/v2/admin/entry-requests", headers=HEADERS).json()
        if row["id"] == request_id
    )
    body = {
        "version": version,
        "name": "GPT-6.3 Terra",
        "familyId": "e-gpt",
        "officialUrl": "https://developers.openai.com/api/docs/models/x",
        **overrides,
    }
    return client.post(
        f"/api/v2/admin/entry-requests/{request_id}/create-model", headers=HEADERS, json=body
    )


def test_creating_the_model_adds_the_entity_and_closes_the_request(client):
    request_id = submit(client)
    response = create(client, request_id)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "resolved"
    assert response.json()["entityId"] == "e-gpt-6-3-terra"
    entity = next(
        e for e in client.get("/api/v2/snapshot").json()["entities"] if e["id"] == "e-gpt-6-3-terra"
    )
    assert entity["familyId"] == "e-gpt" and entity["vendor"] == "OpenAI"
    with client.app.state.database.session() as session:
        actions = set(session.scalars(select(AuditLogRecord.action)))
        assert "catalog.entity.created-from-request" in actions
        assert session.get(EntryRequestRecord, request_id).status == "resolved"


def test_create_refuses_duplicates_stale_versions_and_closed_requests(client):
    request_id = submit(client)
    assert create(client, request_id, version=99).status_code == 409
    assert create(client, request_id, familyId="e-missing").status_code == 422
    # A model the catalog already has is linked, not created twice.
    existing = client.get("/api/v2/snapshot").json()["entities"]
    name = next(e["name"]["en"] for e in existing if e.get("familyId") == "e-gpt")
    assert create(client, request_id, name=name).status_code == 409
    assert create(client, request_id).status_code == 200
    assert create(client, request_id).status_code == 409
    draft = client.get(f"/api/v2/admin/entry-requests/{request_id}/model-draft", headers=HEADERS)
    assert draft.status_code == 409


def test_only_model_requests_have_a_draft(client):
    body = {
        "requestId": str(uuid4()),
        "name": "WorkBuddy",
        "entityType": "product",
        "sourceUrl": "https://example.com/workbuddy",
    }
    client.post("/api/v2/entry-requests", json=body)
    url = f"/api/v2/admin/entry-requests/{body['requestId']}/model-draft"
    assert client.get(url, headers=HEADERS).status_code == 422
