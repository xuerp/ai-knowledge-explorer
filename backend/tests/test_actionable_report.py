import json
import os
from pathlib import Path

import pytest

from app.database import ResearchRecord
from app.decision_task import with_image_requirement

from . import test_decision_citation_scope, test_decision_guidance
from .test_decision_guidance import create
from .test_decision_model_led import (
    SCREENSHOT,
    AnalysisGenerator,
    add_image_fixture,
    context,
    enable,
)

api = test_decision_guidance.api


@pytest.mark.parametrize(
    ("task", "expected"),
    [
        ("帮我生成一张产品海报", False),
        ("这次不需要截图，只看文案", False),
        ("整理会议纪要", False),
        ("帮我对产品截图做视觉审查", True),
        ("review these UI screenshots", True),
    ],
)
def test_task(task, expected):
    original = context(task=task, workflowVersion=2)
    inferred = with_image_requirement(original)
    assert ("image" in inferred.input_modalities) == expected
    assert original.input_modalities == []
    explicit = original.model_copy(update={"input_modalities": ["image"]})
    assert not with_image_requirement(explicit).inferred_modalities


class Scenario(AnalysisGenerator):
    def __init__(self, case):
        super().__init__()
        self.case = case
        self.errors = []

    def analyze(self, *args, previous_error=None, **kwargs):
        self.errors.append(previous_error)
        data = json.loads(super().analyze(*args, **kwargs))
        data["headlineZh"] = "先做小范围验证"
        data["firstSteps"] = [
            {
                "textZh": "先确认实际入口是否能读取图片。",
                "textEn": "Check image input first.",
                "basis": "model-knowledge",
                "claimIds": [],
            }
        ]
        step = data["firstSteps"][0]
        if self.case == "B" or (len(self.calls) == 2 and self.case != "D"):
            step.update(
                check="检查截图中的文字与原图是否一致。", ifFails="换用人工检查并记录差异。"
            )
        elif self.case == "C":
            step.update(check="准确率为 99%", ifFails="改用人工。")
        return json.dumps(data, ensure_ascii=False)


@pytest.mark.parametrize("case", list("ABCD"))
def test_actions(api, case):
    client, owner, other = api
    gen = Scenario(case)
    if case == "B":
        add_image_fixture(api)
    enable(api, gen)
    result = create(api, SCREENSHOT)
    assert len(gen.calls) == (1 if case == "B" else 2)
    if case != "B":
        assert gen.errors[1] == "incomplete:no-follow-up"
    path = "/api/v2/research/" + result["id"]
    saved = client.get(path, headers=owner).json()
    published = client.post(path + "/publish", headers=owner).json()
    share = "/api/v2/share/" + published["publishedSlug"]
    shared = client.get(share, headers=other).json()
    outputs = {"created": result, "saved": saved, "shared": shared}
    for view in outputs.values():
        led = view["decision"]["modelLed"]
        if case == "D":
            assert not led and not view["decisionContext"]["inputModalities"]
            continue
        assert led and led["firstSteps"][0]["check"] and led["firstSteps"][0]["ifFails"]
        assert "99%" not in str(led)
        assert led["readiness"] == ("ready" if case == "B" else "needs-verification")
        if case != "B":
            assert (
                led["headline"].startswith("先确认 ") and "读取图片输入" in led["gaps"][-1]["text"]
            )
    with client.app.state.database.session() as db:
        row = db.get(ResearchRecord, result["id"])
        assert (
            "inferredModalities" not in row.decision_context_json
            and "readiness" not in row.decision_json
        )
        assert json.loads(row.retrieval_diagnostics_json)["generationAttempts"] == len(gen.calls)
    for label, url, headers in [("private", path, owner), ("public", share, {})]:
        md = client.get(url + "/report?format=md", headers=headers)
        assert md.status_code == 200
        if case != "D":
            assert (
                "怎么判断" in md.text
                and "不成功时" in md.text
                and ("待验证" in md.text) == (case != "B")
            )
        outputs[label] = md.text
    folder = os.getenv("AI_RADAR_SYNTHETIC_OUTPUT")
    if folder:
        Path(folder, case + ".json").write_text(
            json.dumps(outputs, ensure_ascii=False), encoding="utf8"
        )
    if case in ("A", "B"):
        pdf = client.get(path + "/report?format=pdf", headers=owner)
        assert pdf.content.startswith(b"%PDF")
        if folder:
            Path(folder, case + ".pdf").write_bytes(pdf.content)


