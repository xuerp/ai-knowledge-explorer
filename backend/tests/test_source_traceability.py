from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.database import (
    DocumentSnapshotRecord,
    IngestionRunRecord,
    SourceDispositionEvent,
    SourceRecord,
)
from app.main import create_app
from app.schemas import DocumentIngestRequest, SourceCreate


@pytest.mark.parametrize("history", [True, False])
def test_two_restarts(tmp_path, history):
    settings = Settings(
        database_url="sqlite:///" + (tmp_path / "only-synthetic.db").as_posix(),
        seed_snapshot_path=Path("data/demo_snapshot.json").resolve(),
        admin_token="fixture",
        cors_origins=(),
    )
    key = "s-google-model-card-index"
    for cycle in range(3):
        app = create_app(settings)
        with TestClient(app):
            db = app.state.database
            service = app.state.services.ingestion
            with db.session() as session:
                if cycle == 0:
                    service.create_source(
                        session,
                        SourceCreate(
                            id=key,
                            title="Fixture",
                            url="https://example.invalid/fixture",
                            publisher="Fixture",
                        ),
                    )
                    if history:
                        for i in (1, 2):
                            service.ingest_document(
                                session,
                                key,
                                DocumentIngestRequest(
                                    content=("Synthetic fixture version " + str(i) + " ") * 25
                                ),
                            )
                else:
                    row = session.get(SourceRecord, key)
                    if history:
                        assert (
                            row.disposition == "archived"
                            and not row.fetch_enabled
                            and not row.active
                        )
                        assert (
                            row.revision == 1
                            and row.disposition_reason == "approved-retired-source"
                        )
                    else:
                        assert row is None
                    assert [
                        len(session.scalars(select(model.id).where(model.source_id == key)).all())
                        for model in (
                            DocumentSnapshotRecord,
                            IngestionRunRecord,
                            SourceDispositionEvent,
                        )
                    ] == ([2, 2, 1] if history else [0, 0, 0])
        db.dispose()


def test_attempts_inventory_and_restore(tmp_path):
    import json
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from app.fetching import FetchedDocument
    from app.model_inventory import scan
    from app.scheduler import IngestionScheduler

    docs = json.loads(
        (Path(__file__).parent / "fixtures/remaining.json").read_text(encoding="utf8")
    )
    settings = Settings(
        database_url="sqlite:///" + (tmp_path / "sources.db").as_posix(),
        seed_snapshot_path=Path("data/demo_snapshot.json").resolve(),
        admin_token="fixture",
        cors_origins=(),
        fetch_allowed_hosts=("example.org",),
    )
    sid = "test-fixture"
    headers = {"X-Admin-Token": "fixture"}
    endpoint = "/api/v2/admin/sources/dispositions"
    payload = {
        "sourceIds": [sid],
        "reason": "fixture",
        "expectedRevisions": {sid: 0},
        "action": "archive",
    }
    url = "https://example.org/models"
    app = create_app(settings)
    with TestClient(app) as client:
        service = app.state.services.ingestion
        with app.state.database.session() as s:
            service.create_source(
                s, SourceCreate(id=sid, title="Fixture", publisher="Fixture", url=url)
            )
            src = s.get(SourceRecord, sid)
            src.fetch_enabled = True
            src.last_successful_fetch_url = (
                "https://example.org/mirror?token=private&key=secret&sig=test"
            )
            now = datetime.now(UTC)
            for i in range(501):
                stamp = now - timedelta(days=i + 1)
                s.add(
                    IngestionRunRecord(
                        id=str(i),
                        source_id=sid,
                        started_at=stamp,
                        finished_at=stamp,
                        status="failed",
                        change_type="failed",
                    )
                )
            s.commit()
            fetcher = SimpleNamespace(
                fetch=lambda *a, **kw: FetchedDocument(docs[0]["text"], "text/plain", None, None)
            )
            scheduler = IngestionScheduler(fetcher, service)
            assert scheduler.run_due(s, source_id=sid, force=True).succeeded == 1
            run = service.list_runs(s, sid, 1)[0]
            assert [a["outcome"] for a in run.attempts] == ["updated", "not-checked"]
            assert not any(k in str(run.attempts) for k in ("token=", "key=", "sig="))
            rows = scan(s, app.state.services)
            assert rows == scan(s, app.state.services)
            assert any(r.get("snapshotId") == run.snapshot_id and r["reason"] for r in rows)
        assert not client.post(endpoint, json=payload, headers=headers).json()[0]["applied"]
        payload["confirm"] = True
        assert client.post(endpoint, json=payload, headers=headers).json()[0]["applied"]
        assert client.post(endpoint, json=payload, headers=headers).json()[0]["status"] == 409
    app = create_app(settings)
    with TestClient(app) as client:
        payload.update(action="restore", expectedRevisions={sid: 1})
        assert client.post(endpoint, json=payload, headers=headers).json()[0]["applied"]
        with app.state.database.session() as s:
            assert s.get(SourceRecord, sid).fetch_enabled
            assert s.get(DocumentSnapshotRecord, run.snapshot_id)
            scheduler = IngestionScheduler(fetcher, app.state.services.ingestion)
            assert scheduler.run_due(s, source_id=sid, force=True).unchanged == 1
