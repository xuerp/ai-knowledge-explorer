from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import extraction_filter as feedback
from app.database import AuditLogRecord, EntryRequestRecord, ReviewJobRecord
from app.fetching import FetchedDocument, SafeHttpFetcher
from app.main import create_app

from . import test_api
from .test_entry_request_automation import _candidate, _request, _settings

client = test_api.client

from app.extraction import StructuredExtractionService
from app.schemas import CandidateCreate


@pytest.mark.parametrize("dated_first", [True, False])
def test_same_campaign_with_partial_window(
    dated_first,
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
    anchor = "2024-06-25 至 2024-07-25，GPT-5 企业新客活动 A42 曾赠送 5000 万 Token。"

    def extracted_candidate(*args, **kwargs):
        nonlocal calls
        calls += 1
        dated = dated_first == (calls == 1)
        return [
            CandidateCreate.model_validate(
                {
                    "id": f"review-rejected-repeat-{calls}",
                    "claim": {
                        "id": f"claim-rejected-repeat-{calls}",
                        "text": {
                            "zh": anchor if dated else "GPT-5 企业新客获赠 5000 万 Token。",
                            "en": "GPT-5 enterprise offer A42 gave 50 million tokens.",
                        },
                        "confidence": "unverified",
                        "sourceIds": [f"evidence-rejected-repeat-{calls}"],
                        "updatedAt": "2026-11-29",
                        "subject": "GPT-5",
                        "predicate": "promotion",
                        "objectOrValue": "50 million tokens" if dated else "5000 万 Token",
                        "validFrom": "2024-06-25" if dated else None,
                        "validTo": "2024-07-25" if dated else None,
                    },
                    "evidence": [
                        {
                            "id": f"evidence-rejected-repeat-{calls}",
                            "title": {"zh": "官方页", "en": "Official page"},
                            "url": "https://example.com/rejected-repeat",
                            "publisher": "Example",
                            "publishedAt": "2026-11-29",
                            "collectedAt": "2026-11-29",
                            "sourceExcerpt": anchor,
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
            json={"content": f"{anchor}\nGPT-5 supports structured output. ({version})"},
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
                    "reasonCategory": "low_value",
                    "reason": "Not a fact worth publishing.",
                },
            )
            assert rejected.status_code == 200, rejected.text
        else:
            assert result.json() == []
            run = client.get("/api/v2/admin/review-feedback/runs", headers=headers).json()["items"][
                0
            ]
            assert run["rejected"] == 1
            idx = next(n for n, d in enumerate(run["details"]) if d.get("text"))
            path = f"/api/v2/admin/review-feedback/{run['id']}/{idx}/restore"
            assert client.post(path).status_code in {401, 403}
            restored = client.post(path, headers=headers)
            assert restored.status_code == 200, restored.text
            assert restored.json()["status"] in {"pending", "needs-more-evidence"}
            assert client.post(path, headers=headers).json()["id"] == restored.json()["id"]
            assert calls == 2


NOW = datetime(2026, 12, 23, 12, tzinfo=UTC)
ADMIN = {"X-Admin-Token": "test-admin-token"}
EXPIRED = "新客请于 2024-07-25 前领取 5000 万 Token。"
SPEC = "GPT-5 supports a 128K token context window."
QUEUE = "/api/v2/admin/review-queue"


@pytest.mark.parametrize("entry", ["manual", "scheduled", "request"])
@pytest.mark.parametrize("page", [EXPIRED, EXPIRED + "\n" + SPEC, SPEC])
def test_provider_boundary(entry, page, tmp_path, monkeypatch):
    url = "https://example.com/filter"
    calls = []

    def provider(self, source, snapshot, *args, **kwargs):
        calls.append(snapshot.content_text)
        self._call_metadata.set({"requestCount": 1})
        c = _candidate(url)
        c.claim.subject = "GPT-5"
        c.claim.predicate = "technical-feature"
        c.claim.object_or_value = "128K"
        c.evidence[0].source_excerpt = SPEC
        return [c]

    monkeypatch.setattr(StructuredExtractionService, "extract", provider)
    monkeypatch.setattr(
        SafeHttpFetcher,
        "fetch",
        lambda self, target, **kw: FetchedDocument(
            content=page,
            content_type="text/markdown",
            etag=None,
            last_modified=None,
            final_url=target,
        ),
    )
    with TestClient(create_app(_settings(tmp_path))) as api:
        db = api.app.state.database
        if entry == "request":
            with db.session() as session:
                session.add(
                    _request("req-filter", url, "访客希望收录模型").remember("visitor", "visitor")
                )
                session.commit()
        else:
            base = "/api/v2/admin/sources"
            assert (
                api.post(
                    base,
                    headers=ADMIN,
                    json={
                        "id": "source-filter",
                        "url": url,
                        "title": "Source",
                        "publisher": "Example",
                    },
                ).status_code
                == 201
            )
            assert (
                api.post(
                    base + "/source-filter/snapshots", headers=ADMIN, json={"content": page}
                ).status_code
                == 200
            )
        if entry == "manual":
            result = api.post(
                base + "/source-filter/extract", headers=ADMIN, json={"maxCandidates": 5}
            )
            assert result.status_code == 200, result.text
        else:
            for _ in range(2):
                result = api.post(
                    "/api/v2/automation/run-cycle",
                    headers={
                        "X-Automation-Token": "test-automation-token-with-at-least-32-characters"
                    },
                )
                assert result.status_code == 200, result.text
        expected = int(SPEC in page)
        assert [c.strip() for c in calls] == ([SPEC] if expected else [])
        with db.session() as session:
            actions = list(session.scalars(select(AuditLogRecord.action)))
            assert actions.count("extraction.reserved") == expected * (entry != "manual")
            assert actions.count("extraction.feedback") == 1
            assert bool(session.get(ReviewJobRecord, "review-request-context")) == bool(expected)
            if entry == "request":
                assert session.get(EntryRequestRecord, "req-filter").status in {
                    "pending",
                    "in-review",
                }
        run = api.get("/api/v2/admin/review-feedback/runs", headers=ADMIN).json()["items"][0]
        assert run["calls"] == run["created"] == expected
        assert run["characters"] == len(EXPIRED) * (EXPIRED in page)
        assert run["avoided"] == 1 - expected


def test_dates_and_scope():
    assert feedback.exclusion(EXPIRED, NOW) == "outdated"
    yesterday = EXPIRED.replace("2024-07-25", "2026-12-22")
    assert feedback.exclusion(yesterday, NOW.replace(hour=0)) == "outdated"
    assert feedback.exclusion(yesterday + " UTC-08", NOW.replace(hour=0)) is None
    assert feedback.exclusion(yesterday + " UTC-08", NOW.replace(hour=8)) == "outdated"
    for value in ("2026-12-23", "2027-12-23", "07-25", "2026-02-30"):
        assert not feedback.exclusion(EXPIRED.replace("2024-07-25", value), NOW)
    for text in (
        "2024-07-25 前注册的新客享有免费层",
        "历史发布和退役公告",
        EXPIRED + "支持企业试用",
        "领取资格截至 2024-07-25，权益长期有效",
        SPEC,
    ):
        assert not feedback.exclusion(text, NOW)
    assert (
        feedback.normalized("5000 万 Token")
        == feedback.normalized("50 million tokens")
        == feedback.normalized("50,000,000 tokens")
    )
    c = _candidate("https://example.com").claim
    c.predicate = "promotion"
    for other in (
        "活动 B02",
        "活动 A01 欧洲",
        "活动 A01 新用户",
        "活动 A01 延至 2027-01-01",
        "5000 万 Token",
    ):
        assert not feedback.same_event(c, c, ["活动 A01 5000 万 Token"], [other])
    assert feedback.exclusion("扫码参与抽奖！", NOW) == "low_value"


def test_dispute_and_batch(client):
    job = client.get(QUEUE + "?scope=open", headers=ADMIN).json()[0]
    route = QUEUE + "/" + job["id"]
    v = job["version"]

    def post(path, payload):
        return client.post(route + path, headers=ADMIN, json=payload)

    for reason in ("conflict", "unknown"):
        assert post("/reject", {"expectedVersion": v, "reasonCategory": reason}).status_code == 422
    payload = {"expectedVersion": v, "action": "dispute", "idempotencyKey": "dispute-01"}
    for _ in range(2):
        assert post("/conflict", payload).status_code == 200
    assert job["id"] in [
        r["id"] for r in client.get(QUEUE + "?scope=disputed&limit=20", headers=ADMIN).json()
    ]
    for path in ("/approve", "/reject"):
        assert (
            post(path, {"expectedVersion": v + 1, "reasonCategory": "duplicate"}).status_code == 409
        )
    for path in ("/batch-reject", "/batch-approve"):
        assert (
            client.post(
                QUEUE + path,
                headers=ADMIN,
                json={
                    "items": [
                        {
                            "id": job["id"],
                            "expectedVersion": v + 1,
                            "reasonCategory": "duplicate",
                            **({"evidenceVersion": "a" * 64} if path == "/batch-reject" else {}),
                        }
                    ]
                },
            ).status_code
            == 409
        )
    payload = {
        "expectedVersion": v + 1,
        "action": "resolve",
        "idempotencyKey": "resolve-01",
        "basis": "核对原文与发布时间",
    }
    for _ in range(2):
        assert post("/conflict", payload).status_code == 200
    assert not client.get(QUEUE + "?scope=disputed", headers=ADMIN).json()
    with client.app.state.database.session() as session:
        row = session.get(ReviewJobRecord, job["id"])
        assert row.reason_category is None
        assert row.version == v + 2


def test_read_only_suggestion_and_version(client):
    db = client.app.state.database
    with db.session() as session:
        candidate = _candidate("https://example.com")
        candidate.claim.text.zh = EXPIRED
        candidate.claim.predicate = "promotion"
        candidate.evidence[0].source_excerpt = EXPIRED
        candidate.entity_id = "test-entity"
        row = client.app.state.services.ingestion.submit_candidate(session, candidate)
        key = row.id
        before = list(session.scalars(select(AuditLogRecord.id)))
    path = "/api/v2/admin/review-feedback"
    assert client.get(path).status_code in (401, 403)
    items = client.get(path, headers=ADMIN).json()["items"]
    assert next(i for i in items if i["id"] == key)["reason"] == "outdated"
    with db.session() as session:
        assert before == list(session.scalars(select(AuditLogRecord.id)))

    version = next(i for i in items if i["id"] == key)["evidenceVersion"]

    def submit(v, evidence=version):
        return client.post(
            QUEUE + "/batch-reject",
            headers=ADMIN,
            json={
                "items": [
                    {
                        "id": key,
                        "expectedVersion": v,
                        "reasonCategory": "outdated",
                        "evidenceVersion": evidence,
                    }
                ]
            },
        )

    assert submit(1, "a" * 64).status_code == 409
    assert submit(2).status_code == 409
    for _ in range(2):
        assert submit(1).status_code == 200
    with db.session() as session:
        assert session.get(ReviewJobRecord, key).version == 2


@pytest.mark.parametrize(
    "reason",
    [
        "duplicate",
        "outdated",
        "low_value",
        "unsupported_evidence",
        "fact_error",
        "entity_issue",
        "low_confidence",
        "schema_error",
        "entity_unresolved",
        "retired_model",
        "conflict",
        None,
    ],
)
def test_reason_memory(reason):
    old = _candidate("https://example.com")
    fp = feedback.claim_semantic_fingerprint(old.claim, "entity")
    row = ReviewJobRecord(id="old", reason_category=reason, entity_id="entity", created_at=NOW)
    history = {fp[:2]: [(row, old.claim, old.evidence)]}
    new = old.model_copy(deep=True)
    new.evidence[0].url = "https://mirror.example.com"
    assert feedback.decision(history, "entity", new.claim, new.evidence)[0] == (
        None if reason == "retired_model" else "rejected"
    )
    assert (
        feedback.decision(history, "entity", new.claim, new.evidence, {"entity"})[0] == "rejected"
    )
    assert feedback.decision(history, "other", new.claim, new.evidence)[0] is None
    new.evidence[0].source_excerpt = "Official independent confirmation of the limit."
    if reason:
        assert feedback.decision(history, "entity", new.claim, new.evidence)[0] == (
            "dispute" if reason == "conflict" else None
        )
    new.claim.object_or_value = "32K"
    assert feedback.decision(history, "entity", new.claim, new.evidence)[0] is None


def test_scope_of_replacement():
    from types import SimpleNamespace

    candidate = _candidate("https://example.com/official")
    old = candidate.claim
    old.subject = "ChatGPT"
    old.predicate = "default-model"
    old.object_or_value = "GPT-5"
    old.text.zh = "ChatGPT 网页端登录用户的默认模型为 GPT-5。"
    other = old.model_copy(deep=True)
    other.entity_id = "chat"
    other.object_or_value = "Next"
    other.text.zh = old.text.zh.replace("GPT-5", "Next")
    other.valid_from = "2026-12-01"
    candidate.evidence[
        0
    ].source_excerpt = "2026-12-01 起，ChatGPT 网页端登录用户的默认模型 Next 取代 GPT-5。"
    snapshot = SimpleNamespace(claims=[], evidence=candidate.evidence)
    assert feedback.replacement(old, "chat", snapshot, NOW) is None
    snapshot.claims.append(other)
    assert feedback.replacement(old, "chat", snapshot, NOW) == other.id
    other.valid_from = "2027-01-01"
    assert feedback.replacement(old, "chat", snapshot, NOW) is None
    other.valid_from = "2026-12-01"
    other.text.zh = other.text.zh.replace("登录用户", "企业用户")
    assert feedback.replacement(old, "chat", snapshot, NOW) is None
    old.text.zh = "2025-08-07 首次发布 GPT-5。"
    assert feedback.replacement(old, "chat", snapshot, NOW) is None


def test_concurrent_repeated_extraction(client, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    gate = Barrier(2)

    def extract(self, source, *args, **kwargs):
        candidate = _candidate(source.url)
        candidate.claim.subject = "GPT-5"
        candidate.claim.predicate = "technical-feature"
        candidate.claim.object_or_value = "128K"
        candidate.id = "review-" + source.id
        candidate.evidence[0].source_excerpt = SPEC
        gate.wait(timeout=30)
        return [candidate]

    monkeypatch.setattr(StructuredExtractionService, "extract", extract)
    base = "/api/v2/admin/sources"
    for name in ("alpha", "beta"):
        assert (
            client.post(
                base,
                headers=ADMIN,
                json={
                    "id": name,
                    "title": name,
                    "publisher": "Example",
                    "url": "https://example.com/" + name,
                },
            ).status_code
            == 201
        )
        assert (
            client.post(
                f"{base}/{name}/snapshots", headers=ADMIN, json={"content": SPEC}
            ).status_code
            == 200
        )

    def run(name):
        return client.post(f"{base}/{name}/extract", headers=ADMIN, json={"maxCandidates": 5})

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(run, ("alpha", "beta")))
    assert all(r.status_code == 200 for r in responses)
    assert sorted(len(r.json()) for r in responses) == [0, 1]
    runs = client.get("/api/v2/admin/review-feedback/runs", headers=ADMIN).json()["items"]
    assert sum(r["merged"] for r in runs) == 1
