import hashlib
import json
import sys
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app import database as db
from scripts import compare_extraction_prompts as compare
from scripts import diagnose_review_and_discovery as diag


def test_readonly_and_compare(tmp_path, monkeypatch):
    path = tmp_path / "test.sqlite"
    url = "sqlite:///" + path.as_posix()
    engine = create_engine(url)
    db.Base.metadata.create_all(engine)
    now = datetime.now(UTC)
    with Session(engine) as session:
        for sid in [*compare.SOURCE_IDS[:5], "s-openai-models"]:
            session.add(
                db.SourceRecord(
                    id=sid,
                    title="Models",
                    url="https://developers.openai.com/" + sid,
                    publisher="OpenAI",
                    created_at=now,
                )
            )
            for n in range(2):
                session.add(
                    db.DocumentSnapshotRecord(
                        id=sid + str(n),
                        source_id=sid,
                        content_hash="hash" + sid + str(n),
                        content_text="[GPT](/api/docs/models/gpt-6-pro)",
                        observed_at=now,
                    )
                )
        session.add(
            db.EntryRequestRecord(
                id="visitor",
                kind="visitor",
                name="PRIVATE",
                context_json="PRIVATE",
                reason="PRIVATE",
                auto_detail="正文不可用",
                auto_state="failed",
                status="pending",
                created_at=now - timedelta(days=2),
                entity_type="model",
                source_url="https://example.invalid",
            )
        )
        session.add(
            db.AutomationRunRecord(
                id="cycle",
                worker_id="worker",
                trigger="scheduled",
                status="success",
                started_at=now - timedelta(hours=12),
                result_json=json.dumps(
                    {"extraction": {"pausedReason": "daily-limit", "errors": ["PRIVATE"]}}
                ),
            )
        )
        session.commit()
    engine.dispose()
    digest = hashlib.sha256(path.read_bytes()).digest()
    out = tmp_path / "reports"
    monkeypatch.setenv("DIAG_DATABASE_URL", url)
    monkeypatch.setattr(sys, "argv", ["diag", "--output-dir", str(out), "--cleanup-preview"])
    assert diag.main() == 0
    assert diag.main() != 0
    raw = (out / "diagnosis.json").read_text(encoding="utf8")
    assert "每日上限 1 次" in raw
    assert "PRIVATE" not in raw and "正文不可用" in raw
    assert json.loads(raw)["funnel"]["roots"]["s-openai-models"]["可以新建线索"] == 1
    assert json.loads((out / "cleanup-preview.json").read_text()) == []
    config = compare.GenerationConfig(
        endpoint="https://example.invalid/v1",
        api_key="mock",
        model="model",
        budget_id="mock",
        month=now.strftime("%Y-%m"),
        currency="USD",
        limit_units=100000000,
        input_rate=1000,
        output_rate=1000,
        max_calls=50,
        user_daily_calls=50,
        user_ids=("automation",),
        billable_input_tokens=100000,
        billable_output_tokens=4096,
    )
    engine = diag.readonly_engine()
    with Session(engine) as session:
        jobs, approved, budget = compare.prepare(session, config)
        session.expunge_all()
    engine.dispose()
    calls = []

    def provider(request):
        calls.append(request.content.decode())
        return httpx.Response(
            200,
            json={
                "model": "model",
                "choices": [
                    {"finish_reason": "stop", "message": {"content": json.dumps({"facts": []})}}
                ],
                "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
            },
        )

    for answer in ("no", "yes"):
        monkeypatch.setattr("builtins.input", lambda _, answer=answer: answer)
        compare.compare(
            jobs, approved, budget, tmp_path / answer, transport=httpx.MockTransport(provider)
        )
        if answer == "no":
            assert not calls
    assert len(calls) == 20
    assert "Return bilingual concise" in calls[0] and "Write complete standalone" in calls[1]
    assert budget.spent * 2 == budget.cap
    failures = []

    def unavailable(request):
        failures.append(1)
        return httpx.Response(503, json={"error": "unavailable"})

    stopped = compare.LocalBound(None, config)
    compare.compare(
        jobs, approved, stopped, tmp_path / "errors", transport=httpx.MockTransport(unavailable)
    )
    assert len(failures) == 40 and stopped.spent == stopped.cap
    assert hashlib.sha256(path.read_bytes()).digest() == digest


def test_rejected_directory_slugs_and_missing_snapshot(tmp_path, monkeypatch):
    path = tmp_path / "directory.sqlite"
    url = "sqlite:///" + path.as_posix()
    engine = create_engine(url)
    db.Base.metadata.create_all(engine)
    now = datetime.now(UTC)
    root = "s-openai-models"
    missing = "s-moonshot-research-index"
    base = "https://developers.openai.com/api/docs/models/"
    with Session(engine) as session:
        for sid, address in [
            (root, base),
            (missing, "https://www.kimi.ai/blog/"),
            ("known", base + "by-source/"),
        ]:
            session.add(
                db.SourceRecord(
                    id=sid,
                    title=sid,
                    publisher="OpenAI",
                    url=address,
                    created_at=now,
                    fetch_enabled=sid != missing,
                )
            )
        session.flush()
        session.add(
            db.IngestionRunRecord(
                id="run",
                source_id=missing,
                status="failed",
                change_type="unknown",
                started_at=now,
                finished_at=now,
                error="timeout PRIVATE",
            )
        )
        session.add(
            db.KnowledgeEntityRecord(
                id="e-by-id",
                slug="model",
                entity_type="model",
                updated_at=now,
                payload_json=json.dumps(
                    {"name": {"zh": "By Name", "en": "By Name"}, "aliases": ["By Alias"]}
                ),
            )
        )
        session.add(
            db.EntryRequestRecord(
                id="request",
                kind="release",
                status="pending",
                created_at=now,
                name="By Request",
                entity_type="model",
                reason="test",
                source_url=base + "by-request",
            )
        )
        slugs = ["zzz", "by-name", "by-alias", "by-id", "by-source", "by-request", "aaa", "zzz"]
        session.add(
            db.DocumentSnapshotRecord(
                id="snap",
                source_id=root,
                content_hash="h",
                content_text=" ".join(f"[item]({base}{slug})" for slug in slugs),
                observed_at=now,
            )
        )
        session.commit()
    engine.dispose()
    digest = hashlib.sha256(path.read_bytes()).digest()
    out = tmp_path / "report"
    monkeypatch.setenv("DIAG_DATABASE_URL", url)
    monkeypatch.setattr(sys, "argv", ["diag", "--output-dir", str(out), "--cleanup-preview"])
    assert diag.main() == 0
    assert hashlib.sha256(path.read_bytes()).digest() == digest
    raw = (out / "diagnosis.json").read_text(encoding="utf8")
    report = (out / "diagnosis.md").read_text(encoding="utf8")
    roots = json.loads(raw)["funnel"]["roots"]
    groups = roots[root]["被筛掉的 slug"]
    assert groups == {
        "已有实体": ["by-alias", "by-id", "by-name"],
        "已有请求或信源": ["by-request", "by-source"],
        "库里没有": ["aaa", "zzz"],
    }
    for label, values in groups.items():
        assert f"{label}（{len(values)}）：" + "、".join(values) in report
    assert roots[missing]["信源存在"] and not roots[missing]["启用"]
    assert roots[missing]["最近抓取时间"] == diag.stamp(now)
    assert roots[missing]["最近错误分类"] == "timeout"
    assert "最近错误分类 timeout" in report and "PRIVATE" not in report + raw
    assert not roots["s-openai-api-changelog"]["信源存在"]
