from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import AuditLogRecord
from app.entity_taxonomy import derived_category, model_kind, taxonomy
from app.main import create_app
from app.schemas import Entity

from .test_entry_requests import HEADERS, settings


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        yield client


def entity(client, entity_id):
    return next(
        e for e in client.get("/api/v2/snapshot").json()["entities"] if e["id"] == entity_id
    )


def edit(client, entity_id, reason="按官方页面更正。", **fields):
    return client.patch(
        f"/api/v2/admin/entities/{entity_id}",
        headers=HEADERS,
        json={"fields": fields, "reason": reason},
    )


def audit(client, action):
    with client.app.state.database.session() as session:
        return session.scalars(select(AuditLogRecord).where(AuditLogRecord.action == action)).all()


def test_every_catalog_entry_falls_into_exactly_one_category(client):
    ids = {item["id"] for item in taxonomy()["categories"]}
    for item in client.get("/api/v2/snapshot").json()["entities"]:
        if item.get("familyId"):
            continue
        assert derived_category(item["type"], item["tags"], item["id"]) in ids, item["id"]
    expected = {
        "e-cursor": "coding",
        "e-claude-code": "coding",
        "e-manus": "work",
        "e-dify": "builder",
        "e-mcp": "infrastructure",
        "e-langchain": "infrastructure",
        "e-swebench": "research",
        "e-openai": "organizations",
    }
    for entity_id, category in expected.items():
        item = entity(client, entity_id)
        assert derived_category(item["type"], item["tags"], item["id"]) == category, entity_id


def test_form_edit_changes_only_sent_fields_and_is_audited(client):
    before = entity(client, "e-claude-45")
    response = edit(
        client,
        "e-claude-45",
        retirementNotBefore="2026-12-31",
        replacementId="e-claude-opus-48",
        aliases=["claude-opus-4-5", " claude-opus-4-5 ", "Opus 4.5"],
    )
    assert response.status_code == 200, response.text
    after = entity(client, "e-claude-45")
    assert after["release"]["retirementNotBefore"] == "2026-12-31"
    assert after["release"]["replacementId"] == "e-claude-opus-48"
    assert after["aliases"] == ["claude-opus-4-5", "Opus 4.5"]
    assert after["knowledge"] == before["knowledge"]
    assert after["specs"] == before["specs"]
    [row] = audit(client, "catalog.entity.edit")
    assert "release.replacementId" in row.detail_json and "按官方页面更正" in row.detail_json


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"replacementId": "e-gpt-56-sol"}, "只有已弃用或已退役"),
        ({"stage": "deprecated", "replacementId": "e-claude-opus-48"}, "不能是它自己"),
        ({"retirementNotBefore": "2026-12-31"}, "下线日期"),
        ({"stage": "deprecated", "replacementId": "e-claude"}, "具体模型版本"),
        ({"stage": "deprecated", "replacementId": "e-claude-opus-48x"}, "具体模型版本"),
        ({"stage": "deprecated", "retirementNotBefore": "2026/12/31"}, "YYYY-MM-DD"),
        ({"stage": "gone"}, "未知的发布阶段"),
        ({"category": "work"}, "不能放进所选分类"),
        ({"type": "agent"}, "不能互改"),
    ],
)
def test_form_edit_rejects_inconsistent_values(client, fields, message):
    response = edit(client, "e-claude-opus-48", **fields)
    assert response.status_code == 422
    assert message in response.json()["detail"]


def test_category_change_moves_an_entry_and_back(client):
    assert edit(client, "e-cursor", category="builder").json()["category"] == "builder"
    assert entity(client, "e-cursor")["category"] == "builder"
    # Choosing the derived category again stores nothing, so tags decide it.
    assert edit(client, "e-cursor", category="coding").status_code == 200
    assert "category" not in entity(client, "e-cursor")
    assert edit(client, "e-cursor", category="organizations").status_code == 422


