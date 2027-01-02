import json
import re
from pathlib import Path

import httpx
from sqlalchemy import select

from app.claim_normalization import _PREDICATE_ALIASES
from app.database import AuditLogRecord, ReviewJobRecord
from app.extraction import StructuredExtractionService
from app.extraction_filter import same_fact
from app.schemas import Claim, ClaimText

from . import test_api
from .test_extraction_meaning import CHANNEL, FEATURE, SOURCE, response

client = test_api.client


def test_aliases():
    src = (
        (Path(__file__).parents[2] / "src/domain/claim-normalization.ts")
        .read_text()
        .split("const canonicalByAlias")[0]
    )
    assert {
        k: (k, *re.findall(r'"([^"]+)"', v))
        for k, v in re.findall(r'"([^"]+)":\s*\[([^\]]+)\]', src)
    } == _PREDICATE_ALIASES


def test_pairs():
    for a, b, v in [
        ("capability-removed", "capability-updated-on", "fast mode"),
        ("input-price", "base-input-price-per-million-tokens", "$5"),
        ("output-price", "base-output-price-per-million-tokens", "$25"),
        ("supports-automatic-integration-with", "supports-automatic-connection-to", "百度搜索"),
        ("integrates-with", "supports-automatic-connection-to", "百度搜索"),
    ]:
        x = Claim.model_construct(
            entity_id="e",
            predicate=a,
            object_or_value=v,
            text=ClaimText(zh="同一条已核实的事实", en="Same fact"),
        )
        y = x.model_copy(update={"predicate": b})
        assert same_fact(x, [], y, [], False)
        for changes in [{"entity_id": "other"}, {"object_or_value": "top_p"}]:
            assert not same_fact(x, [], y.model_copy(update=changes), [], False)
        assert not same_fact(
            x.model_copy(update={"valid_from": "2024"}),
            [],
            y.model_copy(update={"valid_from": "2025"}),
            [],
            False,
        )
    assert not same_fact(
        x.model_copy(update={"predicate": "capability-added"}),
        [],
        y.model_copy(update={"predicate": "capability-removed"}),
        [],
        False,
    )


def test_attach(client, monkeypatch):
    versions = iter(["supports", "supports"])

    def handle(req):
        return response([{**FEATURE, "predicate": next(versions)}, CHANNEL])

    service = StructuredExtractionService(
        "https://example.invalid", "key", "test", transport=httpx.MockTransport(handle)
    )
    monkeypatch.setattr(client.app.state.services, "extraction", service)

    def post(path, payload):
        r = client.post(
            "/api/v2/admin/" + path, headers={"X-Admin-Token": "test-admin-token"}, json=payload
        )
        assert r.is_success, r.text
        return r.json()

    post(
        "sources",
        {
            "id": "test-meaning",
            "title": "Fixture",
            "publisher": "Fixture",
            "url": "https://example.com/meaning",
        },
    )
    base = "sources/test-meaning/"
    post(base + "snapshots", {"content": SOURCE})
    items = post(base + "extract", {"maxCandidates": 5})
    assert len(items) == 1 and "仅在 API" in items[0]["claim"]["text"]["zh"]
    if items:
        post(
            "review-queue/" + items[0]["id"] + "/approve",
            {"expectedVersion": items[0]["version"], "reason": "Test source"},
        )

    post(
        "sources",
        {
            "id": "other",
            "title": "Mirror",
            "publisher": "Mirror",
            "url": "https://example.com/other",
        },
    )
    post("sources/other/snapshots", {"content": SOURCE})
    assert post("sources/other/extract", {"maxCandidates": 5}) == []
    with client.app.state.database.session() as session:
        original = session.get(ReviewJobRecord, items[0]["id"])
        assert len(json.loads(original.evidence_json)) == 2
        assert (
            len(
                session.scalars(
                    select(AuditLogRecord).where(AuditLogRecord.action == "claim.evidence-merged")
                ).all()
            )
            == 1
        )


def test_cleanup(client, monkeypatch):
    from datetime import UTC, datetime

    test_attach(client, monkeypatch)
    with client.app.state.database.session() as session:
        target = session.scalar(
            select(ReviewJobRecord).where(
                ReviewJobRecord.status == "approved",
                ReviewJobRecord.id.like("review-%"),
                ReviewJobRecord.evidence_json.contains("example.com/other"),
            )
        )
        for i in ("one", "two"):
            claim = json.loads(target.claim_json)
            claim.update(id=i, sourceIds=[i])
            ev = json.loads(target.evidence_json)[0]
            ev.update(id=i, url="https://example.com/" + i, supportsClaimIds=[i])
            session.add(
                ReviewJobRecord(
                    id=i,
                    claim_id=i,
                    entity_id=target.entity_id,
                    status="pending",
                    claim_json=json.dumps(claim),
                    evidence_ids_json=json.dumps([i]),
                    evidence_json=json.dumps([ev]),
                    created_at=datetime.now(UTC),
                )
            )
        session.commit()

    def run(items, confirm=False):
        res = client.post(
            "/api/v2/admin/review-jobs/duplicate-cleanup",
            headers={"X-Admin-Token": "test-admin-token"},
            json={"items": items, "confirm": confirm},
        )
        assert res.status_code == 200, res.text
        return res.json()

    preview = [i for i in run([]) if i["id"] in {"one", "two"}]
    assert len(preview) == 2
    assert run(preview) == preview
    preview[0]["version"] += 1
    assert sum("skip" in i for i in run(preview, True)) == 1
    with client.app.state.database.session() as session:
        assert session.get(ReviewJobRecord, "one").status == "pending"
        assert session.get(ReviewJobRecord, "two").reason_category == "duplicate"
        original = session.scalar(
            select(ReviewJobRecord).where(ReviewJobRecord.claim_id == preview[1]["claimId"])
        )
        assert original.status == "approved" and len(json.loads(original.evidence_json)) == 3
