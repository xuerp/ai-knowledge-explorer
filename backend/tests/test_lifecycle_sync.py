"""Approved official lifecycle facts update the model's stage and shutdown date."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.database import KnowledgeEntityRecord, ReviewJobRecord
from app.lifecycle_sync import backfill_lifecycle, shutdown_date
from app.main import create_app
from app.schemas import Entity

SEED_PATH = Path(__file__).resolve().parents[1] / "data" / "demo_snapshot.json"
ADMIN = {"X-Admin-Token": "test-admin-token"}
NOTICE = (
    "Claude Opus 4.5 is deprecated: it is still functional but no longer recommended, "
    "and retires on January 22, 2027. Recommended replacement: Claude Opus 5.5."
)


@pytest.fixture
def client(tmp_path: Path):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'lifecycle.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=(),
        automation_token="test-automation-token-with-at-least-32-characters",
        environment="test",
        jwt_secret="test-jwt-secret-that-is-long-enough-for-hs256",
    )
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def _job(job_id, entity_id, predicate, value, text, *, subject=None, official=True):
    claim = {
        "id": f"claim-{job_id}",
        "entityId": entity_id,
        "text": {"zh": text, "en": text},
        "confidence": "unverified",
        "sourceIds": [f"evidence-{job_id}"],
        "updatedAt": "2026-12-08",
        "subject": subject,
        "predicate": predicate,
        "objectOrValue": value,
        "validFrom": "2026-12-01",
    }
    evidence = {
        "id": f"evidence-{job_id}",
        "title": {"zh": "官方", "en": "Official"},
        "url": "https://platform.claude.com/docs/en/about-claude/model-deprecations",
        "publisher": "Anthropic",
        "publishedAt": "2026-12-01",
        "collectedAt": "2026-12-08",
        "sourceExcerpt": text,
        "type": "official" if official else "news",
    }
    return ReviewJobRecord(
        id=job_id,
        entity_id=entity_id,
        claim_id=claim["id"],
        claim_json=json.dumps(claim, ensure_ascii=False),
        evidence_ids_json=json.dumps([evidence["id"]]),
        evidence_json=json.dumps([evidence], ensure_ascii=False),
        conflict_ids_json="[]",
        status="pending",
        created_at=datetime.now(UTC),
        version=1,
    )


def _entity(client, entity_id) -> Entity:
    with client.app.state.services.database.session() as session:
        return Entity.model_validate_json(
            session.get(KnowledgeEntityRecord, entity_id).payload_json
        )


def _approve(client, job):
    with client.app.state.services.database.session() as session:
        session.add(job)
        session.commit()
    response = client.post(
        f"/api/v2/admin/review-queue/{job.id}/approve",
        headers=ADMIN,
        json={"expectedVersion": 1, "reason": "Official deprecation notice checked."},
    )
    assert response.status_code == 200, response.text


def test_shutdown_date_is_the_shutdown_not_the_announcement():
    assert shutdown_date(NOTICE) == "2027-01-22"
    assert shutdown_date("retired; announcement 2026-04-22; shutdown 2026-10-23") == "2026-10-23"
    assert shutdown_date("Gemini 2.5 Pro was marked deprecated on 2026-12-01.") is None


def test_approved_deprecation_updates_the_version_page_and_can_be_undone(client):
    _approve(client, _job("r-opus", "e-claude-opus-45", "deprecated-on", "2026-12-01", NOTICE))
    entity = _entity(client, "e-claude-opus-45")
    assert entity.status == "deprecated"
    assert entity.release.stage == "deprecated"
    assert entity.release.retirement_not_before == "2027-01-22"
    update = entity.release.lifecycle_update
    assert update.replacement_id == "e-claude-opus-55"
    assert update.source_url.startswith("https://platform.claude.com/")
    assert update.previous_stage == "stable"
    page = client.get("/api/v2/knowledge/model/claude-opus-4-5")
    if page.status_code == 200:
        assert "deprecated" in page.text

    assert (
        client.post("/api/v2/admin/entities/e-claude-opus-45/lifecycle/revert").status_code == 401
    )
    undone = client.post("/api/v2/admin/entities/e-claude-opus-45/lifecycle/revert", headers=ADMIN)
    assert undone.status_code == 200, undone.text
    entity = _entity(client, "e-claude-opus-45")
    assert (entity.status, entity.release.stage) == ("active", "stable")
    assert entity.release.retirement_not_before is None
    assert entity.release.lifecycle_update is None
    # A restart's backfill does not apply the undone fact again.
    services = client.app.state.services
    with services.database.session() as session:
        assert backfill_lifecycle(session, services.repository, services.audit) == []
    assert _entity(client, "e-claude-opus-45").release.stage == "stable"


def test_only_facts_about_this_official_release_change_its_stage(client):
    # Another snapshot ID of the model shutting down is not this model retiring.
    _approve(
        client,
        _job(
            "r-snapshot",
            "e-gemini-25-pro",
            "named-snapshot-api-shutdown",
            "shut down 2026-10-23",
            "The gemini-2.5-pro-preview-05-06 snapshot shut down on 2026-10-23.",
            subject="gemini-2.5-pro-preview-05-06",
        ),
    )
    # Non-official evidence does not change the catalog either.
    _approve(
        client,
        _job(
            "r-news",
            "e-gemini-25-pro",
            "deprecated-on",
            "2026-12-01",
            "Deprecated.",
            official=False,
        ),
    )
    assert _entity(client, "e-gemini-25-pro").release.stage == "stable"
    # The official changelog marking it deprecated does.
    _approve(
        client,
        _job(
            "r-gemini",
            "e-gemini-25-pro",
            "deprecated-on",
            "2026-12-01",
            "Gemini 2.5 Pro is marked deprecated in the 2026-12-01 changelog.",
        ),
    )
    entity = _entity(client, "e-gemini-25-pro")
    assert entity.release.stage == "deprecated"
    assert entity.release.retirement_not_before is None


def test_a_retired_model_is_not_moved_back_to_deprecated(client):
    before = _entity(client, "e-claude-haiku-3")
    assert before.release.stage == "retired"
    _approve(
        client,
        _job(
            "r-haiku",
            "e-claude-haiku-3",
            "api-deprecation-announced",
            "deprecated; shutdown 2026-04-20",
            "Claude Haiku 3 retires on 2026-04-20.",
        ),
    )
    after = _entity(client, "e-claude-haiku-3")
    assert after.release.stage == "retired"
    assert after.release.retirement_not_before == "2026-04-20"
