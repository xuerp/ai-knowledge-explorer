"""E1. Request-local evidence accounting with no external provider or persistent DB."""

import json
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from sqlalchemy import event, select
from sqlalchemy.exc import IntegrityError

from app import decision_trace as trace
from app.answer_generation import AnswerResult
from app.database import ResearchDecisionTraceRecord as TraceRow
from app.database import ResearchRecord, UserRecord
from app.decision_model_led import run_model_led
from app.engagement import EngagementService
from app.generation_runtime import BudgetedAnswerGenerator
from app.model_budget import ModelBudgetBusy, ModelBudgetUnavailable
from app.rag import RagSearchResult
from app.schemas import RetrievalDiagnostics
from tests.test_answer_generation import valid_payload
from tests.test_decision_citation_scope import (  # noqa: F401
    FACTS,
    SNAP,
    TRY,
    ScopeGenerator,
    candidate,
    fact,
    offline,
)
from tests.test_decision_guidance import answer, api, create  # noqa: F401
from tests.test_decision_model_led import SCREENSHOT, enable, payload, point
from tests.test_generation_runtime import setup  # noqa: F401

pytestmark = pytest.mark.usefixtures("offline")
DEMO = "匿名哨兵 private@example.invalid task-file.pdf https://internal.invalid/ sk-demo-secret"
RAW = payload(
    headlineZh="试用",
    headlineEn="Try",
    summary=TRY,
    firstSteps=[{**TRY, "check": "Verify output", "ifFails": "Check manually"}],
    candidates=[candidate(point("X supports timestamps", claim_ids=["ok"]))],
).model_dump_json(by_alias=True)


def outcome_data(recorder, outcome, saved=FACTS):
    result = AnswerResult("demo", "generated" if outcome and outcome.analysis else "extractive")
    return json.loads(trace.serialize(recorder, outcome, result, saved, "a" * 32))


class Synthetic:
    def __init__(self, *outputs):
        self.outputs = iter(outputs)
        self.calls = []

    def analyze(self, task, citations, *args, **kwargs):
        self.calls.append([c.claim.id for c in citations])
        return next(self.outputs)


@pytest.mark.parametrize("mode", ["ok", "empty", "failed", "not-run"])
def test_t09_actual_order_overflow_fit_and_expansion(mode):
    initial = [FACTS[0]] + [fact(f"k{i}", "X", "长" * 980) for i in range(46)]
    broad = [FACTS[1], FACTS[0], fact("retired", "absent", "retired")]
    generator = Synthetic(RAW)
    service = EngagementService()
    service.answer_service.generator = generator
    service.retriever = Mock()
    if mode == "failed":
        service.retriever.search.side_effect = RuntimeError(DEMO)
    else:
        service.retriever.search.return_value = RagSearchResult(
            broad if mode == "ok" else [], RetrievalDiagnostics()
        )
    with trace.collect(True, SNAP) as recorder:
        trace.observe("initial", initial, ["X"])
        outcome = None
        if mode != "not-run":
            outcome = service._model_led(
                Mock(),
                SNAP,
                SimpleNamespace(decision_context=None, question="demo", language="en"),
                RagSearchResult(initial, RetrievalDiagnostics()),
                "demo",
            )
            assert service.retriever.search.call_args.kwargs["limit"] == 24
        data = outcome_data(recorder, outcome, initial)
    stages = data["stages"]
    assert stages["initial"]["total"] == 47
    expanded = stages["expanded"]
    assert expanded["status"] == {"ok": "observed", "empty": "observed"}.get(mode, mode)
    assert expanded["total"] == {"ok": 3, "empty": 0}.get(mode)
    if mode == "not-run":
        assert stages["fitted"]["total"] is None and not data["attempts"]
        return
    merged = stages["merged"]
    assert (
        merged["inputs"]
        == merged["unavailable"]["total"] + merged["duplicates"]["total"] + merged["total"]
    )
    assert merged["total"] == 40 + merged["overflow"]["total"]
    if mode == "ok":
        assert merged["ids"][:2] == ["release", "ok"]
        assert merged["unavailable"]["ids"] == ["retired"]
        assert merged["duplicates"]["ids"] == ["ok"]
    if mode == "failed":
        assert expanded["reason"] == "fallback-initial" and merged["inputs"] == 47
    assert stages["top40"]["total"] == 40
    fitted = stages["fitted"]
    assert 0 < fitted["total"] < 40 and fitted["total"] + fitted["removed"]["total"] == 40
    assert generator.calls == [fitted["ids"]]
    assert data["attempts"][0]["sent"] is None


