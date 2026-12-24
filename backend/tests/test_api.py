import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.config import Settings
from app.database import (
    AuditLogRecord,
    EmailOutboxRecord,
    KnowledgeRelationRecord,
    ModelBudgetRecord,
    ModelCallRecord,
    PublicationRecordRow,
    RagClaimDocumentRecord,
    ReviewJobRecord,
    SourceRecord,
    UserRecord,
)
from app.extraction import (
    EXTRACTION_PIPELINE_VERSION,
    ExtractionUnavailableError,
    StructuredExtractionService,
)
from app.fetching import FetchedDocument, SafeHttpFetcher
from app.generation_runtime import GenerationConfig
from app.main import (
    DATABASE_SCHEMA_REVISION,
    RELATION_CLAIM_PREDICATES,
    RELATION_PREDICATE_ANCHORS,
    create_app,
)
from app.release_baseline import render_markdown
from app.repository import RELATION_PREDICATES
from app.schemas import CandidateCreate, GraphEdge, ModelReleaseMetadata

SEED_PATH = Path(__file__).resolve().parents[1] / "data" / "demo_snapshot.json"
BACKEND_ROOT = Path(__file__).resolve().parents[1]


def test_dense_version_selection_controls_research_evidence_and_keeps_hard_constraints(client):
    account = client.post(
        "/api/v2/auth/register",
        json={
            "email": "dense-candidate-scope@example.com",
            "password": "isolated dense candidate scope password",
        },
    )
    assert account.status_code == 201
    owner = {"Authorization": "Bearer " + account.json()["accessToken"]}
    selected = {"e-mistral-large-3", "e-mistral-large-4"}
    question = "Compare Mistral Large 4 and Large 3 total parameters and active parameters; quality remains unverified."
    context = {
        "task": question,
        "taskType": "model-api",
        "priority": "quality",
        "budget": {"mode": "unknown"},
        "deployment": "undecided",
        "candidateEntityIds": sorted(selected),
        "exclusions": [],
    }
    response = client.post(
        "/api/v2/research",
        headers=owner,
        json={"question": question, "language": "en", "decisionContext": context},
    )
    assert response.status_code == 200
    research = response.json()
    assert {item["claim"]["entityId"] for item in research["citations"]} == selected
    assert research["decision"]["recommendation"]["primaryEntityId"] is None
    assert set(research["decision"]["recommendation"]["alternativeEntityIds"]) == selected
    rows = {item["id"]: item for item in research["decision"]["comparisons"]}
    assert all(cell["state"] == "unknown" for cell in rows["task-quality"]["cells"])
    for field in ("total-parameters", "active-parameters"):
        assert {cell["entityId"] for cell in rows[field]["cells"]} == selected
        assert all(cell["state"] == "supported" for cell in rows[field]["cells"])
    assert research["publishedSlug"] is None
    assert client.get("/api/v2/research/" + research["id"], headers=owner).json() == research
    assert client.get("/api/v2/research/" + research["id"]).status_code == 401
    context.update(
        deployment="private",
        budget={"mode": "range", "max": 100, "currency": "USD", "period": "month"},
    )
    strict = client.post(
        "/api/v2/research",
        headers=owner,
        json={"question": question, "language": "en", "decisionContext": context},
    ).json()
    assert strict["decision"]["status"] == "insufficient-evidence"
    assert strict["decision"]["recommendation"]["primaryEntityId"] is None
    assert strict["decision"]["comparisons"] == []
    assert {item["claim"]["entityId"] for item in strict["citations"]} == selected
    assert any("Mistral Large 3" in item for item in strict["decision"]["nextChecks"])
    assert any("Mistral Large 4" in item for item in strict["decision"]["nextChecks"])


@pytest.mark.parametrize("account_state", ["missing", "disabled", "demoted"])
def test_jwt_uses_current_database_account_and_role(client, account_state):
    bootstrap = client.post(
        "/api/v2/auth/bootstrap",
        headers={"X-Admin-Token": "test-admin-token"},
        json={
            "email": "current-account@example.com",
            "password": "current account fixture password",
        },
    )
    assert bootstrap.status_code == 200
    token = bootstrap.json()["accessToken"]
    if account_state == "missing":
        token = client.app.state.auth.issue_token(
            UserRecord(
                id="absent-current-account",
                email="absent@example.com",
                role="admin",
                active=True,
                daily_digest_enabled=False,
                digest_hour="08:00",
                created_at=datetime.now(UTC),
                password_hash="unused-test-only",
            )
        ).access_token
    else:
        with client.app.state.database.session() as session:
            user = session.scalars(
                select(UserRecord).where(UserRecord.email == "current-account@example.com")
            ).one()
            if account_state == "disabled":
                user.active = False
            else:
                user.role = "viewer"
            session.commit()
    headers = {"Authorization": "Bearer " + token}
    response = client.get("/api/v2/admin/sources", headers=headers)
    assert response.status_code == (403 if account_state == "demoted" else 401)
    research = client.post(
        "/api/v2/research",
        headers=headers,
        json={"question": "Gemini CLI source verification", "language": "en"},
    )
    assert research.status_code == (200 if account_state == "demoted" else 401)


def test_decision_36h_published_price_constraints_and_history(client):
    """Twenty frozen API cases against a reviewed synthetic price, isolated by fixture."""
    auth = client.post(
        "/api/v2/auth/bootstrap",
        headers={"X-Admin-Token": "test-admin-token"},
        json={"email": "decision36h@example.com", "password": "isolated fixture password 36h"},
    )
    assert auth.status_code == 200
    headers = {"Authorization": "Bearer " + auth.json()["accessToken"]}
    price = json.dumps(
        {
            "input": 2,
            "output": 8,
            "currency": "USD",
            "unit": "per-million-tokens",
            "channel": "official",
        }
    )
    candidate = client.post(
        "/api/v2/admin/review-candidates",
        headers=headers,
        json={
            "id": "review-price36h",
            "entityId": "e-gpt",
            "claim": {
                "id": "price36h",
                "text": {"zh": "GPT 测试预算价格", "en": "GPT fixture API budget price"},
                "confidence": "verified",
                "sourceIds": ["source-price36h"],
                "updatedAt": "2026-10-01",
                "subject": "GPT",
                "predicate": "api_price",
                "objectOrValue": price,
                "validFrom": "2026-10-01",
            },
            "evidence": [
                {
                    "id": "source-price36h",
                    "title": {"zh": "隔离测试资料", "en": "Isolated fixture"},
                    "url": "https://example.com/price36h",
                    "publisher": "Fixture",
                    "type": "official",
                    "publishedAt": "2026-10-01",
                    "collectedAt": "2026-10-01",
                    "sourceExcerpt": "GPT " + price,
                }
            ],
        },
    )
    assert candidate.status_code == 201
    base = {
        "task": "GPT fixture API budget comparison",
        "taskType": "model-api",
        "priority": "cost",
        "deployment": "undecided",
        "exclusions": [],
        "candidateEntityIds": ["e-gpt"],
        "budget": {
            "mode": "range",
            "max": 10,
            "currency": "USD",
            "channel": "official",
            "monthlyInputTokens": 1000000,
            "monthlyOutputTokens": 1000000,
        },
    }

    def request(context, language="en"):
        response = client.post(
            "/api/v2/research",
            headers=headers,
            json={
                "question": "GPT fixture API budget price",
                "language": language,
                "decisionContext": context,
            },
        )
        assert response.status_code == 200
        return response.json()

    pending_decision = request(base)["decision"]
    assert pending_decision["recommendation"]["primaryEntityId"] is None
    assert pending_decision["comparisons"] == []
    approved = client.post(
        "/api/v2/admin/review-queue/review-price36h/approve",
        headers=headers,
        json={
            "expectedVersion": candidate.json()["version"],
            "reason": "Isolated test evidence verified.",
        },
    )
    assert approved.status_code == 200
    cases = [
        ("exact-budget", {}, {}, True),
        ("chinese", {}, {}, True),
        ("over-budget", {}, {"max": 9}, False),
        ("zero-budget", {}, {"max": 0}, False),
        ("usd-ceiling", {}, {"max": 11}, True),
        ("currency", {}, {"currency": "CNY"}, False),
        ("channel", {}, {"channel": "reseller"}, False),
        ("missing-channel", {}, {"channel": None}, False),
        ("missing-input", {}, {"monthlyInputTokens": None}, False),
        ("missing-output", {}, {"monthlyOutputTokens": None}, False),
        ("missing-ceiling", {}, {"max": None}, False),
        ("private", {"deployment": "private"}, {}, False),
        ("device", {"deployment": "on-device"}, {}, False),
        ("hybrid", {"deployment": "hybrid"}, {}, False),
        ("excluded", {"exclusions": ["e-gpt"]}, {}, False),
        ("closed-source", {"exclusions": ["不接受闭源"]}, {}, False),
        ("regional", {"region": "CN"}, {}, False),
        ("coding-product", {"taskType": "coding-product"}, {}, False),
        ("agent-development", {"taskType": "agent-development"}, {}, False),
        ("unknown-exclusion", {"exclusions": ["必须支持特殊审计条件"]}, {}, False),
    ]
    saved = None
    for name, changes, budget_changes, expected in cases:
        context = {**base, **changes, "budget": {**base["budget"], **budget_changes}}
        result = request(context, "zh" if name == "chinese" else "en")
        decision = result["decision"]
        assert decision["recommendation"]["primaryEntityId"] == ("e-gpt" if expected else None), (
            name
        )
        assert set(decision["claimIds"]).issubset(result["claimIds"]), name
        if not expected:
            assert decision["claimIds"] == [], name
            assert decision["comparisons"] == [], name
        else:
            assert "price36h" in decision["claimIds"], name
            price_row = next(
                row for row in decision["comparisons"] if row["id"].startswith("api-price")
            )
            price_cell = next(cell for cell in price_row["cells"] if cell["entityId"] == "e-gpt")
            assert price_cell["state"] == "supported", name
            assert any(fact["claimIds"] == ["price36h"] for fact in price_cell["facts"]), name
            saved = result
    retracted = client.post(
        "/api/v2/admin/review-queue/review-price36h/publication-state",
        headers=headers,
        json={
            "action": "retract",
            "expectedVersion": approved.json()["version"],
            "reason": "Isolated withdrawal drill.",
        },
    )
    assert retracted.status_code == 200
    historical = client.get("/api/v2/research/" + saved["id"], headers=headers).json()
    assert historical["citationStates"]["price36h"] == "unavailable"
    assert historical["decision"]["recommendation"]["primaryEntityId"] is None
    assert historical["decision"]["comparisons"] == []
    assert historical["status"] == "insufficient-evidence"


@pytest.fixture
def client(tmp_path: Path):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'test.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=("http://localhost:3000",),
        automation_token="test-automation-token-with-at-least-32-characters",
        environment="test",
        jwt_secret="test-jwt-secret-that-is-long-enough-for-hs256",
        fetch_allowed_hosts=("example.com",),
        build_commit="test-build-commit",
        built_at="2026-08-25T00:00:00Z",
    )
    with TestClient(create_app(settings)) as test_client:
        yield test_client


def test_relation_extraction_covers_every_canonical_graph_predicate():
    canonical_predicates = set(RELATION_PREDICATES.values())

    assert RELATION_CLAIM_PREDICATES == canonical_predicates
    assert set(RELATION_PREDICATE_ANCHORS) == canonical_predicates


def test_integrates_with_is_a_publishable_graph_relation():
    edge = GraphEdge.model_validate(
        {
            "id": "edge-integration",
            "fromId": "e-codex",
            "toId": "e-mcp",
            "kind": "integrates-with",
            "confidence": "verified",
            "sourceIds": ["evidence-integration"],
        }
    )

    assert edge.kind == "integrates-with"


def test_readiness_schema_revision_matches_bundled_alembic_head():
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "migrations"))

    assert ScriptDirectory.from_config(config).get_current_head() == DATABASE_SCHEMA_REVISION


def test_health_exposes_write_boundary(client: TestClient):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {
        "ok": True,
        "release": "2026.09.01-review-observability-v68",
        "buildCommit": "test-build-commit",
        "schemaRevision": DATABASE_SCHEMA_REVISION,
        "builtAt": "2026-08-25T00:00:00Z",
        "environment": "test",
        "dataMode": "demo",
        "database": "sqlite",
        "adminWritesEnabled": True,
        "authEnabled": True,
    }

    ready = client.get("/ready")
    assert ready.status_code == 200
    assert ready.json() == response.json()

    ready_probe = client.head("/ready")
    assert ready_probe.status_code == 200
    assert ready_probe.content == b""


def test_release_baseline_is_protected_read_only_and_uses_precise_claim_metrics(
    client: TestClient,
):
    endpoint = "/api/v2/admin/release-baseline"
    assert client.get(endpoint).status_code == 401
    before = client.get("/api/snapshot").json()

    response = client.get(endpoint, headers={"X-Admin-Token": "test-admin-token"})

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert payload["build"]["buildCommit"] == "test-build-commit"
    assert payload["build"]["schemaRevision"] == DATABASE_SCHEMA_REVISION
    assert payload["claims"]["publicClaimCount"] == len(before["claims"])
    assert payload["claims"]["entityLinkedPublicClaimCount"] == sum(
        bool(claim["entityId"]) for claim in before["claims"]
    )
    assert payload["claims"]["approvedClaimCount"] >= payload["claims"]["humanReviewedClaimCount"]
    assert payload["quality"]["claimCount"] == len(before["claims"])
    assert payload["goldenQuestions"]["total"] == 20
    assert sum(payload["sourceHealth"].values()) == payload["integrations"]["registeredSources"]
    assert client.get("/api/snapshot").json()["claims"] == before["claims"]
    serialized = response.text.casefold()
    assert "test-admin-token" not in serialized
    assert "jwt-secret" not in serialized
    assert "api_key" not in serialized
    assert "database_url" not in serialized
    markdown = render_markdown(payload)
    assert "# AI Radar 发布基线" in markdown
    assert "| 公开 Claim |" in markdown
    assert "test-admin-token" not in markdown
    assert "jwt-secret" not in markdown


def test_claim_entity_audit_is_protected_and_matches_quality_report(client: TestClient):
    endpoint = "/api/v2/admin/claim-entity-audit"
    headers = {"X-Admin-Token": "test-admin-token"}
    assert client.get(endpoint).status_code == 401

    response = client.get(endpoint, headers=headers)
    quality = client.get("/api/v2/admin/data-quality", headers=headers).json()

    assert response.status_code == 200
    assert quality["evaluationScope"] == "overview"
    assert quality["goldenQuestions"]["ragMetrics"] is None
    assert quality["liveReady"] is False
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert payload["missingOrInvalidCount"] == len(payload["items"])
    assert (
        payload["linkedClaimCount"] + payload["missingOrInvalidCount"]
        == payload["publicClaimCount"]
    )
    assert {item["claimId"] for item in payload["items"]} == set(quality["claimsWithMissingEntity"])
    assert (
        payload["deterministicRepairCount"] + payload["manualReviewCount"]
        == payload["missingOrInvalidCount"]
    )


