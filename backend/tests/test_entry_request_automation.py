import dataclasses
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.config import Settings
from app.database import AuditLogRecord, EntryRequestRecord, SourceRecord
from app.entry_request_automation import request_kind
from app.extraction import StructuredExtractionService
from app.fetching import FetchedDocument, SafeHttpFetcher
from app.main import create_app
from app.schemas import CandidateCreate

SEED_PATH = Path(__file__).resolve().parents[1] / "data" / "demo_snapshot.json"
PAGE = "### November 9, 2026\n\nGPT-6.3 Sol has a 2M token context window for every developer."


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        database_url=f"sqlite:///{(tmp_path / 'entry-auto.db').as_posix()}",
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
        auto_extraction_max_snapshots_per_day=10,
    )


def _request(request_id: str, url: str, reason: str, name: str = "GPT-6.3 Sol"):
    return EntryRequestRecord(
        id=request_id,
        name=name,
        entity_type="model",
        source_url=url,
        reason=reason,
        status="pending",
        created_at=datetime.now(UTC) - timedelta(minutes=5),
        version=1,
    )


def _candidate(url: str) -> CandidateCreate:
    return CandidateCreate.model_validate(
        {
            "id": "review-request-context",
            "claim": {
                "id": "claim-request-context",
                "text": {"zh": "GPT 上下文 2M", "en": "GPT has a 2M context window"},
                "confidence": "unverified",
                "sourceIds": ["evidence-request-context"],
                "updatedAt": "2026-11-27",
                "subject": "GPT",
                "predicate": "context-window",
                "objectOrValue": "2M",
            },
            "evidence": [
                {
                    "id": "evidence-request-context",
                    "title": {"zh": "官方页面", "en": "Official page"},
                    "url": url,
                    "publisher": "OpenAI",
                    "publishedAt": "2026-11-09",
                    "collectedAt": "2026-11-27",
                    "sourceExcerpt": PAGE,
                    "type": "official",
                }
            ],
        }
    )


def test_request_kinds_follow_their_origin():
    def row(reason, name="X"):
        return _request("k", "https://example.com/a", reason, name)

    assert request_kind(row("Official release discovery: OpenAI. Verify.")) == "release"
    assert request_kind(row("官方目录发现新模型：OpenAI 官方模型目录出现新型号")) == "release"
    assert request_kind(row("用户请求核验一条内容")) == "verification"
    assert request_kind(row("决策资料补充请求，仅核验公开对象")) == "evidence"
    assert request_kind(row("访客希望收录这个工具，用于团队编程。")) == "visitor"