@pytest.mark.parametrize(
    ("key", "allowed"),
    [("ok", True), ("different", False), ("tier", False), ("no", False), ("other", False)],
)
def test_specific_feature_and_plan(key, allowed):
    from .test_decision_citation_scope import STATEMENT, check, point

    assert bool(check(point(STATEMENT, claim_ids=[key])).candidates) == allowed


def test_channel():
    from .test_decision_citation_scope import check, fact, point

    image = fact("image", "X", "X supports images via API only.", "input_modality", "image")
    for entry, allowed in [("API", True), ("chat", False)]:
        result = check(
            point(f"X supports image input via {entry}.", claim_ids=["image"]),
            extra=[image],
            ctx=context(inputModalities=["image"]),
        )
        assert bool(result.candidates) == allowed


def test_commercial():
    from app.decision_model_led import require_actions

    from .test_decision_citation_scope import SNAP, check, fact, point

    for permission in [False, True]:
        analysis = check(
            point("X supports timestamps on Basic.", claim_ids=["ok"]),
            firstSteps=[
                {
                    **point("Check commercial use", "model-knowledge"),
                    "check": "Check the terms",
                    "ifFails": "Ask the vendor",
                }
            ],
        )
        facts = (
            [fact("license", "X", "commercial use allowed", "commercial_use", "allowed")]
            if permission
            else []
        )
        require_actions(analysis, facts, SNAP, context(commercialUseRequired=True), "en")
        assert analysis.candidates[0].unverified_conditions == (
            [] if permission else ["commercial-use"]
        )


def test_instruction_bytes():
    from app.generation_runtime import BudgetedAnswerGenerator

    class Probe(BudgetedAnswerGenerator):
        def __init__(self):
            pass

        def invoke(self, request, *args, **kwargs):
            assert len(request["instruction"].encode()) <= 4000
            return "{}"

    Probe().analyze("task", [], "zh", user_id="u", context=None, catalog=[])


shared_timeline = test_decision_citation_scope.shared_timeline


def test_merge_timeline(shared_timeline):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app.engagement import EngagementService
    from app.generation_runtime import compact_evidence
    from app.rag import RagSearchResult
    from app.schemas import RetrievalDiagnostics

    snapshot, _, pair = shared_timeline
    service = EngagementService()
    service.retriever = Mock()
    service.retriever.search.return_value = RagSearchResult([pair[0]], RetrievalDiagnostics())
    gen = service.answer_service.generator = Mock()
    gen.analyze.return_value = "{}"
    service._model_led(
        Mock(),
        snapshot,
        SimpleNamespace(decision_context=None, question="GPT-4o", language="en"),
        RagSearchResult([pair[1]], RetrievalDiagnostics()),
        "demo",
    )
    [item] = gen.analyze.call_args.args[1]
    assert compact_evidence(item)["relatedEntityIds"] == ["e-gpt", "e-gpt-4o"]
    assert item.claim.entity_id == "e-gpt"  # retired version is related, never offered


def test_legacy_report(api):
    from app.database import ResearchDecisionTraceRecord
    from app.decision_trace import read_trace

    client, owner, _ = api
    add_image_fixture(api)
    enable(api, Scenario("B"))
    result = create(api, SCREENSHOT)
    path = "/api/v2/research/" + result["id"]
    with client.app.state.database.session() as db:
        row = db.get(ResearchRecord, result["id"])
        row.actions = None
        trace = db.get(ResearchDecisionTraceRecord, row.id)
        assert read_trace(db, row.id, row.user_id)["ruleVersion"] == "citation-scope-2"
        trace.payload_json = trace.payload_json.replace("citation-scope-2", "citation-scope-1")
        assert read_trace(db, row.id, row.user_id)["ruleVersion"] == "citation-scope-1"
        db.commit()
    saved = client.get(path, headers=owner).json()
    public = client.post(path + "/publish", headers=owner).json()
    share = "/api/v2/share/" + public["publishedSlug"]
    for view in [saved, client.get(share).json()]:
        assert (
            view["decision"]["modelLed"]["headline"] == result["decision"]["modelLed"]["headline"]
        )
    for url, headers in [(share, {}), (path, owner)]:
        md = client.get(url + "/report?format=md", headers=headers)
        assert md.status_code == 200 and "怎么判断" not in md.text
