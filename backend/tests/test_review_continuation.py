import json

import httpx
import pytest
from sqlalchemy import select

from app.database import ExtractionContinuation
from app.extraction import (
    CoverageIncomplete,
    ExtractionUnavailableError,
    StructuredExtractionService,
)
from app.extraction_filter import same_fact
from app.spec_verification import spec_basis

from . import test_api
from .test_extraction_coverage import fact, records, response
from .test_spec_verification import _claim, _entity

client = test_api.client


@pytest.mark.parametrize(
    ("n", "limit", "budgets"),
    [(2, 5, [2, 3]), (3, 5, [1, 2, 2]), (5, 5, [1] * 5), (6, 5, [5]), (2, 1, [1]), (9, 5, [])],
)
def test_segments(n, limit, budgets):
    calls = []

    def handle(req):
        prompt = json.loads(req.content)["messages"][1]["content"]
        size = int(prompt.split("Maximum facts: ")[1].splitlines()[0])
        calls.append(size)
        return response([fact(f"Model{len(calls)}A{i}") for i in range(size)])

    service = StructuredExtractionService(
        "https://example.invalid", "key", "test", transport=httpx.MockTransport(handle)
    )
    source, snapshot = records(
        "".join(
            (
                "x" * 2000
                + "\n"
                + "".join(f"Model{j}A{i} has a 128K context window.\n" for i in range(5))
            ).ljust(59000, "x")
            for j in range(1, n + 1)
        )
    )
    if n > 8:
        with pytest.raises(ExtractionUnavailableError, match="document_too_large"):
            service.extract(source, snapshot, limit)
    elif n > limit:
        with pytest.raises(CoverageIncomplete) as exc:
            service.extract(source, snapshot, limit, capacity_limited=limit == 1)
        assert len(exc.value.held) == limit
        assert exc.value.reason == ("审核容量不足" if limit == 1 else "名额用满")
    else:
        service.extract(source, snapshot, limit)
    assert calls == budgets


@pytest.mark.parametrize("change", [False, True])
def test_held_until_complete(client, monkeypatch, change):
    prompts = []

    def handle(req):
        prompt = json.loads(req.content)["messages"][1]["content"]
        prompts.append(prompt)
        return response([fact("GPT-5", "128K" if "128K context window." in prompt else "256K")])

    service = StructuredExtractionService(
        "https://example.invalid", "key", "test", transport=httpx.MockTransport(handle)
    )
    monkeypatch.setattr(client.app.state.services, "extraction", service)
    base = "/api/v2/admin/sources"

    def post(path, payload):
        return client.post(base + path, headers={"X-Admin-Token": "test-admin-token"}, json=payload)

    assert (
        post(
            "",
            {
                "id": "test-doc",
                "title": "Example",
                "publisher": "Example",
                "url": "https://example.com/doc",
            },
        ).status_code
        == 201
    )
    tail = "GPT-5 has a 256K context window."
    assert (
        post(
            "/test-doc/snapshots",
            {"content": "GPT-5 has a 128K context window.\n" + "background\n" * 6000 + tail},
        ).status_code
        == 200
    )
    first = post("/test-doc/extract", {"maxCandidates": 1})
    assert first.status_code == 503, first.text
    with client.app.state.database.session() as db:
        row = db.scalar(select(ExtractionContinuation))
        assert row.completed_segments == 1 and row.status == "pending"
    if change:
        assert post("/test-doc/snapshots", {"content": tail}).status_code == 200
    last = post("/test-doc/extract", {"maxCandidates": 1})
    assert last.status_code == 200, last.text
    assert len(prompts) == 2 and tail in prompts[-1]
    assert len(last.json()) == (1 if change else 2), last.text
    with client.app.state.database.session() as db:
        assert db.scalar(select(ExtractionContinuation)).status == (
            "discarded" if change else "completed"
        )


def test_spec_regression():
    entity = _entity(input_price="$2.50 / 1M tokens")
    current = _claim("now", "standard-input-price", "$2.50", "2026-11-01")
    for start, end, value in [
        (None, None, "$3"),
        ("2026-09-01", None, "$3"),
        ("2026-12-01", "2026-12-02", "$3"),
        ("2099-01-01", None, "$3"),
        ("2026-12-01", None, "$3 / 1K"),
    ]:
        old = _claim("old", "standard-input-price", value, start)
        old.updated_at = "2026-12-27"
        old.valid_to = end
        for claims in ([old, current], [current, old]):
            assert spec_basis(entity, claims)[0].claim.id == "now"
    assert not spec_basis(
        entity, [current, _claim("other", "standard-input-price", "$3", "2026-11-01")]
    )
    assert not spec_basis(entity, [_claim("old", "standard-input-price", "$3", None)])
    from types import SimpleNamespace

    evidence = [SimpleNamespace(source_excerpt="GPT-5 input $2.50 / 1M")]
    assert same_fact(
        current.model_copy(update={"valid_from": None}), evidence, current, evidence, False
    )


def test_stale_adoption(client):
    from app.database import SpecAdoptionEvent

    test_api.test_reviewed_spec_change_is_listed_and_adopted_onto_the_card(client)
    response = client.post(
        "/api/v2/admin/spec-update-candidates/adopt",
        headers={"X-Admin-Token": "test-admin-token"},
        json={
            "entityId": "e-claude-45",
            "field": "input_price",
            "claimId": "claim-spec-cut",
            "expectedClaimId": "claim-spec-cut",
            "expectedValue": "$3 / 1M tokens",
        },
    )
    assert response.status_code == 409
    with client.app.state.database.session() as session:
        event = session.scalars(select(SpecAdoptionEvent)).one()
        assert event.previous_value == "$3 / 1M tokens" and event.new_value == "$2.50 / 1M tokens"
        assert event.actor and event.claim_id == "claim-spec-cut"


def test_same_budget_replay():
    from pathlib import Path

    docs = {
        item["case"]: item["text"]
        for item in json.loads(
            (Path(__file__).parent / "fixtures" / "remaining.json").read_text("utf8")
        )
    }
    lines = [docs["api"], docs["price"], "fixture-A-1 retires on 2026-12-02.", docs["repeat"]]

    def handle(req):
        prompt = json.loads(req.content)["messages"][1]["content"]
        assert "Maximum facts: 1" in prompt
        item = fact("fixture-A-2", "图片输入")
        item.update(
            predicate="supports",
            textZh="fixture-A-2 仅 API 入口支持图片输入",
            textEn="fixture-A-2 supports images via API only.",
        )
        if lines[1] in prompt:
            item.update(
                predicate="input-price", objectOrValue="$3", textZh=lines[1], textEn=lines[1]
            )
        if lines[2] in prompt:
            item.update(
                subject="fixture-A-1",
                predicate="retirement",
                objectOrValue="2026-12-02",
                textZh=lines[2],
                textEn=lines[2],
            )
        return response([item])

    service = StructuredExtractionService(
        "https://example.invalid", "key", "test", transport=httpx.MockTransport(handle)
    )
    batch = [service.extract(*records(line), 1)[0] for line in lines]
    batch[0].claim.valid_from = "2026-11-02"
    assert batch[0].claim.subject == "fixture-A-2" and "仅 API" in batch[0].claim.text.zh
    assert batch[1].claim.object_or_value == "$3" and batch[2].claim.subject == "fixture-A-1"
    # Previous rule required equal dates even for identical passages.
    assert batch[0].claim.valid_from != batch[3].claim.valid_from
    assert same_fact(batch[3].claim, batch[3].evidence, batch[0].claim, batch[0].evidence, False)