def test_data_quality_overview_does_not_run_full_rag_index_sync(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    with client.app.state.database.session() as session:
        before = session.query(RagClaimDocumentRecord).count()

    response = client.get("/api/v2/admin/data-quality", headers=headers)

    assert response.status_code == 200
    assert response.json()["evaluationScope"] == "overview"
    with client.app.state.database.session() as session:
        assert session.query(RagClaimDocumentRecord).count() == before


def test_public_quality_metrics_separate_business_and_evaluation_timestamps(
    client: TestClient,
):
    with client.app.state.database.session() as session:
        indexed_before = session.query(RagClaimDocumentRecord).count()
    response = client.get("/api/quality/metrics")

    assert response.status_code == 200
    payload = response.json()
    snapshot = client.get("/api/v2/snapshot").json()
    assert payload["dataMode"] == "demo"
    assert payload["business"]["entityCount"] == len(snapshot["entities"])
    assert payload["business"]["claimCount"] == len(snapshot["claims"])
    assert payload["business"]["evidenceCount"] == len(snapshot["evidence"])
    assert payload["business"]["relationCount"] == len(snapshot["graph"]["edges"])
    assert payload["business"]["timelineEntryCount"] == sum(
        len(items) for items in snapshot["timeline"].values()
    )
    assert payload["business"]["updatedAt"]
    published = json.loads((BACKEND_ROOT / "data/quality_evaluation.json").read_text("utf-8"))
    assert response.headers["cache-control"] == "no-store"
    for field in (
        "goldenSetVersion",
        "sampleCount",
        "retrievalMode",
        "recallAt8",
        "precisionAt8",
        "entityRecallAt8",
        "passRatio",
        "evaluationCommit",
        "artifactPath",
    ):
        assert payload["evaluation"][field] == published[field]
    assert payload["evaluation"]["cadence"] == "on-evaluation-publication"
    applicability = payload["evaluation"]["applicability"]
    assert applicability["status"] == "historical"
    assert applicability["corpusMatches"] is False
    assert applicability["configuredRetrievalMode"] == "lexical"
    assert applicability["configuredConfiguration"]["databaseDialect"] == "sqlite"
    assert applicability["configuredConfiguration"]["embeddingProvider"] == "none"
    all_content = [
        *snapshot["claims"],
        *snapshot["graph"]["edges"],
        *[e for entries in snapshot["timeline"].values() for e in entries],
    ]
    source_ids = {e["id"] for e in snapshot["evidence"]}
    counts = payload["business"]["counts"]
    assert counts["referencedContent"] == len(all_content)
    assert counts["resolvedReferences"] == sum(
        bool(c["sourceIds"]) and set(c["sourceIds"]).issubset(source_ids) for c in all_content
    )
    assert counts["evidenceWithReviewTime"] == sum(
        bool(e.get("verifiedAt")) for e in snapshot["evidence"]
    )
    assert counts["verifiedContent"] == sum(c["confidence"] == "verified" for c in all_content)
    assert counts["freshnessWindowDays"] == 180
    legacy = next(
        item for item in payload["evaluationHistory"] if item["goldenSetVersion"] == "1.0.0"
    )
    assert legacy["sampleCount"] == 80
    reference = json.loads((BACKEND_ROOT / "data/quality_evaluation.json").read_text("utf-8"))[
        "reference"
    ]
    current_claim_ids = {claim["id"] for claim in snapshot["claims"]}
    assert applicability["missingExpectedClaimSampleCount"] == sum(
        not set(ids).issubset(current_claim_ids) for ids in reference["expectedClaimIdsBySample"]
    )
    assert "reference" not in payload["evaluation"]
    with client.app.state.database.session() as session:
        assert session.query(RagClaimDocumentRecord).count() == indexed_before
    versioned = client.get("/api/v2/quality/metrics")
    assert versioned.status_code == 200
    assert versioned.json()["dataMode"] == payload["dataMode"]
    assert versioned.json()["business"] == payload["business"]
    assert versioned.json()["evaluation"] == payload["evaluation"]


def test_claim_entity_repair_requires_dry_run_and_explicit_bounded_apply(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    claim = {
        "id": "claim-legacy-unlinked",
        "text": {
            "zh": "GPT 是 OpenAI 的模型系列。",
            "en": "GPT is an OpenAI model family.",
        },
        "confidence": "verified",
        "sourceIds": ["evidence-legacy-unlinked"],
        "updatedAt": "2026-08-20",
        "subject": "GPT",
        "predicate": "description",
        "objectOrValue": "OpenAI 模型系列",
        "validFrom": "2026-08-20",
    }
    with client.app.state.database.session() as session:
        session.add(
            ReviewJobRecord(
                id="review-legacy-unlinked",
                entity_id=None,
                claim_id=claim["id"],
                claim_json=json.dumps(claim, ensure_ascii=False),
                evidence_ids_json='["evidence-legacy-unlinked"]',
                evidence_json="[]",
                conflict_ids_json="[]",
                status="approved",
                created_at=datetime.now(UTC),
                reviewed_at=datetime.now(UTC),
                reviewed_by="reviewer@example.com",
                review_reason="历史记录缺少持久化实体关联。",
                version=1,
            )
        )
        session.commit()

    endpoint = "/api/v2/admin/claim-entity-repair"
    assert client.post(endpoint, json={"mode": "dry-run"}).status_code == 401
    dry_run = client.post(endpoint, headers=headers, json={"mode": "dry-run"})
    assert dry_run.status_code == 200
    assert dry_run.json()["repairableCount"] == 1
    assert dry_run.json()["repairedCount"] == 0
    assert dry_run.json()["items"][0]["proposedEntityId"] == "e-gpt"

    unsafe_apply = client.post(endpoint, headers=headers, json={"mode": "apply"})
    assert unsafe_apply.status_code == 422

    applied = client.post(
        endpoint,
        headers=headers,
        json={"mode": "apply", "claimIds": [claim["id"]]},
    )
    assert applied.status_code == 200
    assert applied.json()["repairableCount"] == 1
    assert applied.json()["repairedCount"] == 1
    assert applied.json()["items"][0]["status"] == "repaired"
    assert applied.json()["items"][0]["previousEntityId"] is None

    with client.app.state.database.session() as session:
        row = session.get(ReviewJobRecord, "review-legacy-unlinked")
        assert row is not None
        assert row.entity_id == "e-gpt"
        assert row.version == 2
        assert json.loads(row.claim_json)["entityId"] == "e-gpt"
        assert session.query(PublicationRecordRow).filter_by(claim_id=claim["id"]).count() == 1
        audit_entry = (
            session.query(AuditLogRecord)
            .filter_by(
                action="claim.entity.repair",
                target_id=row.id,
            )
            .one()
        )
        assert json.loads(audit_entry.detail_json)["entityId"] == "e-gpt"

    repeated = client.post(
        endpoint,
        headers=headers,
        json={"mode": "apply", "claimIds": [claim["id"]]},
    )
    assert repeated.status_code == 200
    assert repeated.json()["repairedCount"] == 0
    assert repeated.json()["items"][0]["status"] == "skipped"


def test_historical_relation_repair_is_dry_run_first_explicit_and_idempotent(
    client: TestClient,
    monkeypatch,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    claim = {
        "id": "claim-legacy-relation",
        "entityId": "e-devin",
        "text": {
            "zh": "Devin 使用 Model Context Protocol。",
            "en": "Devin uses the Model Context Protocol.",
        },
        "confidence": "verified",
        "sourceIds": ["evidence-legacy-relation"],
        "updatedAt": "2026-08-20",
        "subject": "Devin",
        "predicate": "uses",
        "objectOrValue": "Model Context Protocol",
        "validFrom": "2026-08-20",
    }
    evidence = [
        {
            "id": "evidence-legacy-relation",
            "title": {"zh": "官方集成说明", "en": "Official integration notes"},
            "url": "https://example.com/devin-mcp",
            "publisher": "Example",
            "publishedAt": "2026-08-20",
            "collectedAt": "2026-08-20",
            "type": "official",
            "sourceExcerpt": "Devin uses the Model Context Protocol.",
        }
    ]
    with client.app.state.database.session() as session:
        session.add(
            ReviewJobRecord(
                id="review-legacy-relation",
                entity_id="e-devin",
                claim_id=claim["id"],
                claim_json=json.dumps(claim, ensure_ascii=False),
                evidence_ids_json='["evidence-legacy-relation"]',
                evidence_json=json.dumps(evidence, ensure_ascii=False),
                conflict_ids_json="[]",
                status="approved",
                created_at=datetime.now(UTC),
                reviewed_at=datetime.now(UTC),
                reviewed_by="reviewer@example.com",
                review_reason="历史批准发生在关系自动发布能力上线之前。",
                version=1,
            )
        )
        session.commit()

    audit_endpoint = "/api/v2/admin/relation-claim-audit"
    repair_endpoint = "/api/v2/admin/relation-claim-repair"
    assert client.get(audit_endpoint).status_code == 401
    original_public_snapshot = client.app.state.repository.public_snapshot
    snapshot_calls = 0

    def counted_public_snapshot(session):
        nonlocal snapshot_calls
        snapshot_calls += 1
        return original_public_snapshot(session)

    monkeypatch.setattr(client.app.state.repository, "public_snapshot", counted_public_snapshot)
    audit_response = client.get(audit_endpoint, headers=headers)
    assert audit_response.status_code == 200
    assert snapshot_calls == 1
    assert audit_response.headers["cache-control"] == "no-store"
    audit_payload = audit_response.json()
    item = next(item for item in audit_payload["items"] if item["claimId"] == claim["id"])
    assert item["status"] == "repairable"
    assert item["sourceEntityId"] == "e-devin"
    assert item["proposedTargetEntityId"] == "e-mcp"
    assert item["relationKind"] == "uses"

    assert client.post(repair_endpoint, json={"mode": "dry-run"}).status_code == 401
    dry_run = client.post(repair_endpoint, headers=headers, json={"mode": "dry-run"})
    assert dry_run.status_code == 200
    dry_run_item = next(item for item in dry_run.json()["items"] if item["claimId"] == claim["id"])
    assert dry_run_item["status"] == "repairable"
    assert dry_run.json()["repairableCount"] >= 1
    assert dry_run.json()["repairedCount"] == 0

    with client.app.state.database.session() as session:
        assert (
            session.query(KnowledgeRelationRecord)
            .filter_by(from_id="e-devin", to_id="e-mcp", kind="uses")
            .count()
            == 0
        )

    assert client.post(repair_endpoint, headers=headers, json={"mode": "apply"}).status_code == 422
    applied = client.post(
        repair_endpoint,
        headers=headers,
        json={"mode": "apply", "claimIds": [claim["id"]]},
    )
    assert applied.status_code == 200
    assert applied.json()["repairedCount"] == 1
    assert applied.json()["items"][0]["status"] == "repaired"

    with client.app.state.database.session() as session:
        relation = (
            session.query(KnowledgeRelationRecord)
            .filter_by(from_id="e-devin", to_id="e-mcp", kind="uses")
            .one()
        )
        assert "evidence-legacy-relation" in json.loads(relation.payload_json)["sourceIds"]
        audit_entry = (
            session.query(AuditLogRecord)
            .filter_by(
                action="relation.claim.repair",
                target_id="review-legacy-relation",
            )
            .one()
        )
        assert json.loads(audit_entry.detail_json)["relationId"] == relation.id

    repeated = client.post(
        repair_endpoint,
        headers=headers,
        json={"mode": "apply", "claimIds": [claim["id"]]},
    )
    assert repeated.status_code == 200
    assert repeated.json()["repairedCount"] == 0
    assert repeated.json()["items"][0]["status"] == "skipped"


def test_manual_entity_resolution_assigns_or_retracts_only_unlinked_public_claims(
    client: TestClient,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    endpoint = "/api/v2/admin/claim-entity-resolution"
    manual_claim = {
        "id": "claim-manual-unlinked",
        "text": {
            "zh": "Manus 是自主通用 AI Agent。",
            "en": "Manus is an autonomous general AI agent.",
        },
        "confidence": "verified",
        "sourceIds": ["s-manus-docs"],
        "updatedAt": "2026-08-20",
        "subject": "Manus",
        "predicate": "product-type",
        "objectOrValue": "autonomous general AI agent",
    }
    with client.app.state.database.session() as session:
        session.add(
            ReviewJobRecord(
                id="review-manual-unlinked",
                entity_id=None,
                claim_id=manual_claim["id"],
                claim_json=json.dumps(manual_claim, ensure_ascii=False),
                evidence_ids_json='["s-manus-docs"]',
                evidence_json="[]",
                conflict_ids_json="[]",
                status="approved",
                lifecycle_status="current",
                created_at=datetime.now(UTC),
                reviewed_at=datetime.now(UTC),
                reviewed_by="reviewer@example.com",
                review_reason="旧版本未保存人工消歧后的实体。",
                version=1,
            )
        )
        session.commit()

    audit_payload = client.get(
        "/api/v2/admin/claim-entity-audit",
        headers=headers,
    ).json()
    ambiguous = next(
        item for item in audit_payload["items"] if item["claimId"] == manual_claim["id"]
    )
    assert ambiguous["reviewJobId"]
    assert ambiguous["version"] >= 1

    assignment = {
        "claimId": manual_claim["id"],
        "action": "assign",
        "entityId": "e-manus",
        "expectedVersion": ambiguous["version"],
        "reason": "根据官方产品说明，人工确认该事实属于 Manus 产品实体。",
    }
    assert client.post(endpoint, json=assignment).status_code == 401
    assigned = client.post(endpoint, headers=headers, json=assignment)
    assert assigned.status_code == 200
    assert assigned.json()["status"] == "assigned"
    assert assigned.json()["entityId"] == "e-manus"

    with client.app.state.database.session() as session:
        row = session.get(ReviewJobRecord, ambiguous["reviewJobId"])
        assert row is not None
        assert row.entity_id == "e-manus"
        assert json.loads(row.claim_json)["entityId"] == "e-manus"
        assert row.version == ambiguous["version"] + 1
        assert (
            session.query(AuditLogRecord)
            .filter_by(
                action="claim.entity.manual-assign",
                target_id=row.id,
            )
            .count()
            == 1
        )

    assert client.post(endpoint, headers=headers, json=assignment).status_code == 409

    noise_claim = {
        "id": "claim-unlinked-noise",
        "text": {
            "zh": "arXiv 是开放访问存档。",
            "en": "arXiv is an open-access archive.",
        },
        "confidence": "verified",
        "sourceIds": ["evidence-unlinked-noise"],
        "updatedAt": "2026-08-20",
        "subject": "arXiv",
        "predicate": "archive-type",
        "objectOrValue": "open-access archive",
    }
    with client.app.state.database.session() as session:
        session.add(
            ReviewJobRecord(
                id="review-unlinked-noise",
                entity_id=None,
                claim_id=noise_claim["id"],
                claim_json=json.dumps(noise_claim, ensure_ascii=False),
                evidence_ids_json='["evidence-unlinked-noise"]',
                evidence_json="[]",
                conflict_ids_json="[]",
                status="approved",
                lifecycle_status="current",
                created_at=datetime.now(UTC),
                reviewed_at=datetime.now(UTC),
                reviewed_by="reviewer@example.com",
                review_reason="旧抽取器将来源页说明误当作实体事实。",
                version=1,
            )
        )
        session.commit()

    retracted = client.post(
        endpoint,
        headers=headers,
        json={
            "claimId": noise_claim["id"],
            "action": "retract",
            "expectedVersion": 1,
            "reason": "事实主体不是知识库实体，确认为历史抽取噪声并撤回。",
        },
    )
    assert retracted.status_code == 200
    assert retracted.json()["status"] == "retracted"
    assert retracted.json()["lifecycleStatus"] == "retracted"
    assert noise_claim["id"] not in {
        claim["id"] for claim in client.get("/api/v2/snapshot").json()["claims"]
    }

    with client.app.state.database.session() as session:
        row = session.get(ReviewJobRecord, "review-unlinked-noise")
        assert row is not None
        assert row.lifecycle_status == "retracted"
        assert (
            session.query(AuditLogRecord)
            .filter_by(
                action="claim.entity.retract-unlinked",
                target_id=row.id,
            )
            .count()
            == 1
        )

    with client.app.state.database.session() as session:
        valid_row = session.get(ReviewJobRecord, ambiguous["reviewJobId"])
        assert valid_row is not None
        valid_version = valid_row.version
    blocked = client.post(
        endpoint,
        headers=headers,
        json={
            "claimId": manual_claim["id"],
            "action": "retract",
            "expectedVersion": valid_version,
            "reason": "不应允许通过未关联 Claim 清理入口撤回正常事实。",
        },
    )
    assert blocked.status_code == 409


def test_admin_operations_requires_admin_and_starts_without_false_heartbeat(
    client: TestClient,
):
    assert client.get("/api/v2/admin/operations").status_code == 401
    response = client.get(
        "/api/v2/admin/operations",
        headers={"X-Admin-Token": "test-admin-token"},
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert payload["heartbeatStatus"] == "missing"
    assert payload["worker"] is None
    assert payload["recentRuns"] == []
    assert payload["queues"] == {
        "automaticSources": 0,
        "sourcesDue": 0,
        "sourcesRetrying": 0,
        "sourcesPaused": 0,
        "extractionReady": 0,
        "extractionRetrying": 0,
        "emailQueued": 0,
        "emailRetrying": 0,
        "emailSending": 0,
        "emailFailed": 0,
    }
    serialized = response.text.casefold()
    assert "password" not in serialized
    assert "api_key" not in serialized


def test_golden_question_report_is_protected_and_executable(client: TestClient):
    endpoint = "/api/v2/admin/golden-questions"
    assert client.get(endpoint).status_code == 401
    response = client.get(endpoint, headers={"X-Admin-Token": "test-admin-token"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["total"] == 20
    assert payload["passed"] == 20
    assert payload["passRatio"] == 1.0
    assert payload["requiredRatio"] == 0.85
    assert payload["ready"] is True
    assert payload["retrievalPassRatio"] == 1.0
    assert payload["ragReady"] is True
    assert payload["ragMetrics"]["citationCoverage"] == 1.0
    assert payload["ragMetrics"]["lifecyclePrecision"] == 1.0
    assert payload["ragMetrics"]["entityRecallAt8"] == 1.0
    assert payload["ragMetrics"]["temporalAccuracy"] == 1.0
    assert len(payload["results"]) == 20


def test_automation_cycle_uses_dedicated_token_and_records_heartbeat(client: TestClient):
    endpoint = "/api/v2/automation/run-cycle"
    assert client.post(endpoint).status_code == 401
    assert client.post(endpoint, headers={"X-Automation-Token": "wrong-token"}).status_code == 401

    response = client.post(
        endpoint,
        headers={"X-Automation-Token": "test-automation-token-with-at-least-32-characters"},
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["workerId"] == "scheduler"
    assert payload["status"] == "succeeded"
    assert payload["result"]["ingestion"] == {
        "due": 0,
        "succeeded": 0,
        "unchanged": 0,
        "failed": 0,
        "failedSourceIds": [],
    }
    assert payload["result"]["extraction"] == {
        "configured": False,
        "enabled": False,
        "pipelineVersion": EXTRACTION_PIPELINE_VERSION,
        "planned": 0,
        "processed": 0,
        "candidatesCreated": 0,
        "duplicatesSkipped": 0,
        "relationsAutoApproved": 0,
        "newModelsAutoCreated": 0,
        "failed": 0,
    }

    operations = client.get(
        "/api/v2/admin/operations",
        headers={"X-Admin-Token": "test-admin-token"},
    ).json()
    assert operations["heartbeatStatus"] == "healthy"
    assert operations["worker"]["lastCycleStatus"] == "succeeded"
    assert operations["recentRuns"][0]["id"] == payload["cycleId"]
    # The review-latency state is visible live and persisted with the cycle record.
    assert [track["budgetHours"] for track in operations["freshness"]["tracks"]] == [24, 72, 72]
    persisted = operations["recentRuns"][0]["result"]["freshness"]
    assert persisted["status"] == payload["result"]["freshness"]["status"]
    assert {track["track"] for track in persisted["tracks"]} == {
        "relation",
        "fact",
        "verification",
    }
    quality = client.get("/api/v2/quality/metrics").json()
    assert quality["freshness"]["status"] in {"on-track", "overdue"}


def test_automation_cycle_extracts_each_new_stored_snapshot_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'automatic-extraction.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=("http://localhost:3000",),
        automation_token="test-automation-token-with-at-least-32-characters",
        environment="test",
        jwt_secret="test-jwt-secret-that-is-long-enough-for-hs256",
        fetch_allowed_hosts=("example.com",),
        extraction_api_url="https://provider.example/v1/chat/completions",
        extraction_api_key="test-provider-key",
        extraction_model="test-structured-model",
        auto_extraction_max_snapshots_per_cycle=2,
    )
    monkeypatch.setattr(
        StructuredExtractionService,
        "extract",
        lambda self, source, snapshot, max_candidates, catalog_entities=None, **kwargs: [],
    )
    with TestClient(create_app(settings)) as automatic_client:
        admin_headers = {"X-Admin-Token": "test-admin-token"}
        automation_headers = {
            "X-Automation-Token": "test-automation-token-with-at-least-32-characters"
        }
        integrations = automatic_client.get(
            "/api/v2/admin/integrations",
            headers=admin_headers,
        ).json()
        assert integrations["automaticExtractionEnabled"] is True
        assert integrations["automaticExtractionMaxSnapshotsPerCycle"] == 2
        assert integrations["automaticExtractionMaxCandidatesPerSnapshot"] == 5
        assert integrations["automaticExtractionRetryMinutes"] == 360
        assert integrations["automaticRelationApprovalEnabled"] is False
        assert integrations["extractionPipelineVersion"] == EXTRACTION_PIPELINE_VERSION
        created = automatic_client.post(
            "/api/v2/admin/sources",
            headers=admin_headers,
            json={
                "id": "source-automatic-extraction",
                "url": "https://example.com/automatic-extraction",
                "title": "Automatic extraction source",
                "publisher": "Example",
            },
        )
        assert created.status_code == 201
        snapshot = automatic_client.post(
            "/api/v2/admin/sources/source-automatic-extraction/snapshots",
            headers=admin_headers,
            json={"content": "This source contains an explicit, verifiable product fact."},
        )
        assert snapshot.status_code == 200
        with automatic_client.app.state.database.session() as session:
            source = session.get(SourceRecord, "source-automatic-extraction")
            assert source is not None
            assert source.fetch_enabled is False
            session.add(
                AuditLogRecord(
                    actor="automation@ai-radar.local",
                    action="extraction.failed",
                    target_type="document_snapshot",
                    target_id=snapshot.json()["snapshotId"],
                    detail_json='{"pipelineVersion":"retired-pipeline"}',
                    created_at=datetime.now(UTC),
                )
            )
            session.commit()

        first = automatic_client.post(
            "/api/v2/automation/run-cycle",
            headers=automation_headers,
        )
        assert first.status_code == 200
        assert first.json()["result"]["extraction"] == {
            "configured": True,
            "enabled": True,
            "pipelineVersion": EXTRACTION_PIPELINE_VERSION,
            "planned": 1,
            "processed": 1,
            "candidatesCreated": 0,
            "duplicatesSkipped": 0,
            "relationsAutoApproved": 0,
            "newModelsAutoCreated": 0,
            "failed": 0,
            "reviewBacklog": 1,
            "dailySlotsRemaining": 9,
        }

        second = automatic_client.post(
            "/api/v2/automation/run-cycle",
            headers=automation_headers,
        )
        assert second.status_code == 200
        assert second.json()["result"]["extraction"]["planned"] == 0
        assert second.json()["result"]["extraction"]["processed"] == 0

        changed = automatic_client.post(
            "/api/v2/admin/sources/source-automatic-extraction/snapshots",
            headers=admin_headers,
            json={"content": "This revised source contains another explicit product fact."},
        )
        assert changed.status_code == 200

        def fail_extraction(*args, **kwargs):
            raise ExtractionUnavailableError("Provider is temporarily unavailable.")

        monkeypatch.setattr(StructuredExtractionService, "extract", fail_extraction)
        failed = automatic_client.post(
            "/api/v2/automation/run-cycle",
            headers=automation_headers,
        )
        assert failed.status_code == 200
        assert failed.json()["status"] == "partial"
        assert failed.json()["result"]["extraction"]["processed"] == 0
        assert failed.json()["result"]["extraction"]["failed"] == 1
        assert failed.json()["result"]["extraction"]["dailySlotsRemaining"] == 8
        retry_plan = automatic_client.get(
            "/api/v2/admin/extraction-plan",
            headers=admin_headers,
        ).json()
        assert any(item["snapshotId"] == changed.json()["snapshotId"] for item in retry_plan)
        cooling_down = automatic_client.post(
            "/api/v2/automation/run-cycle",
            headers=automation_headers,
        )
        assert cooling_down.status_code == 200
        assert cooling_down.json()["result"]["extraction"]["planned"] == 0


def test_production_automation_pauses_extraction_without_monetary_budget(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'unbudgeted-extraction.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=(),
        environment="production",
        automation_token="test-automation-token-with-at-least-32-characters",
        extraction_api_url="https://provider.example/v1/chat/completions",
        extraction_api_key="test-provider-key",
        extraction_model="test-structured-model",
        auto_extraction_max_snapshots_per_cycle=1,
    )
    with TestClient(create_app(settings)) as client:
        integrations = client.get(
            "/api/v2/admin/integrations", headers={"X-Admin-Token": settings.admin_token}
        ).json()
        assert integrations["extractionConfigured"] is True
        assert integrations["automaticExtractionEnabled"] is False
        response = client.post(
            "/api/v2/automation/run-cycle",
            headers={"X-Automation-Token": settings.automation_token},
        )
        assert response.is_success, response.text
        extraction = response.json()["result"]["extraction"]
        assert extraction["enabled"] is False
        assert extraction["pausedReason"] == "monetary-budget-not-configured"


def test_a_locked_extraction_budget_pauses_without_spending_daily_slots(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'locked-extraction.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=(),
        automation_token="test-automation-token-with-at-least-32-characters",
        environment="production",
        fetch_allowed_hosts=("example.com",),
        extraction_api_url="https://provider.example/v1/chat/completions",
        extraction_api_key="test-provider-key",
        extraction_model="test-structured-model",
        extraction_generation=GenerationConfig(
            endpoint="https://provider.example/v1/chat/completions",
            api_key="test-provider-key",
            model="test-structured-model",
            budget_id="locked-extraction-budget",
            month=datetime.now(UTC).strftime("%Y-%m"),
            currency="CNY",
            limit_units=1_000_000,
            input_rate=1_000_000,
            output_rate=2_000_000,
            max_calls=5,
            user_daily_calls=5,
            user_ids=("automation",),
            billable_input_tokens=65_000,
            billable_output_tokens=4_096,
        ),
        extraction_source_ids=("*",),
        auto_extraction_max_snapshots_per_cycle=1,
    )
    app = create_app(settings)
    services = app.state.services
    with TestClient(app) as client:
        with services.database.session() as session:
            session.add(
                ModelBudgetRecord(
                    id="locked-extraction-budget",
                    profile_sha256=services.extraction.budgeted_generator.budget.profile,
                    limit_units=1_000_000,
                    charged_units=0,
                    used_calls=1,
                    blocked=True,
                )
            )
            session.commit()
        response = client.post(
            "/api/v2/automation/run-cycle",
            headers={"X-Automation-Token": settings.automation_token},
        )
        assert response.is_success, response.text
        extraction = response.json()["result"]["extraction"]
        assert extraction["pausedReason"] == "monetary-budget-unavailable"
        assert extraction["budgetReason"] == "budget-locked"
        assert extraction["planned"] == 0
        with services.database.session() as session:
            reserved = session.scalar(
                select(func.count())
                .select_from(AuditLogRecord)
                .where(AuditLogRecord.action == "extraction.reserved")
            )
        assert reserved == 0


@pytest.mark.parametrize("budgeted", [False, True])
def test_scheduled_collection_publishes_only_reviewed_facts_and_respects_limits(tmp_path, budgeted):
    source_id = "qa-release-mercury"
    extraction_generation = (
        GenerationConfig(
            endpoint="https://provider.example/v1/messages",
            api_key="test-provider-key",
            model="test-structured-model",
            budget_id="test-scheduled-extraction",
            month=datetime.now(UTC).strftime("%Y-%m"),
            currency="CNY",
            limit_units=73_192,
            input_rate=1_000_000,
            output_rate=2_000_000,
            max_calls=2,
            user_daily_calls=2,
            user_ids=("automation",),
            protocol="anthropic-messages",
            billable_input_tokens=65_000,
            billable_output_tokens=4_096,
        )
        if budgeted
        else None
    )
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'scheduled-catalog.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=(),
        automation_token="test-automation-token-with-at-least-32-characters",
        environment="production" if budgeted else "test",
        fetch_allowed_hosts=("example.com",),
        extraction_api_url="https://provider.example/v1/chat/completions",
        extraction_api_key="test-provider-key",
        extraction_model="test-structured-model",
        extraction_require_json_schema=True,
        extraction_generation=extraction_generation,
        extraction_source_ids=(source_id,) if budgeted else (),
        auto_extraction_max_snapshots_per_cycle=1,
        auto_extraction_max_snapshots_per_day=2,
        auto_extraction_review_backlog_limit=2,
        auto_extraction_max_candidates_per_snapshot=1,
    )
    entity_id = "e-qa-release-mercury"
    source_url = "https://example.com/synthetic-release-mercury"
    sentence = "QA Mercury supports 37000 tokens in the context window."
    localized_name = {"zh": "QA Mercury", "en": "QA Mercury"}
    current_etag = '"initial"'
    provider_calls = []

    def fetch(request):
        assert str(request.url) == source_url
        headers = {"etag": current_etag, "content-type": "text/plain"}
        if request.headers.get("If-None-Match") == current_etag:
            return httpx.Response(304, headers=headers)
        return httpx.Response(200, text=f"{sentence}\nRevision {current_etag}", headers=headers)

    def extract(request):
        body = json.loads(request.content)
        assert sentence in body["messages"][0 if budgeted else 1]["content"]
        provider_calls.append(body)
        if len(provider_calls) > 1:
            return httpx.Response(422, json={"error": {"message": "Synthetic failure"}})
        fact = {
            "subject": "QA Mercury",
            "predicate": "context-window",
            "objectOrValue": "37000 tokens",
            "textZh": "QA Mercury 的上下文窗口支持 37000 tokens。",
            "textEn": sentence,
            "validFrom": None,
            "validTo": None,
        }
        if budgeted:
            return httpx.Response(
                200,
                json={
                    "id": "msg_scheduled_extraction",
                    "model": "test-structured-model",
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 100, "output_tokens": 85},
                    "content": [{"type": "text", "text": json.dumps({"facts": [fact]})}],
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": json.dumps({"facts": [fact]})},
                    }
                ]
            },
        )

    app = create_app(settings)
    services = app.state.services
    services.fetcher.resolver = lambda _: ("93.184.216.34",)
    services.fetcher.transport = httpx.MockTransport(fetch)
    if budgeted:
        services.extraction.budgeted_generator.transport = httpx.MockTransport(extract)
    else:
        services.extraction.transport = httpx.MockTransport(extract)
    admin = {"X-Admin-Token": settings.admin_token}
    automation = {"X-Automation-Token": settings.automation_token}
    with TestClient(app) as client:
        registered = client.post(
            "/api/v2/admin/entities",
            headers=admin,
            json={
                "id": entity_id,
                "type": "model",
                "slug": source_id,
                "name": localized_name,
                "summary": localized_name,
                "status": "preview",
                "tags": [],
                "lastUpdatedAt": "2026-11-20",
            },
        )
        assert registered.status_code == 201, registered.text
        created = client.post(
            "/api/v2/admin/sources",
            headers=admin,
            json={"id": source_id, "url": source_url, "title": "QA Mercury", "publisher": "QA"},
        )
        assert created.status_code == 201, created.text
        assert client.post(f"/api/v2/admin/sources/{source_id}/probe", headers=admin).is_success
        assert client.patch(
            f"/api/v2/admin/sources/{source_id}", headers=admin, json={"fetchEnabled": True}
        ).is_success
        if budgeted:
            assert client.post(
                "/api/v2/admin/sources",
                headers=admin,
                json={
                    "id": "other-source",
                    "url": "https://example.com/other-source",
                    "title": "Outside scope",
                    "publisher": "QA",
                },
            ).is_success
            assert client.post(
                "/api/v2/admin/sources/other-source/snapshots",
                headers=admin,
                json={"content": "This document is outside the approved model input."},
            ).is_success

        def cycle():
            with services.database.session() as session:
                source = session.get(SourceRecord, source_id)
                source.next_fetch_at = datetime.now(UTC)
                session.commit()
            response = client.post("/api/v2/automation/run-cycle", headers=automation)
            assert response.is_success, response.text
            return response.json()

        page = f"/api/v2/entity-pages/model/{source_id}"
        search = f"/api/v2/entities/{entity_id}/claims?q=37000"
        cached = client.get(page)
        assert cached.is_success
        first = cycle()["result"]
        assert first["ingestion"]["succeeded"] == 1
        assert first["extraction"]["candidatesCreated"] == 1
        assert first["extraction"]["dailySlotsRemaining"] == 1
        queue = client.get("/api/v2/admin/review-queue", headers=admin).json()
        candidate = next(row for row in queue if row["entityId"] == entity_id)
        assert candidate["status"] == "pending"
        assert client.get(search).json()["total"] == 0
        not_modified = client.get(page, headers={"If-None-Match": cached.headers["etag"]})
        assert not_modified.status_code == 304

        paused = cycle()["result"]
        assert paused["ingestion"]["unchanged"] == 1
        assert paused["extraction"]["pausedReason"] == "review-backlog"
        assert len(provider_calls) == 1

        approved = client.post(
            f"/api/v2/admin/review-queue/{candidate['id']}/approve",
            headers=admin,
            json={"expectedVersion": candidate["version"], "reason": "Verified exact QA fixture."},
        )
        assert approved.is_success, approved.text
        claim_id = candidate["claim"]["id"]
        revised = client.get(page, headers={"If-None-Match": cached.headers["etag"]})
        assert revised.status_code == 200 and revised.headers["etag"] != cached.headers["etag"]
        assert any(row["id"] == claim_id for row in revised.json()["claims"])
        assert client.get(search).json()["items"][0]["id"] == claim_id
        assert any(row["sourceExcerpt"] == sentence for row in revised.json()["evidence"])

        current_etag = '"updated"'
        failed = cycle()
        assert failed["status"] == "partial"
        assert failed["result"]["ingestion"]["succeeded"] == 1
        assert failed["result"]["extraction"]["failed"] == 1
        assert cycle()["result"]["extraction"]["pausedReason"] == "daily-limit"
        if budgeted:
            assert failed["result"]["extraction"]["pausedReason"] == "monetary-budget-unavailable"
            assert len(provider_calls) == 1
            with services.database.session() as session:
                allocations = session.scalars(
                    select(ModelCallRecord).where(ModelCallRecord.purpose == "extraction")
                ).all()
            assert len(allocations) == 1
            assert allocations[0].state == "validated"
            assert allocations[0].reserved_units == 73_192
            assert allocations[0].charged_units == 270
            assert (
                json.loads(allocations[0].receipt_json)["responseId"] == "msg_scheduled_extraction"
            )
        else:
            assert len(provider_calls) == 2


def test_relation_backfill_is_audited_and_stops_at_the_configured_total_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'relation-backfill.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=("http://localhost:3000",),
        automation_token="test-automation-token-with-at-least-32-characters",
        environment="test",
        jwt_secret="test-jwt-secret-that-is-long-enough-for-hs256",
        fetch_allowed_hosts=("example.com",),
        extraction_api_url="https://provider.example/v1/chat/completions",
        extraction_api_key="test-provider-key",
        extraction_model="test-structured-model",
        auto_extraction_max_snapshots_per_cycle=1,
        relation_backfill_batch_id="test-core-relations-01",
        relation_backfill_max_snapshots=1,
    )
    extraction_calls: list[str] = []

    def record_extraction(
        self,
        source,
        snapshot,
        max_candidates,
        catalog_entities=None,
        **kwargs,
    ):
        extraction_calls.append(snapshot.id)
        return []

    monkeypatch.setattr(StructuredExtractionService, "extract", record_extraction)
    with TestClient(create_app(settings)) as automatic_client:
        admin_headers = {"X-Admin-Token": "test-admin-token"}
        automation_headers = {
            "X-Automation-Token": "test-automation-token-with-at-least-32-characters"
        }
        regular = automatic_client.post(
            "/api/v2/admin/sources",
            headers=admin_headers,
            json={
                "id": "source-regular-automatic",
                "url": "https://example.com/regular-automatic",
                "title": "Regular automatic extraction source",
                "publisher": "Example",
            },
        )
        assert regular.status_code == 201
        regular_snapshot = automatic_client.post(
            "/api/v2/admin/sources/source-regular-automatic/snapshots",
            headers=admin_headers,
            json={"content": "A regular automatic extraction document."},
        )
        assert regular_snapshot.status_code == 200
        with automatic_client.app.state.database.session() as session:
            regular_source = session.get(SourceRecord, "source-regular-automatic")
            assert regular_source is not None
            regular_source.fetch_enabled = True
            regular_source.next_fetch_at = datetime.now(UTC) + timedelta(days=1)
            session.commit()
        created = automatic_client.post(
            "/api/v2/admin/sources",
            headers=admin_headers,
            json={
                "id": "source-relation-backfill",
                "url": "https://example.com/claude-code-relations",
                "title": "Claude Code official relations",
                "publisher": "Example",
            },
        )
        assert created.status_code == 201
        snapshot = automatic_client.post(
            "/api/v2/admin/sources/source-relation-backfill/snapshots",
            headers=admin_headers,
            json={"content": "Claude Code uses the Model Context Protocol."},
        )
        assert snapshot.status_code == 200
        snapshot_id = snapshot.json()["snapshotId"]
        with automatic_client.app.state.database.session() as session:
            source = session.get(SourceRecord, "source-relation-backfill")
            assert source is not None
            assert source.fetch_enabled is False
            source.fetch_url = "https://mirror.example.net/claude-code-relations"
            source.auto_paused_at = datetime.now(UTC)
            source.next_fetch_at = datetime.now(UTC) + timedelta(days=1)
            for relation_id in (
                "r-landscape-claude-code-codex",
                "r-landscape-claude-code-devin",
                "r-landscape-claude-code-gemini-cli",
            ):
                relation = session.get(KnowledgeRelationRecord, relation_id)
                assert relation is not None
                session.delete(relation)
            session.add(
                AuditLogRecord(
                    actor="automation@ai-radar.local",
                    action="extraction.run",
                    target_type="document_snapshot",
                    target_id=snapshot_id,
                    detail_json=json.dumps(
                        {
                            "pipelineVersion": "2026-08-symmetric-relation-dedup-v7",
                            "sourceId": source.id,
                        }
                    ),
                    created_at=datetime.now(UTC),
                )
            )
            session.commit()

        before = automatic_client.get("/api/v2/public/relation-backfill-status")
        assert before.status_code == 200
        assert before.json()["status"] == "waiting"
        assert before.json()["attempts"] == 0
        assert before.json()["eligibleSnapshots"] == 1

        first = automatic_client.post(
            "/api/v2/automation/run-cycle",
            headers=automation_headers,
        )
        assert first.status_code == 200
        first_summary = first.json()["result"]["extraction"]
        assert first_summary["planned"] == 1
        assert first_summary["processed"] == 1
        assert first_summary["relationBackfillBatchId"] == "test-core-relations-01"
        assert first_summary["relationBackfillAttemptsRemaining"] == 0
        assert extraction_calls == [snapshot_id]
        source_after = automatic_client.get(
            "/api/v2/admin/sources",
            headers=admin_headers,
        ).json()
        backfill_source = next(
            item for item in source_after if item["id"] == "source-relation-backfill"
        )
        assert backfill_source["fetchEnabled"] is False
        assert backfill_source["healthState"] == "paused"

        public_status = automatic_client.get("/api/v2/public/relation-backfill-status")
        assert public_status.status_code == 200
        assert public_status.json() == {
            "configured": True,
            "status": "complete",
            "batchId": "test-core-relations-01",
            "budget": 1,
            "attempts": 1,
            "succeeded": 1,
            "failed": 0,
            "candidatesCreated": 0,
            "duplicatesSkipped": 0,
            "relationsAutoApproved": 0,
            "attemptsRemaining": 0,
            "eligibleSnapshots": 0,
            "relationDeficit": before.json()["relationDeficit"],
            "coreEntitiesBelowRequirement": before.json()["coreEntitiesBelowRequirement"],
        }

        second = automatic_client.post(
            "/api/v2/automation/run-cycle",
            headers=automation_headers,
        )
        assert second.status_code == 200
        second_summary = second.json()["result"]["extraction"]
        assert second_summary["planned"] == 1
        assert second_summary["processed"] == 1
        assert second_summary["relationBackfillAttemptsRemaining"] == 0
        assert extraction_calls == [snapshot_id, regular_snapshot.json()["snapshotId"]]

        with automatic_client.app.state.database.session() as session:
            batch_rows = [
                row
                for row in session.scalars(
                    select(AuditLogRecord).where(
                        AuditLogRecord.target_id == snapshot_id,
                        AuditLogRecord.action == "extraction.run",
                    )
                ).all()
                if json.loads(row.detail_json).get("relationBackfillBatchId")
                == "test-core-relations-01"
            ]
            assert len(batch_rows) == 1


def test_automation_extraction_failure_does_not_block_the_next_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'isolated-extraction.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=("http://localhost:3000",),
        automation_token="test-automation-token-with-at-least-32-characters",
        environment="test",
        jwt_secret="test-jwt-secret-that-is-long-enough-for-hs256",
        fetch_allowed_hosts=("example.com",),
        extraction_api_url="https://provider.example/v1/chat/completions",
        extraction_api_key="test-provider-key",
        extraction_model="test-structured-model",
        auto_extraction_max_snapshots_per_cycle=3,
    )
    extraction_calls: list[str] = []

    def extract_with_first_failure(
        self,
        source,
        snapshot,
        max_candidates,
        catalog_entities=None,
        **kwargs,
    ):
        extraction_calls.append(source.id)
        if len(extraction_calls) == 1:
            raise ExtractionUnavailableError("The first source is temporarily unavailable.")
        return []

    monkeypatch.setattr(StructuredExtractionService, "extract", extract_with_first_failure)
    with TestClient(create_app(settings)) as automatic_client:
        admin_headers = {"X-Admin-Token": "test-admin-token"}
        for suffix in ("one", "two", "three"):
            source_id = f"source-isolated-{suffix}"
            created = automatic_client.post(
                "/api/v2/admin/sources",
                headers=admin_headers,
                json={
                    "id": source_id,
                    "url": f"https://example.com/isolated-{suffix}",
                    "title": f"Isolated extraction source {suffix}",
                    "publisher": "Example",
                },
            )
            assert created.status_code == 201
            snapshot = automatic_client.post(
                f"/api/v2/admin/sources/{source_id}/snapshots",
                headers=admin_headers,
                json={"content": f"Explicit source fact for {suffix}."},
            )
            assert snapshot.status_code == 200
            with automatic_client.app.state.database.session() as session:
                source = session.get(SourceRecord, source_id)
                assert source is not None
                source.fetch_enabled = True
                source.next_fetch_at = datetime.now(UTC) + timedelta(days=1)
                session.commit()

        response = automatic_client.post(
            "/api/v2/automation/run-cycle",
            headers={"X-Automation-Token": "test-automation-token-with-at-least-32-characters"},
        )
        assert response.status_code == 200
        extraction = response.json()["result"]["extraction"]
        assert extraction["planned"] == 3
        assert extraction["processed"] == 2
        assert extraction["failed"] == 1
        assert len(extraction_calls) == 3
        assert extraction["errors"][0]["sourceTitle"].startswith("Isolated extraction source")
        assert datetime.fromisoformat(extraction["errors"][0]["retryAt"]) > datetime.now(UTC)


def test_automation_only_auto_approves_strictly_grounded_low_ambiguity_relations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'grounded-relations.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=("http://localhost:3000",),
        automation_token="test-automation-token-with-at-least-32-characters",
        environment="test",
        jwt_secret="test-jwt-secret-that-is-long-enough-for-hs256",
        fetch_allowed_hosts=("example.com",),
        extraction_api_url="https://provider.example/v1/chat/completions",
        extraction_api_key="test-provider-key",
        extraction_model="test-structured-model",
        auto_extraction_max_snapshots_per_cycle=1,
        auto_approve_grounded_relations=True,
    )

    def candidate(candidate_id: str, predicate: str, value: str) -> CandidateCreate:
        return CandidateCreate.model_validate(
            {
                "id": candidate_id,
                "claim": {
                    "id": f"claim-{candidate_id}",
                    "text": {
                        "zh": f"GPT 系列的关系为 {predicate} {value}。",
                        "en": f"GPT family has relation {predicate} {value}.",
                    },
                    "confidence": "unverified",
                    "sourceIds": [f"evidence-{candidate_id}"],
                    "updatedAt": "2026-08-13",
                    "subject": "GPT family",
                    "predicate": predicate,
                    "objectOrValue": value,
                },
                "evidence": [
                    {
                        "id": f"evidence-{candidate_id}",
                        "title": {"zh": "官方关系说明", "en": "Official relation note"},
                        "url": "https://example.com/grounded-relations",
                        "publisher": "Example",
                        "publishedAt": "2026-08-13",
                        "collectedAt": "2026-08-13",
                        "type": "official",
                    }
                ],
            }
        )

    with TestClient(create_app(settings)) as automatic_client:
        admin_headers = {"X-Admin-Token": "test-admin-token"}
        automation_headers = {
            "X-Automation-Token": "test-automation-token-with-at-least-32-characters"
        }
        source = automatic_client.post(
            "/api/v2/admin/sources",
            headers=admin_headers,
            json={
                "id": "source-grounded-relations",
                "url": "https://example.com/grounded-relations",
                "title": "Grounded relations",
                "publisher": "Example",
            },
        )
        assert source.status_code == 201
        first_snapshot = automatic_client.post(
            "/api/v2/admin/sources/source-grounded-relations/snapshots",
            headers=admin_headers,
            json={"content": "GPT family uses MCP according to this official record."},
        )
        assert first_snapshot.status_code == 200
        with automatic_client.app.state.database.session() as session:
            row = session.get(SourceRecord, "source-grounded-relations")
            assert row is not None
            row.fetch_enabled = True
            row.next_fetch_at = datetime.now(UTC) + timedelta(days=1)
            session.commit()
        monkeypatch.setattr(
            StructuredExtractionService,
            "extract",
            lambda *args, **kwargs: [candidate("review-grounded-relation", "uses", "MCP")],
        )

        approved = automatic_client.post(
            "/api/v2/automation/run-cycle",
            headers=automation_headers,
        )
        assert approved.status_code == 200
        assert approved.json()["result"]["extraction"]["relationsAutoApproved"] == 1
        queue = automatic_client.get(
            "/api/v2/admin/review-queue",
            headers=admin_headers,
        ).json()
        grounded = next(item for item in queue if item["id"] == "review-grounded-relation")
        assert grounded["status"] == "approved"
        assert grounded["reviewMethod"] == "automation"
        assert grounded["reviewReason"].startswith("自动批准")
        publications = automatic_client.get(
            "/api/v2/admin/publication-history",
            headers=admin_headers,
        ).json()
        assert publications[0]["actor"] == "automation@ai-radar.local"
        snapshot = automatic_client.get("/api/snapshot").json()
        automatic_evidence = next(
            evidence
            for evidence in snapshot["evidence"]
            if evidence["id"] == "evidence-review-grounded-relation"
        )
        assert automatic_evidence["verifiedAt"] is None

        verified = automatic_client.post(
            "/api/v2/admin/review-queue/batch-verify-automation",
            headers=admin_headers,
            json={
                "items": [
                    {
                        "id": grounded["id"],
                        "expectedVersion": grounded["version"],
                        "reason": "人工复核：已对照官方证据确认关系表述一致。",
                    }
                ]
            },
        )
        assert verified.status_code == 200
        assert verified.json()[0]["reviewMethod"] == "human"
        assert verified.json()[0]["version"] == grounded["version"] + 1
        verified_snapshot = automatic_client.get("/api/snapshot").json()
        verified_evidence = next(
            evidence
            for evidence in verified_snapshot["evidence"]
            if evidence["id"] == "evidence-review-grounded-relation"
        )
        assert verified_evidence["verifiedAt"] is not None
        repeated = automatic_client.post(
            "/api/v2/admin/review-queue/batch-verify-automation",
            headers=admin_headers,
            json={
                "items": [
                    {
                        "id": grounded["id"],
                        "expectedVersion": grounded["version"],
                        "reason": "再次确认不应覆盖首次人工复核。",
                    }
                ]
            },
        )
        assert repeated.status_code == 200
        assert repeated.json()[0]["reviewMethod"] == "human"
        assert repeated.json()[0]["version"] == grounded["version"] + 1

        second_snapshot = automatic_client.post(
            "/api/v2/admin/sources/source-grounded-relations/snapshots",
            headers=admin_headers,
            json={"content": "GPT family and Anthropic are both mentioned in this record."},
        )
        assert second_snapshot.status_code == 200
        monkeypatch.setattr(
            StructuredExtractionService,
            "extract",
            lambda *args, **kwargs: [
                candidate("review-unanchored-relation", "developed-by", "Anthropic")
            ],
        )
        pending = automatic_client.post(
            "/api/v2/automation/run-cycle",
            headers=automation_headers,
        )
        assert pending.status_code == 200
        assert pending.json()["result"]["extraction"]["relationsAutoApproved"] == 0
        queue = automatic_client.get(
            "/api/v2/admin/review-queue",
            headers=admin_headers,
        ).json()
        unanchored = next(item for item in queue if item["id"] == "review-unanchored-relation")
        assert unanchored["status"] == "pending"

        merged_snapshot = automatic_client.post(
            "/api/v2/admin/sources/source-grounded-relations/snapshots",
            headers=admin_headers,
            json={"content": "GPT family and Anthropic are repeated with additional evidence."},
        )
        assert merged_snapshot.status_code == 200
        monkeypatch.setattr(
            StructuredExtractionService,
            "extract",
            lambda *args, **kwargs: [
                candidate("review-merged-evidence", "developed-by", "Anthropic")
            ],
        )
        merged = automatic_client.post(
            "/api/v2/automation/run-cycle",
            headers=automation_headers,
        )
        assert merged.status_code == 200
        merged_extraction = merged.json()["result"]["extraction"]
        assert merged_extraction["candidatesCreated"] == 0
        assert merged_extraction["duplicatesSkipped"] == 1
        queue = automatic_client.get(
            "/api/v2/admin/review-queue",
            headers=admin_headers,
        ).json()
        merged_candidate = next(
            item for item in queue if item["id"] == "review-unanchored-relation"
        )
        assert len(merged_candidate["evidenceIds"]) == 2
        assert merged_candidate["version"] == 2
        assert all(item["id"] != "review-merged-evidence" for item in queue)

        duplicate_snapshot = automatic_client.post(
            "/api/v2/admin/sources/source-grounded-relations/snapshots",
            headers=admin_headers,
            json={
                "content": "GPT family is developed-by OpenAI according to this repeated record."
            },
        )
        assert duplicate_snapshot.status_code == 200
        monkeypatch.setattr(
            StructuredExtractionService,
            "extract",
            lambda *args, **kwargs: [
                candidate("review-duplicate-relation", "developed-by", "OpenAI")
            ],
        )
        duplicate = automatic_client.post(
            "/api/v2/automation/run-cycle",
            headers=automation_headers,
        )
        assert duplicate.status_code == 200
        extraction = duplicate.json()["result"]["extraction"]
        assert extraction["candidatesCreated"] == 0
        assert extraction["duplicatesSkipped"] == 1
        queue = automatic_client.get(
            "/api/v2/admin/review-queue",
            headers=admin_headers,
        ).json()
        assert all(item["id"] != "review-duplicate-relation" for item in queue)