def test_cycle_turns_requests_into_review_candidates_and_closes_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    url = "https://example.com/models/gpt-6-3-sol"
    fetched: list[str] = []

    def fake_fetch(self, target, **_):
        fetched.append(target)
        return FetchedDocument(
            content=PAGE,
            content_type="text/markdown",
            etag=None,
            last_modified=None,
            final_url=target,
        )

    monkeypatch.setattr(SafeHttpFetcher, "fetch", fake_fetch)
    monkeypatch.setattr(
        StructuredExtractionService, "extract", lambda *args, **kwargs: [_candidate(url)]
    )
    automation = {"X-Automation-Token": "test-automation-token-with-at-least-32-characters"}
    admin = {"X-Admin-Token": "test-admin-token"}
    with TestClient(create_app(_settings(tmp_path))) as client:
        database = client.app.state.database
        with database.session() as session:
            session.add_all(
                [
                    _request("req-visitor", url, "访客希望收录这个模型，用于长文档。").remember(
                        "visitor", "visitor"
                    ),
                    _request(
                        "req-offlist", "https://other.example.org/x", "访客希望收录另一个对象。"
                    ),
                    _request(
                        "req-placeholder",
                        "https://airadar.rainza.cn/admin/review",
                        "用户请求核验一条内容",
                        "核验：某产品",
                    ),
                ]
            )
            session.commit()

        cycle = client.post("/api/v2/automation/run-cycle", headers=automation)
        assert cycle.status_code == 200, cycle.text
        requests = cycle.json()["result"]["extraction"]["entryRequests"]
        assert requests["attempted"] == 1
        assert requests["skipped"] == 2
        assert requests["candidatesCreated"] == 1
        assert fetched == [url]

        views = {
            item["id"]: item
            for item in client.get("/api/v2/admin/entry-requests", headers=admin).json()
        }
        visitor = views["req-visitor"]
        assert visitor["kind"] == "visitor"
        assert visitor["status"] == "in-review"
        assert visitor["autoState"] == "candidates"
        assert visitor["candidateIds"] == ["review-request-context"]
        assert visitor["candidatesOpen"] == 1
        assert views["req-offlist"]["autoState"] == "skipped"
        assert "允许名单" in views["req-offlist"]["autoDetail"]
        assert views["req-placeholder"]["kind"] == "verification"
        assert "没有可访问的官方页面" in views["req-placeholder"]["autoDetail"]

        with database.session() as session:
            source = session.scalars(select_source_by_url(url)).one()
            # A request page is never put on the collection schedule.
            assert source.fetch_enabled is False
            reservations = session.scalars(
                select_audit("extraction.reserved", "entry_request")
            ).all()
            assert len(reservations) == 1

        queue = {
            item["id"]: item
            for item in client.get("/api/v2/admin/review-queue", headers=admin).json()
        }
        job = queue["review-request-context"]
        approved = client.post(
            "/api/v2/admin/review-queue/review-request-context/approve",
            headers=admin,
            json={"expectedVersion": job["version"]},
        )
        assert approved.status_code == 200, approved.text
        second = client.post("/api/v2/automation/run-cycle", headers=automation)
        assert second.status_code == 200, second.text
        assert "entryRequests" not in second.json()["result"]["extraction"]
        with database.session() as session:
            original = session.get(EntryRequestRecord, "req-visitor")
            assert original.status == "in-review" and original.entity_id is None
            from app.database import KnowledgeEntityRecord
            from app.schemas import Entity

            target = Entity.model_validate_json(
                session.get(KnowledgeEntityRecord, job["entityId"]).payload_json
            )
            exact = _request("req-match", url, "核对目标", target.name.en).remember(
                "visitor", "visitor"
            )
            exact.status = "in-review"
            exact.auto_state = "candidates"
            exact.candidate_ids_json = original.candidate_ids_json
            session.add(exact)
            session.commit()
        third = client.post("/api/v2/automation/run-cycle", headers=automation)
        assert third.json()["result"]["extraction"]["entryRequests"]["closed"] == 1
        closed = {
            item["id"]: item
            for item in client.get("/api/v2/admin/entry-requests", headers=admin).json()
        }["req-match"]
        assert closed["status"] == "resolved"
        assert closed["entityId"] == job["entityId"]
        assert closed["candidatesApproved"] == 1
        # Handled requests are not fetched or charged again.
        assert fetched == [url]


def select_source_by_url(url: str):
    return select(SourceRecord).where(SourceRecord.url == url)


def select_audit(action: str, target_type: str):
    return select(AuditLogRecord).where(
        AuditLogRecord.action == action, AuditLogRecord.target_type == target_type
    )


