import json
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from app.database import (
    DecisionEvidenceRequestRecord,
    EntryRequestRecord,
    ResearchEvidenceNotice,
    ResearchRecord,
    ReviewJobRecord,
    SourceRecord,
)
from app.decision_citation_scope import explicit_mismatch
from app.extraction_filter import same_fact
from app.model_inventory import scan
from app.schemas import CandidateCreate

from . import test_decision_guidance
from .test_actionable_report import SCREENSHOT, Scenario, create, enable
from .test_decision_citation_scope import fact

api = test_decision_guidance.api
ADMIN = {"X-Admin-Token": "guidance-test-admin"}


def test_remaining_flow(api):
    client, owner, other = api
    services = client.app.state.services
    docs = {
        d["case"]: d["text"]
        for d in json.loads(
            (Path(__file__).parent / "fixtures/remaining.json").read_text(encoding="utf8")
        )
    }
    base = "/api/v2/admin/"

    def post(path, body):
        r = client.post(base + path, headers=ADMIN, json=body)
        assert r.is_success, r.text
        return r.json()

    post(
        "sources",
        {
            "id": "test-directory",
            "title": "Fixture",
            "publisher": "Fixture",
            "url": "https://example.org/models",
        },
    )
    directory = post("sources/test-directory/snapshots", {"content": docs["directory"]})
    with client.app.state.database.session() as s:
        s.get(SourceRecord, "test-directory").fetch_enabled = True
        s.commit()
        rows = scan(s, services)
        assert rows == scan(s, services)
        versions = {r["name"] for r in rows if r.get("snapshotId") == directory["snapshotId"]}
        assert versions == {"fixture-A-1", "fixture-A-2"}
        lead = next(r for r in rows if r["name"] == "fixture-A-2")
    document = post("sources/test-directory/snapshots", {"content": docs["api"]})
    assert (
        post("sources/test-directory/snapshots", {"content": docs["repeat"]})["changeType"]
        == "unchanged"
    )
    from . import test_review_continuation

    test_review_continuation.test_spec_regression()
    generator = Scenario("A")
    enable(api, generator)
    saved = create(api, SCREENSHOT, candidateEntityIds=["e-gpt"])
    path = "/api/v2/research/" + saved["id"]
    assert saved["decision"]["modelLed"]["readiness"] == "needs-verification"
    assert "evidenceChanges" not in client.get(path, headers=owner).json()
    target = "e-gpt"
    image = fact("fixture-image", target, docs["api"], "input_modality", "image")
    repeat = fact("repeat", target, docs["repeat"], "input_modality", "image")
    assert same_fact(image.claim, image.evidence, repeat.claim, repeat.evidence, True)
    job = post(
        "review-candidates",
        CandidateCreate(
            id="review-fixture", entity_id=target, claim=image.claim, evidence=image.evidence
        ).model_dump(by_alias=True, mode="json"),
    )
    assert "仅 API" in str(job)
    assert lead["name"] in image.claim.text.zh and document["snapshotId"] != directory["snapshotId"]

    with client.app.state.database.session() as s:
        for kind in ("verification", "release", "evidence", "visitor"):
            s.add(
                EntryRequestRecord(
                    id=kind,
                    kind=kind,
                    entity_type="model",
                    name=lead["name"],
                    source_url=lead["sourceUrl"],
                    reason=SCREENSHOT,
                    target_id=target,
                    candidate_ids_json=json.dumps([job["id"]]),
                    created_at=datetime.now(UTC),
                )
            )
        s.flush()
        s.add(
            DecisionEvidenceRequestRecord(
                id="evidence",
                research_id=saved["id"],
                user_id=s.get(ResearchRecord, saved["id"]).user_id,
                candidate_id=target,
                dimensions_json=json.dumps(["input-modalities", "tools"]),
            )
        )
        s.commit()

    def gaps():
        data = client.get(base + "knowledge-gaps", headers=ADMIN).json()
        assert {r["requests"][0] for r in data} >= {
            "verification",
            "release",
            "evidence",
            "visitor",
        }
        return {
            r["dimension"]
            for r in data
            if r["requests"] == ["evidence"] and job["id"] in r["reviews"]
        }

    assert gaps() == {"input-modalities", "工具调用"}
    assert client.get(base + "knowledge-gaps", headers=owner).status_code == 403
    assert SCREENSHOT not in client.get(base + "knowledge-gaps", headers=ADMIN).text
    post(
        "review-queue/review-fixture/approve",
        {"expectedVersion": job["version"], "reason": "Verified fixture"},
    )
    with client.app.state.database.session() as s:
        approved = next(
            c for c in services.get_public_snapshot(s).claims if c.id == "fixture-image"
        )
        assert (
            approved.entity_id == target and s.get(ReviewJobRecord, job["id"]).status == "approved"
        )
        assert explicit_mismatch("聊天产品支持图片输入", [approved])
        assert not explicit_mismatch("API 支持图片输入", [approved])
    assert gaps() == {"工具调用"}
    report = client.get(path, headers=owner).json()
    assert any(c["kind"] == "新增" and c["id"] == approved.id for c in report["evidenceChanges"])
    assert "evidenceChanges" not in client.get(path, headers=owner).json()
    assert client.get(path + "/original", headers=other).status_code == 404
    original = client.get(path + "/original", headers=owner).json()
    assert original["claimIds"] == saved["claimIds"] and original["summary"] == saved["summary"]
    assert len(generator.calls) == 2

    class FollowUp(Scenario):
        def analyze(self, task, citations, *args, **kwargs):
            ordered = sorted(citations, key=lambda item: item.claim.id != approved.id)
            return super().analyze(task, ordered, *args, **kwargs)

    enable(api, FollowUp("B"))
    revised = create(
        api,
        "用 API 核对 fixture-A-2 图片输入，" + SCREENSHOT,
        candidateEntityIds=[target],
        inputModalities=["image"],
    )
    assert revised["id"] != saved["id"]
    assert approved.id in revised["claimIds"]
    assert approved.id in revised["decision"]["modelLed"]["candidates"][0]["points"][0]["claimIds"]
    slug = client.post(path + "/publish", headers=owner).json()["publishedSlug"]
    shared = client.get("/api/v2/share/" + slug, headers=other).json()
    assert "evidenceChanges" not in shared and "original" not in shared
    assert client.get(base + "public-coverage", headers=other).status_code == 403
    matrix = client.get(base + "public-coverage", headers=ADMIN).json()
    assert matrix["rows"] and SCREENSHOT not in str(matrix)
    assert any(r["label"] == "输入" and r["known"] for r in matrix["rows"])
    assert len({r["group"] for r in matrix["rows"]}) == 6
    public = services.get_public_snapshot
    for state, kind in [("conflict", "冲突"), (None, "撤回")]:

        def changed(session, state=state):
            snapshot = public(session)
            claims = [c for c in snapshot.claims if c.id != "fixture-image"]
            if state:
                claims.append(approved.model_copy(update={"confidence": state}))
            return snapshot.model_copy(update={"claims": claims})

        services.get_public_snapshot = changed
        changes = client.get(path, headers=owner).json()["evidenceChanges"]
        assert any(c["kind"] == kind and c["id"] == approved.id for c in changes)
        assert "evidenceChanges" not in client.get(path, headers=owner).json()
    services.get_public_snapshot = public
    assert "evidenceChanges" not in client.get(path, headers=owner).json()
    assert client.delete(path, headers=owner).is_success
    with client.app.state.database.session() as s:
        assert not s.scalar(select(ResearchEvidenceNotice))
        assert s.get(ReviewJobRecord, job["id"]).status == "approved"


def test_public_matrix_separates_expired_absent_and_explicit_negative(api):
    from app.public_coverage import coverage

    client, _, _ = api
    with client.app.state.database.session() as s:
        snapshot = client.app.state.services.get_public_snapshot(s)
        base = next(e for e in snapshot.entities if e.id == "e-gpt")
        entities = [base.model_copy(update={"id": str(i), "model_kind": "image"}) for i in range(5)]
        entries = [
            fact("f" + str(i), str(i), "fixture", "editing", value)
            for i, value in enumerate(["yes", "unsupported", "yes", "yes"])
        ]
        entries[2].claim.valid_to = "2020-01-01"
        entries[3].claim.confidence = "conflict"
        sample = snapshot.model_copy(
            update={
                "entities": [*entities, entities[0]],
                "claims": [e.claim for e in entries],
                "evidence": [e.evidence[0] for e in entries],
            }
        )
        rows = coverage(s, sample)["rows"]
        cell = next(r for r in rows if r["group"] == "图像与视频生成" and r["label"] == "编辑")
        assert (cell["known"], cell["negative"], cell["unknown"]) == (1, 1, 3)