def test_public_snapshot_is_live_and_hides_unreviewed_claims(client: TestClient):
    response = client.get("/api/snapshot")
    assert response.status_code == 200
    payload = response.json()
    assert payload["meta"]["mode"] == "demo"
    assert payload["meta"]["freshness"] == "cached"
    assert "演示种子" in payload["meta"]["message"]["zh"]
    assert payload["reviewCandidates"] == []
    assert payload["syncRuns"] == []
    assert "c-gpt5-1m" not in {claim["id"] for claim in payload["claims"]}
    assert payload["changes"]
    assert all(
        change["id"].startswith(("change-release-", "change-event-"))
        for change in payload["changes"]
    )


def test_changes_project_only_current_approved_dated_claims_with_anchored_evidence(
    client: TestClient,
):
    def add_review(
        suffix: str,
        *,
        status: str = "approved",
        lifecycle: str = "current",
        fact_date: str | None = "2026-08-20",
        observed_at: str | None = None,
        predicate: str = "release",
        excerpt: str = "Official release notes confirm the update.",
        entity_id: str = "e-gpt",
        url: str | None = None,
    ) -> None:
        claim_id = f"claim-change-{suffix}"
        evidence_id = f"evidence-change-{suffix}"
        claim = {
            "id": claim_id,
            "entityId": entity_id,
            "text": {"zh": f"审核事实 {suffix}", "en": f"Reviewed fact {suffix}"},
            "confidence": "verified",
            "sourceIds": [evidence_id],
            "updatedAt": "2026-09-01",
            "validFrom": fact_date,
            "observedAt": observed_at,
            "predicate": predicate,
        }
        evidence = {
            "id": evidence_id,
            "title": {"zh": "官方说明", "en": "Official notes"},
            "url": url or f"https://example.com/{suffix}",
            "publisher": "Example",
            "publishedAt": "2026-08-20",
            "collectedAt": "2026-08-21",
            "type": "official",
            "sourceExcerpt": excerpt,
        }
        with client.app.state.database.session() as session:
            session.add(
                ReviewJobRecord(
                    id=f"review-change-{suffix}",
                    entity_id=entity_id,
                    claim_id=claim_id,
                    claim_json=json.dumps(claim, ensure_ascii=False),
                    evidence_ids_json=json.dumps([evidence_id]),
                    evidence_json=json.dumps([evidence], ensure_ascii=False),
                    conflict_ids_json="[]",
                    status=status,
                    lifecycle_status=lifecycle,
                    created_at=datetime.now(UTC),
                    reviewed_at=datetime.now(UTC) if status == "approved" else None,
                    reviewed_by="reviewer@example.com" if status == "approved" else None,
                    version=1,
                )
            )
            session.commit()

    add_review("valid")
    add_review("observed", fact_date=None, observed_at="2026-08-21T12:00:00Z")
    add_review("static", predicate="supports")
    add_review("status-note", predicate="official-release-status")
    add_review("pending", status="pending")
    add_review("historical", lifecycle="superseded")
    add_review("undated", fact_date=None)
    add_review("unanchored", excerpt="")
    add_review("unknown-entity", entity_id="e-missing")
    add_review("bad-url", url="https://[invalid")
    add_review("future", fact_date="2099-01-01")
    add_review("blocked-catalog-release", status="pending", entity_id="e-gpt-61-sol")

    payload = client.get("/api/v2/snapshot").json()
    assert [
        change for change in payload["changes"] if change["id"].startswith("change-claim-")
    ] == [
        {
            "id": "change-claim-claim-change-valid",
            "detail": {
                "description": {"zh": "审核事实 valid", "en": "Reviewed fact valid"},
                "before": {
                    "zh": "来源未说明变化前的状态。",
                    "en": "The source does not state the prior state.",
                },
                "after": {"zh": "审核事实 valid", "en": "Reviewed fact valid"},
                "affected": {"zh": "GPT 系列 的使用者", "en": "Users of GPT family"},
                "action": {
                    "zh": "发布说明以官方来源为准；接入前核对可用地区、价格和配额。",
                    "en": "Confirm region, pricing and quotas in the official source before adopting.",
                },
            },
            "entityId": "e-gpt",
            "date": "2026-08-20",
            "summary": {"zh": "审核事实 valid", "en": "Reviewed fact valid"},
            "kind": "new",
            "confidence": "verified",
            "sourceIds": ["evidence-change-valid"],
        },
    ]
    assert any(item["id"] == "evidence-change-valid" for item in payload["evidence"])
    assert all(change["entityId"] != "e-gpt-61-sol" for change in payload["changes"])
    # The same approved fact also appears on the entity timeline.
    timeline = payload["timeline"]["e-gpt"]
    projected = [item for item in timeline if item["id"] == "t-change-claim-claim-change-valid"]
    assert len(projected) == 1
    assert projected[0]["date"] == "2026-08-20"
    assert projected[0]["confidence"] == "verified"
    assert projected[0]["sourceIds"] == ["evidence-change-valid"]
    assert not any(item["id"] == "t-change-claim-claim-change-undated" for item in timeline)


def test_live_mode_fails_closed_until_data_quality_is_ready(tmp_path: Path):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'live-gate.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=("https://radar.example",),
        environment="production",
        data_mode="live",
        jwt_secret="test-jwt-secret-that-is-long-enough-for-hs256",
    )
    with TestClient(create_app(settings)) as live_client:
        assert live_client.get("/health").status_code == 200
        ready = live_client.get("/ready")
        assert ready.status_code == 503
        assert ready.json()["detail"] == "Live data quality gate is not satisfied."
        assert live_client.head("/ready").status_code == 503
        snapshot = live_client.get("/api/v2/snapshot")
        assert snapshot.status_code == 503
        assert snapshot.json()["detail"] == "Live data quality gate is not satisfied."

        quality = live_client.get(
            "/api/v2/admin/data-quality",
            headers={"X-Admin-Token": "test-admin-token"},
        )
        assert quality.status_code == 200
        assert quality.json()["liveReady"] is False
        assert quality.json()["issues"]


