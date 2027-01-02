from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.database import EntryRequestRecord as Request
from app.entry_request_automation import automation_candidates, record_outcome
from app.entry_requests import list_entry_requests
from app.release_discovery import DISCOVERY_ROOTS, directory_candidates


def test_directory_filters():
    source = SimpleNamespace(id="s-openai-models", url="https://developers.openai.com")
    document = SimpleNamespace(
        content_type="text/markdown",
        final_url=None,
        links=[],
        content="[GPT](/api/docs/models/gpt-6-pro) [Other](/api/docs/models/other)",
    )
    ok, rejected = directory_candidates(source, document, DISCOVERY_ROOTS[source.id])
    assert len(ok) == 1 and rejected == {"other"}


def test_retry_and_open_models():
    engine = create_engine("sqlite://")
    from app.database import Base

    Base.metadata.create_all(engine)
    now = datetime.now(UTC)
    with Session(engine) as session:
        for i in range(3):
            session.add(
                Request(
                    id=str(i),
                    kind="release",
                    status="pending" if i < 2 else "resolved",
                    name="GPT",
                    source_url="https://example.invalid",
                    entity_type="model",
                    reason="test",
                    created_at=now - timedelta(days=6 - i),
                )
            )
        session.flush()
        row = session.get(Request, "0")
        for msg in ["first", "second"]:
            record_outcome(row, "failed", msg, now - timedelta(days=2))
        assert row.auto_attempts == 2
        assert [r.id for r in automation_candidates(session, now, 2)] == ["1", "0"]
        record_outcome(row, "failed", "second", now - timedelta(days=2))
        assert "转人工" in row.auto_detail
        assert [r.id for r in automation_candidates(session, now, 2)] == ["1"]
        assert [r.id for r in list_entry_requests(session, None, 0, 5, None, "open-release")] == [
            "1",
            "0",
        ]


def test_different_failures_exhaust_retries_and_require_action():
    from app.database import Base

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    now = datetime.now(UTC)
    with Session(engine) as session:
        row = Request(
            id="request",
            kind="visitor",
            status="pending",
            name="GPT",
            source_url="https://example.invalid",
            entity_type="model",
            reason="test",
            created_at=now - timedelta(days=7),
        )
        session.add(row)
        session.flush()
        for days, msg in [(6, "timeout"), (4, "empty"), (2, "invalid" * 400)]:
            assert automation_candidates(session, now, 2) == [row]
            record_outcome(row, "failed", msg, now - timedelta(days=days))
            session.flush()
        assert row.auto_attempts == 3
        assert row.auto_detail == ("自动处理已失败三次，已转人工处理。" + "invalid" * 400)[:2000]
        assert not automation_candidates(session, now, 2)
        assert [r.id for r in list_entry_requests(session, None, 0, 5, None, "action")] == [row.id]
