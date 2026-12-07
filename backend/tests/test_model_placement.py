import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import AuditLogRecord
from app.main import create_app

from .test_entry_requests import HEADERS, settings


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        yield client


def entity(client, entity_id):
    return next(
        e for e in client.get("/api/v2/snapshot").json()["entities"] if e["id"] == entity_id
    )


def move(client, entity_id, **body):
    return client.post(
        f"/api/v2/admin/entities/{entity_id}/placement",
        headers=HEADERS,
        json={"reason": "官方页面把它归在这个产品线。", **body},
    )


def test_an_existing_model_gets_a_new_line_then_shares_it(client):
    first = move(client, "e-claude-4", familyId="e-claude", newProductLineName="Claude Opus")
    assert first.status_code == 200, first.text
    line = entity(client, "e-claude-4")["release"]["productLine"]
    assert (line["id"], line["name"]["zh"]) == ("claude-opus", "Claude Opus")
    options = client.get("/api/v2/admin/entities/e-claude-45/placement", headers=HEADERS).json()
    assert {"id": "claude-opus", "name": "Claude Opus"} in options["productLines"]["e-claude"]
    assert (
        move(client, "e-claude-45", familyId="e-claude", productLineId="claude-opus").status_code
        == 200
    )
    assert entity(client, "e-claude-45")["release"]["productLine"]["id"] == "claude-opus"
    # Clearing the line keeps the model in its family.
    assert move(client, "e-claude-45", familyId="e-claude").status_code == 200
    assert entity(client, "e-claude-45")["release"].get("productLine") is None
    with client.app.state.database.session() as session:
        details = session.scalars(
            select(AuditLogRecord.detail_json).where(
                AuditLogRecord.action == "catalog.entity.placement"
            )
        ).all()
    assert len(details) == 3 and "before.productLineId" in details[0]


def test_typing_an_existing_line_name_reuses_that_line(client):
    assert (
        move(
            client, "e-claude-4", familyId="e-claude", newProductLineName="Claude Opus"
        ).status_code
        == 200
    )
    assert (
        move(
            client, "e-claude-45", familyId="e-claude", newProductLineName="claude  opus"
        ).status_code
        == 200
    )
    options = client.get("/api/v2/admin/entities/e-claude-45/placement", headers=HEADERS).json()
    ids = [line["id"] for line in options["productLines"]["e-claude"]]
    assert ids.count("claude-opus") == 1 and len(ids) == len(set(ids))


def test_placement_rejects_unknown_lines_families_and_non_versions(client):
    assert (
        move(client, "e-claude-4", familyId="e-claude", productLineId="line-x").status_code == 422
    )
    assert move(client, "e-claude-4", familyId="e-missing").status_code == 422
    assert move(client, "e-claude", familyId="e-claude").status_code == 422
    assert move(client, "e-unknown", familyId="e-claude").status_code == 404
    reviewer_only = client.post(
        "/api/v2/admin/entities/e-claude-4/placement",
        json={"familyId": "e-claude", "reason": "没有登录"},
    )
    assert reviewer_only.status_code == 401


def test_the_reason_is_optional(client):
    response = client.post(
        "/api/v2/admin/entities/e-claude-4/placement",
        headers=HEADERS,
        json={"familyId": "e-claude", "newProductLineName": "Claude Opus"},
    )
    assert response.status_code == 200, response.text
    assert entity(client, "e-claude-4")["release"]["productLine"]["id"] == "claude-opus"