def test_entity_and_graph_reads_use_the_same_snapshot(client: TestClient):
    entity = client.get("/api/v2/entities/model/gpt")
    assert entity.status_code == 200
    assert entity.json()["id"] == "e-gpt"

    query = client.post(
        "/api/v2/graph/query",
        json={"entityTypes": ["model"], "confidences": ["verified"]},
    )
    assert query.status_code == 200
    assert all(node["type"] == "model" for node in query.json()["nodes"])
    assert query.json()["edges"]
    assert all(edge["confidence"] == "verified" for edge in query.json()["edges"])

    neighbors = client.get("/api/v2/entities/e-gpt/neighbors")
    assert neighbors.status_code == 200
    assert len(neighbors.json()["nodes"]) > 1
    assert neighbors.json()["edges"]


def test_non_model_entities_expose_editorial_knowledge_articles(client: TestClient):
    entity = client.get("/api/v2/entities/framework/mcp")
    assert entity.status_code == 200
    knowledge = entity.json()["knowledge"]
    assert len(knowledge["introduction"]) >= 2
    assert len(knowledge["keyPoints"]) >= 3
    assert len(knowledge["useCases"]) >= 3
    assert len(knowledge["limitations"]) >= 2
    assert knowledge["officialUrl"].startswith("https://")
    assert all(point["sourceIds"] for point in knowledge["keyPoints"])


def test_model_families_expose_editorial_guides(client: TestClient):
    families = client.get("/api/v2/model-families")
    assert families.status_code == 200
    assert {family["id"] for family in families.json()} == {
        "e-gpt",
        "e-claude",
        "e-gemini",
        "e-deepseek",
        "e-qwen",
        "e-kimi",
        "e-glm",
        "e-hunyuan",
        "e-doubao",
        "e-ernie",
        "e-grok",
        "e-minimax",
        "e-mistral",
    }

    for family in families.json():
        entity = client.get(f"/api/v2/entities/model/{family['slug']}")
        assert entity.status_code == 200
        knowledge = entity.json()["knowledge"]
        assert knowledge["introduction"]
        assert all(
            paragraph["zh"].strip() and paragraph["en"].strip()
            for paragraph in knowledge["introduction"]
        )
        assert len(knowledge["keyPoints"]) >= 3
        # Catalog guides deliberately keep two distinct adoption paths concise.
        assert len(knowledge["useCases"]) >= 2
        assert len(knowledge["limitations"]) >= 2
        for use_case in knowledge["useCases"]:
            assert all(
                use_case[field][language].strip()
                for field in ("title", "description")
                for language in ("zh", "en")
            )
        assert knowledge["officialUrl"].startswith("https://")
        assert any(point.get("sourceIds") for point in knowledge["keyPoints"])


def test_model_family_version_catalog_and_comparison(client: TestClient):
    families = client.get("/api/v2/model-families")
    assert families.status_code == 200
    family_ids = {item["id"] for item in families.json()}
    assert {"e-gpt", "e-claude", "e-gemini", "e-deepseek", "e-qwen"} <= family_ids
    assert all(item.get("familyId") is None for item in families.json())

    versions = client.get("/api/v2/model-families/e-qwen/versions")
    assert versions.status_code == 200
    qwen_by_id = {item["id"]: item for item in versions.json()}
    assert {
        "e-qwen-25-max",
        "e-qwen-3-max",
        "e-qwen-3-8-max",
        "e-qwen-38-flash",
        "e-qwen-coder-plus",
    } <= set(qwen_by_id)
    assert all(item["familyId"] == "e-qwen" for item in versions.json())
    assert qwen_by_id["e-qwen-3-max"]["specs"]["contextWindow"] == "256K tokens"
    release = qwen_by_id["e-qwen-3-8-max"]["release"]
    assert release["generation"] == "Qwen 3.8"
    assert release["variant"] == "Max"
    assert release["releaseId"] == "qwen3.8-max-0902"
    assert release["stage"] == "stable"
    assert release["lastVerifiedAt"] == "2026-10-01"
    assert "qwen3.8-max" in release["apiModelIds"]
    assert any(channel["type"] == "official-api" for channel in release["accessChannels"])

    gemini_versions = client.get("/api/v2/model-families/e-gemini/versions")
    assert gemini_versions.status_code == 200
    gemini_lines = {
        item["id"]: item.get("release", {}).get("productLine", {}).get("id")
        for item in gemini_versions.json()
    }
    assert {
        "e-gemini-15-pro",
        "e-gemini-25-pro",
        "e-gemini-3-1-pro",
        "e-gemini-20-flash",
        "e-gemini-25-flash",
        "e-gemini-35-flash",
        "e-gemini-36-flash",
        "e-gemini-37-flash",
        "e-gemini-3-8-flash",
        "e-gemini-20-flash-lite",
        "e-gemini-25-flash-lite",
        "e-gemini-31-flash-lite",
        "e-gemini-3-5-flash-lite",
        "e-gemini-4-pending",
        "e-gemini-38-live",
        "e-gemini-38-flash-tts",
        "e-gemini-35-transcribe",
        "e-gemini-31-flash-image",
        "e-gemini-omni-flash",
        "e-gemini-deep-research",
        "e-gemini-embedding-2",
        "e-gemini-robotics-er-2",
    } <= set(gemini_lines)
    line_counts = {
        line: list(gemini_lines.values()).count(line) for line in set(gemini_lines.values())
    }
    assert line_counts == {
        "gemini-4": 4,
        "gemini-pro": 9,
        "gemini-flash": 9,
        "gemini-flash-lite": 5,
        "gemini-live": 8,
        "gemini-tts": 5,
        "gemini-transcribe": 1,
        "gemini-image": 8,
        "gemini-video": 1,
        "gemini-deep-research": 2,
        "gemini-embedding": 2,
        "gemini-robotics-er": 3,
    }
    assert all(gemini_lines.values())
    gemini_by_id = {item["id"]: item for item in gemini_versions.json()}
    assert gemini_by_id["e-gemini-15-pro"]["status"] == "deprecated"
    assert gemini_by_id["e-gemini-15-pro"]["release"]["stage"] == "retired"
    assert gemini_by_id["e-gemini-20-flash"]["release"]["stage"] == "retired"
    assert gemini_by_id["e-gemini-20-flash-lite"]["release"]["stage"] == "retired"
    assert gemini_by_id["e-gemini-31-flash-lite"]["release"]["stage"] == "stable"
    assert gemini_by_id["e-gemini-25-flash"]["status"] == "active"
    assert gemini_by_id["e-gemini-25-flash-lite"]["status"] == "active"
    assert gemini_by_id["e-gemini-4-pending"]["release"]["stage"] == "stable"
    assert gemini_by_id["e-gemini-4-pending"]["release"]["apiModelIds"] == ["gemini-4-argon"]
    assert gemini_by_id["e-gemini-4-carbon"]["release"]["apiModelIds"] == ["gemini-4-carbon"]
    assert len({item["slug"] for item in gemini_versions.json()}) == 57
    assert {
        item["release"]["apiModelIds"][0]
        for item in gemini_versions.json()
        if item["release"]["productLine"]["id"] == "gemini-4"
    } == {"gemini-4-argon", "gemini-4-carbon", "gemini-4-hydrogen", "gemini-4-neon"}
    gemini_timeline = client.get("/api/v2/entities/e-gemini/timeline")
    assert gemini_timeline.status_code == 200
    assert {
        "t-gemini-family-3-1-pro",
        "t-gemini-family-3-5-flash-lite",
        "t-gemini-family-3-8-flash",
    } <= {item["id"] for item in gemini_timeline.json()}

    kimi_versions = client.get("/api/v2/model-families/e-kimi/versions")
    assert kimi_versions.status_code == 200
    assert {"e-kimi-k26", "e-kimi-k3", "e-kimi-k27-code", "e-kimi-k27-code-highspeed"} <= {
        item["id"] for item in kimi_versions.json()
    }

    ernie_versions = client.get("/api/v2/model-families/e-ernie/versions")
    assert ernie_versions.status_code == 200
    assert {"e-ernie-45", "e-ernie-50", "e-ernie-51", "e-ernie-x11", "e-ernie-turbo-text"} <= {
        item["id"] for item in ernie_versions.json()
    }

    comparison = client.post(
        "/api/v2/model-versions/compare",
        json={"versionIds": ["e-gpt-5", "e-gemini-25-pro", "e-qwen-3-max"]},
    )
    assert comparison.status_code == 200
    assert [item["id"] for item in comparison.json()] == [
        "e-gpt-5",
        "e-gemini-25-pro",
        "e-qwen-3-max",
    ]
    assert all(item["familyId"] for item in comparison.json())

    assert client.get("/api/v2/model-families/missing/versions").status_code == 404
    duplicate = client.post(
        "/api/v2/model-versions/compare",
        json={"versionIds": ["e-gpt-5", "e-gpt-5"]},
    )
    assert duplicate.status_code == 422