def test_every_model_version_gets_one_model_kind_and_staff_can_change_it(client):
    kinds = {item["id"] for item in taxonomy()["modelKinds"]}
    payload = client.get("/api/v2/snapshot").json()["entities"]
    versions = [
        Entity.model_validate(e) for e in payload if e["type"] == "model" and e.get("familyId")
    ]
    assert versions and all(model_kind(e) in kinds for e in versions)
    by_id = {e.id: model_kind(e) for e in versions}
    assert by_id["e-gpt-image-2"] == "image"
    assert by_id["e-gpt-realtime-2-1"] == "speech"
    assert by_id["e-gemini-embedding-2"] == "embedding"
    assert by_id["e-kimi-k3-1-pro"] == "chat"
    assert edit(client, "e-kimi-k3-1-pro", modelKind="video").json()["modelKind"] == "video"
    # Choosing the derived kind again stores nothing.
    assert edit(client, "e-kimi-k3-1-pro", modelKind="chat").status_code == 200
    assert "modelKind" not in entity(client, "e-kimi-k3-1-pro")
    assert edit(client, "e-kimi-k3-1-pro", modelKind="nope").status_code == 422
    assert edit(client, "e-kimi", modelKind="image").status_code == 422


def test_manual_stage_replaces_an_automatic_update_and_backfill_keeps_it(client):
    services = client.app.state.services
    with client.app.state.database.session() as session:
        from app.database import KnowledgeEntityRecord
        from app.schemas import Entity, ModelLifecycleUpdate

        record = session.get(KnowledgeEntityRecord, "e-claude-opus-48")
        model = Entity.model_validate_json(record.payload_json)
        model.status = "deprecated"
        model.release.stage = "deprecated"
        model.release.lifecycle_update = ModelLifecycleUpdate(
            claim_id="claim-wrong",
            applied_at="2026-12-10",
            replacement_id="e-gpt-56-sol",
            previous_stage="stable",
            previous_status="active",
        )
        record.payload_json = model.model_dump_json(by_alias=True)
        services.audit.record(
            session,
            _actor(),
            "catalog.lifecycle.applied",
            "entity",
            "e-claude-opus-48",
            {"claimId": "claim-wrong"},
        )
        session.commit()
    response = edit(client, "e-claude-opus-48", stage="stable", replacementId="")
    assert response.status_code == 200, response.text
    saved = entity(client, "e-claude-opus-48")
    assert saved["release"]["stage"] == "stable" and saved["status"] == "active"
    assert "lifecycleUpdate" not in saved["release"]
    [reverted] = audit(client, "catalog.lifecycle.reverted")
    assert "claim-wrong" in reverted.detail_json
    from app.lifecycle_sync import reverted_claim_ids

    with client.app.state.database.session() as session:
        assert "claim-wrong" in reverted_claim_ids(session)


def _actor():
    from app.auth import Principal

    return Principal(subject="test", email="test@example.com", role="admin")


def test_create_any_category_and_from_a_request(client):
    created = client.post(
        "/api/v2/admin/entities/new",
        headers=HEADERS,
        json={"fields": {"nameEn": "Coze Studio", "category": "builder"}, "reason": "官方开源"},
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert (body["type"], body["category"], body["slug"]) == (
        "application",
        "builder",
        "coze-studio",
    )
    assert (
        client.post(
            "/api/v2/admin/entities/new",
            headers=HEADERS,
            json={"fields": {"nameEn": "Coze Studio", "category": "builder"}},
        ).status_code
        == 409
    )
    model = client.post(
        "/api/v2/admin/entities/new",
        headers=HEADERS,
        json={"fields": {"nameEn": "Claude Test 9", "category": "model", "familyId": "e-claude"}},
    )
    assert model.status_code == 201, model.text
    assert model.json()["familyId"] == "e-claude"

    request_id = str(uuid4())
    client.post(
        "/api/v2/entry-requests",
        json={
            "requestId": request_id,
            "name": "Ragflow",
            "entityType": "builder",
            "sourceUrl": "https://ragflow.io/",
        },
    )
    row = client.get("/api/v2/admin/entry-requests", headers=HEADERS).json()[0]
    resolved = client.post(
        f"/api/v2/admin/entry-requests/{request_id}/create-entity",
        headers=HEADERS,
        json={
            "version": row["version"],
            "name": "Ragflow",
            "category": "builder",
            "officialUrl": "https://ragflow.io/",
        },
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["status"] == "resolved"
    new = entity(client, resolved.json()["entityId"])
    assert new["knowledge"]["officialUrl"] == "https://ragflow.io/"
    assert new["category"] == "builder"