def runtime(pair, protocol, outputs):
    database, cfg = pair
    if protocol == "anthropic-messages":
        cfg = replace(cfg, protocol=protocol, endpoint="https://provider.example/v1/messages")
    calls = []
    responses = iter(outputs)

    def handler(request):
        body = json.loads(request.content)
        calls.append(body)
        raw = next(responses)
        if raw == "timeout":
            raise httpx.ReadTimeout(DEMO)
        if raw == "error":
            return httpx.Response(503, text=DEMO)
        if protocol == "anthropic-messages":
            return httpx.Response(
                200,
                json={
                    "model": cfg.model,
                    "stop_reason": "end_turn",
                    "usage": {"input_tokens": 100, "output_tokens": 50},
                    "content": [{"type": "text", "text": raw}],
                },
            )
        return httpx.Response(
            200,
            json={
                "model": cfg.model,
                "usage": {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
                "choices": [{"finish_reason": "stop", "message": {"content": raw}}],
            },
        )

    generator = BudgetedAnswerGenerator(database, cfg, transport=httpx.MockTransport(handler))
    generator.budget.reserve = Mock(wraps=generator.budget.reserve)
    generator.budget.finish = Mock(wraps=generator.budget.finish)
    return generator, calls


def exercise(gen, task=DEMO, enabled=True, owner="test-owner"):
    with trace.collect(enabled, SNAP) as recorder:
        outcome = run_model_led(gen, task, FACTS, SNAP, None, "en", user_id=owner)
        data = outcome_data(recorder, outcome) if enabled else None
    return outcome, data


@pytest.mark.parametrize("protocol", ["openai-chat", "anthropic-messages"])
@pytest.mark.parametrize(("case", "sent"), [("timeout", None), ("error", True), ("success", True)])
def test_t10_transport_response_boundary(setup, protocol, case, sent):  # noqa: F811
    gen, calls = runtime(setup, protocol, [RAW if case == "success" else case])
    result, data = exercise(gen)
    (attempt,) = data["attempts"]
    assert attempt["sent"] is sent and attempt["reserved"] and attempt["adapter"]
    assert attempt["httpStatus"] == {"success": 200, "error": 503}.get(case)
    assert bool(result.analysis) == (case == "success") == attempt["accepted"]
    assert len(calls) == gen.budget.finish.call_count == 1
    assert attempt["evidence"]["ids"] == [c.claim.id for c in FACTS]
    assert "private@" not in str(data)


@pytest.mark.parametrize("reason", ["missing", "denied", "oversized", "busy", "exhausted"])
def test_t10_presend_failures(setup, reason):  # noqa: F811
    gen, calls = runtime(setup, "openai-chat", [])
    if reason in ("busy", "exhausted"):
        exc = ModelBudgetBusy if reason == "busy" else ModelBudgetUnavailable
        gen.budget.reserve.side_effect = exc(DEMO)
    outcome, data = exercise(
        None if reason == "missing" else gen,
        "大" * 100000 if reason == "oversized" else "task",
        owner="denied" if reason == "denied" else "test-owner",
    )
    assert not outcome.analysis and not calls and not gen.budget.finish.called
    assert data["reason"] == outcome.fallback_reason
    if reason in ("missing", "denied"):
        assert not data["attempts"] and data["stages"]["fitted"]["status"] == "not-run"
    else:
        (attempt,) = data["attempts"]
        assert attempt["sent"] is False and not attempt["reserved"]
        if reason == "oversized":
            assert data["stages"]["fitted"]["overLimit"] and not gen.budget.reserve.called


@pytest.mark.parametrize(("second", "accepted"), [(RAW, True), ("{", False)])
def test_t11_corrective_retry_keeps_both_requests(setup, second, accepted):  # noqa: F811
    gen, calls = runtime(setup, "openai-chat", ["{", second])
    outcome, data = exercise(gen)
    a, b = data["attempts"]
    assert bool(outcome.analysis) == accepted and b["accepted"] == accepted
    assert a["reason"] == "output-not-json" and not a["accepted"]
    assert a["sent"] and b["sent"] and a["evidence"] == b["evidence"]
    assert len(calls) == gen.budget.finish.call_count == 2
    assert "previousAttemptError" not in str(data)


@pytest.mark.parametrize("raw", [RAW, "error"])
def test_t11_instrumentation_failure_never_changes_settlement(setup, monkeypatch, raw):  # noqa: F811
    gen, calls = runtime(setup, "openai-chat", [raw, raw])
    old, _ = exercise(gen, enabled=False)
    monkeypatch.setattr(trace.DecisionTrace, "response", Mock(side_effect=RuntimeError(DEMO)))
    new, data = exercise(gen)
    assert data["reason"] == "trace-failed" and "private@" not in str(data)
    assert old.analysis == new.analysis and old.fallback_reason == new.fallback_reason
    assert (
        calls[0] == calls[1]
        and len(calls) == gen.budget.reserve.call_count == gen.budget.finish.call_count == 2
    )


def test_t11_legacy_invocation_separate_from_analysis(setup):  # noqa: F811
    gen, calls = runtime(setup, "openai-chat", [json.dumps(valid_payload("ok"))])
    with trace.collect(True, SNAP) as recorder:
        trace.observe("initial", FACTS, ["X"])
        gen.generate(DEMO, FACTS, "en", user_id="test-owner")
        data = json.loads(
            trace.serialize(recorder, None, AnswerResult("ok", "generated"), FACTS, "a" * 32)
        )
    assert data["path"] == "legacy" and data["attempts"] == []
    assert data["stages"]["legacy"]["sent"] and len(calls) == 1


def test_t12_two_real_envelopes_and_one_business_rejection(setup):  # noqa: F811
    rejected = payload(
        candidates=[candidate(point("X launched", claim_ids=["release"]))]
    ).model_dump_json(by_alias=True)
    gen, calls = runtime(setup, "openai-chat", [RAW, rejected])
    for index, accepted in enumerate((True, False)):
        outcome, data = exercise(gen)
        assert bool(outcome.analysis) == accepted
        (attempt,) = data["attempts"]
        assert attempt["sent"] and attempt["accepted"] == accepted
        body = json.loads(calls[index]["messages"][1]["content"])
        actual = [e["claimId"] for e in body["evidence"]]
        assert actual == attempt["evidence"]["ids"] == attempt["provided"]["ids"]
        assert set(data["final"]["cited"]["ids"]) == ({"ok"} if accepted else set())
        assert "release" in actual and "release" not in data["final"]["cited"]["ids"]
    assert len(calls) == gen.budget.reserve.call_count == gen.budget.finish.call_count == 2


def test_t12_source_final_positions_and_untrusted_ids(caplog):
    bad = point("X supports audio", claim_ids=["release"])
    invalid = point(DEMO, claim_ids=[DEMO])
    valid = point("X supports timestamps", claim_ids=["ok"])
    raw = payload(
        summary=bad,
        firstSteps=[{**TRY, "check": "Verify output", "ifFails": "Check manually"}],
        candidates=[
            candidate(bad, valid),
            candidate(TRY, key=DEMO, role="alternative"),
            candidate(bad, key="Z", role="alternative"),
        ],
        gaps=[invalid] * 4,
    ).model_dump(by_alias=True)
    raw["gaps"].append(invalid)
    gen = Synthetic(json.dumps(raw))
    with trace.collect(True, SNAP) as recorder:
        outcome = run_model_led(gen, DEMO, FACTS, SNAP, None, "en")
        data = outcome_data(recorder, outcome, [*FACTS, fact("saved-only", "X", "hidden")])
    assert outcome.analysis and len(gen.calls) == 1
    assert data["validation"]["trims"] == 1
    lines = data["validation"]["items"]
    assert any(p["action"] == "skipped" for p in lines)
    assert any(p["action"] == "removed" and p.get("entityId") == "Z" for p in lines)
    kept = next(
        p for p in lines if p.get("claimIds", {}).get("ids") == ["ok"] and p["action"] == "kept"
    )
    assert kept["source"]["index"] == 1 and kept["final"]["index"] == 0
    assert any(p["action"] == "replaced" and p.get("from") == kept["source"] for p in lines)
    assert "saved-only" in data["final"]["saved"]["ids"] and "saved-only" not in gen.calls[0]
    assert set(data["final"]["cited"]["ids"]) == {"ok"} < set(gen.calls[0])
    assert not any(v in json.dumps(data, ensure_ascii=False) + caplog.text for v in DEMO.split())
    rejected = Synthetic(payload(candidates=[candidate(bad)]).model_dump_json(by_alias=True))
    result, failed = exercise(rejected)
    assert len(rejected.calls) == 1 and not result.analysis and failed["path"] == "model-fallback"
    assert not failed["final"]["cited"]["ids"]


def test_t13_utf8_bounds_unknown_and_minimal_record(monkeypatch):
    citations = [fact(str(i) + "好" * 60, "X", "x") for i in range(170)]
    citations[:0] = [fact("前缀" * 100, "X", "x"), fact("bad\nid", "X", "x")]
    with trace.collect(True, SNAP) as recorder:
        trace.observe("initial", citations, ["X", DEMO])
        trace.observe(
            "expanded", RagSearchResult(citations, RetrievalDiagnostics(fallback_reason=DEMO))
        )
        value = trace.serialize(
            recorder, None, AnswerResult("ok", "extractive", DEMO), citations, "b" * 32
        )
        data = json.loads(value)
        assert len(value.encode()) <= 65536 and data["truncated"] and data["reason"] == "other"
        assert "前缀" not in value and "bad" not in value and "private@" not in value
        for stage in ("initial", "expanded"):
            group = data["stages"][stage]
            assert group["total"] == 172 == len(group["ids"]) + group["omitted"]
            assert len(group["ids"]) <= 128
        monkeypatch.setattr(trace, "MAX_BYTES", 1100)
        assert outcome_data(recorder, None, citations)["reason"] == "trace-size-limit"
        monkeypatch.setattr(trace, "_encode", Mock(side_effect=ValueError(DEMO)))
        assert outcome_data(recorder, None)["reason"] == "trace-failed"


def test_t14_owner_private_only_and_bad_payload_does_not_break_read_or_delete(api):  # noqa: F811
    client, owner, other = api
    db = client.app.state.database
    with db.session() as session:
        admin = session.scalar(select(UserRecord).where(UserRecord.email == "other@example.com"))
        admin.role = "admin"
        admin_id = admin.id
        session.commit()
    enable(api, ScopeGenerator())
    result = create(api, SCREENSHOT)
    key = result["id"]
    path = "/api/v2/research/" + key
    with db.session() as session:
        uid = session.get(ResearchRecord, key).user_id
        data = trace.read_trace(session, key, uid)
        assert data["path"] == "model" and data["final"]["cited"]["ids"]
        assert (
            trace.read_trace(session, key, admin_id)
            is trace.read_trace(session, "missing", uid)
            is None
        )
        row = session.get(TraceRow, key)
        for raw in ("{", '{"schemaVersion":404}', "x" * 65537, '{"schemaVersion":1}'):
            row.payload_json = raw
            session.flush()
            assert trace.read_trace(session, key, uid) == {"status": "unknown"}
        session.commit()
    admin_view = create((client, other, owner), SCREENSHOT)
    assert admin_view["retrievalDiagnostics"]["generationAttempts"] == 1
    published = client.post(path + "/publish", headers=owner).json()
    share = "/api/v2/share/" + published["publishedSlug"]
    assert client.get(path, headers=other).status_code == 404
    for url, auth in [
        (path, owner),
        ("/api/v2/research", owner),
        (share, {}),
        (path + "/knowledge-checks", owner),
        (path + "/evidence-requests", owner),
        (share + "/markdown", {}),
        (path + "/report?format=md", owner),
    ]:
        response = client.get(url, headers=auth)
        assert response.status_code == 200
        assert "ruleVersion" not in response.text and "decisionTrace" not in response.text
    assert all("ruleVersion" not in str(view) for view in (result, published, admin_view))
    assert client.delete(path, headers=owner).status_code == 204
    with db.session() as session:
        assert session.get(TraceRow, key) is None


def test_t15_duplicate_clarification_rollback_and_disabled(api, monkeypatch):  # noqa: F811
    client, _, _ = api
    db = client.app.state.database
    engagement = client.app.state.services.engagement
    first = create(api, "想用 AI 提高办公效率")
    revision = answer(api, first, "knowledge-workspace").json()
    assert answer(api, first, "knowledge-workspace").json()["id"] == revision["id"]
    with db.session() as session:
        for result in (first, revision):
            row = session.get(TraceRow, result["id"])
            assert json.loads(row.payload_json)["path"] == "rules"
    gen = ScopeGenerator()
    enable(api, gen)
    original = create(api, SCREENSHOT)
    key = original["id"]
    with db.session() as session:
        before = session.get(TraceRow, key).payload_json
    assert create(api, SCREENSHOT)["id"] == key and len(gen.calls) == 1
    with db.session() as session:
        assert session.get(TraceRow, key).payload_json == before
    engagement.record_decision_trace = False
    disabled = create(api, SCREENSHOT + " 修改说明")
    assert disabled["decision"]["modelLed"] == original["decision"]["modelLed"]
    with db.session() as session:
        assert session.get(TraceRow, disabled["id"]) is None
    engagement.record_decision_trace = True

    def fail(*args):
        raise IntegrityError("synthetic", {}, ValueError("trace write"))

    event.listen(TraceRow, "before_insert", fail)
    try:
        with pytest.raises(IntegrityError):
            create(api, SCREENSHOT + " 故障")
    finally:
        event.remove(TraceRow, "before_insert", fail)
    with db.session() as session:
        assert not session.scalar(
            select(ResearchRecord).where(ResearchRecord.question == SCREENSHOT + " 故障")
        )
    monkeypatch.setattr(trace, "_encode", Mock(side_effect=ValueError(DEMO)))
    encoded = create(api, SCREENSHOT + " 安全降级")
    with db.session() as session:
        row = session.get(TraceRow, encoded["id"])
        assert json.loads(row.payload_json)["reason"] == "trace-failed"
        assert "private@" not in row.payload_json


def test_t15_parent_collision_reuses_owner_only_and_never_overwrites(api):  # noqa: F811
    client, _, _ = api
    saved = create(api, SCREENSHOT)
    with client.app.state.database.session() as session:
        key = saved["id"]
        owner = session.get(ResearchRecord, key).user_id
        original = session.get(TraceRow, key).payload_json
        session.expunge_all()

        def duplicate(user):
            from datetime import UTC, datetime

            return ResearchRecord(
                id=key,
                user_id=user,
                created_at=datetime.now(UTC),
                question="new",
                summary="new",
                status="ready",
            )

        row = EngagementService._save_research(session, duplicate(owner), "{}")
        assert row.question == saved["question"]
        session.expunge_all()
        with pytest.raises(IntegrityError):
            EngagementService._save_research(session, duplicate("different"), "{}")
        assert session.get(TraceRow, key).payload_json == original


def test_t15_interleaved_requests_have_separate_scopes():
    barrier = Barrier(2)

    def run(index):
        with trace.collect(True, SNAP) as rec:
            trace.observe("initial", [FACTS[index]], ["X"])
            barrier.wait(timeout=10)
            with trace.collect(False, SNAP):
                trace.observe("initial", [], [])
            return outcome_data(rec, None)["stages"]["initial"]["ids"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(run, [0, 1])) == [["ok"], ["release"]]


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize(
    "other", [FACTS[0].model_copy(deep=True), fact("ok", "Y", "other"), fact("ok", "X", "changed")]
)
def test_r3_merge_conflicts(reverse, other):
    a, b = (other, FACTS[0]) if reverse else (FACTS[0], other)
    conflict = a.claim != b.claim
    service = EngagementService()
    gen = service.answer_service.generator = Synthetic(RAW)
    service.retriever = Mock()
    service.retriever.search.return_value = RagSearchResult([a], RetrievalDiagnostics())
    with trace.collect(True, SNAP) as recorder:
        trace.observe("initial", [b], [])
        outcome = service._model_led(
            Mock(),
            SNAP,
            SimpleNamespace(decision_context=None, question="demo", language="en"),
            RagSearchResult([b], RetrievalDiagnostics()),
            "demo",
        )
        data = outcome_data(recorder, outcome, [b])
    merged = data["stages"]["merged"]
    assert read_sample(data) == data
    assert bool(outcome.analysis) is not conflict
    assert gen.calls == ([[]] if conflict else [["ok"]])
    assert merged["conflicts"]["ids"] == (["ok", "ok"] if conflict else [])
    assert merged["duplicates"]["total"] == int(not conflict)
    assert merged["inputs"] == merged["total"] + sum(
        merged[k]["total"] for k in ("conflicts", "duplicates", "unavailable")
    )


@pytest.mark.parametrize("adopted", [True, False])
def test_r5_adopted_lead(api, adopted, monkeypatch):  # noqa: F811
    from app.answer_generation import CitedAnswerService
    from tests.test_decision_model_summary import LeadGenerator

    class Lead(LeadGenerator):
        def generate(self, q, citations, *args, **kw):
            result = json.loads(super().generate(q, citations, *args, **kw))
            self.lead = citations[-1].claim.id
            self.body = citations[0].claim.id
            result["summary"]["claimIds"] = [self.lead]
            return json.dumps(result)

    generator = Lead()
    service = api[0].app.state.services.engagement
    service.model_led = False
    service.answer_service = CitedAnswerService(generator, enabled=True)
    if not adopted:
        # Keep the same eligible facts and change only the adoption decision.
        from app import engagement

        build = engagement.build_guidance

        def conditional(*args, **kwargs):
            return build(*args, **kwargs).model_copy(update={"outcome": "conditional"})

        monkeypatch.setattr(engagement, "build_guidance", conditional)
    result = create(api, "我想让同事查询公司的 PDF 文档，回答能找到出处")
    with api[0].app.state.database.session() as session:
        row = session.get(ResearchRecord, result["id"])
        data = trace.read_trace(session, row.id, row.user_id)
    rec = result["decision"]["guidance"]["recommendation"]
    assert (rec["summarySource"] == "model") is adopted
    assert generator.contexts and generator.lead != generator.body
    final = data["final"]
    lines = {line["position"]["section"]: line["claimIds"]["ids"] for line in final["lines"]}
    assert lines["reasons"] == rec["reasons"][0]["claimIds"] == [generator.body]
    if adopted:
        assert lines["summary"] == rec["summaryClaimIds"] == [generator.lead]
        assert set(final["cited"]["ids"]) == {generator.body, generator.lead}
    else:
        assert "summary" not in lines and generator.lead not in final["cited"]["ids"]


@pytest.mark.parametrize(
    ("count", "clip"), [(5, "citation-limit"), (0, None), (1, "text-limit"), (70, "citation-limit")]
)
def test_r6_original_counts(count, clip):
    raw = json.loads(RAW)
    ids = (["ok"] * 4 + ["release"] + [DEMO] * 65)[:count]
    raw["candidates"][0]["points"].append(
        point("长" * 241 if count == 1 else "裁剪样本", claim_ids=ids)
    )
    gen = Synthetic(json.dumps(raw))
    outcome, data = exercise(gen)
    assert len(gen.calls) == 1 and outcome.analysis
    item = data["validation"]["items"][1]
    assert item["source"] == {"index": 1, "candidateIndex": 0, "section": "candidates"}
    assert item["action"] == "pruned" and item["reason"] == "verified-without-citation"
    assert item["claimTotal"] == min(64, count)
    assert item.get("clip") == clip and ("clip" in item) == bool(clip)
    assert not item["claimIds"]["ids"] and not item["claimIds"]["truncated"]
    assert "private@" not in str(data)
    assert data["validation"]["trims"] == int(bool(clip))
    assert read_sample(data) == data


def read_sample(data):
    session = Mock()
    session.scalar.return_value = json.dumps(data) if data is not None else None
    return trace.read_trace(session, "report", "owner")


def test_r7_nested_shapes_and_missing():
    from copy import deepcopy

    _, original = exercise(Synthetic(RAW))
    assert read_sample(original) == original and read_sample(None) is None
    mutations = [
        (("attempts", 0, "sent"), "false"),
        (("attempts", 0, "reserved"), 1),
        (("attempts", 0, "number"), True),
        (("validation", "items"), None),
        (("final",), {}),
        (("final", "saved", "total"), -1),
        (("final", "cited", "total"), 99),
        (("final", "lines", 0, "position", "index"), "0"),
        (("validation", "items", 0, "source", "candidateIndex"), False),
        (("validation", "items", 0, "action"), "wrong"),
        (("validation", "items", 0, "claimTotal"), 65),
        (("validation", "items", 0, "clip"), "unknown"),
        (("stages", "fitted", "bytes"), -1),
        (("stages", "initial", "extra"), True),
        (("attempts", 0, "parsed"), None),
        (("catalogFingerprint",), "unsafe"),
        (("truncated",), 1),
    ]
    for path, value in mutations:
        changed = deepcopy(original)
        node = changed
        for key in path[:-1]:
            node = node[key]
        node[path[-1]] = value
        assert read_sample(changed) == {"status": "unknown"}, path
    del original["attempts"][0]["sent"]
    assert read_sample(original) == {"status": "unknown"}


def test_r7_size_limit_and_group_omission(monkeypatch):
    citations = [fact(str(i), "X", "demo") for i in range(140)]
    with trace.collect(True, SNAP) as rec:
        trace.observe("initial", citations, [])
        data = outcome_data(rec, None, citations)
        assert data["stages"]["initial"]["omitted"] == 12 and data["truncated"]
        assert read_sample(data) == data
        monkeypatch.setattr(trace, "MAX_BYTES", 650)
        compact = outcome_data(rec, None, citations)
        assert compact["reason"] == "trace-size-limit" and "final" not in compact
        assert read_sample(compact) == compact
        compact["stages"]["initial"]["extra"] = 1
        assert read_sample(compact) == {"status": "unknown"}


@pytest.mark.parametrize("outputs", [["{", RAW], ["timeout"]])
def test_r7_transport_and_retry_roundtrip(setup, outputs):  # noqa: F811
    gen, calls = runtime(setup, "openai-chat", outputs)
    _, data = exercise(gen)
    assert len(data["attempts"]) == len(calls) == len(outputs)
    assert read_sample(data) == data


def test_r6_shared_sections_and_retry_reset():
    raw = json.loads(RAW)
    clipped = point("核对说明", claim_ids=["ok"] * 5)
    raw.update(
        summary=clipped,
        firstSteps=[clipped, {**TRY, "check": "Verify output", "ifFails": "Check manually"}],
        gaps=[clipped],
        tradeoffs=[clipped],
    )
    gen = Synthetic(json.dumps(raw))
    outcome, data = exercise(gen)
    assert outcome.analysis and len(gen.calls) == 1
    assert {
        item["source"]["section"]
        for item in data["validation"]["items"]
        if item.get("clip") == "citation-limit"
    } == {"summary", "first_steps", "tradeoffs", "gaps"}
    assert read_sample(data) == data
    raw["refused"] = "bad-type"
    gen = Synthetic(json.dumps(raw), RAW)
    outcome, data = exercise(gen)
    assert outcome.analysis and len(gen.calls) == 2
    assert not any("clip" in item for item in data["validation"]["items"])
