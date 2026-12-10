"""Approved official lifecycle facts update the model's stage and shutdown date."""

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.database import AuditLogRecord, KnowledgeEntityRecord, ReviewJobRecord
from app.lifecycle_sync import (
    WITHDRAWN_ACTION,
    backfill_lifecycle,
    shutdown_date,
    withdraw_invalid_updates,
)
from app.main import create_app
from app.schemas import Entity, ModelLifecycleUpdate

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


FAST_MODE = "We've deprecated fast mode for Claude Opus 4.8, with removal on November 30, 2026."
EU_TIER = (
    "| **Jan 11, 2027** | GPT-5.2, GPT-5.4, and GPT-5.4 mini with EU data residency and "
    "`service_tier: fast` or `priority` | Deprecated | The same models with EU data residency "
    "and Standard processing"
)


def test_a_feature_or_conditional_deprecation_does_not_deprecate_the_model(client):
    # Live 2026-12-09: these four were wrongly marked deprecated by #84.
    _approve(
        client,
        _job(
            "r-fast-mode",
            "e-claude-opus-48",
            "feature-deprecated",
            "fast mode",
            FAST_MODE,
            subject="Claude Opus 4.8",
        ),
    )
    # The claim text dropped the condition; the official excerpt still has it.
    job = _job("r-eu-tier", "e-gpt-52", "deprecated-on", "Jan 11, 2027", "GPT-5.2 deprecated.")
    evidence = json.loads(job.evidence_json)
    evidence[0]["sourceExcerpt"] = EU_TIER
    job.evidence_json = json.dumps(evidence)
    _approve(client, job)
    assert _entity(client, "e-claude-opus-48").release.stage == "stable"
    assert _entity(client, "e-gpt-52").release.stage == "stable"
    # A whole-model notice next to unrelated entries still applies.
    _approve(
        client,
        _job(
            "r-argon",
            "e-gemini-4-pending",
            "deprecated-on",
            "deprecated",
            "## December 1, 2026\n* Gemini 4 Argon deprecation: `gemini-4-argon` is deprecated. "
            "Review your thinking level when you migrate.",
            subject="gemini-4-argon",
        ),
    )
    assert _entity(client, "e-gemini-4-pending").release.stage == "deprecated"


def test_startup_withdraws_stage_changes_the_rule_no_longer_supports(client):
    """A stage written by the earlier, broader rule is restored on the next start."""
    services = client.app.state.services
    job = _job(
        "r-old-rule",
        "e-claude-opus-48",
        "feature-deprecated",
        "fast mode",
        FAST_MODE,
        subject="Claude Opus 4.8",
    )
    job.status = "approved"
    job.reviewed_at = datetime.now(UTC)
    with services.database.session() as session:
        session.add(job)
        record = session.get(KnowledgeEntityRecord, "e-claude-opus-48")
        entity = Entity.model_validate_json(record.payload_json)
        update = ModelLifecycleUpdate(
            claim_id=job.claim_id,
            source_url="https://platform.claude.com/docs/en/release-notes/overview.md",
            applied_at="2026-12-09",
            previous_stage="stable",
            previous_status="active",
        )
        release = entity.release.model_copy(
            update={"stage": "deprecated", "lifecycle_update": update}
        )
        record.payload_json = entity.model_copy(
            update={"status": "deprecated", "release": release}
        ).model_dump_json(by_alias=True)
        session.commit()
    with services.database.session() as session:
        assert withdraw_invalid_updates(session, services.repository, services.audit) == [
            "e-claude-opus-48"
        ]
        session.commit()
    restored = _entity(client, "e-claude-opus-48")
    assert (restored.status, restored.release.stage) == ("active", "stable")
    assert restored.release.lifecycle_update is None
    with services.database.session() as session:
        assert backfill_lifecycle(session, services.repository, services.audit) == []
        assert (
            session.scalar(
                select(AuditLogRecord.target_id).where(AuditLogRecord.action == WITHDRAWN_ACTION)
            )
            == "e-claude-opus-48"
        )
