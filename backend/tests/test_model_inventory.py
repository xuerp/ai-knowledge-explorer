import json
from datetime import UTC, datetime
from types import SimpleNamespace

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.database import (
    Base,
    DocumentSnapshotRecord,
    EntryRequestRecord,
    InventoryRecord,
    SourceRecord,
)
from app.model_inventory import offline, resume, scan
from app.request_identity import classify, key


def test_identity_keeps_versions_and_does_not_infer_release():
    assert key("GPT‑5.2 Instant") == key("GPT-5.2 Instant") != key("GPT-5.3 Instant")
    assert classify("GPT‑5.2 Instant", "Introducing GPT-5.3 Instant") == "未知"
    assert classify("千帆", "千帆平台") == "非模型产品"
    assert classify("Qwen-Coder-Qoder", None) == "未知"
    assert classify("CodeBuddy", "CodeBuddy 更名为 WorkBuddy") == "改名"
    assert key("OpenCode") != key("OpenClaw")
    assert key("DeepSeek Harness") != key("DeepSeek")
    assert key("Version Fast") != key("Version Flash")
    assert not offline(["sample"])["rows"][0]["verified"]


def test_inventory_read_only_then_resume(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'inventory.db'}")
    Base.metadata.create_all(engine)
    now = datetime.now(UTC)
    url = "https://example.org/models"
    snapshot = SimpleNamespace(
        entities=[],
        claims=[],
        evidence=[SimpleNamespace(url=url, type="official", verified_at=now)],
    )
    services = SimpleNamespace(
        get_public_snapshot=lambda _: snapshot,
        fetcher=SimpleNamespace(allowed_hosts=("example.org",)),
    )
    with Session(engine) as session:
        session.add(
            SourceRecord(
                id="s",
                url=url,
                title="Models",
                publisher="Example",
                created_at=now,
                fetch_enabled=True,
            )
        )
        session.flush()
        session.add(
            DocumentSnapshotRecord(
                id="doc",
                source_id="s",
                content_hash="1",
                observed_at=now,
                content_text="Model ID: test-video-2.0\nModel ID: test-audio-1\nModel ID: old-model compared with x",
            )
        )
        session.commit()
        rows = scan(session, services)
        assert len(rows) == 2 and resume(session, services, 1) == 0
        for r in rows:
            record = session.get(InventoryRecord, r["key"])
            assert not record.confirmed
            assert json.loads(record.details)["state"] == "确认缺条目"
            record.confirmed = True
        session.commit()
        assert resume(session, services, 0) == 0
        assert resume(session, services, 1) == 1
        assert resume(session, services, 1) == 1
        assert resume(session, services, 1) == 0
        assert len(list(session.scalars(select(EntryRequestRecord)))) == 2
        assert {r["state"] for r in scan(session, services)} == {"已有在途任务"}
        rejected = session.scalar(
            select(EntryRequestRecord).where(EntryRequestRecord.name == "test-audio-1")
        )
        rejected.status = "rejected"
        rejected.active_key = None
        session.commit()
        assert {r["state"] for r in scan(session, services)} == {"已有在途任务", "有依据排除"}
        assert resume(session, services, 1) == 0
        doc = session.get(DocumentSnapshotRecord, "doc")
        doc.content_text = "Model ID: test-image-1\nModel ID: test-3D-1\nModel ID: test-embedding-1\nModel ID: test-rerank-1\nModel ID: test-other-1"
        session.commit()
        assert {r["ability"] for r in scan(session, services)} == {
            "image",
            "3D",
            "embedding",
            "rerank",
            "待核实",
        }
        services.fetcher.allowed_hosts = ()
        assert all(r["state"] == "证据不足" for r in scan(session, services))
        services.fetcher.allowed_hosts = ("example.org",)
        from pathlib import Path

        from app.database import KnowledgeEntityRecord, ReviewJobRecord
        from app.schemas import Entity

        sample = json.loads(
            (Path(__file__).resolve().parents[1] / "data/demo_snapshot.json").read_text(
                encoding="utf-8"
            )
        )["entities"][0]
        sample.update(
            id="e-test",
            name={"zh": "测试", "en": "test-image-1"},
            slug="test-image-1",
            vendor="Example",
        )
        proposal = Entity.model_validate(sample)
        job = ReviewJobRecord(
            id="pending",
            claim_id="claim",
            claim_json="{}",
            created_at=now,
            status="pending",
            evidence_ids_json="[]",
            proposed_entity_json=proposal.model_dump_json(),
        )
        session.add(job)
        session.commit()
        assert scan(session, services)[0]["state"] == "已有在途任务"
        job.status = "approved"
        session.add(
            KnowledgeEntityRecord(
                id=proposal.id,
                slug=proposal.slug,
                entity_type=proposal.type,
                payload_json=proposal.model_dump_json(),
                updated_at=now,
            )
        )
        session.commit()
        assert scan(session, services)[0]["state"] == "已建不可见或错分"
    engine.dispose()


def test_concurrent_active_key_is_unique(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy.exc import IntegrityError

    engine = create_engine(f"sqlite:///{tmp_path / 'race.db'}")
    Base.metadata.create_all(engine)
    barrier = Barrier(2)

    def submit(number):
        with Session(engine) as session:
            row = EntryRequestRecord(
                id=str(number),
                name="Test Model",
                entity_type="model",
                reason="",
                source_url="https://example.org",
                status="pending",
                created_at=datetime.now(UTC),
                active_key="one-key",
            ).remember("release", "directory" if number else "extraction")
            session.add(row)
            barrier.wait()
            try:
                session.commit()
            except IntegrityError:
                session.rollback()
                return False
            return True

    with ThreadPoolExecutor(2) as pool:
        assert sum(pool.map(submit, [0, 1])) == 1
    engine.dispose()