def test_request_page_on_a_manual_source_is_extracted_as_requested(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A page already registered as a manual source is extracted with requested=True."""
    url = "https://example.com/models/opus"

    def fake_fetch(self, target, **_):
        return FetchedDocument(
            content=PAGE,
            content_type="text/markdown",
            etag=None,
            last_modified=None,
            final_url=target,
        )

    calls: list[tuple[str, bool]] = []

    def fake_extract(self, source, snapshot, max_candidates, *args, requested=False, **kwargs):
        calls.append((source.id, requested))
        return [_candidate(url)]

    monkeypatch.setattr(SafeHttpFetcher, "fetch", fake_fetch)
    monkeypatch.setattr(StructuredExtractionService, "extract", fake_extract)
    automation = {"X-Automation-Token": "test-automation-token-with-at-least-32-characters"}
    with TestClient(create_app(_settings(tmp_path))) as client:
        with client.app.state.database.session() as session:
            session.add(
                SourceRecord(
                    id="manual-opus",
                    url=url,
                    title="Opus",
                    publisher="Example",
                    active=True,
                    fetch_enabled=False,
                    fetch_interval_minutes=1440,
                    created_at=datetime.now(UTC),
                )
            )
            session.add(_request("req-manual", url, "", "Opus"))
            session.commit()
        cycle = client.post("/api/v2/automation/run-cycle", headers=automation)
        assert cycle.status_code == 200, cycle.text
        assert calls == [("manual-opus", True)]
        requests = cycle.json()["result"]["extraction"]["entryRequests"]
        assert requests["candidatesCreated"] == 1


def test_skipped_request_is_rechecked_after_a_day(tmp_path: Path):
    from app.entry_request_automation import automation_candidates

    with (
        TestClient(create_app(_settings(tmp_path))) as client,
        client.app.state.database.session() as session,
    ):
        row = _request("req-skip", "https://dify.ai", "")
        row.auto_state = "skipped"
        row.auto_attempted_at = datetime.now(UTC) - timedelta(hours=1)
        session.add(row)
        session.commit()
        now = datetime.now(UTC)
        assert automation_candidates(session, now, 5) == []
        later = now + timedelta(hours=24)
        assert [item.id for item in automation_candidates(session, later, 5)] == ["req-skip"]


def test_requested_model_with_only_prices_becomes_a_pending_proposal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A pricing page for a model the catalog lacks proposes it; nothing is auto-approved."""
    url = "https://example.com/pricing"
    page = "| Model | Input | Output |\n| GPT-6.3 Sol | $15 | $120 |"
    seen_catalog: list[str] = []

    def fake_fetch(self, target, **_):
        return FetchedDocument(
            content=page,
            content_type="text/markdown",
            etag=None,
            last_modified=None,
            final_url=target,
        )

    def fake_extract(self, source, snapshot, max_candidates, *args, **kwargs):
        seen_catalog.append(kwargs.get("requested_model") or "")
        return [
            CandidateCreate.model_validate(
                {
                    "id": "review-requested-price",
                    "claim": {
                        "id": "claim-requested-price",
                        "text": {"zh": "GPT-6.3 Sol 输出价格 120 美元", "en": "Output $120"},
                        "confidence": "unverified",
                        "sourceIds": ["evidence-requested-price"],
                        "updatedAt": "2026-11-30",
                        "subject": "GPT-6.3 Sol",
                        "predicate": "output-price",
                        "objectOrValue": "$120",
                    },
                    "evidence": [
                        {
                            "id": "evidence-requested-price",
                            "title": {"zh": "定价页", "en": "Pricing"},
                            "url": url,
                            "publisher": "OpenAI",
                            "publishedAt": "2026-11-30",
                            "collectedAt": "2026-11-30",
                            "sourceExcerpt": page,
                            "type": "official",
                        }
                    ],
                }
            )
        ]

    monkeypatch.setattr(SafeHttpFetcher, "fetch", fake_fetch)
    monkeypatch.setattr(StructuredExtractionService, "extract", fake_extract)
    automation = {"X-Automation-Token": "test-automation-token-with-at-least-32-characters"}
    admin = {"X-Admin-Token": "test-admin-token"}
    with TestClient(create_app(_settings(tmp_path))) as client:
        with client.app.state.database.session() as session:
            session.add(
                SourceRecord(
                    id="openai-pricing",
                    url=url,
                    title="Pricing",
                    publisher="OpenAI",
                    active=True,
                    fetch_enabled=False,
                    fetch_interval_minutes=1440,
                    created_at=datetime.now(UTC),
                )
            )
            session.add(_request("req-price", url, "", "GPT-6.3 Sol"))
            session.commit()
        cycle = client.post("/api/v2/automation/run-cycle", headers=automation)
        assert cycle.status_code == 200, cycle.text
        assert seen_catalog == ["GPT-6.3 Sol"]
        extraction = cycle.json()["result"]["extraction"]
        assert extraction["entryRequests"]["candidatesCreated"] == 1
        assert extraction["newModelsAutoCreated"] == 0
        queue = {
            item["id"]: item
            for item in client.get("/api/v2/admin/review-queue", headers=admin).json()
        }
        job = queue["review-requested-price"]
        assert job["status"] == "pending"
        assert job["entityId"] == "e-gpt-6-3-sol"
        assert "新模型" in (job["reviewReason"] or "")


def test_visitor_request_for_an_agent_adds_the_entry_and_attaches_its_facts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Not only models: an agent named verbatim on its official page is added."""
    url = "https://example.com/opencode"
    page = "OpenCode is an open source coding agent for the terminal."

    def fake_fetch(self, target, **_):
        return FetchedDocument(
            content=page,
            content_type="text/markdown",
            etag=None,
            last_modified=None,
            final_url=target,
        )

    seen: list[list[str]] = []

    def fake_extract(self, source, snapshot, max_candidates, catalog_entities=None, *a, **k):
        seen.append([entity.id for entity in catalog_entities or []])
        return []

    monkeypatch.setattr(SafeHttpFetcher, "fetch", fake_fetch)
    monkeypatch.setattr(StructuredExtractionService, "extract", fake_extract)
    automation = {"X-Automation-Token": "test-automation-token-with-at-least-32-characters"}
    admin = {"X-Admin-Token": "test-admin-token"}
    with TestClient(create_app(_settings(tmp_path))) as client:
        with client.app.state.database.session() as session:
            row = _request("req-agent", url, "访客希望收录这个编程 Agent。", "OpenCode")
            row.entity_type = "coding"
            missing = _request("req-absent", url + "/x", "访客希望收录。", "NotOnPage")
            missing.entity_type = "coding"
            session.add_all([row, missing])
            session.commit()
        # One request per cycle (one daily slot each); run one cycle per request.
        for _ in range(2):
            cycle = client.post("/api/v2/automation/run-cycle", headers=automation)
            assert cycle.status_code == 200, cycle.text
        entities = {e["id"]: e for e in client.get("/api/v2/snapshot").json()["entities"]}
        assert entities["e-opencode"]["type"] == "agent"
        assert entities["e-opencode"]["knowledge"]["officialUrl"] == url
        assert "e-notonpage" not in entities
        # The new entry is in the catalog the extraction sees, so facts can attach.
        assert any("e-opencode" in ids for ids in seen)
        views = {
            item["id"]: item
            for item in client.get("/api/v2/admin/entry-requests", headers=admin).json()
        }
        assert views["req-agent"]["entityId"] == "e-opencode"
        withdrawn = client.post(
            "/api/v2/admin/entities/e-opencode/withdraw",
            headers=admin,
            json={"reason": "误收录"},
        )
        assert withdrawn.status_code == 200, withdrawn.text


def test_request_skipped_for_its_host_is_retried_once_the_host_is_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    url = "https://example.com/dify"

    def fake_fetch(self, target, **_):
        return FetchedDocument(
            content=PAGE,
            content_type="text/markdown",
            etag=None,
            last_modified=None,
            final_url=target,
        )

    monkeypatch.setattr(SafeHttpFetcher, "fetch", fake_fetch)
    monkeypatch.setattr(
        StructuredExtractionService, "extract", lambda *args, **kwargs: [_candidate(url)]
    )
    automation = {"X-Automation-Token": "test-automation-token-with-at-least-32-characters"}
    with TestClient(create_app(_settings(tmp_path))) as client:
        with client.app.state.database.session() as session:
            # Skipped an hour ago, before example.com was on the allow-list.
            row = _request("req-was-blocked", url, "")
            row.auto_state = "skipped"
            row.auto_detail = (
                "官方页面所在域名 example.com 不在采集允许名单里，需要先把它加入名单。"
            )
            row.auto_attempted_at = datetime.now(UTC) - timedelta(hours=1)
            session.add(row)
            session.commit()
        cycle = client.post("/api/v2/automation/run-cycle", headers=automation)
        assert cycle.status_code == 200, cycle.text
        requests = cycle.json()["result"]["extraction"]["entryRequests"]
        assert requests["attempted"] == 1
        assert requests["candidatesCreated"] == 1


def test_staff_can_send_a_no_evidence_request_back_on_a_readable_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    shell = "https://example.com/models/gpt-6-3-sol"
    readable = "https://example.com/models/gpt-6-3-sol.md"
    fetched: list[str] = []

    def fake_fetch(self, target, **_):
        fetched.append(target)
        return FetchedDocument(
            content=PAGE,
            content_type="text/markdown",
            etag=None,
            last_modified=None,
            final_url=target,
        )

    results = iter([[], [_candidate(readable)]])
    monkeypatch.setattr(SafeHttpFetcher, "fetch", fake_fetch)
    monkeypatch.setattr(
        StructuredExtractionService, "extract", lambda *args, **kwargs: next(results)
    )
    automation = {"X-Automation-Token": "test-automation-token-with-at-least-32-characters"}
    admin = {"X-Admin-Token": "test-admin-token"}
    endpoint = "/api/v2/admin/entry-requests/req-shell"
    with TestClient(create_app(_settings(tmp_path))) as client:
        database = client.app.state.database
        with database.session() as session:
            session.add(
                _request("req-shell", shell, "官方目录发现新模型：OpenAI 官方模型目录出现新型号")
            )
            session.commit()
        assert client.post("/api/v2/automation/run-cycle", headers=automation).status_code == 200
        row = next(
            item
            for item in client.get("/api/v2/admin/entry-requests", headers=admin).json()
            if item["id"] == "req-shell"
        )
        assert row["autoState"] == "no-evidence"

        stale = client.post(
            f"{endpoint}/retry",
            headers=admin,
            json={"version": row["version"] - 1, "reviewerNote": "改用正文页"},
        )
        assert stale.status_code == 409
        insecure = client.post(
            f"{endpoint}/retry",
            headers=admin,
            json={
                "version": row["version"],
                "reviewerNote": "改用正文页",
                "sourceUrl": "http://example.com/x",
            },
        )
        assert insecure.status_code == 422
        retried = client.post(
            f"{endpoint}/retry",
            headers=admin,
            json={"version": row["version"], "reviewerNote": "改用正文页", "sourceUrl": readable},
        )
        assert retried.status_code == 200, retried.text
        body = retried.json()
        assert body["autoState"] is None
        assert body["status"] == "pending"
        assert body["sourceUrl"] == readable

        assert client.post("/api/v2/automation/run-cycle", headers=automation).status_code == 200
        assert fetched == [shell, readable]
        again = next(
            item
            for item in client.get("/api/v2/admin/entry-requests", headers=admin).json()
            if item["id"] == "req-shell"
        )
        assert again["autoState"] == "candidates"
        assert again["candidatesOpen"] == 1
        # A request with open candidates is not sent back again.
        blocked = client.post(
            f"{endpoint}/retry",
            headers=admin,
            json={"version": again["version"], "reviewerNote": "再试一次"},
        )
        assert blocked.status_code == 409
        with database.session() as session:
            audit = session.scalars(select_audit("entry-request.retry", "entry-request")).one()
            assert readable in audit.detail_json and shell in audit.detail_json


def test_budget_refusal_names_the_limit_and_marks_waiting_requests(tmp_path):
    """A paused cycle says which budget limit refused it, and requests say they wait."""
    from types import SimpleNamespace

    from app.entry_request_automation import mark_budget_wait
    from app.model_budget import budget_refusal_reason

    cfg = SimpleNamespace(month="2026-11", max_calls=5, effective_limit_units=100)
    row = SimpleNamespace(
        profile_sha256="p",
        blocked=False,
        used_calls=0,
        charged_units=0,
        limit_units=100,
        active_attempt_id=None,
    )
    december = datetime(2026, 12, 9, tzinfo=UTC)
    assert budget_refusal_reason(cfg, row, "p", now=december) == "budget-month-expired"
    cfg.month = "2026-12"
    assert budget_refusal_reason(cfg, row, "p", now=december) is None
    assert budget_refusal_reason(cfg, None, "p", now=december) is None
    assert budget_refusal_reason(cfg, row, "other", now=december) == "budget-changed"
    row.used_calls = 5
    assert budget_refusal_reason(cfg, row, "p", now=december) == "budget-calls-exhausted"
    row.used_calls, row.charged_units = 1, 100
    assert budget_refusal_reason(cfg, row, "p", now=december) == "budget-amount-exhausted"
    row.charged_units, row.blocked = 0, True
    assert budget_refusal_reason(cfg, row, "p", now=december) == "budget-locked"

    app = create_app(
        Settings(
            database_url=f"sqlite:///{(tmp_path / 'budget-wait.db').as_posix()}",
            seed_snapshot_path=SEED_PATH,
            admin_token="test-admin-token",
            cors_origins=(),
            automation_token="test-automation-token-with-at-least-32-characters",
            environment="test",
            jwt_secret="test-jwt-secret-that-is-long-enough-for-hs256",
        )
    )
    with TestClient(app), app.state.services.database.session() as session:
        session.add(
            EntryRequestRecord(
                id="visitor-waiting",
                name="OpenCode",
                entity_type="tool",
                source_url="https://example.com/docs",
                reason="访客建议",
                status="pending",
                created_at=datetime.now(UTC),
                version=1,
            )
        )
        session.commit()
        assert mark_budget_wait(session, "budget-month-expired") == 1
        # Marking again with the same reason does not bump the version.
        assert mark_budget_wait(session, "budget-month-expired") == 0
        session.commit()
        row = session.get(EntryRequestRecord, "visitor-waiting")
        assert row.auto_state is None
        assert row.auto_detail == "因模型预算暂停而等待：抽取预算的月份已过期。"


def test_github_repository_requests_read_the_readme_from_an_allowed_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from app.entry_request_automation import collection_url

    repo = "https://github.com/deepseek-ai/deepseek-harness"
    readme = "https://raw.githubusercontent.com/deepseek-ai/deepseek-harness/HEAD/README.md"
    assert collection_url(repo) == readme
    assert collection_url(repo + "/") == readme
    # Deeper GitHub pages and other hosts are left alone.
    assert collection_url(repo + "/issues") == repo + "/issues"
    assert collection_url("https://example.com/a/b") == "https://example.com/a/b"

    fetched: list[str] = []

    def fake_fetch(self, target, **_):
        fetched.append(target)
        return FetchedDocument(
            content=PAGE,
            content_type="text/plain",
            etag=None,
            last_modified=None,
            final_url=target,
        )

    monkeypatch.setattr(SafeHttpFetcher, "fetch", fake_fetch)
    monkeypatch.setattr(
        StructuredExtractionService, "extract", lambda *args, **kwargs: [_candidate(readme)]
    )
    settings = dataclasses.replace(
        _settings(tmp_path), fetch_allowed_hosts=("raw.githubusercontent.com",)
    )
    automation = {"X-Automation-Token": "test-automation-token-with-at-least-32-characters"}
    with TestClient(create_app(settings)) as client:
        with client.app.state.database.session() as session:
            session.add(_request("req-github", repo, "访客希望收录这个工具。", "DeepSeek Harness"))
            session.commit()
        cycle = client.post("/api/v2/automation/run-cycle", headers=automation)
        assert cycle.status_code == 200, cycle.text
        requests = cycle.json()["result"]["extraction"]["entryRequests"]
        assert requests["skipped"] == 0
        assert requests["attempted"] == 1
        assert fetched == [readme]
        with client.app.state.database.session() as session:
            row = session.get(EntryRequestRecord, "req-github")
            assert row.auto_state == "candidates"
            assert row.source_url == repo


def test_product_request_gets_a_category_on_retry_and_adds_the_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """An old "product" request adds no entry until staff fix its name and category on retry."""
    url = "https://example.com/codebuddy"
    page = "CodeBuddy is an AI coding assistant for the IDE."

    def fake_fetch(self, target, **_):
        return FetchedDocument(
            content=page,
            content_type="text/markdown",
            etag=None,
            last_modified=None,
            final_url=target,
        )

    monkeypatch.setattr(SafeHttpFetcher, "fetch", fake_fetch)
    monkeypatch.setattr(StructuredExtractionService, "extract", lambda *args, **kwargs: [])
    automation = {"X-Automation-Token": "test-automation-token-with-at-least-32-characters"}
    admin = {"X-Admin-Token": "test-admin-token"}
    endpoint = "/api/v2/admin/entry-requests/req-product"
    with TestClient(create_app(_settings(tmp_path))) as client:
        with client.app.state.database.session() as session:
            row = _request("req-product", url, "访客希望收录。", "CodeBuddy IDE")
            row.entity_type = "product"
            session.add(row)
            session.commit()
        assert client.post("/api/v2/automation/run-cycle", headers=automation).status_code == 200
        entities = {e["id"] for e in client.get("/api/v2/snapshot").json()["entities"]}
        assert "e-codebuddy" not in entities
        view = next(
            item
            for item in client.get("/api/v2/admin/entry-requests", headers=admin).json()
            if item["id"] == "req-product"
        )
        assert view["autoState"] == "no-evidence"
        bad = client.post(
            f"{endpoint}/retry",
            headers=admin,
            json={"version": view["version"], "entityType": "product"},
        )
        assert bad.status_code == 422
        retried = client.post(
            f"{endpoint}/retry",
            headers=admin,
            json={"version": view["version"], "name": " CodeBuddy ", "entityType": "coding"},
        )
        assert retried.status_code == 200, retried.text
        assert retried.json()["entityType"] == "coding"
        assert retried.json()["name"] == "CodeBuddy"
        assert client.post("/api/v2/automation/run-cycle", headers=automation).status_code == 200
        entities = {e["id"]: e for e in client.get("/api/v2/snapshot").json()["entities"]}
        assert entities["e-codebuddy"]["type"] == "agent"
