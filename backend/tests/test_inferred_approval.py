from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect

from app.database import ReviewJobRecord
from app.main import create_app

from .test_api import create_lifecycle_candidate
from .test_entry_requests import settings

HEADERS = {"X-Admin-Token": "test-admin-token"}
NOTE = "官方页写明 9B 参数并以开源权重发布，可推出能在单卡部署。"


def approve(client, candidate, **body):
    return client.post(
        f"/api/v2/admin/review-queue/{candidate['id']}/approve",
        headers=HEADERS,
        json={"expectedVersion": candidate["version"], "reason": "已核对官方页。", **body},
    )


def published(client, claim_id):
    return next(c for c in client.get("/api/v2/snapshot").json()["claims"] if c["id"] == claim_id)


def test_an_inferred_approval_is_published_as_inferred_with_its_reasoning(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        candidate = create_lifecycle_candidate(client, HEADERS, "inferred", "single-gpu")
        response = approve(client, candidate, approvalBasis="inferred", inferenceNote=NOTE)
        assert response.status_code == 200, response.text
        assert response.json()["approvalBasis"] == "inferred"
        assert response.json()["inferenceNote"] == NOTE
        assert published(client, candidate["claim"]["id"])["confidence"] == "inferred"


def test_a_stated_approval_stays_verified(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        candidate = create_lifecycle_candidate(client, HEADERS, "stated", "1M")
        assert approve(client, candidate).status_code == 200
        assert published(client, candidate["claim"]["id"])["confidence"] == "verified"


def test_an_inferred_approval_needs_an_excerpt(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        candidate = create_lifecycle_candidate(client, HEADERS, "no-note", "x")
        with client.app.state.database.session() as session:
            row = session.get(ReviewJobRecord, candidate["id"])
            row.evidence_json = row.evidence_json.replace('"GPT context-window x."', '""')
            session.commit()
        assert (
            approve(client, candidate, approvalBasis="inferred", inferenceNote=NOTE).status_code
            == 422
        )


def test_approval_basis_migration_matches_orm_and_rolls_back(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite:///{(tmp_path / 'basis.db').as_posix()}"
    monkeypatch.setenv("AI_RADAR_DATABASE_URL", url)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    command.upgrade(config, "20261205_0035")
    engine = create_engine(url)
    columns = {c["name"] for c in inspect(engine).get_columns("review_jobs")}
    fields = set(ReviewJobRecord.__table__.columns.keys())
    assert columns == fields - {"related_claim_id", "dedup_status"}
    engine.dispose()
    command.upgrade(config, "head")
    engine = create_engine(url)
    assert {c["name"] for c in inspect(engine).get_columns("review_jobs")} == fields
    engine.dispose()
    command.downgrade(config, "20261127_0034")
    engine = create_engine(url)
    columns = {c["name"] for c in inspect(engine).get_columns("review_jobs")}
    assert not columns & {"approval_basis", "inference_note"}
    engine.dispose()


def test_the_inference_note_is_optional(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        candidate = create_lifecycle_candidate(client, HEADERS, "bare", "single-gpu")
        response = approve(client, candidate, approvalBasis="inferred")
        assert response.status_code == 200, response.text
        assert response.json()["approvalBasis"] == "inferred"
        assert response.json()["inferenceNote"] is None
        assert published(client, candidate["claim"]["id"])["confidence"] == "inferred"