def test_admin_can_extend_persistent_catalog_without_frontend_changes(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    assert client.post("/api/v2/admin/entities", json={}, headers={}).status_code == 401

    family = client.get("/api/v2/entities/model/gpt").json()
    family.update(
        {
            "id": "e-test-series",
            "slug": "test-series",
            "name": {"zh": "测试模型系列", "en": "Test Model Series"},
            "summary": {"zh": "用于验证目录持久化。", "en": "Catalog persistence fixture."},
            "vendor": "Test Vendor",
            "latestVersion": "Test Model v1",
            "lastUpdatedAt": "2026-07-29",
        }
    )
    created_family = client.post(
        "/api/v2/admin/entities",
        headers=headers,
        json=family,
    )
    assert created_family.status_code == 201

    version = client.get("/api/v2/model-families/e-gpt/versions").json()[0]
    version.update(
        {
            "id": "e-test-v1",
            "slug": "test-v1",
            "name": {"zh": "测试模型 v1", "en": "Test Model v1"},
            "summary": {"zh": "首个具体版本。", "en": "First concrete release."},
            "vendor": "Test Vendor",
            "familyId": "e-test-series",
            "latestVersion": None,
            "firstReleasedAt": "2026-07-01",
            "lastUpdatedAt": "2026-07-29",
        }
    )
    created_version = client.post(
        "/api/v2/admin/entities",
        headers=headers,
        json=version,
    )
    assert created_version.status_code == 201

    event = {
        "id": "timeline-test-v1-launch",
        "date": "2026-07-01",
        "title": {"zh": "测试模型 v1 发布", "en": "Test Model v1 launched"},
        "summary": {"zh": "验证新增版本的时间线。", "en": "Verifies an extensible timeline."},
        "kind": "release",
        "sourceIds": ["s-openai-gpt5"],
        "confidence": "verified",
    }
    timeline = client.post(
        "/api/v2/admin/entities/e-test-series/timeline",
        headers=headers,
        json=event,
    )
    assert timeline.status_code == 201

    relation = {
        "id": "edge-test-v1-family",
        "fromId": "e-test-v1",
        "toId": "e-test-series",
        "kind": "part-of",
        "label": {"zh": "属于系列", "en": "Part of family"},
        "confidence": "verified",
        "sourceIds": ["s-openai-gpt5"],
        "validFrom": "2026-07-01",
        "validTo": None,
    }
    created_relation = client.post(
        "/api/v2/admin/relations",
        headers=headers,
        json=relation,
    )
    assert created_relation.status_code == 201

    versions = client.get("/api/v2/model-families/e-test-series/versions")
    assert versions.status_code == 200
    assert [item["id"] for item in versions.json()] == ["e-test-v1"]
    assert client.get("/api/v2/entities/model/test-series").status_code == 200
    assert client.get("/api/v2/entities/e-test-series/timeline").json() == [
        {**event, "dateKind": None, "releaseEntityId": None, "changeKind": None, "detail": None}
    ]
    neighbors = client.get("/api/v2/entities/e-test-series/neighbors").json()
    assert any(item["id"] == "edge-test-v1-family" for item in neighbors["edges"])

    audit_log = client.get("/api/v2/admin/audit-log", headers=headers).json()
    actions = {item["action"] for item in audit_log}
    assert {
        "catalog.entity.upsert",
        "catalog.timeline.upsert",
        "catalog.relation.upsert",
    } <= actions

    invalid_version = dict(version, id="e-orphan-version", slug="orphan-version")
    invalid_version["familyId"] = "e-missing-family"
    rejected = client.post(
        "/api/v2/admin/entities",
        headers=headers,
        json=invalid_version,
    )
    assert rejected.status_code == 422


def test_admin_queue_requires_token(client: TestClient):
    assert client.get("/api/v2/admin/review-queue").status_code == 401
    assert (
        client.get(
            "/api/v2/admin/review-queue",
            headers={"X-Admin-Token": "wrong"},
        ).status_code
        == 401
    )


def test_admin_integration_status_never_exposes_secrets(client: TestClient):
    response = client.get(
        "/api/v2/admin/integrations",
        headers={"X-Admin-Token": "test-admin-token"},
    )
    assert response.status_code == 200
    payload = response.json()
    registered_sources = payload.pop("registeredSources")
    public_evidence = client.get("/api/v2/snapshot").json()["evidence"]
    # Fetch registrations are deduplicated by canonical URL, while evidence
    # records can cite the same official document for multiple reviewed facts.
    assert registered_sources >= len({item["url"].rstrip("/") for item in public_evidence})
    assert payload == {
        "extractionConfigured": False,
        "extractionPipelineVersion": EXTRACTION_PIPELINE_VERSION,
        "extractionEndpointHost": None,
        "extractionModel": None,
        "extractionReasoningEffort": None,
        "extractionMaxCompletionTokens": None,
        "automaticExtractionEnabled": False,
        "automaticExtractionMaxSnapshotsPerCycle": 0,
        "automaticExtractionMaxCandidatesPerSnapshot": 5,
        "automaticExtractionRetryMinutes": 360,
        "automaticRelationApprovalEnabled": False,
        "retrievalMode": "lexical",
        "embeddingConfigured": False,
        "embeddingProvider": "none",
        "embeddingModel": None,
        "embeddingVersion": None,
        "embeddingDimension": None,
        "embeddingDailyNeuronBudget": None,
        "embeddingDailyApiCallBudget": None,
        "smtpConfigured": False,
        "smtpHost": None,
        "smtpFrom": None,
        "emailDeliveryProvider": "smtp",
        "emailDeliveryEndpointHost": None,
        "fetchAllowedHosts": ["example.com"],
        "automaticSources": 0,
        "digestTimezone": "Asia/Shanghai",
        "extractionBudget": None,
    }
    serialized = response.text.casefold()
    assert "secret" not in serialized
    assert "password" not in serialized
    assert "api_key" not in serialized


def test_admin_integration_status_reports_guarded_hybrid_without_credentials(
    tmp_path: Path,
):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'hybrid-status.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=("http://localhost:3000",),
        retrieval_mode="hybrid",
        embedding_provider="cloudflare",
        cloudflare_account_id="account-id",
        cloudflare_api_token="secret-token",
    )
    with TestClient(create_app(settings)) as test_client:
        response = test_client.get(
            "/api/v2/admin/integrations",
            headers={"X-Admin-Token": "test-admin-token"},
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["retrievalMode"] == "hybrid"
    assert payload["embeddingConfigured"] is True
    assert payload["embeddingProvider"] == "cloudflare"
    assert payload["embeddingModel"] == "@cf/baai/bge-m3"
    assert payload["embeddingDimension"] == 1024
    assert "account-id" not in response.text
    assert "secret-token" not in response.text


def test_admin_extraction_probe_is_protected_audited_and_safe_when_unconfigured(
    client: TestClient,
):
    endpoint = "/api/v2/admin/integrations/extraction/probe"
    assert client.post(endpoint).status_code == 401

    response = client.post(endpoint, headers={"X-Admin-Token": "test-admin-token"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["configured"] is False
    assert payload["passed"] is False
    assert payload["errorCode"] == "not_configured"
    assert payload["endpointHost"] is None
    assert "api_key" not in response.text.casefold()
    audit = client.get(
        "/api/v2/admin/audit-log",
        headers={"X-Admin-Token": "test-admin-token"},
    ).json()
    assert any(entry["action"] == "integration.extraction.probe" for entry in audit)


def test_admin_production_readiness_reports_blockers_without_secrets(client: TestClient):
    assert client.get("/api/v2/admin/production-readiness").status_code == 401
    response = client.get(
        "/api/v2/admin/production-readiness",
        headers={"X-Admin-Token": "test-admin-token"},
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    payload = response.json()
    assert payload["automatedReady"] is False
    assert payload["blockingCount"] > 0
    assert payload["warningCount"] == 3
    checks = {check["code"]: check for check in payload["checks"]}
    assert checks["runtime_environment"]["status"] == "blocked"
    assert checks["live_data_mode"]["status"] == "warning"
    assert checks["smtp_delivery"]["status"] == "warning"
    assert checks["database_schema"]["status"] == "blocked"
    assert checks["jwt_authentication"]["status"] == "ready"
    assert checks["legacy_admin_token"]["status"] == "warning"
    assert checks["worker_heartbeat"]["status"] == "blocked"
    assert len(payload["manualChecks"]) == 4
    serialized = response.text.casefold()
    assert "test-admin-token" not in serialized
    assert "jwt-secret" not in serialized
    assert "password" not in serialized
    assert "api_key" not in serialized


def test_admin_writes_are_disabled_without_configuration(tmp_path: Path):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'disabled.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token=None,
        cors_origins=(),
        environment="test",
    )
    with TestClient(create_app(settings)) as test_client:
        health = test_client.get("/health").json()
        assert health["adminWritesEnabled"] is False
        response = test_client.get("/api/v2/admin/review-queue")
        assert response.status_code == 503
        assert "disabled" in response.json()["detail"]
        automation = test_client.post("/api/v2/automation/run-cycle")
        assert automation.status_code == 503
        assert "not configured" in automation.json()["detail"]


def test_approve_publishes_claim_once_and_records_history(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    queue_response = client.get("/api/v2/admin/review-queue", headers=headers)
    assert queue_response.headers["cache-control"] == "no-store"
    queue = queue_response.json()
    review = next(item for item in queue if item["id"] == "review-gpt-context")
    assert review["evidenceItems"]
    assert review["evidenceItems"][0]["id"] in review["evidenceIds"]
    assert review["evidenceItems"][0]["url"].startswith("https://")

    approved = client.post(
        f"/api/v2/admin/review-queue/{review['id']}/approve",
        headers=headers,
        json={
            "expectedVersion": review["version"],
            "reason": "Official evidence checked by a human reviewer.",
        },
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"
    assert approved.json()["version"] == review["version"] + 1
    assert approved.json()["claim"]["confidence"] == "verified"
    assert approved.json()["reviewMethod"] == "human"

    snapshot = client.get("/api/snapshot").json()
    published_claim = next(claim for claim in snapshot["claims"] if claim["id"] == "c-gpt5-1m")
    assert published_claim["confidence"] == "verified"
    published_evidence = next(
        evidence for evidence in snapshot["evidence"] if evidence["id"] in review["evidenceIds"]
    )
    assert published_evidence["verifiedAt"] is not None

    repeated = client.post(
        f"/api/v2/admin/review-queue/{review['id']}/approve",
        headers=headers,
        json={
            "expectedVersion": review["version"],
            "reason": "Attempting the same review again.",
        },
    )
    assert repeated.status_code == 200
    assert repeated.json()["status"] == "approved"
    assert repeated.json()["version"] == approved.json()["version"]

    opposite = client.post(
        f"/api/v2/admin/review-queue/{review['id']}/reject",
        headers=headers,
        json={
            "expectedVersion": approved.json()["version"],
            "reason": "Attempting the opposite decision.",
        },
    )
    assert opposite.status_code == 409

    history = client.get("/api/v2/admin/publication-history", headers=headers)
    assert history.status_code == 200
    assert len(history.json()) == 1
    assert history.json()[0]["claimId"] == "c-gpt5-1m"


def test_approval_rejects_candidate_without_a_valid_entity(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    created = client.post(
        "/api/v2/admin/review-candidates",
        headers=headers,
        json={
            "id": "review-unresolved-entity",
            "claim": {
                "id": "claim-unresolved-entity",
                "text": {
                    "zh": "一个尚未登记的产品发布了新功能。",
                    "en": "An unregistered product released a new capability.",
                },
                "confidence": "unverified",
                "sourceIds": ["evidence-unresolved-entity"],
                "updatedAt": "2026-08-25",
                "subject": "尚未登记的产品",
                "predicate": "released-at",
                "objectOrValue": "2026-08-25",
                "validFrom": "2026-08-25",
            },
            "evidence": [
                {
                    "id": "evidence-unresolved-entity",
                    "title": {"zh": "官方发布", "en": "Official release"},
                    "url": "https://example.com/unresolved-product",
                    "publisher": "Example",
                    "publishedAt": "2026-08-25",
                    "collectedAt": "2026-08-25",
                    "sourceExcerpt": "An unregistered product released a new capability.",
                    "type": "official",
                }
            ],
        },
    )
    assert created.status_code == 201
    candidate = created.json()
    assert candidate["entityId"] is None

    approved = client.post(
        f"/api/v2/admin/review-queue/{candidate['id']}/approve",
        headers=headers,
        json={
            "expectedVersion": candidate["version"],
            "reason": "尝试批准没有实体关联的候选。",
        },
    )

    assert approved.status_code == 422
    assert approved.json()["detail"] == (
        "A claim cannot be published without one valid knowledge entity."
    )
    queue = client.get(
        "/api/v2/admin/review-queue",
        params={"scope": "open"},
        headers=headers,
    ).json()
    unchanged = next(item for item in queue if item["id"] == candidate["id"])
    assert unchanged["status"] == candidate["status"]
    assert unchanged["version"] == candidate["version"]


def create_lifecycle_candidate(
    client: TestClient,
    headers: dict[str, str],
    suffix: str,
    value: str,
) -> dict[str, object]:
    created = client.post(
        "/api/v2/admin/review-candidates",
        headers=headers,
        json={
            "id": f"review-lifecycle-{suffix}",
            "entityId": "e-gpt",
            "claim": {
                "id": f"claim-lifecycle-{suffix}",
                "text": {
                    "zh": f"GPT 的上下文窗口为 {value}。",
                    "en": f"GPT has a {value} context window.",
                },
                "confidence": "unverified",
                "sourceIds": [f"evidence-lifecycle-{suffix}"],
                "updatedAt": "2026-08-22",
                "subject": "GPT",
                "predicate": "context-window",
                "objectOrValue": value,
                "validFrom": "2026-08-22",
            },
            "evidence": [
                {
                    "id": f"evidence-lifecycle-{suffix}",
                    "title": {"zh": "GPT 官方规格", "en": "GPT official specification"},
                    "url": f"https://example.com/gpt-spec-{suffix}",
                    "publisher": "OpenAI",
                    "publishedAt": "2026-08-22",
                    "collectedAt": "2026-08-22",
                    "sourceExcerpt": f"GPT context-window {value}.",
                    "type": "official",
                }
            ],
        },
    )
    assert created.status_code == 201
    return created.json()


def approve_lifecycle_candidate(
    client: TestClient,
    headers: dict[str, str],
    candidate: dict[str, object],
) -> dict[str, object]:
    approved = client.post(
        f"/api/v2/admin/review-queue/{candidate['id']}/approve",
        headers=headers,
        json={
            "expectedVersion": candidate["version"],
            "reason": "已人工核对官方规格、有效期和证据锚点。",
        },
    )
    assert approved.status_code == 200
    return approved.json()


def test_merge_evidence_keeps_one_public_claim_and_is_idempotent(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    target = approve_lifecycle_candidate(
        client,
        headers,
        create_lifecycle_candidate(client, headers, "base", "1M"),
    )
    duplicate = create_lifecycle_candidate(client, headers, "duplicate", "1M")
    decision = {
        "expectedVersion": duplicate["version"],
        "targetClaimId": target["claim"]["id"],
        "expectedTargetVersion": target["version"],
        "idempotencyKey": "merge-lifecycle-duplicate-v1",
        "reason": "事实相同，仅把新的官方证据合并到已有事实。",
    }

    merged = client.post(
        f"/api/v2/admin/review-queue/{duplicate['id']}/merge-evidence",
        headers=headers,
        json=decision,
    )
    assert merged.status_code == 200
    assert merged.json()["publicationAction"] == "merged-evidence"
    assert merged.json()["targetClaimId"] == target["claim"]["id"]

    snapshot = client.get("/api/snapshot").json()
    lifecycle_claims = [
        claim for claim in snapshot["claims"] if claim["id"].startswith("claim-lifecycle-")
    ]
    assert [claim["id"] for claim in lifecycle_claims] == [target["claim"]["id"]]
    assert set(lifecycle_claims[0]["sourceIds"]) == {
        "evidence-lifecycle-base",
        "evidence-lifecycle-duplicate",
    }
    assert "evidence-lifecycle-duplicate" in {evidence["id"] for evidence in snapshot["evidence"]}

    repeated = client.post(
        f"/api/v2/admin/review-queue/{duplicate['id']}/merge-evidence",
        headers=headers,
        json=decision,
    )
    assert repeated.status_code == 200
    assert repeated.json()["version"] == merged.json()["version"]
    repeated_snapshot = client.get("/api/snapshot").json()
    repeated_target = next(
        claim for claim in repeated_snapshot["claims"] if claim["id"] == target["claim"]["id"]
    )
    assert repeated_target["sourceIds"].count("evidence-lifecycle-duplicate") == 1


def test_review_inventory_is_read_only_and_classifies_duplicates(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    target = approve_lifecycle_candidate(
        client,
        headers,
        create_lifecycle_candidate(client, headers, "inventory-base", "1M"),
    )
    create_lifecycle_candidate(client, headers, "inventory-duplicate", "1M")
    create_lifecycle_candidate(client, headers, "inventory-update", "2M")
    before = client.get(
        "/api/v2/admin/review-queue", params={"scope": "open"}, headers=headers
    ).json()

    report = client.get("/api/v2/admin/review-queue-inventory", headers=headers)

    assert report.status_code == 200
    assert report.json()["openTotal"] == len(before)
    decided = client.get("/api/v2/review/stats").json()["reviewedCount"]
    assert report.json()["decidedTotal"] == decided
    assert report.json()["duplicateWithPublishedItems"] == 1
    assert report.json()["possibleUpdateGroups"] >= 1
    assert report.json()["riskCounts"]["high"] >= 2
    after = client.get(
        "/api/v2/admin/review-queue", params={"scope": "open"}, headers=headers
    ).json()
    assert after == before
    assert target["claim"]["id"] not in {item["claim"]["id"] for item in after}


def test_batch_merge_duplicates_keeps_one_current_claim(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    target = approve_lifecycle_candidate(
        client,
        headers,
        create_lifecycle_candidate(client, headers, "batch-merge-base", "1M"),
    )
    duplicate = create_lifecycle_candidate(client, headers, "batch-merge-duplicate", "1M")

    merged = client.post(
        "/api/v2/admin/review-queue/batch-merge-duplicates?limit=50",
        headers=headers,
    )

    assert merged.status_code == 200
    matching = next(item for item in merged.json() if item["id"] == duplicate["id"])
    assert matching["publicationAction"] == "merged-evidence"
    snapshot = client.get("/api/snapshot").json()
    matching_claims = [
        claim for claim in snapshot["claims"] if claim["id"] == target["claim"]["id"]
    ]
    assert len(matching_claims) == 1
    assert "evidence-lifecycle-batch-merge-duplicate" in matching_claims[0]["sourceIds"]


def test_batch_reject_invalid_only_rejects_deterministically_unpublishable_items(
    client: TestClient,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    candidate = create_lifecycle_candidate(client, headers, "batch-reject-invalid", "1M")
    with client.app.state.database.session() as session:
        row = session.get(ReviewJobRecord, candidate["id"])
        assert row is not None
        row.evidence_ids_json = "[]"
        row.evidence_json = "[]"
        session.commit()

    rejected = client.post(
        "/api/v2/admin/review-queue/batch-reject-invalid?limit=50",
        headers=headers,
    )

    assert rejected.status_code == 200
    matching = next(item for item in rejected.json() if item["id"] == candidate["id"])
    assert matching["status"] == "rejected"
    assert "确定性队列治理" in matching["reviewReason"]


def test_batch_reject_invalid_keeps_official_excerpt_that_misses_the_value(
    client: TestClient,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    candidate = create_lifecycle_candidate(client, headers, "anchor-gap", "deprecated")
    with client.app.state.database.session() as session:
        row = session.get(ReviewJobRecord, candidate["id"])
        assert row is not None
        evidence = json.loads(row.evidence_json)
        evidence[0]["sourceExcerpt"] = "GPT deprecation and automatic routing."
        row.evidence_json = json.dumps(evidence)
        session.commit()

    rejected = client.post(
        "/api/v2/admin/review-queue/batch-reject-invalid?limit=50",
        headers=headers,
    )

    assert rejected.status_code == 200
    assert candidate["id"] not in {item["id"] for item in rejected.json()}


def test_superseding_claim_hides_old_fact_and_checks_target_version(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    target = approve_lifecycle_candidate(
        client,
        headers,
        create_lifecycle_candidate(client, headers, "old", "1M"),
    )
    replacement = create_lifecycle_candidate(client, headers, "new", "2M")
    endpoint = f"/api/v2/admin/review-queue/{replacement['id']}/approve-superseding"
    decision = {
        "expectedVersion": replacement["version"],
        "targetClaimId": target["claim"]["id"],
        "expectedTargetVersion": target["version"],
        "idempotencyKey": "supersede-lifecycle-context-v1",
        "reason": "新版官方规格改变了同一有效期内的上下文窗口值。",
    }

    stale = client.post(
        endpoint,
        headers=headers,
        json={**decision, "expectedTargetVersion": target["version"] + 1},
    )
    assert stale.status_code == 409

    superseding = client.post(endpoint, headers=headers, json=decision)
    assert superseding.status_code == 200
    assert superseding.json()["publicationAction"] == "superseding"
    assert superseding.json()["lifecycleStatus"] == "current"
    assert superseding.json()["targetClaimId"] == target["claim"]["id"]

    snapshot = client.get("/api/snapshot").json()
    public_ids = {claim["id"] for claim in snapshot["claims"]}
    assert replacement["claim"]["id"] in public_ids
    assert target["claim"]["id"] not in public_ids

    history = client.get(
        "/api/v2/admin/review-queue", params={"scope": "history"}, headers=headers
    ).json()
    old = next(item for item in history if item["id"] == target["id"])
    assert old["lifecycleStatus"] == "superseded"
    assert old["supersededByClaimId"] == replacement["claim"]["id"]

    first_page = client.get(
        "/api/v2/entities/e-gpt/claims",
        params={"scope": "history", "limit": 1},
    )
    assert first_page.status_code == 200
    assert first_page.json()["items"][0]["id"] == target["claim"]["id"]
    assert first_page.json()["items"][0]["validTo"] == "2026-08-22"
    assert first_page.json()["evidence"]


@pytest.mark.parametrize("revision", ["identical", "qualification", "undated-value", "validity"])
def test_review_revision_preserves_effective_dates_and_requires_changed_content(client, revision):
    headers = {"X-Admin-Token": "test-admin-token"}
    original = approve_lifecycle_candidate(
        client, headers, create_lifecycle_candidate(client, headers, "qualified-old", "1M")
    )
    claim = {
        **original["claim"],
        "id": "claim-qualified-revision",
        "confidence": "unverified",
        "sourceIds": ["evidence-qualified-revision"],
    }
    if revision == "qualification":
        claim["text"] = {
            "zh": "GPT 在启用预览开关时支持 1M 上下文。",
            "en": "GPT supports a 1M context window with the preview flag enabled.",
        }
    elif revision == "undated-value":
        claim["objectOrValue"] = "2M"
        claim["text"] = {"zh": "GPT 支持 2M 上下文。", "en": "GPT supports a 2M context window."}
        claim["validFrom"] = None
    elif revision == "validity":
        claim["validFrom"] = "2026-08-23"
    evidence = {
        **original["evidenceItems"][0],
        "id": "evidence-qualified-revision",
        "supportsClaimIds": [claim["id"]],
        "sourceExcerpt": claim["text"]["en"],
    }
    candidate = client.post(
        "/api/v2/admin/review-candidates",
        headers=headers,
        json={
            "id": "review-qualified-revision",
            "entityId": "e-gpt",
            "claim": claim,
            "evidence": [evidence],
        },
    )
    assert candidate.status_code == 201
    decision = {
        "expectedVersion": candidate.json()["version"],
        "targetClaimId": original["claim"]["id"],
        "expectedTargetVersion": original["version"],
        "idempotencyKey": "review-qualified-revision-v1",
        "reason": "Reviewed qualification or value correction.",
    }
    response = client.post(
        "/api/v2/admin/review-queue/review-qualified-revision/approve-superseding",
        headers=headers,
        json=decision,
    )
    assert response.status_code == (409 if revision == "identical" else 200)
    history = client.get(
        "/api/v2/admin/review-queue", params={"scope": "history"}, headers=headers
    ).json()
    previous = next(row for row in history if row["id"] == original["id"])
    assert previous["claim"]["validTo"] is None
    assert previous["lifecycleStatus"] == ("current" if revision == "identical" else "superseded")
    public = {row["id"]: row for row in client.get("/api/v2/snapshot").json()["claims"]}
    if revision == "identical":
        assert original["claim"]["id"] in public and claim["id"] not in public
    else:
        assert (
            original["claim"]["id"] not in public
            and public[claim["id"]]["text"] == response.json()["claim"]["text"]
        )


def test_review_queue_supports_bounded_open_and_history_scopes(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    queue = client.get("/api/v2/admin/review-queue", headers=headers).json()
    review = next(item for item in queue if item["id"] == "review-gpt-context")
    approved = client.post(
        f"/api/v2/admin/review-queue/{review['id']}/approve",
        headers=headers,
        json={
            "expectedVersion": review["version"],
            "reason": "Official evidence checked for scoped queue testing.",
        },
    )
    assert approved.status_code == 200

    open_items = client.get(
        "/api/v2/admin/review-queue",
        params={"scope": "open", "limit": 1},
        headers=headers,
    )
    history_items = client.get(
        "/api/v2/admin/review-queue",
        params={"scope": "history", "limit": 10},
        headers=headers,
    )

    assert open_items.status_code == 200
    assert len(open_items.json()) <= 1
    assert all(item["status"] in {"pending", "needs-more-evidence"} for item in open_items.json())
    assert history_items.status_code == 200
    assert any(item["id"] == review["id"] for item in history_items.json())
    assert all(item["status"] in {"approved", "rejected"} for item in history_items.json())
    assert (
        client.get(
            "/api/v2/admin/review-queue",
            params={"scope": "unsupported"},
            headers=headers,
        ).status_code
        == 422
    )


def test_malformed_historical_review_does_not_break_workspace_queue(client: TestClient):
    with client.app.state.database.session() as session:
        session.add(
            ReviewJobRecord(
                id="malformed-history",
                entity_id="e-gpt",
                claim_id="malformed-claim",
                claim_json="{bad-json",
                evidence_ids_json="[]",
                evidence_json="[]",
                conflict_ids_json="[]",
                status="rejected",
                created_at=datetime.now(UTC),
                reviewed_at=datetime.now(UTC),
                reviewed_by="reviewer@example.com",
                review_reason="历史坏数据回归测试",
                version=2,
            )
        )
        session.commit()

    response = client.get(
        "/api/v2/admin/review-queue",
        params={"scope": "history", "limit": 100},
        headers={"X-Admin-Token": "test-admin-token"},
    )

    assert response.status_code == 200
    assert all(item["id"] != "malformed-history" for item in response.json())


def create_batch_review_candidate(
    client: TestClient,
    headers: dict[str, str],
    suffix: str,
    *,
    anchored: bool = True,
) -> dict[str, object]:
    evidence = {
        "id": f"evidence-batch-context-{suffix}",
        "title": {"zh": "GPT 官方文档", "en": "GPT official docs"},
        "url": f"https://example.com/gpt-context-{suffix}",
        "publisher": "OpenAI",
        "publishedAt": "2026-08-14",
        "collectedAt": "2026-08-14",
        "type": "official",
    }
    if anchored:
        evidence["sourceExcerpt"] = f"GPT has configurable context {suffix}."
    created = client.post(
        "/api/v2/admin/review-candidates",
        headers=headers,
        json={
            "id": f"review-batch-context-{suffix}",
            "entityId": "e-gpt",
            "claim": {
                "id": f"claim-batch-context-{suffix}",
                "text": {
                    "zh": f"GPT 系列提供可配置的上下文能力 {suffix}。",
                    "en": f"The GPT family provides configurable context capability {suffix}.",
                },
                "confidence": "unverified",
                "sourceIds": [f"evidence-batch-context-{suffix}"],
                "updatedAt": "2026-08-14",
                "subject": "GPT",
                "predicate": "has-capability",
                "objectOrValue": f"configurable context {suffix}",
            },
            "evidence": [evidence],
        },
    )
    assert created.status_code == 201
    candidate = created.json()
    assert candidate["status"] == "pending"
    return candidate


def test_batch_approve_publishes_multiple_reviews_in_one_transaction(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    first = create_batch_review_candidate(client, headers, "one")
    second = create_batch_review_candidate(client, headers, "two")

    endpoint = "/api/v2/admin/review-queue/batch-approve"
    assert client.post(endpoint, json={"items": []}).status_code == 401
    approved = client.post(
        endpoint,
        headers=headers,
        json={
            "items": [
                {
                    "id": first["id"],
                    "expectedVersion": first["version"],
                    "reason": "已批量核对官方证据和事实。",
                },
                {
                    "id": second["id"],
                    "expectedVersion": second["version"],
                    "reason": "已批量核对官方证据和事实。",
                },
            ]
        },
    )
    assert approved.status_code == 200
    assert {item["id"] for item in approved.json()} == {first["id"], second["id"]}
    assert all(item["status"] == "approved" for item in approved.json())
    history = client.get("/api/v2/admin/publication-history", headers=headers).json()
    assert {item["claimId"] for item in history} == {
        "claim-batch-context-one",
        "claim-batch-context-two",
    }


def test_batch_approve_rejects_evidence_without_an_anchored_excerpt(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    candidate = create_batch_review_candidate(
        client,
        headers,
        "unanchored",
        anchored=False,
    )

    response = client.post(
        "/api/v2/admin/review-queue/batch-approve",
        headers=headers,
        json={
            "items": [
                {
                    "id": candidate["id"],
                    "expectedVersion": candidate["version"],
                    "reason": "缺少原文锚点时不能批量批准。",
                }
            ]
        },
    )

    assert response.status_code == 409
    queue = client.get("/api/v2/admin/review-queue", headers=headers).json()
    unchanged = next(item for item in queue if item["id"] == candidate["id"])
    assert unchanged["status"] == "pending"


def test_batch_approve_rolls_back_every_decision_when_one_item_fails(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    existing = create_batch_review_candidate(client, headers, "rollback")
    response = client.post(
        "/api/v2/admin/review-queue/batch-approve",
        headers=headers,
        json={
            "items": [
                {
                    "id": existing["id"],
                    "expectedVersion": existing["version"],
                    "reason": "已核对第一条事实和官方证据。",
                },
                {
                    "id": "review-does-not-exist",
                    "expectedVersion": 1,
                    "reason": "该条用于验证事务回滚。",
                },
            ]
        },
    )
    assert response.status_code == 404
    refreshed = next(
        item
        for item in client.get("/api/v2/admin/review-queue", headers=headers).json()
        if item["id"] == existing["id"]
    )
    assert refreshed["status"] == existing["status"]
    assert refreshed["version"] == existing["version"]
    assert client.get("/api/v2/admin/publication-history", headers=headers).json() == []


def test_reject_keeps_claim_out_of_public_snapshot(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    review = client.get("/api/v2/admin/review-queue", headers=headers).json()[0]
    rejected = client.post(
        f"/api/v2/admin/review-queue/{review['id']}/reject",
        headers=headers,
        json={
            "expectedVersion": review["version"],
            "reasonCategory": "unsupported_evidence",
            "reason": "The source does not meet the publication threshold.",
        },
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"
    assert rejected.json()["reasonCategory"] == "unsupported_evidence"
    assert rejected.json()["reasonNote"] == rejected.json()["reviewReason"]

    snapshot = client.get("/api/snapshot").json()
    assert review["claim"]["id"] not in {claim["id"] for claim in snapshot["claims"]}
    history = client.get("/api/v2/admin/publication-history", headers=headers)
    assert history.json() == []


def test_public_review_stats_are_aggregate_and_rejection_category_is_required(
    client: TestClient,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    baseline = client.get("/api/review/stats")
    assert baseline.status_code == 200
    versioned = client.get("/api/v2/review/stats")
    assert versioned.status_code == 200
    assert {key: value for key, value in versioned.json().items() if key != "generatedAt"} == {
        key: value for key, value in baseline.json().items() if key != "generatedAt"
    }
    review = client.get("/api/v2/admin/review-queue?scope=open", headers=headers).json()[0]

    missing_category = client.post(
        f"/api/v2/admin/review-queue/{review['id']}/reject",
        headers=headers,
        json={
            "expectedVersion": review["version"],
            "reasonNote": "The evidence is not sufficient for publication.",
        },
    )
    assert missing_category.status_code == 422

    note = "The evidence is not sufficient for publication."
    rejected = client.post(
        f"/api/v2/admin/review-queue/{review['id']}/reject",
        headers=headers,
        json={
            "expectedVersion": review["version"],
            "reasonCategory": "low_confidence",
            "reasonNote": note,
        },
    )
    assert rejected.status_code == 200

    stats = client.get("/api/review/stats")
    assert stats.status_code == 200
    payload = stats.json()
    previous = baseline.json()
    assert payload["reviewedCount"] == previous["reviewedCount"] + 1
    assert payload["rejectedCount"] == previous["rejectedCount"] + 1
    assert payload["openCount"] == previous["openCount"] - 1
    assert payload["reviewedWithDurationCount"] <= payload["reviewedCount"]
    assert payload["averageReviewSeconds"] is not None
    breakdown = {item["category"]: item for item in payload["rejectionReasons"]}
    assert breakdown["unsupported_evidence"]["count"] >= 1
    assert "low_confidence" not in breakdown
    assert note not in stats.text
    assert "test-admin-token" not in stats.text


def test_invalid_rejection_category_does_not_change_review_state(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    review = client.get("/api/v2/admin/review-queue?scope=open", headers=headers).json()[0]

    response = client.post(
        f"/api/v2/admin/review-queue/{review['id']}/reject",
        headers=headers,
        json={
            "expectedVersion": review["version"],
            "reasonCategory": "other",
            "reasonNote": "This category is outside the controlled vocabulary.",
        },
    )

    assert response.status_code == 422
    refreshed = next(
        item
        for item in client.get("/api/v2/admin/review-queue?scope=open", headers=headers).json()
        if item["id"] == review["id"]
    )
    assert refreshed["status"] == review["status"]
    assert refreshed["version"] == review["version"]


def test_historical_rejection_without_category_is_reported_as_uncategorized(
    client: TestClient,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    review = client.get("/api/v2/admin/review-queue?scope=open", headers=headers).json()[0]
    rejected = client.post(
        f"/api/v2/admin/review-queue/{review['id']}/reject",
        headers=headers,
        json={
            "expectedVersion": review["version"],
            "reasonCategory": "fact_error",
        },
    )
    assert rejected.status_code == 200
    assert rejected.json()["reasonNote"] is None
    with client.app.state.database.session() as session:
        row = session.get(ReviewJobRecord, review["id"])
        assert row is not None
        row.reason_category = None
        session.commit()

    breakdown = {
        item["category"]: item
        for item in client.get("/api/review/stats").json()["rejectionReasons"]
    }
    assert breakdown["uncategorized"]["count"] >= 1


def test_review_stats_exclude_missing_durations_and_clamp_negative_history(
    client: TestClient,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    review = client.get("/api/v2/admin/review-queue?scope=open", headers=headers).json()[0]
    rejected = client.post(
        f"/api/v2/admin/review-queue/{review['id']}/reject",
        headers=headers,
        json={"expectedVersion": review["version"], "reasonCategory": "low_confidence"},
    )
    assert rejected.status_code == 200
    second = create_batch_review_candidate(client, headers, "duration-missing")
    approved = client.post(
        f"/api/v2/admin/review-queue/{second['id']}/approve",
        headers=headers,
        json={"expectedVersion": second["version"], "reason": "Verified for duration test."},
    )
    assert approved.status_code == 200

    with client.app.state.database.session() as session:
        terminal_rows = list(
            session.scalars(
                select(ReviewJobRecord).where(ReviewJobRecord.status.in_(("approved", "rejected")))
            ).all()
        )
        assert terminal_rows
        for row in terminal_rows:
            row.reviewed_at = None
        terminal_rows[0].reviewed_at = terminal_rows[0].created_at - timedelta(minutes=5)
        session.commit()

    stats = client.get("/api/review/stats")
    assert stats.status_code == 200
    payload = stats.json()
    assert payload["reviewedCount"] == len(terminal_rows)
    assert payload["reviewedWithDurationCount"] == 1
    assert payload["averageReviewSeconds"] == 0.0


def test_concurrent_conflicting_review_decisions_have_one_terminal_winner(
    client: TestClient,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    review = next(
        item
        for item in client.get("/api/v2/admin/review-queue?scope=open", headers=headers).json()
        if item["id"] == "review-gpt-context"
    )

    def decide(action: str):
        payload = {
            "expectedVersion": review["version"],
            "reasonNote": f"Concurrent {action} decision for optimistic-lock verification.",
        }
        if action == "reject":
            payload["reasonCategory"] = "fact_error"
        return client.post(
            f"/api/v2/admin/review-queue/{review['id']}/{action}",
            headers=headers,
            json=payload,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(decide, ("approve", "reject")))

    assert sorted(response.status_code for response in responses) == [200, 409]
    history = client.get("/api/v2/admin/review-queue?scope=history", headers=headers).json()
    terminal = [item for item in history if item["id"] == review["id"]]
    assert len(terminal) == 1
    assert terminal[0]["status"] in {"approved", "rejected"}


def test_approved_canonical_relation_claim_updates_graph(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    submitted = client.post(
        "/api/v2/admin/review-candidates",
        headers=headers,
        json={
            "id": "review-claude-code-uses-mcp",
            "entityId": "e-claude-code",
            "claim": {
                "id": "claim-claude-code-uses-mcp",
                "text": {
                    "zh": "Claude Code 使用 MCP 连接外部工具。",
                    "en": "Claude Code uses MCP to connect external tools.",
                },
                "confidence": "unverified",
                "sourceIds": ["evidence-claude-code-uses-mcp"],
                "updatedAt": "2026-08-13",
                "subject": "Claude Code",
                "predicate": "uses",
                "objectOrValue": "MCP",
            },
            "evidence": [
                {
                    "id": "evidence-claude-code-uses-mcp",
                    "title": {"zh": "Claude Code 官方文档", "en": "Claude Code docs"},
                    "url": "https://example.com/claude-code-mcp",
                    "publisher": "Anthropic",
                    "publishedAt": "2026-08-13",
                    "collectedAt": "2026-08-13",
                    "type": "official",
                }
            ],
        },
    )
    assert submitted.status_code == 201
    review = submitted.json()

    approved = client.post(
        f"/api/v2/admin/review-queue/{review['id']}/approve",
        headers=headers,
        json={
            "expectedVersion": review["version"],
            "reason": "Official relation evidence checked by a human reviewer.",
        },
    )
    assert approved.status_code == 200

    snapshot = client.get("/api/snapshot").json()
    relation = next(
        edge
        for edge in snapshot["graph"]["edges"]
        if edge["fromId"] == "e-claude-code" and edge["toId"] == "e-mcp" and edge["kind"] == "uses"
    )
    assert relation["confidence"] == "verified"
    assert "evidence-claude-code-uses-mcp" in relation["sourceIds"]


def test_reverse_competition_claim_merges_the_existing_symmetric_relation(
    client: TestClient,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    before = client.get("/api/snapshot").json()
    submitted = client.post(
        "/api/v2/admin/review-candidates",
        headers=headers,
        json={
            "id": "review-claude-competes-gpt",
            "entityId": "e-claude",
            "claim": {
                "id": "claim-claude-competes-gpt",
                "text": {
                    "zh": "Claude 系列与 GPT 系列竞争。",
                    "en": "Claude family competes with GPT family.",
                },
                "confidence": "unverified",
                "sourceIds": ["evidence-claude-competes-gpt"],
                "updatedAt": "2026-08-14",
                "subject": "Claude family",
                "predicate": "competes-with",
                "objectOrValue": "GPT family",
            },
            "evidence": [
                {
                    "id": "evidence-claude-competes-gpt",
                    "title": {"zh": "官方竞争说明", "en": "Official competition note"},
                    "url": "https://example.com/claude-competes-gpt",
                    "publisher": "Example",
                    "publishedAt": "2026-08-14",
                    "collectedAt": "2026-08-14",
                    "type": "official",
                }
            ],
        },
    )
    assert submitted.status_code == 201
    review = submitted.json()

    approved = client.post(
        f"/api/v2/admin/review-queue/{review['id']}/approve",
        headers=headers,
        json={
            "expectedVersion": review["version"],
            "reason": "已人工核对双向竞争关系与官方来源。",
        },
    )
    assert approved.status_code == 200

    after = client.get("/api/snapshot").json()
    assert len(after["graph"]["edges"]) == len(before["graph"]["edges"])
    relation = next(
        edge
        for edge in after["graph"]["edges"]
        if {edge["fromId"], edge["toId"]} == {"e-gpt", "e-claude"}
        and edge["kind"] == "competes-with"
    )
    assert "evidence-claude-competes-gpt" in relation["sourceIds"]


def test_jwt_bootstrap_login_roles_and_audit_log(client: TestClient):
    legacy_headers = {"X-Admin-Token": "test-admin-token"}
    bootstrap = client.post(
        "/api/v2/auth/bootstrap",
        headers=legacy_headers,
        json={"email": "admin@example.com", "password": "correct horse battery staple"},
    )
    assert bootstrap.status_code == 200
    admin_token = bootstrap.json()["accessToken"]
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    me = client.get("/api/v2/auth/me", headers=admin_headers)
    assert me.status_code == 200
    assert me.json()["role"] == "admin"

    reviewer = client.post(
        "/api/v2/admin/users",
        headers=admin_headers,
        json={
            "email": "reviewer@example.com",
            "password": "another correct horse battery",
            "role": "reviewer",
        },
    )
    assert reviewer.status_code == 201

    login = client.post(
        "/api/v2/auth/login",
        json={
            "email": "reviewer@example.com",
            "password": "another correct horse battery",
        },
    )
    assert login.status_code == 200
    reviewer_headers = {"Authorization": f"Bearer {login.json()['accessToken']}"}
    assert client.get("/api/v2/admin/review-queue", headers=reviewer_headers).status_code == 200
    assert client.get("/api/v2/admin/sources", headers=reviewer_headers).status_code == 403
    assert client.get("/api/v2/admin/integrations", headers=reviewer_headers).status_code == 403
    assert client.get("/api/v2/admin/operations", headers=reviewer_headers).status_code == 403
    assert (
        client.get("/api/v2/admin/production-readiness", headers=reviewer_headers).status_code
        == 403
    )

    audit = client.get("/api/v2/admin/audit-log", headers=admin_headers)
    assert audit.status_code == 200
    assert {item["action"] for item in audit.json()} >= {"user.bootstrap", "user.create"}


def test_public_registration_creates_viewer_and_rejects_duplicate(client: TestClient):
    payload = {
        "email": "new-viewer@example.com",
        "password": "correct horse battery staple",
    }
    registered = client.post("/api/v2/auth/register", json=payload)
    assert registered.status_code == 201
    assert registered.json()["user"]["email"] == payload["email"]
    assert registered.json()["user"]["role"] == "viewer"

    headers = {"Authorization": f"Bearer {registered.json()['accessToken']}"}
    assert client.get("/api/v2/auth/me", headers=headers).status_code == 200
    assert client.get("/api/v2/admin/review-queue", headers=headers).status_code == 403
    login = client.post("/api/v2/auth/login", json=payload)
    assert login.status_code == 200
    assert login.json()["user"]["role"] == "viewer"
    wrong_password = client.post(
        "/api/v2/auth/login", json={**payload, "password": "a different long password"}
    )
    assert wrong_password.status_code == 401

    duplicate = client.post("/api/v2/auth/register", json=payload)
    assert duplicate.status_code == 409
    assert duplicate.json()["detail"] == "An account with this email already exists."

    too_short = client.post(
        "/api/v2/auth/register",
        json={"email": "short-password@example.com", "password": "abcde"},
    )
    assert too_short.status_code == 422

    for length in (6, 9):
        short_allowed = {
            "email": f"registration-boundary-{length}@example.com",
            "password": "a" * length,
        }
        created = client.post("/api/v2/auth/register", json=short_allowed)
        assert created.status_code == 201
        assert created.json()["user"]["role"] == "viewer"
        login = client.post("/api/v2/auth/login", json=short_allowed)
        assert login.status_code == 200
        assert login.json()["user"]["role"] == "viewer"

    assert (
        client.post("/api/v2/auth/register", json={**short_allowed, "role": "admin"}).status_code
        == 422
    )


def test_source_snapshots_are_normalized_deduplicated_and_diffed(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    created = client.post(
        "/api/v2/admin/sources",
        headers=headers,
        json={
            "id": "source-demo-release",
            "url": "https://Example.com/releases/#latest",
            "title": "Example release feed",
            "publisher": "Example",
        },
    )
    assert created.status_code == 201
    assert created.json()["url"] == "https://example.com/releases"
    assert created.json()["fetchEnabled"] is False

    monkeypatch.setattr(
        SafeHttpFetcher,
        "fetch",
        lambda self, url, **kwargs: FetchedDocument(
            content="A sufficiently long official release document for preflight.",
            content_type="text/html",
            etag=None,
            last_modified=None,
        ),
    )
    probe = client.post(
        "/api/v2/admin/sources/source-demo-release/probe",
        headers=headers,
    )
    assert probe.status_code == 200

    enabled = client.patch(
        "/api/v2/admin/sources/source-demo-release",
        headers=headers,
        json={"fetchEnabled": True, "fetchIntervalMinutes": 360},
    )
    assert enabled.status_code == 200
    assert enabled.json()["active"] is True
    assert enabled.json()["fetchEnabled"] is True
    assert enabled.json()["fetchIntervalMinutes"] == 360
    assert enabled.json()["nextFetchAt"] is None

    retried = client.post(
        "/api/v2/admin/sources/source-demo-release/retry",
        headers=headers,
        json={"expectedFailureCount": 0},
    )
    assert retried.status_code == 200
    assert retried.json()["nextFetchAt"] is None
    assert retried.json()["consecutiveFailures"] == 0

    first = client.post(
        "/api/v2/admin/sources/source-demo-release/snapshots",
        headers=headers,
        json={"content": "Version 1 introduces evidence-linked graph queries."},
    )
    assert first.status_code == 200
    assert first.json()["changeType"] == "created"

    snapshots = client.get(
        "/api/v2/admin/sources/source-demo-release/snapshots",
        headers=headers,
    )
    assert snapshots.status_code == 200
    assert snapshots.json()[0]["id"] == first.json()["snapshotId"]
    assert snapshots.json()[0]["readableCharacters"] == 51
    assert "evidence-linked graph" in snapshots.json()[0]["contentPreview"]
    assert client.get("/api/v2/admin/sources/source-demo-release/snapshots").status_code == 401

    duplicate = client.post(
        "/api/v2/admin/sources/source-demo-release/snapshots",
        headers=headers,
        json={"content": "Version 1 introduces evidence-linked graph queries.   "},
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["changeType"] == "unchanged"
    assert duplicate.json()["snapshotId"] == first.json()["snapshotId"]

    changed = client.post(
        "/api/v2/admin/sources/source-demo-release/snapshots",
        headers=headers,
        json={"content": "Version 2 adds a human review gate before public release."},
    )
    assert changed.status_code == 200
    assert changed.json()["changeType"] == "updated"
    assert changed.json()["previousSnapshotId"] == first.json()["snapshotId"]

    runs = client.get(
        "/api/v2/admin/ingestion-runs",
        headers=headers,
        params={"sourceId": "source-demo-release"},
    )
    assert runs.status_code == 200
    assert {item["changeType"] for item in runs.json()} == {
        "created",
        "updated",
        "unchanged",
    }

    collected = client.post(
        "/api/v2/admin/sources/source-demo-release/collect",
        headers=headers,
    )
    assert collected.status_code == 200
    assert collected.json() == {
        "due": 1,
        "succeeded": 1,
        "unchanged": 0,
        "failed": 0,
        "failedSourceIds": [],
    }
    assert client.post("/api/v2/admin/sources/source-demo-release/collect").status_code == 401

    duplicate_source = client.post(
        "/api/v2/admin/sources",
        headers=headers,
        json={
            "id": "source-duplicate",
            "url": "https://example.com/releases",
            "title": "Duplicate release feed",
            "publisher": "Example",
        },
    )
    assert duplicate_source.status_code == 409

    disabled = client.patch(
        "/api/v2/admin/sources/source-demo-release",
        headers=headers,
        json={"active": False},
    )
    assert disabled.status_code == 200
    assert disabled.json()["active"] is False
    assert disabled.json()["fetchEnabled"] is False

    missing = client.patch(
        "/api/v2/admin/sources/source-missing",
        headers=headers,
        json={"fetchEnabled": True},
    )
    assert missing.status_code == 404


def test_extraction_plan_only_returns_latest_unprocessed_snapshot(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    created = client.post(
        "/api/v2/admin/sources",
        headers=headers,
        json={
            "id": "source-extraction-plan",
            "url": "https://example.com/extraction-plan",
            "title": "Extraction plan source",
            "publisher": "Example",
        },
    )
    assert created.status_code == 201
    first = client.post(
        "/api/v2/admin/sources/source-extraction-plan/snapshots",
        headers=headers,
        json={"content": "The first source document contains an explicit fact."},
    ).json()
    latest = client.post(
        "/api/v2/admin/sources/source-extraction-plan/snapshots",
        headers=headers,
        json={"content": "The latest source document contains a revised explicit fact."},
    ).json()

    assert client.get("/api/v2/admin/extraction-plan").status_code == 401
    planned = client.get("/api/v2/admin/extraction-plan", headers=headers)
    assert planned.status_code == 200
    assert planned.headers["cache-control"] == "no-store"
    item = next(row for row in planned.json() if row["sourceId"] == "source-extraction-plan")
    assert item["snapshotId"] == latest["snapshotId"]
    assert item["snapshotId"] != first["snapshotId"]

    extraction_limits: list[int] = []

    def extract_with_limit(
        self,
        source,
        snapshot,
        max_candidates,
        catalog_entities=None,
        **kwargs,
    ):
        extraction_limits.append(max_candidates)
        return []

    monkeypatch.setattr(StructuredExtractionService, "extract", extract_with_limit)
    extracted = client.post(
        "/api/v2/admin/sources/source-extraction-plan/extract",
        headers=headers,
        json={"snapshotId": latest["snapshotId"], "maxCandidates": 15},
    )
    assert extracted.status_code == 200
    assert extracted.json() == []
    assert extraction_limits == [15]

    refreshed = client.get("/api/v2/admin/extraction-plan", headers=headers).json()
    assert not any(row["sourceId"] == "source-extraction-plan" for row in refreshed)


def test_swebench_feed_is_left_out_of_automatic_extraction(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    snapshot = client.post(
        "/api/v2/admin/sources/s-swebench/snapshots",
        headers=headers,
        json={"content": '{"gpt-5": {"pytest-dev__pytest-10356": {"resolved": true}}}'},
    )
    assert snapshot.status_code == 200, snapshot.text
    services = client.app.state.services
    with services.database.session() as session:
        automatic = services.build_extraction_plan(session, 100, automatic_only=True)
        manual = services.build_extraction_plan(session, 100)
    assert "s-swebench" not in {source.id for source, _ in automatic}
    # Staff can still extract it by hand from the extraction plan.
    assert "s-swebench" in {source.id for source, _ in manual}


def test_extraction_drops_unresolved_entity_then_queues_once_resolvable(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    created = client.post(
        "/api/v2/admin/sources",
        headers=headers,
        json={
            "id": "source-entity-repair",
            "url": "https://example.com/entity-repair",
            "title": "Entity repair source",
            "publisher": "Example",
        },
    )
    assert created.status_code == 201
    snapshot = client.post(
        "/api/v2/admin/sources/source-entity-repair/snapshots",
        headers=headers,
        json={"content": "3.5 Transcribe handles live language switches."},
    )
    assert snapshot.status_code == 200

    calls = 0

    def extracted_candidate(*args, **kwargs):
        nonlocal calls
        calls += 1
        text_en = (
            "A transcription model handles live language switches."
            if calls == 1
            else "Gemini 3.5 Transcribe handles live language switches."
        )
        return [
            CandidateCreate.model_validate(
                {
                    "id": "review-entity-repair",
                    "claim": {
                        "id": "claim-entity-repair",
                        "text": {"zh": "转写模型能处理实时语言切换。", "en": text_en},
                        "confidence": "unverified",
                        "sourceIds": ["evidence-entity-repair"],
                        "updatedAt": "2026-09-08",
                        "subject": "3.5 Transcribe",
                        "predicate": "capability",
                        "objectOrValue": "live language switches",
                    },
                    "evidence": [
                        {
                            "id": "evidence-entity-repair",
                            "title": {"zh": "官方模型页", "en": "Official model page"},
                            "url": "https://example.com/entity-repair",
                            "publisher": "Example",
                            "publishedAt": "2026-09-08",
                            "collectedAt": "2026-09-08",
                            "sourceExcerpt": ("3.5 Transcribe handles live language switches."),
                            "type": "official",
                        }
                    ],
                }
            )
        ]

    monkeypatch.setattr(StructuredExtractionService, "extract", extracted_candidate)
    endpoint = "/api/v2/admin/sources/source-entity-repair/extract"
    first = client.post(endpoint, headers=headers, json={"maxCandidates": 10})
    assert first.status_code == 200
    # An unattributable fact can never be published, so it must not reach reviewers.
    assert first.json() == []
    queue = client.get(
        "/api/v2/admin/review-queue?scope=open&limit=500",
        headers=headers,
    ).json()
    assert not any(item["id"] == "review-entity-repair" for item in queue)

    second = client.post(endpoint, headers=headers, json={"maxCandidates": 10})
    assert second.status_code == 200
    assert [item["id"] for item in second.json()] == ["review-entity-repair"]
    assert second.json()[0]["entityId"] == "e-gemini-35-transcribe"


def test_rejected_fact_is_not_queued_again_from_a_later_page_version(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    created = client.post(
        "/api/v2/admin/sources",
        headers=headers,
        json={
            "id": "source-rejected-repeat",
            "url": "https://example.com/rejected-repeat",
            "title": "Rejected repeat source",
            "publisher": "Example",
        },
    )
    assert created.status_code == 201
    calls = 0

    def extracted_candidate(*args, **kwargs):
        nonlocal calls
        calls += 1
        return [
            CandidateCreate.model_validate(
                {
                    # A new id each run, as a re-extraction of a changed page produces.
                    "id": f"review-rejected-repeat-{calls}",
                    "claim": {
                        "id": f"claim-rejected-repeat-{calls}",
                        "text": {"zh": "GPT-5 输出价格 10 美元。", "en": "GPT-5 costs $10."},
                        "confidence": "unverified",
                        "sourceIds": [f"evidence-rejected-repeat-{calls}"],
                        "updatedAt": "2026-11-29",
                        "subject": "GPT-5",
                        "predicate": "output-price",
                        "objectOrValue": "$10 per million tokens",
                    },
                    "evidence": [
                        {
                            "id": f"evidence-rejected-repeat-{calls}",
                            "title": {"zh": "官方页", "en": "Official page"},
                            "url": "https://example.com/rejected-repeat",
                            "publisher": "Example",
                            "publishedAt": "2026-11-29",
                            "collectedAt": "2026-11-29",
                            "sourceExcerpt": "GPT-5 costs $10 per million output tokens.",
                            "type": "official",
                        }
                    ],
                }
            )
        ]

    monkeypatch.setattr(StructuredExtractionService, "extract", extracted_candidate)
    endpoint = "/api/v2/admin/sources/source-rejected-repeat/extract"
    for version in ("first", "second"):
        snapshot = client.post(
            "/api/v2/admin/sources/source-rejected-repeat/snapshots",
            headers=headers,
            json={"content": f"GPT-5 costs $10 per million output tokens. ({version})"},
        )
        assert snapshot.status_code == 200
        result = client.post(endpoint, headers=headers, json={"maxCandidates": 5})
        assert result.status_code == 200, result.text
        if version == "first":
            first = result.json()
            assert len(first) == 1
            rejected = client.post(
                f"/api/v2/admin/review-queue/{first[0]['id']}/reject",
                headers=headers,
                json={
                    "expectedVersion": first[0]["version"],
                    "reasonCategory": "unsupported_evidence",
                    "reason": "Not a fact worth publishing.",
                },
            )
            assert rejected.status_code == 200, rejected.text
        else:
            assert result.json() == []


def test_extraction_plan_prioritizes_sources_that_mention_relation_gaps(
    client: TestClient,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    for source_id in (
        "source-high-priority-plan",
        "source-low-priority-plan",
        "source-generic-plan",
    ):
        response = client.post(
            "/api/v2/admin/sources",
            headers=headers,
            json={
                "id": source_id,
                "url": f"https://example.com/{source_id}",
                "title": source_id,
                "publisher": "Example",
            },
        )
        assert response.status_code == 201

    high_priority = client.post(
        "/api/v2/admin/sources/source-high-priority-plan/snapshots",
        headers=headers,
        json={"content": "Manus uses an official tool integration."},
    )
    assert high_priority.status_code == 200
    low_priority = client.post(
        "/api/v2/admin/sources/source-low-priority-plan/snapshots",
        headers=headers,
        json={"content": "Gemini family uses an official tool integration."},
    )
    assert low_priority.status_code == 200
    generic = client.post(
        "/api/v2/admin/sources/source-generic-plan/snapshots",
        headers=headers,
        json={"content": "A newer generic document contains an explicit fact."},
    )
    assert generic.status_code == 200

    with client.app.state.database.session() as session:
        for relation_id in (
            "r-landscape-claude-code-manus",
            "r-landscape-codex-manus",
            "r-landscape-deepseek-gemini",
            "r-gemini-3-1-pro-family",
            "r-gemini-3-8-flash-family",
            "r-gemini-3-5-flash-lite-family",
        ):
            relation = session.get(KnowledgeRelationRecord, relation_id)
            assert relation is not None
            session.delete(relation)
        for relation in session.scalars(
            select(KnowledgeRelationRecord).where(KnowledgeRelationRecord.to_id == "e-gemini")
        ):
            session.delete(relation)
        session.commit()

    planned = client.get(
        "/api/v2/admin/extraction-plan?limit=50",
        headers=headers,
    ).json()
    source_order = [row["sourceId"] for row in planned]
    assert source_order.index("source-high-priority-plan") < source_order.index(
        "source-generic-plan"
    )
    assert source_order.index("source-low-priority-plan") < source_order.index(
        "source-generic-plan"
    )


def test_source_probe_is_admin_only_read_only_and_audited(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    created = client.post(
        "/api/v2/admin/sources",
        headers=headers,
        json={
            "id": "source-probe",
            "url": "https://example.com/releases",
            "title": "Example probe source",
            "publisher": "Example",
        },
    )
    assert created.status_code == 201

    monkeypatch.setattr(
        SafeHttpFetcher,
        "fetch",
        lambda self, url: FetchedDocument(
            content="A sufficiently long official release document for preflight.",
            content_type="text/html",
            etag='"release-v1"',
            last_modified="Wed, 12 Aug 2026 12:00:00 GMT",
            final_url="https://example.com/canonical-release",
        ),
    )

    assert client.post("/api/v2/admin/sources/source-probe/probe").status_code == 401
    response = client.post(
        "/api/v2/admin/sources/source-probe/probe",
        headers=headers,
    )
    assert response.status_code == 200
    assert response.json() == {
        "sourceId": "source-probe",
        "url": "https://example.com/canonical-release",
        "contentType": "text/html",
        "readableCharacters": 60,
        "etag": '"release-v1"',
        "lastModified": "Wed, 12 Aug 2026 12:00:00 GMT",
    }
    source = client.get("/api/v2/admin/sources", headers=headers).json()[-1]
    assert source["lastSeenAt"] is None
    assert source["lastProbeStatus"] == "passed"
    assert source["lastProbeContentType"] == "text/html"
    assert source["lastProbeReadableCharacters"] == 60
    assert source["url"] == "https://example.com/canonical-release"
    audit = client.get("/api/v2/admin/audit-log", headers=headers)
    assert any(
        entry["action"] == "source.probe" and entry["targetId"] == "source-probe"
        for entry in audit.json()
    )
    assert any(
        entry["action"] == "source.canonical_url_adopted" and entry["targetId"] == "source-probe"
        for entry in audit.json()
    )


def test_preflight_redirecting_to_another_sources_page_fails_without_a_500(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    # A retired model's spec page now redirects to the deprecations list, which
    # another source already collects. Adopting that URL broke the unique key.
    headers = {"X-Admin-Token": "test-admin-token"}
    for source_id, url in (
        ("s-spec-page", "https://example.com/models/old/overview.md"),
        ("s-deprecations", "https://example.com/deprecations"),
    ):
        created = client.post(
            "/api/v2/admin/sources",
            headers=headers,
            json={"id": source_id, "url": url, "title": source_id, "publisher": "Example"},
        )
        assert created.status_code == 201
    monkeypatch.setattr(
        SafeHttpFetcher,
        "fetch",
        lambda self, url: FetchedDocument(
            content="Deprecated models and retirement dates. " * 4,
            content_type="text/markdown",
            etag=None,
            last_modified=None,
            final_url="https://example.com/deprecations",
        ),
    )
    probe = client.post("/api/v2/admin/sources/s-spec-page/probe", headers=headers)
    assert probe.status_code == 422, probe.text
    assert "s-deprecations already collects" in probe.json()["detail"]
    source = next(
        item
        for item in client.get("/api/v2/admin/sources", headers=headers).json()
        if item["id"] == "s-spec-page"
    )
    assert source["lastProbeStatus"] == "failed"
    assert source["url"] == "https://example.com/models/old/overview.md"


def test_passed_preflight_clears_a_stale_allowlist_circuit_breaker(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    headers = {"X-Admin-Token": "test-admin-token"}
    created = client.post(
        "/api/v2/admin/sources",
        headers=headers,
        json={
            "id": "source-paused-allowlist",
            "url": "https://example.com/gemini-changelog",
            "title": "Gemini changelog",
            "publisher": "Google",
        },
    )
    assert created.status_code == 201
    with client.app.state.database.session() as session:
        row = session.get(SourceRecord, "source-paused-allowlist")
        row.fetch_enabled = True
        row.consecutive_failures = 3
        row.auto_paused_at = datetime.now(UTC)
        row.failure_kind = "policy"
        row.last_fetch_error = "Source hostname is not in AI_RADAR_FETCH_ALLOWED_HOSTS."
        session.commit()
    monkeypatch.setattr(
        SafeHttpFetcher,
        "fetch",
        lambda self, url: FetchedDocument(
            content="Gemini API changelog " * 20,
            content_type="text/markdown",
            etag=None,
            last_modified=None,
            final_url=url,
        ),
    )
    probe = client.post("/api/v2/admin/sources/source-paused-allowlist/probe", headers=headers)
    assert probe.status_code == 200, probe.text
    source = next(
        item
        for item in client.get("/api/v2/admin/sources", headers=headers).json()
        if item["id"] == "source-paused-allowlist"
    )
    assert source["autoPausedAt"] is None
    assert source["consecutiveFailures"] == 0
    assert source["lastFetchError"] is None
    assert source["lastProbeStatus"] == "passed"


def test_dynamic_candidate_is_private_until_human_approval(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}
    candidate_payload = {
        "id": "review-ingested-capability",
        "entityId": "e-gpt",
        "claim": {
            "id": "c-ingested-capability",
            "text": {
                "zh": "演示采集内容在人工批准后进入公共快照。",
                "en": "Demo ingestion enters the public snapshot only after human approval.",
            },
            "confidence": "verified",
            "sourceIds": ["s-ingested-release"],
            "updatedAt": "2026-07-29",
            "validFrom": "2026-07-29",
            "observedAt": "2026-07-29",
        },
        "evidence": [
            {
                "id": "s-ingested-release",
                "title": {
                    "zh": "演示发布记录",
                    "en": "Demo release record",
                },
                "url": "https://example.com/releases/v2",
                "publisher": "Example",
                "publishedAt": "2026-07-29",
                "collectedAt": "2026-07-29",
                "verifiedAt": "2026-07-29",
                "type": "official",
            }
        ],
    }
    submitted = client.post(
        "/api/v2/admin/review-candidates",
        headers=headers,
        json=candidate_payload,
    )
    assert submitted.status_code == 201
    assert submitted.json()["status"] == "pending"

    before = client.get("/api/snapshot").json()
    assert "c-ingested-capability" not in {claim["id"] for claim in before["claims"]}
    assert "s-ingested-release" not in {item["id"] for item in before["evidence"]}

    approved = client.post(
        "/api/v2/admin/review-queue/review-ingested-capability/approve",
        headers=headers,
        json={
            "expectedVersion": submitted.json()["version"],
            "reason": "The source, timestamps, and claim scope were manually checked.",
        },
    )
    assert approved.status_code == 200

    after = client.get("/api/snapshot").json()
    assert "c-ingested-capability" in {claim["id"] for claim in after["claims"]}
    published_claim = next(
        claim for claim in after["claims"] if claim["id"] == "c-ingested-capability"
    )
    assert published_claim["entityId"] == "e-gpt"
    assert "s-ingested-release" in {item["id"] for item in after["evidence"]}


def test_follow_notification_digest_and_private_research_flow(client: TestClient):
    bootstrap = client.post(
        "/api/v2/auth/bootstrap",
        headers={"X-Admin-Token": "test-admin-token"},
        json={"email": "owner@example.com", "password": "correct horse battery staple"},
    )
    headers = {"Authorization": f"Bearer {bootstrap.json()['accessToken']}"}

    followed = client.post(
        "/api/v2/following",
        headers=headers,
        json={"entityId": "e-gpt", "intensity": "instant"},
    )
    assert followed.status_code == 200
    assert (
        client.delete(f"/api/v2/following/{followed.json()['id']}", headers=headers).status_code
        == 204
    )
    assert client.get("/api/v2/following", headers=headers).json() == []

    followed = client.post(
        "/api/v2/following",
        headers=headers,
        json={"entityId": "e-gpt", "intensity": "instant"},
    )
    assert followed.status_code == 200

    candidate = client.post(
        "/api/v2/admin/review-candidates",
        headers=headers,
        json={
            "id": "review-gpt-notification",
            "entityId": "e-gpt",
            "claim": {
                "id": "claim-gpt-notification",
                "text": {
                    "zh": "GPT 的演示更新已经通过人工审核。",
                    "en": "The GPT demo update passed human review.",
                },
                "confidence": "verified",
                "sourceIds": ["evidence-gpt-notification"],
                "updatedAt": "2026-07-29",
                "subject": "GPT",
                "predicate": "demo-status",
                "objectOrValue": "reviewed",
            },
            "evidence": [
                {
                    "id": "evidence-gpt-notification",
                    "title": {"zh": "官方更新", "en": "Official update"},
                    "url": "https://example.com/gpt-update",
                    "publisher": "Example",
                    "publishedAt": "2026-07-29",
                    "collectedAt": "2026-07-29",
                    "type": "official",
                }
            ],
        },
    )
    assert candidate.status_code == 201
    approved = client.post(
        "/api/v2/admin/review-queue/review-gpt-notification/approve",
        headers=headers,
        json={
            "expectedVersion": candidate.json()["version"],
            "reason": "Official evidence and entity mapping verified.",
        },
    )
    assert approved.status_code == 200

    notifications = client.get("/api/v2/notifications", headers=headers)
    assert notifications.status_code == 200
    assert notifications.json()[0]["changeId"] == "claim-gpt-notification"
    assert notifications.json()[0]["priority"] == "important"

    preferences = client.post(
        "/api/v2/notification-preferences",
        headers=headers,
        json={"enabled": True, "hour": "08:30"},
    )
    assert preferences.status_code == 200
    digest = client.post("/api/v2/admin/digests/run", headers=headers)
    assert digest.json() == {"recipients": 1, "messagesQueued": 1}
    outbox = client.get("/api/v2/admin/email-outbox", headers=headers).json()[0]
    assert outbox["status"] == "queued"
    with client.app.state.database.session() as session:
        row = session.get(EmailOutboxRecord, outbox["id"])
        assert row is not None
        row.status = "failed"
        row.attempt_count = 5
        row.error = "Temporary test delivery failure"
        session.commit()
    retried = client.post(
        f"/api/v2/admin/email-outbox/{outbox['id']}/retry",
        headers=headers,
        json={"expectedAttemptCount": 5},
    )
    assert retried.status_code == 200
    assert retried.json()["status"] == "queued"
    assert retried.json()["attemptCount"] == 0
    assert retried.json()["error"] is None
    assert (
        client.post(
            f"/api/v2/admin/email-outbox/{outbox['id']}/retry",
            headers=headers,
            json={"expectedAttemptCount": 5},
        ).status_code
        == 409
    )

    research = client.post(
        "/api/v2/research",
        headers=headers,
        json={"question": "GPT 最近有什么已经核验的变化？", "language": "zh"},
    )
    assert research.status_code == 200
    assert research.json()["status"] == "ready"
    assert "claim-gpt-notification" in research.json()["claimIds"]
    assert research.json()["retrievalMode"] == "lexical"
    assert research.json()["answerMode"] == "extractive"
    assert research.json()["retrievalDiagnostics"]["returnedCount"] > 0
    notification_citation = next(
        item
        for item in research.json()["citations"]
        if item["claim"]["id"] == "claim-gpt-notification"
    )
    assert notification_citation["evidence"][0]["publisher"] == "Example"

    decision_research = client.post(
        "/api/v2/research",
        headers=headers,
        json={
            "question": "为长文档分析选择模型；优先级：cost；部署：private",
            "language": "zh",
            "decisionContext": {
                "task": "为长文档分析选择合适的模型",
                "priority": "cost",
                "budget": {"mode": "cost-first"},
                "deployment": "private",
                "exclusions": ["不接受无来源结论"],
                "candidateEntityIds": [],
            },
        },
    )
    assert decision_research.status_code == 200
    decision_payload = decision_research.json()
    assert decision_payload["decisionContext"]["priority"] == "cost"
    assert decision_payload["decision"]["status"] in {"ready", "insufficient-evidence"}
    assert set(decision_payload["decision"]["claimIds"]).issubset(decision_payload["claimIds"])
    # Explicit self-hosting evidence can qualify a candidate for investigation;
    # mere retrieval coverage cannot establish a private deployment guarantee.
    primary = decision_payload["decision"]["recommendation"]["primaryEntityId"]
    if primary:
        assert any(
            item["claim"]["entityId"] == primary
            and item["claim"]["predicate"] == "deployment"
            and item["claim"]["objectOrValue"] == "private"
            and item["claim"]["confidence"] == "verified"
            and item["evidence"]
            for item in decision_payload["citations"]
        )
    cloud_only = client.post(
        "/api/v2/research",
        headers=headers,
        json={
            "question": "为长文档分析选择私有部署模型",
            "language": "zh",
            "decisionContext": {
                **decision_payload["decisionContext"],
                "candidateEntityIds": ["e-gpt-4o"],
            },
        },
    )
    assert cloud_only.status_code == 200
    assert cloud_only.json()["decision"]["recommendation"]["primaryEntityId"] is None
    assert all(
        set(item["claimIds"]).issubset(set(decision_payload["claimIds"]))
        for item in decision_payload["decision"]["tradeoffs"]
    )
    assert decision_payload["decision"]["nextChecks"]

    viewer = client.post(
        "/api/v2/admin/users",
        headers=headers,
        json={
            "email": "research-viewer@example.com",
            "password": "correct horse battery staple",
            "role": "viewer",
        },
    )
    assert viewer.status_code == 201
    viewer_login = client.post(
        "/api/v2/auth/login",
        json={
            "email": "research-viewer@example.com",
            "password": "correct horse battery staple",
        },
    )
    viewer_headers = {"Authorization": f"Bearer {viewer_login.json()['accessToken']}"}
    viewer_research = client.post(
        "/api/v2/research",
        headers=viewer_headers,
        json={"question": "GPT 最近有什么已经核验的变化？", "language": "zh"},
    )
    assert viewer_research.status_code == 200
    assert viewer_research.json()["retrievalDiagnostics"] == {
        "candidateCount": 0,
        "returnedCount": 0,
        "filteredCount": 0,
        "elapsedMs": 0,
        "matchedEntityIds": [],
        "fallbackReason": None,
        "generationFallbackReason": None,
    }

    agent_research = client.post(
        "/api/v2/research",
        headers=headers,
        json={
            "question": "OpenAI Codex、Claude Code 和 Devin 分别能做什么？",
            "language": "zh",
        },
    )
    assert agent_research.status_code == 200
    assert {
        "c-codex-agent",
        "c-claude-code-agent",
        "c-devin-agent",
    }.issubset(set(agent_research.json()["claimIds"]))
    assert agent_research.json()["steps"][1]["detail"]["en"] == (
        f"Matched 3 entities and {len(agent_research.json()['claimIds'])} claims"
    )

    published = client.post(
        f"/api/v2/research/{research.json()['id']}/publish",
        headers=headers,
    )
    slug = published.json()["publishedSlug"]
    assert slug
    shared = client.get(f"/api/v2/share/{slug}")
    assert shared.status_code == 200
    assert published.json()["createdAt"] == research.json()["createdAt"]
    assert shared.json()["createdAt"] == research.json()["createdAt"]
    assert shared.json()["publishedAt"] == published.json()["publishedAt"]
    assert datetime.fromisoformat(shared.json()["createdAt"]).tzinfo is not None
    assert datetime.fromisoformat(shared.json()["publishedAt"]).tzinfo is not None
    shared_notification = next(
        item
        for item in shared.json()["citations"]
        if item["claim"]["id"] == "claim-gpt-notification"
    )
    assert shared_notification["evidence"][0]["publisher"] == "Example"
    markdown = client.get(f"/api/v2/share/{slug}/markdown")
    assert markdown.status_code == 200
    assert "claim-gpt-notification" in markdown.text


def test_updated_snapshot_extracts_only_new_text_after_a_full_first_pass(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    assert (
        client.post(
            "/api/v2/admin/sources",
            headers=headers,
            json={
                "id": "source-delta",
                "url": "https://example.com/changelog",
                "title": "Changelog",
                "publisher": "Example",
            },
        ).status_code
        == 201
    )
    older = "\n".join(
        ["# Changelog", "", "## 2026-11-01", "- GPT supports streaming."]
        + [f"- Historical entry {index}." for index in range(40)]
    )
    sent: list[str] = []

    def record(self, source, snapshot, *args, **kwargs):
        sent.append(snapshot.content_text)
        return []

    monkeypatch.setattr(StructuredExtractionService, "extract", record)
    endpoint = "/api/v2/admin/sources/source-delta/extract"

    first = client.post(
        "/api/v2/admin/sources/source-delta/snapshots", headers=headers, json={"content": older}
    )
    assert first.status_code == 200
    assert client.post(endpoint, headers=headers, json={"maxCandidates": 5}).status_code == 200
    assert sent[-1] == older

    newer = older.replace(
        "# Changelog\n", "# Changelog\n\n## 2026-11-20\n- GPT adds tool search.\n"
    )
    second = client.post(
        "/api/v2/admin/sources/source-delta/snapshots", headers=headers, json={"content": newer}
    )
    assert second.status_code == 200
    assert second.json()["previousSnapshotId"] == first.json()["snapshotId"]
    assert client.post(endpoint, headers=headers, json={"maxCandidates": 5}).status_code == 200

    assert "- GPT adds tool search." in sent[-1]
    assert "## 2026-11-20" in sent[-1]
    assert "Historical entry 30." not in sent[-1]
    audit = client.get("/api/v2/admin/audit-log", headers=headers).json()
    latest = next(
        item
        for item in audit
        if item["action"] == "extraction.run" and item["targetId"] == second.json()["snapshotId"]
    )
    scope = latest["detail"]["providerCall"]["documentScope"]
    assert scope["mode"] == "delta"
    assert scope["sentCharacters"] < scope["documentCharacters"] / 3


def test_auto_approval_shadow_report_flags_rule_approvals_that_humans_rejected(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    # The switch stays off: candidates queue for humans, the report replays the rule.
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'shadow.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=("http://localhost:3000",),
        automation_token="test-automation-token-with-at-least-32-characters",
        environment="test",
        jwt_secret="test-jwt-secret-that-is-long-enough-for-hs256",
        fetch_allowed_hosts=("example.com",),
        extraction_api_url="https://provider.example/v1/chat/completions",
        extraction_api_key="test-provider-key",
        extraction_model="test-structured-model",
    )

    def candidate(candidate_id: str, value: str) -> CandidateCreate:
        return CandidateCreate.model_validate(
            {
                "id": candidate_id,
                "claim": {
                    "id": f"claim-{candidate_id}",
                    "text": {"zh": f"GPT 系列使用 {value}。", "en": f"GPT family uses {value}."},
                    "confidence": "unverified",
                    "sourceIds": [f"evidence-{candidate_id}"],
                    "updatedAt": "2026-11-23",
                    "subject": "GPT family",
                    "predicate": "uses",
                    "objectOrValue": value,
                },
                "evidence": [
                    {
                        "id": f"evidence-{candidate_id}",
                        "title": {"zh": "官方关系说明", "en": "Official relation note"},
                        "url": "https://example.com/shadow-relations",
                        "publisher": "Example",
                        "publishedAt": "2026-11-23",
                        "collectedAt": "2026-11-23",
                        "type": "official",
                    }
                ],
            }
        )

    with TestClient(create_app(settings)) as shadow_client:
        headers = {"X-Admin-Token": "test-admin-token"}
        assert (
            shadow_client.post(
                "/api/v2/admin/sources",
                headers=headers,
                json={
                    "id": "source-shadow",
                    "url": "https://example.com/shadow-relations",
                    "title": "Shadow relations",
                    "publisher": "Example",
                },
            ).status_code
            == 201
        )
        assert (
            shadow_client.post(
                "/api/v2/admin/sources/source-shadow/snapshots",
                headers=headers,
                json={"content": "GPT family uses MCP. GPT family uses LangChain."},
            ).status_code
            == 200
        )
        monkeypatch.setattr(
            StructuredExtractionService,
            "extract",
            lambda *args, **kwargs: [
                candidate("review-shadow-mcp", "MCP"),
                candidate("review-shadow-langchain", "LangChain"),
            ],
        )
        created = shadow_client.post(
            "/api/v2/admin/sources/source-shadow/extract",
            headers=headers,
            json={"maxCandidates": 5},
        )
        assert created.status_code == 200
        by_id = {item["id"]: item for item in created.json()}
        assert {item["status"] for item in by_id.values()} == {"pending"}

        approve = shadow_client.post(
            "/api/v2/admin/review-queue/review-shadow-mcp/approve",
            headers=headers,
            json={"expectedVersion": by_id["review-shadow-mcp"]["version"]},
        )
        assert approve.status_code == 200
        reject = shadow_client.post(
            "/api/v2/admin/review-queue/review-shadow-langchain/reject",
            headers=headers,
            json={
                "expectedVersion": by_id["review-shadow-langchain"]["version"],
                "reasonCategory": "unsupported_evidence",
            },
        )
        assert reject.status_code == 200

        assert shadow_client.get("/api/v2/admin/auto-approval-shadow").status_code == 401
        report = shadow_client.get("/api/v2/admin/auto-approval-shadow", headers=headers).json()

    outcomes = {item["reviewId"]: item["outcome"] for item in report["items"]}
    assert outcomes == {
        "review-shadow-mcp": "agreed-approval",
        "review-shadow-langchain": "false-approval",
    }
    assert report["evaluatedCount"] == 2
    assert report["falseApprovalCount"] == 1
    assert report["readyToEnable"] is False


def test_integration_status_describes_budgeted_extraction_without_secrets(tmp_path):
    secret = "budget-secret-value-never-returned"
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'budget-status.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=(),
        environment="test",
        extraction_api_url="https://provider.example/v1/chat/completions",
        extraction_api_key=secret,
        extraction_model="gpt-6.1-sol",
        extraction_generation=GenerationConfig(
            endpoint="https://provider.example/v1/chat/completions",
            api_key=secret,
            model="gpt-6.1-sol",
            budget_id="extraction-2026-11-b",
            month=datetime.now(UTC).strftime("%Y-%m"),
            currency="CNY",
            limit_units=5_000_000,
            input_rate=600_000,
            output_rate=3_000_000,
            max_calls=100,
            user_daily_calls=20,
            user_ids=("automation",),
            max_output_tokens=8192,
            billable_input_tokens=120_000,
            billable_output_tokens=8192,
        ),
        extraction_source_ids=("s-openai-api-changelog",),
    )
    with TestClient(create_app(settings)) as budget_client:
        response = budget_client.get(
            "/api/v2/admin/integrations", headers={"X-Admin-Token": "test-admin-token"}
        )
    assert response.status_code == 200
    assert secret not in response.text
    budget = response.json()["extractionBudget"]
    assert budget == {
        "endpointHost": "provider.example",
        "endpointPath": "/v1/chat/completions",
        "sameEndpointAsLegacy": True,
        "sameKeyAsLegacy": True,
        "model": "gpt-6.1-sol",
        "protocol": "openai-chat",
        "budgetId": "extraction-2026-11-b",
        "budgetMonth": datetime.now(UTC).strftime("%Y-%m"),
        "currency": "CNY",
        "sourceIds": ["s-openai-api-changelog"],
        "limitCalls": 100,
        "usedCalls": 0,
        "chargedUnits": 0,
        "limitUnits": 5_000_000,
        "blocked": False,
        "inFlight": False,
        "refusalReason": None,
        "lastCallState": None,
        "lastErrorType": None,
    }


def test_reviewed_free_form_change_predicates_reach_updates_with_a_detail(client: TestClient):
    """Extracted predicates such as feature-deprecated used to be dropped from /updates."""
    rows = [
        ("deprecation", "feature-deprecated", "fast mode", "deprecated"),
        ("rollout", "released-to", "Responses API", "availability"),
        ("static-limit", "maximum-context-window", "1M tokens", None),
    ]
    with client.app.state.database.session() as session:
        for suffix, predicate, value, _ in rows:
            claim_id = f"claim-free-{suffix}"
            evidence_id = f"evidence-free-{suffix}"
            claim = {
                "id": claim_id,
                "entityId": "e-gpt",
                "text": {"zh": f"GPT {value}", "en": f"GPT {value}"},
                "confidence": "verified",
                "sourceIds": [evidence_id],
                "updatedAt": "2026-11-24",
                "validFrom": "2026-10-30",
                "subject": "GPT",
                "predicate": predicate,
                "objectOrValue": value,
            }
            evidence = {
                "id": evidence_id,
                "title": {"zh": "官方更新日志", "en": "Official changelog"},
                "url": f"https://example.com/changelog-{suffix}",
                "publisher": "Example",
                "publishedAt": "2026-10-30",
                "collectedAt": "2026-11-23",
                "type": "official",
                "sourceExcerpt": f"GPT {value} on 2026-10-30.",
            }
            session.add(
                ReviewJobRecord(
                    id=f"review-free-{suffix}",
                    entity_id="e-gpt",
                    claim_id=claim_id,
                    claim_json=json.dumps(claim),
                    evidence_ids_json=json.dumps([evidence_id]),
                    evidence_json=json.dumps([evidence]),
                    conflict_ids_json="[]",
                    status="approved",
                    created_at=datetime.now(UTC),
                    reviewed_at=datetime.now(UTC),
                    reviewed_by="reviewer@example.com",
                    version=1,
                )
            )
        session.commit()

    changes = {change["id"]: change for change in client.get("/api/v2/updates").json()["changes"]}
    for suffix, _, value, kind in rows:
        change = changes.get(f"change-claim-claim-free-{suffix}")
        if kind is None:
            assert change is None
            continue
        assert change["kind"] == kind
        assert change["date"] == "2026-10-30"
        assert change["detail"]["after"]["en"] == value
        assert change["sourceIds"] == [f"evidence-free-{suffix}"]


def test_wildcard_extraction_scope_follows_automatic_collection(tmp_path):
    """AI_RADAR_EXTRACTION_SOURCE_IDS=* : enabling collection is enough to extract."""
    extraction_generation = GenerationConfig(
        endpoint="https://provider.example/v1/chat/completions",
        api_key="test-provider-key",
        model="gpt-6.2-sol",
        budget_id="test-wildcard-scope",
        month=datetime.now(UTC).strftime("%Y-%m"),
        currency="CNY",
        limit_units=5_000_000,
        input_rate=600_000,
        output_rate=3_000_000,
        max_calls=100,
        user_daily_calls=20,
        user_ids=("automation",),
        max_output_tokens=8192,
        billable_input_tokens=120_000,
        billable_output_tokens=8192,
    )
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'wildcard-scope.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=(),
        environment="test",
        fetch_allowed_hosts=("example.com",),
        extraction_api_url=extraction_generation.endpoint,
        extraction_api_key=extraction_generation.api_key,
        extraction_model=extraction_generation.model,
        extraction_generation=extraction_generation,
        extraction_source_ids=("*",),
        auto_extraction_max_snapshots_per_cycle=1,
    )
    with TestClient(create_app(settings)) as wildcard_client:
        headers = {"X-Admin-Token": "test-admin-token"}
        for source_id in ("source-collected", "source-manual", "source-paused"):
            assert (
                wildcard_client.post(
                    "/api/v2/admin/sources",
                    headers=headers,
                    json={
                        "id": source_id,
                        "url": f"https://example.com/{source_id}",
                        "title": source_id,
                        "publisher": "Example",
                    },
                ).status_code
                == 201
            )
            assert (
                wildcard_client.post(
                    f"/api/v2/admin/sources/{source_id}/snapshots",
                    headers=headers,
                    json={"content": f"{source_id} changelog entry."},
                ).status_code
                == 200
            )
        services = wildcard_client.app.state.services
        with wildcard_client.app.state.database.session() as session:
            session.get(SourceRecord, "source-collected").fetch_enabled = True
            paused = session.get(SourceRecord, "source-paused")
            paused.fetch_enabled = True
            paused.auto_paused_at = datetime.now(UTC)
            session.commit()
            planned = services.build_extraction_plan(session, 10, automatic_only=True)

    assert [source.id for source, _ in planned] == ["source-collected"]


def test_reviewed_spec_change_is_listed_and_adopted_onto_the_card(client: TestClient):
    headers = {"X-Admin-Token": "test-admin-token"}

    def approved(suffix: str, value: str, valid_from: str) -> None:
        claim_id = f"claim-spec-{suffix}"
        evidence_id = f"evidence-spec-{suffix}"
        claim = {
            "id": claim_id,
            "entityId": "e-claude-45",
            "text": {"zh": f"输入价格 {value}", "en": f"Input price {value}"},
            "confidence": "verified",
            "sourceIds": [evidence_id],
            "updatedAt": "2026-11-26",
            "subject": "Claude Sonnet 4.5",
            "predicate": "standard-input-price",
            "objectOrValue": value,
            "validFrom": valid_from,
        }
        evidence = {
            "id": evidence_id,
            "title": {"zh": "官方价格", "en": "Official pricing"},
            "url": f"https://example.com/pricing-{suffix}",
            "publisher": "Anthropic",
            "publishedAt": valid_from,
            "collectedAt": "2026-11-26",
            "type": "official",
            "sourceExcerpt": f"Input {value}",
        }
        with client.app.state.database.session() as session:
            session.add(
                ReviewJobRecord(
                    id=f"review-spec-{suffix}",
                    entity_id="e-claude-45",
                    claim_id=claim_id,
                    claim_json=json.dumps(claim),
                    evidence_ids_json=json.dumps([evidence_id]),
                    evidence_json=json.dumps([evidence]),
                    conflict_ids_json="[]",
                    status="approved",
                    created_at=datetime.now(UTC),
                    reviewed_at=datetime.now(UTC),
                    reviewed_by="reviewer@example.com",
                    version=1,
                )
            )
            session.commit()

    # Same price in other words: not a change. A later, lower price: a change.
    approved("same", "$3 USD per MTok", "2026-06-01")
    assert not [
        item
        for item in client.get("/api/v2/admin/spec-update-candidates", headers=headers).json()
        if item["entityId"] == "e-claude-45"
    ]
    approved("cut", "$2.50", "2026-11-20")
    [candidate] = [
        item
        for item in client.get("/api/v2/admin/spec-update-candidates", headers=headers).json()
        if item["entityId"] == "e-claude-45"
    ]
    assert candidate["field"] == "input_price"
    assert candidate["cardValue"] == "$3 / 1M tokens"
    assert candidate["factValue"] == "$2.50"
    assert candidate["claimId"] == "claim-spec-cut"

    payload = {
        "entityId": "e-claude-45",
        "field": "input_price",
        "claimId": "claim-spec-cut",
        "value": "$2.50 / 1M tokens",
    }
    assert (
        client.post("/api/v2/admin/spec-update-candidates/adopt", json=payload).status_code == 401
    )
    adopted = client.post(
        "/api/v2/admin/spec-update-candidates/adopt", headers=headers, json=payload
    )
    assert adopted.status_code == 200
    assert adopted.json()["specs"]["inputPrice"] == "$2.50 / 1M tokens"
    assert not [
        item
        for item in client.get("/api/v2/admin/spec-update-candidates", headers=headers).json()
        if item["entityId"] == "e-claude-45"
    ]
    audit = client.get("/api/v2/admin/audit-log", headers=headers).json()
    record = next(item for item in audit if item["action"] == "catalog.spec.adopted")
    assert record["detail"]["previous"] == "$3 / 1M tokens"
    assert record["detail"]["claimId"] == "claim-spec-cut"

    mismatched = {**payload, "field": "context_window"}
    assert (
        client.post(
            "/api/v2/admin/spec-update-candidates/adopt", headers=headers, json=mismatched
        ).status_code
        == 422
    )


def test_a_release_of_an_unknown_model_creates_the_entity_when_approved(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    assert (
        client.post(
            "/api/v2/admin/sources",
            headers=headers,
            json={
                "id": "source-new-model",
                "url": "https://example.com/release-notes",
                "title": "Release notes",
                "publisher": "Anthropic",
            },
        ).status_code
        == 201
    )
    page = (
        "### November 9, 2026\n\n"
        "* We launched **Claude Fable 5.2** (`claude-fable-5-2`), built for agentic work. "
        "Claude Fable 5.2 has a 1M token context window."
    )
    assert (
        client.post(
            "/api/v2/admin/sources/source-new-model/snapshots",
            headers=headers,
            json={"content": page},
        ).status_code
        == 200
    )

    def candidate(suffix, predicate, value, valid_from=None):
        excerpt = (
            "### November 9, 2026\n* We launched **Claude Fable 5.2** (`claude-fable-5-2`), built for agentic work."
            if predicate == "released-on"
            else "Claude Fable 5.2 has a 1M token context window."
        )
        return CandidateCreate.model_validate(
            {
                "id": f"review-fable-{suffix}",
                "claim": {
                    "id": f"claim-fable-{suffix}",
                    "text": {"zh": f"Claude Fable 5.2 {value}", "en": f"Claude Fable 5.2 {value}"},
                    "confidence": "unverified",
                    "sourceIds": [f"evidence-fable-{suffix}"],
                    "updatedAt": "2026-11-26",
                    "subject": "Claude Fable 5.2",
                    "predicate": predicate,
                    "objectOrValue": value,
                    "validFrom": valid_from,
                },
                "evidence": [
                    {
                        "id": f"evidence-fable-{suffix}",
                        "title": {"zh": "版本说明", "en": "Release notes"},
                        "url": "https://example.com/release-notes",
                        "publisher": "Anthropic",
                        "publishedAt": "2026-11-09",
                        "collectedAt": "2026-11-26",
                        "sourceExcerpt": excerpt,
                        "type": "official",
                    }
                ],
            }
        )

    monkeypatch.setattr(
        StructuredExtractionService,
        "extract",
        lambda *args, **kwargs: [
            candidate("release", "released-on", "2026-11-09", "2026-11-09"),
            candidate("context", "context-window", "1M token context window"),
        ],
    )
    created = client.post(
        "/api/v2/admin/sources/source-new-model/extract", headers=headers, json={"maxCandidates": 5}
    )
    assert created.status_code == 200
    by_id = {item["id"]: item for item in created.json()}
    # Both facts are kept and attributed to the proposed entity instead of being dropped.
    assert {item["entityId"] for item in by_id.values()} == {"e-claude-fable-5-2"}
    assert "新模型" in by_id["review-fable-release"]["reviewReason"]
    assert client.get("/api/v2/entities/model/claude-fable-5-2").status_code == 404

    # The release fact is approved first: the entity is created under the Claude family.
    release = client.post(
        "/api/v2/admin/review-queue/review-fable-release/approve",
        headers=headers,
        json={"expectedVersion": by_id["review-fable-release"]["version"]},
    )
    assert release.status_code == 200
    entity = client.get("/api/v2/entities/model/claude-fable-5-2").json()
    assert entity["familyId"] == "e-claude"
    assert entity["release"]["releasedAt"] == "2026-11-09"
    assert entity["release"]["apiModelIds"] == ["claude-fable-5-2"]
    assert entity["release"]["productLine"]["id"] == "claude-fable"

    # The other fact now publishes against the new entity.
    context = client.post(
        "/api/v2/admin/review-queue/review-fable-context/approve",
        headers=headers,
        json={"expectedVersion": by_id["review-fable-context"]["version"]},
    )
    assert context.status_code == 200
    audit = client.get("/api/v2/admin/audit-log", headers=headers).json()
    assert [item for item in audit if item["action"] == "catalog.entity.created-from-review"]


def test_a_release_with_no_family_to_join_becomes_an_entry_request(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
):
    headers = {"X-Admin-Token": "test-admin-token"}
    assert (
        client.post(
            "/api/v2/admin/sources",
            headers=headers,
            json={
                "id": "source-unplaced",
                "url": "https://example.com/new-vendor-notes",
                "title": "New vendor notes",
                "publisher": "Nova Labs",
            },
        ).status_code
        == 201
    )
    page = "### November 9, 2026\n\n* We launched **Zephyr-9 Pro** for agentic work."
    assert (
        client.post(
            "/api/v2/admin/sources/source-unplaced/snapshots",
            headers=headers,
            json={"content": page},
        ).status_code
        == 200
    )

    def release(suffix, subject):
        return CandidateCreate.model_validate(
            {
                "id": f"review-unplaced-{suffix}",
                "claim": {
                    "id": f"claim-unplaced-{suffix}",
                    "text": {"zh": f"{subject} 发布", "en": f"{subject} was released"},
                    "confidence": "unverified",
                    "sourceIds": [f"evidence-unplaced-{suffix}"],
                    "updatedAt": "2026-11-26",
                    "subject": subject,
                    "predicate": "released-on",
                    "objectOrValue": "2026-11-09",
                    "validFrom": "2026-11-09",
                },
                "evidence": [
                    {
                        "id": f"evidence-unplaced-{suffix}",
                        "title": {"zh": "版本说明", "en": "Release notes"},
                        "url": "https://example.com/new-vendor-notes",
                        "publisher": "Nova Labs",
                        "publishedAt": "2026-11-09",
                        "collectedAt": "2026-11-26",
                        "sourceExcerpt": page,
                        "type": "official",
                    }
                ],
            }
        )

    monkeypatch.setattr(
        StructuredExtractionService,
        "extract",
        lambda *args, **kwargs: [release("a", "Zephyr-9 Pro"), release("b", "Zephyr-9 Pro")],
    )
    for _ in range(2):
        created = client.post(
            "/api/v2/admin/sources/source-unplaced/extract",
            headers=headers,
            json={"maxCandidates": 5},
        )
        assert created.status_code == 200, created.text
        # No family to place it in, so no unpublishable fact enters the review queue.
        assert created.json() == []
    requests = [
        item
        for item in client.get("/api/v2/admin/entry-requests", headers=headers).json()
        if item["name"] == "Zephyr-9 Pro"
    ]
    # One request per model and page, however often it is extracted.
    assert len(requests) == 1
    request = requests[0]
    assert request["kind"] == "release"
    assert request["sourceUrl"] == "https://example.com/new-vendor-notes"
    # Re-extracting the same page cannot place it either, so a person handles it.
    assert request["autoState"] == "no-evidence"


def test_any_fact_about_a_proposed_model_can_be_approved_first(client: TestClient, monkeypatch):
    headers = {"X-Admin-Token": "test-admin-token"}
    client.post(
        "/api/v2/admin/sources",
        headers=headers,
        json={
            "id": "source-mythos",
            "url": "https://example.com/notes",
            "title": "Notes",
            "publisher": "Anthropic",
        },
    )
    client.post(
        "/api/v2/admin/sources/source-mythos/snapshots",
        headers=headers,
        json={
            "content": "### November 9, 2026\n* Claude Fable 5.2 launched. It supports 128k max output tokens."
        },
    )

    def candidate(suffix, predicate, value, valid_from=None):
        return CandidateCreate.model_validate(
            {
                "id": f"review-order-{suffix}",
                "claim": {
                    "id": f"claim-order-{suffix}",
                    "text": {"zh": value, "en": value},
                    "confidence": "unverified",
                    "sourceIds": [f"evidence-order-{suffix}"],
                    "updatedAt": "2026-11-26",
                    "subject": "Claude Fable 5.2",
                    "predicate": predicate,
                    "objectOrValue": value,
                    "validFrom": valid_from,
                },
                "evidence": [
                    {
                        "id": f"evidence-order-{suffix}",
                        "title": {"zh": "说明", "en": "Notes"},
                        "url": "https://example.com/notes",
                        "publisher": "Anthropic",
                        "publishedAt": "2026-11-09",
                        "collectedAt": "2026-11-26",
                        "sourceExcerpt": f"Claude Fable 5.2 {value}",
                        "type": "official",
                    }
                ],
            }
        )

    monkeypatch.setattr(
        StructuredExtractionService,
        "extract",
        lambda *args, **kwargs: [
            candidate("release", "launched-as", "2026-11-09", "2026-11-09"),
            candidate("output", "maximum-output-tokens", "128k max output tokens"),
        ],
    )
    created = {
        item["id"]: item
        for item in client.post(
            "/api/v2/admin/sources/source-mythos/extract",
            headers=headers,
            json={"maxCandidates": 5},
        ).json()
    }
    for review_id in ("review-order-output", "review-order-release"):
        approved = client.post(
            f"/api/v2/admin/review-queue/{review_id}/approve",
            headers=headers,
            json={"expectedVersion": created[review_id]["version"]},
        )
        assert approved.status_code == 200, approved.text
    audit = client.get("/api/v2/admin/audit-log", headers=headers).json()
    assert (
        len([item for item in audit if item["action"] == "catalog.entity.created-from-review"]) == 1
    )


def test_automation_adds_an_officially_announced_new_model_without_review(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'auto-new-model.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=("http://localhost:3000",),
        automation_token="test-automation-token-with-at-least-32-characters",
        environment="test",
        jwt_secret="test-jwt-secret-that-is-long-enough-for-hs256",
        fetch_allowed_hosts=("example.com",),
        extraction_api_url="https://provider.example/v1/chat/completions",
        extraction_api_key="test-provider-key",
        extraction_model="test-structured-model",
        auto_extraction_max_snapshots_per_cycle=1,
        auto_create_new_models=True,
    )
    page = (
        "### November 9, 2026\n\n"
        "* We launched **Claude Fable 5.2** (`claude-fable-5-2`), built for agentic work. "
        "Claude Fable 5.2 has a 1M token context window."
    )

    def candidate(suffix, predicate, value, valid_from=None):
        return CandidateCreate.model_validate(
            {
                "id": f"review-auto-{suffix}",
                "claim": {
                    "id": f"claim-auto-{suffix}",
                    "text": {"zh": f"Claude Fable 5.2 {value}", "en": f"Claude Fable 5.2 {value}"},
                    "confidence": "unverified",
                    "sourceIds": [f"evidence-auto-{suffix}"],
                    "updatedAt": "2026-11-26",
                    "subject": "Claude Fable 5.2",
                    "predicate": predicate,
                    "objectOrValue": value,
                    "validFrom": valid_from,
                },
                "evidence": [
                    {
                        "id": f"evidence-auto-{suffix}",
                        "title": {"zh": "版本说明", "en": "Release notes"},
                        "url": "https://example.com/release-notes",
                        "publisher": "Anthropic",
                        "publishedAt": "2026-11-09",
                        "collectedAt": "2026-11-26",
                        "sourceExcerpt": page,
                        "type": "official",
                    }
                ],
            }
        )

    with TestClient(create_app(settings)) as automatic_client:
        admin = {"X-Admin-Token": "test-admin-token"}
        automation = {"X-Automation-Token": "test-automation-token-with-at-least-32-characters"}
        assert (
            automatic_client.post(
                "/api/v2/admin/sources",
                headers=admin,
                json={
                    "id": "source-auto-new-model",
                    "url": "https://example.com/release-notes",
                    "title": "Release notes",
                    "publisher": "Anthropic",
                },
            ).status_code
            == 201
        )
        assert (
            automatic_client.post(
                "/api/v2/admin/sources/source-auto-new-model/snapshots",
                headers=admin,
                json={"content": page},
            ).status_code
            == 200
        )
        with automatic_client.app.state.database.session() as session:
            row = session.get(SourceRecord, "source-auto-new-model")
            row.fetch_enabled = True
            row.next_fetch_at = datetime.now(UTC) + timedelta(days=1)
            session.commit()
        monkeypatch.setattr(
            StructuredExtractionService,
            "extract",
            lambda *args, **kwargs: [
                candidate("release", "released-on", "2026-11-09", "2026-11-09"),
                candidate("context", "context-window", "1M token context window"),
            ],
        )
        cycle = automatic_client.post("/api/v2/automation/run-cycle", headers=automation)
        assert cycle.status_code == 200
        assert cycle.json()["result"]["extraction"]["newModelsAutoCreated"] == 1
        entity = automatic_client.get("/api/v2/entities/model/claude-fable-5-2")
        assert entity.status_code == 200
        assert entity.json()["familyId"] == "e-claude"
        queue = {
            item["id"]: item
            for item in automatic_client.get("/api/v2/admin/review-queue", headers=admin).json()
        }
        # Only the release fact is approved automatically; other facts still wait for review.
        assert queue["review-auto-release"]["status"] == "approved"
        assert queue["review-auto-release"]["reviewMethod"] == "automation"
        assert queue["review-auto-context"]["status"] == "pending"

        # A wrongly added model can be withdrawn: the entity goes, its facts are closed.
        withdrawn = automatic_client.post(
            "/api/v2/admin/entities/e-claude-fable-5-2/withdraw",
            headers=admin,
            json={"reason": "误收录，撤回"},
        )
        assert withdrawn.status_code == 200
        assert withdrawn.json() == {"retracted": 1, "rejected": 1}
        assert automatic_client.get("/api/v2/entities/model/claude-fable-5-2").status_code == 404
        # Seed entities were not created from review and cannot be withdrawn this way.
        refused = automatic_client.post(
            "/api/v2/admin/entities/e-claude/withdraw", headers=admin, json={"reason": "测试拒绝"}
        )
        assert refused.status_code == 409


@pytest.mark.parametrize(
    ("switch_on", "evidence_type"),
    [(False, "official"), (True, "news")],
)
def test_a_new_model_waits_for_review_when_the_switch_is_off_or_the_source_is_not_official(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    switch_on: bool,
    evidence_type: str,
):
    settings = Settings(
        database_url=f"sqlite:///{(tmp_path / 'manual-new-model.db').as_posix()}",
        seed_snapshot_path=SEED_PATH,
        admin_token="test-admin-token",
        cors_origins=("http://localhost:3000",),
        automation_token="test-automation-token-with-at-least-32-characters",
        environment="test",
        jwt_secret="test-jwt-secret-that-is-long-enough-for-hs256",
        fetch_allowed_hosts=("example.com",),
        extraction_api_url="https://provider.example/v1/chat/completions",
        extraction_api_key="test-provider-key",
        extraction_model="test-structured-model",
        auto_extraction_max_snapshots_per_cycle=1,
        auto_create_new_models=switch_on,
    )
    page = "### November 9, 2026\n* We launched **Claude Fable 5.2** (`claude-fable-5-2`)."
    release = CandidateCreate.model_validate(
        {
            "id": "review-manual-release",
            "claim": {
                "id": "claim-manual-release",
                "text": {"zh": "Claude Fable 5.2 发布", "en": "Claude Fable 5.2 released"},
                "confidence": "unverified",
                "sourceIds": ["evidence-manual-release"],
                "updatedAt": "2026-11-26",
                "subject": "Claude Fable 5.2",
                "predicate": "released-on",
                "objectOrValue": "2026-11-09",
                "validFrom": "2026-11-09",
            },
            "evidence": [
                {
                    "id": "evidence-manual-release",
                    "title": {"zh": "版本说明", "en": "Release notes"},
                    "url": "https://example.com/release-notes",
                    "publisher": "Anthropic",
                    "publishedAt": "2026-11-09",
                    "collectedAt": "2026-11-26",
                    "sourceExcerpt": page,
                    "type": evidence_type,
                }
            ],
        }
    )
    with TestClient(create_app(settings)) as automatic_client:
        admin = {"X-Admin-Token": "test-admin-token"}
        automation = {"X-Automation-Token": "test-automation-token-with-at-least-32-characters"}
        automatic_client.post(
            "/api/v2/admin/sources",
            headers=admin,
            json={
                "id": "source-manual-new-model",
                "url": "https://example.com/release-notes",
                "title": "Release notes",
                "publisher": "Anthropic",
            },
        )
        automatic_client.post(
            "/api/v2/admin/sources/source-manual-new-model/snapshots",
            headers=admin,
            json={"content": page},
        )
        with automatic_client.app.state.database.session() as session:
            row = session.get(SourceRecord, "source-manual-new-model")
            row.fetch_enabled = True
            row.next_fetch_at = datetime.now(UTC) + timedelta(days=1)
            session.commit()
        monkeypatch.setattr(StructuredExtractionService, "extract", lambda *a, **k: [release])
        assert (
            automatic_client.post("/api/v2/automation/run-cycle", headers=automation).status_code
            == 200
        )
        assert automatic_client.get("/api/v2/entities/model/claude-fable-5-2").status_code == 404
        queue = automatic_client.get("/api/v2/admin/review-queue", headers=admin).json()
        item = next(entry for entry in queue if entry["id"] == "review-manual-release")
        assert item["status"] == "pending"


def test_batch_reject_retired_keeps_lifecycle_facts(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    headers = {"X-Admin-Token": "test-admin-token"}
    spec = create_lifecycle_candidate(client, headers, "retired-spec", "1M")
    shutdown = create_lifecycle_candidate(client, headers, "retired-shutdown", "2026-09-01")
    with client.app.state.database.session() as session:
        row = session.get(ReviewJobRecord, shutdown["id"])
        claim = json.loads(row.claim_json)
        claim["predicate"] = "api-shutdown-record"
        row.claim_json = json.dumps(claim)
        session.commit()
    services = client.app.state.services
    original = services.get_catalog_snapshot

    def retired_snapshot(session):
        snapshot = original(session)
        entities = []
        for entity in snapshot.entities:
            if entity.id == "e-gpt":
                release = ModelReleaseMetadata(
                    generation="GPT",
                    variant="GPT",
                    release_id="gpt",
                    stage="retired",
                    last_verified_at="2026-12-07",
                )
                entity = entity.model_copy(update={"release": release})
            entities.append(entity)
        return snapshot.model_copy(update={"entities": entities})

    monkeypatch.setattr(services, "get_catalog_snapshot", retired_snapshot)

    rejected = client.post("/api/v2/admin/review-queue/batch-reject-retired", headers=headers)

    assert rejected.status_code == 200
    by_id = {item["id"]: item for item in rejected.json()}
    assert by_id[spec["id"]]["status"] == "rejected"
    assert by_id[spec["id"]]["reasonCategory"] == "outdated"
    assert shutdown["id"] not in by_id


def test_extraction_skips_retired_model_facts_but_keeps_lifecycle(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    headers = {"X-Admin-Token": "test-admin-token"}
    assert (
        client.post(
            "/api/v2/admin/sources",
            headers=headers,
            json={
                "id": "source-retired-model",
                "url": "https://example.com/retired-model",
                "title": "Retired model source",
                "publisher": "Example",
            },
        ).status_code
        == 201
    )
    page = "GPT-5 costs $10 per million output tokens. GPT-5 was deprecated on 2026-09-01."
    assert (
        client.post(
            "/api/v2/admin/sources/source-retired-model/snapshots",
            headers=headers,
            json={"content": page},
        ).status_code
        == 200
    )

    def fact(suffix, predicate, value):
        return CandidateCreate.model_validate(
            {
                "id": f"review-retired-{suffix}",
                "claim": {
                    "id": f"claim-retired-{suffix}",
                    "text": {"zh": f"GPT-5 {value}", "en": f"GPT-5 {value}"},
                    "confidence": "unverified",
                    "sourceIds": [f"evidence-retired-{suffix}"],
                    "updatedAt": "2026-12-07",
                    "subject": "GPT-5",
                    "predicate": predicate,
                    "objectOrValue": value,
                },
                "evidence": [
                    {
                        "id": f"evidence-retired-{suffix}",
                        "title": {"zh": "官方页", "en": "Official page"},
                        "url": "https://example.com/retired-model",
                        "publisher": "Example",
                        "publishedAt": "2026-12-07",
                        "collectedAt": "2026-12-07",
                        "sourceExcerpt": page,
                        "type": "official",
                    }
                ],
            }
        )

    monkeypatch.setattr(
        StructuredExtractionService,
        "extract",
        lambda *args, **kwargs: [
            fact("price", "output-price", "$10 per million tokens"),
            fact("deprecated", "deprecated-on", "2026-09-01"),
        ],
    )
    services = client.app.state.services
    original = services.get_catalog_snapshot

    def retired_snapshot(session):
        snapshot = original(session)
        entities = [
            entity.model_copy(
                update={
                    "release": ModelReleaseMetadata(
                        generation="GPT-5",
                        variant="GPT-5",
                        release_id="gpt-5",
                        stage="retired",
                        last_verified_at="2026-12-07",
                    )
                }
            )
            if entity.id == "e-gpt-5"
            else entity
            for entity in snapshot.entities
        ]
        return snapshot.model_copy(update={"entities": entities})

    monkeypatch.setattr(services, "get_catalog_snapshot", retired_snapshot)
    result = client.post(
        "/api/v2/admin/sources/source-retired-model/extract",
        headers=headers,
        json={"maxCandidates": 5},
    )

    assert result.status_code == 200, result.text
    assert [item["id"] for item in result.json()] == ["review-retired-deprecated"]


def test_model_page_skips_prices_of_models_in_its_comparison_table(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
):
    headers = {"X-Admin-Token": "test-admin-token"}
    source_id = "s-specs-e-gpt-5"
    page = "| Model | Price |\n| GPT-5 (this model) | $10 |\n| GPT | $30 |"
    assert (
        client.post(
            "/api/v2/admin/sources",
            headers=headers,
            json={
                "id": source_id,
                "url": "https://example.com/gpt-5-overview",
                "title": "GPT-5 overview",
                "publisher": "Example",
            },
        ).status_code
        == 201
    )
    assert (
        client.post(
            f"/api/v2/admin/sources/{source_id}/snapshots",
            headers=headers,
            json={"content": page},
        ).status_code
        == 200
    )

    def price(suffix, subject, value):
        return CandidateCreate.model_validate(
            {
                "id": f"review-table-{suffix}",
                "claim": {
                    "id": f"claim-table-{suffix}",
                    "text": {"zh": f"{subject} {value}", "en": f"{subject} {value}"},
                    "confidence": "unverified",
                    "sourceIds": [f"evidence-table-{suffix}"],
                    "updatedAt": "2026-12-07",
                    "subject": subject,
                    "predicate": "base-output-price",
                    "objectOrValue": value,
                },
                "evidence": [
                    {
                        "id": f"evidence-table-{suffix}",
                        "title": {"zh": "官方页", "en": "Official page"},
                        "url": "https://example.com/gpt-5-overview",
                        "publisher": "Example",
                        "publishedAt": "2026-12-07",
                        "collectedAt": "2026-12-07",
                        "sourceExcerpt": page,
                        "type": "official",
                    }
                ],
            }
        )

    monkeypatch.setattr(
        StructuredExtractionService,
        "extract",
        lambda *args, **kwargs: [
            price("own", "GPT-5", "$10"),
            price("neighbour", "GPT", "$30"),
            # The same price spelled differently is one fact, not two.
            price("own-repeat", "GPT-5", "US$10 per million tokens"),
        ],
    )
    result = client.post(
        f"/api/v2/admin/sources/{source_id}/extract",
        headers=headers,
        json={"maxCandidates": 5},
    )

    assert result.status_code == 200, result.text
    assert [item["id"] for item in result.json()] == ["review-table-own"]
