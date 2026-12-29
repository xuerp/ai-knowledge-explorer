"""E0. All names and proposals below are synthetic. Never open a network socket."""

import json
import socket
from types import SimpleNamespace

import pytest

from app.database import EntryRequestRecord, ResearchRecord
from app.decision_model_led import parse_model_led, validate_model_led
from app.schemas import Claim, Entity, Evidence, ResearchCitation
from tests.test_decision_guidance import api, create  # noqa: F401
from tests.test_decision_model_led import (
    SCREENSHOT,
    AnalysisGenerator,
    context,
    enable,
    payload,
    point,
)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    attempted = []

    def blocked(*args, **kwargs):
        attempted.append(True)
        pytest.fail("external connection attempted")

    monkeypatch.setattr(socket, "getaddrinfo", blocked)
    connect = socket.socket.connect

    def local_pipe(sock, address):
        # Windows asyncio constructs its internal socketpair over loopback.
        if isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1"}:
            return connect(sock, address)
        blocked()

    monkeypatch.setattr(socket.socket, "connect", local_pipe)
    monkeypatch.setattr(socket.socket, "connect_ex", blocked)
    yield
    assert not attempted


def local(text):
    return {"zh": text, "en": text}


def entity(key):
    return Entity(
        id=key,
        slug=key,
        type="model",
        name=local(key),
        status="active",
        tags=[],
        aliases=["Shared"] if key in {"X", "Y"} else [],
        summary=local("Demo"),
        last_updated_at="2026-12-01",
    )


def fact(key, owner, text, predicate="capability", value=None):
    evidence = Evidence(
        id="ref-" + key,
        title=local("Demo"),
        url="https://demo.invalid",
        publisher="Demo",
        published_at="2026-12-01",
        collected_at="2026-12-01",
        type="official",
        source_excerpt=text,
        source_excerpt_kind="quote",
    )
    claim = Claim(
        id=key,
        entity_id=owner,
        text=local(text),
        confidence="verified",
        source_ids=[evidence.id],
        updated_at="2026-12-01",
        subject=owner or "unknown",
        predicate=predicate,
        object_or_value=value,
    )
    return ResearchCitation(claim=claim, evidence=[evidence])


STATEMENT = "X supports timestamps on Basic."
FACTS = [
    fact("ok", "X", STATEMENT),
    fact("release", "Y", "Y launched."),
    fact("different", "X", "X supports audio on Basic."),
    fact("tier", "X", "X supports timestamps on Pro only."),
    fact("no", "X", "X does not support timestamps on Basic."),
    fact("other", "Y", "Y supports audio on Basic."),
    fact("third", "Z", "Z launched."),
    fact("xnum", "X", "X costs $10."),
    fact("ynum", "Y", "Y costs $20."),
]
SNAP = SimpleNamespace(entities=[entity(k) for k in ("X", "Y", "Z", "GPT-5", "GPT-5.4")])
TRY = point("Try", "model-knowledge")


def candidate(*lines, key="X", role="primary"):
    return {"entityId": key, "role": role, "points": list(lines)}


def check(*lines, key="X", extra=(), ctx=None, **overrides):
    data = {
        "headlineZh": "比较",
        "headlineEn": "Compare",
        "summary": TRY,
        "candidates": [candidate(*lines, key=key)] if lines else [],
    }
    return validate_model_led(payload(**(data | overrides)), [*FACTS, *extra], SNAP, ctx, "en")


def test_t01_only_change_citation_preserve_original_error_priority():
    assert check(point(STATEMENT, claim_ids=["ok"])).candidates
    bad = check(point(STATEMENT, claim_ids=["release"]))
    assert not bad.candidates
    assert bad.pruned[0].reason == "citation-owner-mismatch"
    for line, reason in [
        (point(STATEMENT, claim_ids=["unknown"]), "unknown-claim"),
        (point(STATEMENT, claim_ids=["empty"]), "claim-without-evidence"),
        (point("X reached 88%", claim_ids=["release"]), "value-absent-from-claims"),
        (point("X is free", claim_ids=["release"]), "unverified-free"),
        (point("X most cited", claim_ids=["release"]), "evidence-volume-ranking"),
    ]:
        empty = fact("empty", "Y", "Y launched.").model_copy(update={"evidence": []})
        assert check(line, extra=[empty]).pruned[0].reason == reason


def test_t02_exact_versions_duplicates_ambiguous_alias_and_derived_owner():
    old = fact("old", "GPT-5", "GPT-5 launched.")
    new = fact("new", "GPT-5.4", "GPT-5.4 launched.")
    for key in ("X", "GPT-5"):
        assert not check(point("Launched", claim_ids=["new"]), key=key, extra=[new]).candidates
    assert check(
        point("GPT-5.4 launched.", claim_ids=["new"]), key="GPT-5.4", extra=[old, new]
    ).candidates
    assert check(point("Supports timestamps", claim_ids=["ok"])).candidates
    for text, ids, more in [
        ("Shared supports timestamps", ["ok"], []),
        ("Y launched", ["ok"], []),
        (STATEMENT, ["ok", "release"], []),
        (STATEMENT, ["empty"], [fact("empty", None, "Hi")]),
        (STATEMENT, ["ok"], [fact("ok", "Y", STATEMENT)]),
        (STATEMENT, ["ok"], [fact("ok", "X", "different")]),
        (STATEMENT, ["edge"], [fact("edge", "Y", "Y uses X", "uses", "X")]),
    ]:
        assert not check(point(text, claim_ids=ids), extra=more).candidates


def test_t03_comparison_bind_values_and_subjects_per_language():
    line = point("X 价格为 $10，Y 价格为 $20", claim_ids=["xnum", "ynum"])
    line["textEn"] = "Y costs $20 and X costs $10"
    assert not check(line).pruned
    for change in [
        {"claimIds": ["xnum"]},
        {"claimIds": ["xnum", "ynum", "third"]},
        {"textEn": "X costs $20 and Y costs $10"},
        {"textZh": "X 和 Y"},
        {"textZh": "X 价格为 $10，Z 价格为 $20"},
    ]:
        good = point(STATEMENT, claim_ids=["ok"])
        result = check(line | change, good)
        assert [p.claim_ids for p in result.candidates[0].points] == [["ok"]]


def test_t04_shared_sections_and_trimmed_point_do_not_resurrect_bad_reason():
    bad = point(STATEMENT, claim_ids=["release"])
    good = point("支持时间戳", claim_ids=["ok"])
    result = check(
        good, summary=bad, tradeoffs=[bad], gaps=[bad], firstSteps=[bad, TRY], headlineEn=STATEMENT
    )
    assert not result.gaps and not result.tradeoffs and len(result.first_steps) == 1
    assert result.summary.claim_ids == ["ok"] and result.headline != STATEMENT
    raw = payload(candidates=[candidate(good, good, good)]).model_dump(by_alias=True)
    raw["candidates"][0]["points"][1]["claimIds"] = ["ok"] * 4 + ["release"]
    raw["candidates"][0]["points"][2]["textZh"] = "长" * 241
    parsed, trims = parse_model_led(json.dumps(raw))
    result = validate_model_led(parsed, FACTS, SNAP, None, "zh")
    assert trims and len(result.candidates[0].points) == 1
    mixed = check(
        candidates=[candidate(good), candidate(TRY, key="Y", role="alternative")], gaps=[good]
    )
    assert not mixed.gaps


class ScopeGenerator(AnalysisGenerator):
    def __init__(self, keep=True):
        super().__init__()
        self.keep = keep
        self.legacy_calls = 0

    def generate(self, *args, **kwargs):
        self.legacy_calls += 1
        raise AssertionError("unexpected second generation")

    def analyze(self, task, citations, *args, **kwargs):
        self.calls.append([c.claim.id for c in citations])
        first = next(c.claim for c in citations if c.claim.entity_id)
        other = next(
            c.claim for c in citations if c.claim.entity_id and c.claim.entity_id != first.entity_id
        )
        lines = [point("错误首选理由", claim_ids=[other.id])]
        if self.keep:
            lines += [
                point("已核对试用依据", claim_ids=[first.id]),
                point("用样本做交叉检查", "model-knowledge"),
            ]
        return payload(
            headlineZh="错误首选理由",
            headlineEn="Check",
            summary=point("错误首选理由", "model-knowledge"),
            candidates=[candidate(*lines, key=first.entity_id)],
            firstSteps=[
                {
                    **point("用一份脱敏样本核对结果", "model-knowledge"),
                    "check": "检查图片和音频输入是否与样本一致",
                    "ifFails": "切换到人工核对",
                }
            ],
        ).model_dump_json(by_alias=True)


def test_t05_failure_restores_rules_without_second_call(api):  # noqa: F811
    gen = ScopeGenerator(False)
    enable(api, gen)
    result = create(api, SCREENSHOT)
    assert len(gen.calls) == 1 and gen.legacy_calls == 0
    assert result["answerMode"] == "extractive" and "错误首选理由" not in str(result)
    decision = result["decision"]
    assert not decision.get("modelLed") and decision["guidance"]["nextAction"]
    assert result["summary"] == decision["guidance"]["recommendation"]["summary"]
    assert decision["workflowState"] and decision["status"]
    if decision["status"] != "ready":
        assert result["status"] != "ready"
    assert result["retrievalDiagnostics"]["generationFallbackReason"] == "model-led-invalid"


def test_t05_uncertain_alternative_is_not_promoted():
    result = check(
        candidates=[
            candidate(point(STATEMENT, claim_ids=["release"])),
            candidate(TRY, key="Y", role="alternative"),
        ],
        firstSteps=[TRY],
    )
    assert not any(c.role == "primary" for c in result.candidates)
    assert result.first_steps[0].basis == "model-knowledge"


def test_t06_created_reopened_shared_and_both_exports(api, monkeypatch):  # noqa: F811
    from app.services import reports

    client, owner, other = api
    gen = ScopeGenerator()
    enable(api, gen)
    result = create(api, SCREENSHOT)
    url = "/api/v2/research/" + result["id"]
    published = client.post(url + "/publish", headers=owner).json()
    share = "/api/v2/share/" + published["publishedSlug"]
    for view in (
        result,
        client.get(url, headers=owner).json(),
        published,
        client.get(share).json(),
    ):
        assert "错误首选理由" not in str(view)
        led = view["decision"]["modelLed"]
        line = led["candidates"][0]["points"][0]
        assert line["claimIds"] and set(line["claimIds"]) <= set(view["claimIds"]) & set(
            gen.calls[0]
        )
        assert line["text"] == "已核对试用依据" and led["firstSteps"]
    assert client.get(url, headers=other).status_code == 404
    assert (
        client.get("/api/v2/research", headers=owner).json()["items"][0]["headline"] == SCREENSHOT
    )
    documents = []
    render = reports.report_pdf

    def capture(doc):
        documents.append(reports.report_markdown(doc))
        return render(doc)

    monkeypatch.setattr(reports, "report_pdf", capture)
    for path, headers in ((url, owner), (share, {})):
        md = client.get(path + "/report?format=md", headers=headers).text
        pdf = client.get(path + "/report?format=pdf", headers=headers)
        assert documents[-1] == md and "已核对试用依据" in md and "错误首选理由" not in md
        assert "[" in md and "]" in md and pdf.content.startswith(b"%PDF-")
        assert b"/Type /Page" in pdf.content and pdf.content.rstrip().endswith(b"%%EOF")

    from app.engagement import revalidate_research

    services = client.app.state.services
    with client.app.state.database.session() as session:
        saved = services.engagement._research_view(session.get(ResearchRecord, result["id"]))
        snapshot = services.get_public_snapshot(session)
        cited = line["claimIds"][0]
        original = next(c.claim for c in saved.citations if c.claim.id == cited)
        for change in ("updated", "withdrawn", "conflict", "expired"):
            changed = snapshot.model_copy(deep=True)
            if change == "updated":
                changed.claims = [
                    c.model_copy(update={"text": c.text.model_copy(update={"zh": "已更新"})})
                    if c.id == cited
                    else c
                    for c in changed.claims
                ]
            elif change == "withdrawn":
                changed.claims = [c for c in changed.claims if c.id != cited]
            elif change == "conflict":
                changed.claims.append(
                    original.model_copy(update={"id": "conflicting-new", "confidence": "conflict"})
                )
            else:
                changed.claims = [
                    c.model_copy(update={"valid_to": "2000-01-01"}) if c.id == cited else c
                    for c in changed.claims
                ]
            refreshed = revalidate_research(saved, changed)
            assert (
                not refreshed.decision.model_led and refreshed.status == "insufficient-evidence"
            ), change
            assert saved.decision.model_led


def test_t07_legacy_check_positions_never_rebound(api):  # noqa: F811
    client, owner, other = api
    service = client.app.state.services.engagement
    service.record_decision_trace = False
    enable(api, ScopeGenerator())
    result = create(api, SCREENSHOT)
    url = "/api/v2/research/" + result["id"]
    path = url + "/knowledge-checks"
    position = {"section": "candidate", "candidateIndex": 0, "index": 1}
    check_id = client.post(path, json=position, headers=owner).json()["id"]
    assert client.post(path, json=position, headers=owner).json()["id"] == check_id
    assert client.get(path, headers=owner).json()[0]["index"] == 1
    with client.app.state.database.session() as session:
        row = session.get(ResearchRecord, result["id"])
        data = json.loads(row.decision_json)
        led = data["modelLed"]
        led["headline"] = "遗留错误推荐"
        choice = led["candidates"][0]
        wrong = next(
            c["claim"]["id"]
            for c in result["citations"]
            if c["claim"]["entityId"] and c["claim"]["entityId"] != choice["entityId"]
        )
        choice["points"][0]["claimIds"] = [wrong]
        original = row.decision_json = json.dumps(data)
        session.commit()
    assert not client.get(url, headers=owner).json()["decision"].get("modelLed")
    assert "遗留错误推荐" not in client.get("/api/v2/research", headers=owner).text
    assert client.get(path, headers=owner).json() == []
    assert client.post(path, json=position, headers=owner).status_code == 422
    assert client.get(path, headers=other).status_code == 404
    assert client.post(path, json=position, headers=other).status_code == 404
    with client.app.state.database.session() as session:
        assert session.get(ResearchRecord, result["id"]).decision_json == original
        assert session.get(EntryRequestRecord, check_id).status == "pending"
    assert client.delete(url, headers=owner).status_code == 204
    with client.app.state.database.session() as session:
        assert session.get(EntryRequestRecord, check_id) is None


@pytest.mark.parametrize(
    ("ids", "expected"),
    [
        (["ok"], True),
        (["release"], False),
        (["different"], None),
        (["tier"], None),
        (["no"], None),
        (["ok", "other"], True),
    ],
)
def test_t08_fixed_six_cases(ids, expected, record_property):
    text = STATEMENT if len(ids) == 1 else "On Basic, X supports timestamps and Y supports audio."
    result = check(point(text, claim_ids=ids))
    reasons = [p.reason for p in result.pruned if p.section == "candidates"]
    record_property("observed", (bool(result.candidates), reasons))
    assert result.candidates or reasons
    if expected is not None:
        assert bool(result.candidates) == expected


def test_t08_structured_conditions_require_target_evidence():
    extra = [
        fact("price", "X", "price", "api_price"),
        fact("audio", "X", "audio input", "input_modality", "audio"),
        fact("deny", "X", "not for commercial use", "commercial_use", "prohibited"),
        fact("allow", "X", "commercial", "commercial_use", "allowed"),
    ]
    ctx = context(inputModalities=["audio"])
    unknown = check(
        point("X supports audio input", "model-knowledge"),
        ctx=ctx,
        firstSteps=[point("Check audio input on a sample", "model-knowledge")],
    )
    assert not unknown.candidates and unknown.first_steps[0].basis == "model-knowledge"
    assert check(point("Check audio input on a sample", "model-knowledge"), ctx=ctx).candidates
    for key, ok in (("price", False), ("audio", True)):
        result = check(point("X supports audio input", claim_ids=[key]), ctx=ctx, extra=extra)
        assert bool(result.candidates) == ok
    for policy, ok in (("deny", False), ("allow", True)):
        result = check(
            point("X supports commercial use", claim_ids=[policy]),
            ctx=context(commercialUseRequired=True),
            extra=[c for c in extra if c.claim.id == policy],
        )
        assert bool(result.candidates) == ok


@pytest.mark.parametrize(
    "echo",
    [
        "能自动定位截图中的文字溢出",
        "能自动，定位截图中的文字溢出!",
        "能 自动\n定位截图中的文字溢出",
        "ＦＩＮＤ overflow",
    ],
)
def test_r1_normalized_repetition_and_safe_leads(echo):
    rejected = point("能自动定位截图中的文字溢出。", claim_ids=["release"])
    rejected["textEn"] = "Find overflow."
    good = point("有可查的资料。", claim_ids=["ok"])
    repeated = point(echo, "model-knowledge")
    result = check(
        good,
        rejected,
        headlineEn=echo,
        summary=repeated,
        tradeoffs=[repeated],
        gaps=[repeated],
        firstSteps=[repeated, TRY],
    )
    assert result.headline == "Start with X" and result.summary.claim_ids == ["ok"]
    assert not result.tradeoffs and not result.gaps
    assert [p.text for p in result.first_steps] == ["Try"]
    safe = check(good, point("短句", claim_ids=["release"]), headlineEn="可以先从 X 开始，读短句")
    assert safe.headline == "可以先从 X 开始，读短句"
    neutral = check(TRY, headlineEn="Try X")
    assert neutral.headline == "Try X"


def test_r1_unsupported_summary_and_substitute():
    bad = point("错误的理由", claim_ids=["release"])
    result = check(
        point("另一个理由", claim_ids=["ok"]),
        bad,
        headlineEn="Use Y",
        summary=point("Try Y", "model-knowledge"),
    )
    assert result.headline == "Start with X"
    assert result.summary.claim_ids == ["ok"]
    assert sum(p.reason == "recommends-unsupported" for p in result.pruned) == 2
    result = check(
        point("Try Y", "model-knowledge"), point("可以核对", claim_ids=["ok"]), summary=bad
    )
    assert result.summary.claim_ids == ["ok"]


AUDIO_GAP = "音频输入尚未确认，请先核实。"
AUDIO_STEP = "向供应商询问音频输入限制。"
OVERFLOW = "能自动定位截图中的文字溢出"


class ReviewGenerator(ScopeGenerator):
    def __init__(self, case):
        super().__init__()
        self.case = case

    def analyze(self, task, citations, *args, **kwargs):
        self.calls.append([c.claim.id for c in citations])
        names = {item["entityId"]: item["name"] for item in kwargs["catalog"]}
        first = next(c.claim for c in citations if c.claim.entity_id in names)
        other = next(
            c.claim for c in citations if c.claim.entity_id and c.claim.entity_id != first.entity_id
        )
        name = names[first.entity_id]
        good = point("有可查的资料。", claim_ids=[first.id])
        if self.case == "empty":
            data = payload(
                understoodTaskZh=task,
                headlineZh="直接采用 " + name,
                headlineEn="Use " + name,
                summary=point(name + " 能自动定位截图溢出。", claim_ids=[other.id]),
                firstSteps=[point("准备一份截图样本。", "model-knowledge")],
            )
        elif self.case == "audio":
            data = payload(
                understoodTaskZh=task,
                headlineZh="先核实输入条件",
                headlineEn="Check first",
                summary=point("先确认入口限制，再决定能否试用。", "model-knowledge"),
                candidates=[candidate(good, key=first.entity_id)],
                gaps=[point(AUDIO_GAP, "model-knowledge")],
                firstSteps=[
                    {
                        **point(AUDIO_STEP, "model-knowledge"),
                        "check": "检查图片和音频输入是否与样本一致",
                        "ifFails": "切换到人工核对",
                    }
                ],
            )
        else:
            data = payload(
                understoodTaskZh=task,
                headlineZh=OVERFLOW,
                headlineEn="Review the screen",
                summary=point(OVERFLOW, "model-knowledge"),
                candidates=[
                    candidate(
                        good, point(OVERFLOW + "。", claim_ids=[other.id]), key=first.entity_id
                    )
                ],
                firstSteps=[
                    {
                        **point("核对一个样本。", "model-knowledge"),
                        "check": "检查图片和音频输入是否与样本一致",
                        "ifFails": "切换到人工核对",
                    }
                ],
            )
        return data.model_dump_json(by_alias=True)


@pytest.mark.parametrize("case", ["partial", "empty"])
def test_r1_all_report_exits(api, monkeypatch, case):  # noqa: F811
    from unittest.mock import Mock

    from app.model_budget import ModelBudget
    from app.services import reports

    client, owner, other = api
    gen = ReviewGenerator(case)
    enable(api, gen)
    understand, reserve = Mock(), Mock()
    monkeypatch.setattr(
        client.app.state.services.engagement.task_meaning_service, "understand", understand
    )
    monkeypatch.setattr(ModelBudget, "reserve", reserve)
    docs = []
    render = reports.report_pdf

    def capture(doc):
        docs.append(reports.report_markdown(doc))
        return render(doc)

    monkeypatch.setattr(reports, "report_pdf", capture)
    result = create(api, SCREENSHOT)
    path = "/api/v2/research/" + result["id"]
    saved = client.get(path, headers=owner).json()
    history = client.get("/api/v2/research", headers=owner).json()["items"][0]
    published = client.post(path + "/publish", headers=owner).json()
    share = "/api/v2/share/" + published["publishedSlug"]
    views = [result, saved, history, published, client.get(share, headers=other).json()]
    for url, auth in [(path, owner), (share, {})]:
        md = client.get(url + "/report?format=md", headers=auth)
        pdf = client.get(url + "/report?format=pdf", headers=auth)
        assert md.status_code == pdf.status_code == 200 and docs[-1] == md.text
        assert (
            pdf.content.startswith(b"%PDF-")
            and b"/Type /Page" in pdf.content
            and pdf.content.rstrip().endswith(b"%%EOF")
        )
        views.append(md.text)
    assert len(docs) == 2 and len(gen.calls) == 1 and gen.legacy_calls == 0
    understand.assert_not_called()
    reserve.assert_not_called()
    assert all(
        not any(bad in str(v) for bad in (OVERFLOW, "直接采用 ", "能自动定位截图溢出"))
        for v in views
    )
    if case == "empty":
        assert result["status"] == result["decision"]["status"] == "insufficient-evidence"
        assert result["answerMode"] == "extractive" and not result["decision"].get("modelLed")
        assert "generationFallbackDetail" not in result["retrievalDiagnostics"]
        with client.app.state.database.session() as session:
            row = session.get(ResearchRecord, result["id"])
            assert (
                json.loads(row.retrieval_diagnostics_json)["generationFallbackDetail"]
                == "headline:recommends-unsupported"
            )
    else:
        assert all("有可查的资料。" in doc for doc in docs)


@pytest.mark.parametrize(
    "text", ["X 支持音频输入。", "X 可以接收音频。", "X 能处理音频。", "X handles audio input."]
)
def test_r2_required_audio(text):
    from app.decision_constraints import api_price_value

    price = fact(
        "price",
        "X",
        "X 的输入输出计价。",
        "api_price",
        json.dumps(
            {
                "unit": "per-million-tokens",
                "currency": "USD",
                "channel": "test",
                "input": 1,
                "output": 2,
            }
        ),
    )
    price.claim.valid_from = "2026-12-01"
    assert api_price_value(price.claim) is not None
    ctx = context(inputModalities=["audio"])
    line = point(text, claim_ids=["price"])
    denied = fact("no-audio", "X", "不支持音频", "input_modality", "text")
    audio = fact("audio", "X", "audio input", "input_modality", "audio")
    assert not check(line, ctx=ctx, extra=[price]).candidates
    assert not check(line | {"claimIds": ["no-audio"]}, ctx=ctx, extra=[denied]).candidates
    assert check(line | {"claimIds": ["audio"]}, ctx=ctx, extra=[audio]).candidates
    assert check(point("X 的计价", claim_ids=["price"]), ctx=ctx, extra=[price]).candidates


def test_r2_section_and_old_analysis():
    from app.decision_model_led import saved_analysis_safe

    ctx = context(inputModalities=["audio"])
    gap = point(AUDIO_GAP, "model-knowledge")
    step = {
        **point(AUDIO_STEP, "model-knowledge"),
        "check": "检查图片和音频输入是否与样本一致",
        "ifFails": "切换到人工核对",
    }
    good = point(STATEMENT, claim_ids=["ok"])
    old = check(good, gaps=[gap], firstSteps=[step])
    assert saved_analysis_safe(old, FACTS, SNAP, ctx)
    named = point("X 音频输入未知，请咨询。", "model-knowledge")
    result = check(
        good,
        ctx=ctx,
        gaps=[gap, named, point("X 支持音频输入。", "model-knowledge")],
        firstSteps=[step],
        tradeoffs=[named],
    )
    assert [g.text for g in result.gaps] == [AUDIO_GAP, named["textEn"]]
    assert result.first_steps[0].text == AUDIO_STEP and not result.tradeoffs
    assert saved_analysis_safe(result, FACTS, SNAP, ctx)


def test_r2_reopen_audio(api):  # noqa: F811
    enable(api, ReviewGenerator("audio"))
    result = create(api, "核对语音转录入口的音频输入限制", inputModalities=["audio"])
    saved = api[0].get("/api/v2/research/" + result["id"], headers=api[1]).json()
    for view in (result, saved):
        led = view["decision"]["modelLed"]
        assert led["gaps"][0]["text"] == AUDIO_GAP and led["firstSteps"][0]["text"] == AUDIO_STEP


@pytest.mark.parametrize("name", ["GPT-5.5", "GPT-5.4-mini", "GPT-5.4 v2", "GPT-5.4 和 GPT-5.5"])
def test_r3_unlisted_version(name):
    refs = [fact("v1", "GPT-5", "支持文本输入"), fact("v2", "GPT-5.4", "支持文本输入")]
    bad = check(point(name + " 支持文本输入。", claim_ids=["v2"]), key="GPT-5.4", extra=refs)
    assert not bad.candidates and bad.pruned[0].reason == "citation-owner-unknown"
    for text in ["GPT-5。", "GPT-5 的文本输入"]:
        assert check(point(text, claim_ids=["v1"]), key="GPT-5", extra=refs).candidates
    for text in ["支持文本输入", "GPT-5.4 支持文本输入"]:
        assert check(point(text, claim_ids=["v2"]), key="GPT-5.4", extra=refs).candidates


def test_r4_numbers_in_names():
    refs = [
        fact("v1", "GPT-5", "支持文本输入。", "input_modality", "text"),
        fact("v2", "GPT-5.4", "支持图片输入。", "input_modality", "image"),
    ]
    line = point("GPT-5 支持文本输入，GPT-5.4 支持图片输入。", claim_ids=["v1", "v2"])
    line["textEn"] = "GPT-5 supports text input and GPT-5.4 supports image input."
    assert check(line, key="GPT-5", extra=refs).candidates[0].role == "primary"
    for a, b in [
        ("$10", "$20"),
        ("2026-01-01", "2026-02-01"),
        ("6000 tokens", "8000 tokens"),
        ("30%", "40%"),
    ]:
        refs = [fact("v1", "GPT-5", a), fact("v2", "GPT-5.4", b)]
        swapped = point(f"GPT-5 costs {b} and GPT-5.4 costs {a}", claim_ids=["v1", "v2"])
        assert not check(swapped, key="GPT-5", extra=refs).candidates


def test_r1_candidate_free_steps_cannot_authorize_a_report():
    from unittest.mock import Mock

    from app.decision_model_led import run_model_led

    data = payload(
        headlineZh="首选 X",
        headlineEn="Use X",
        summary=TRY,
        tradeoffs=[point("缺引用的描述")],
        firstSteps=[point(STATEMENT, claim_ids=["ok"])],
    )
    gen = Mock(spec=["analyze"])
    gen.analyze.return_value = data.model_dump_json(by_alias=True)
    outcome = run_model_led(gen, "demo", FACTS, SNAP, None, "zh")
    assert outcome.analysis is None and outcome.detail == "headline:recommends-unsupported"
    gen.analyze.assert_called_once()


@pytest.fixture
def shared_timeline():
    from datetime import UTC, datetime
    from pathlib import Path

    from app.rag import grounded_retrieval_citations
    from app.repository import KnowledgeRepository
    from app.schemas import ResearchView

    seed = Path(__file__).resolve().parents[1] / "data" / "demo_snapshot.json"
    snapshot = KnowledgeRepository(seed).load_seed()
    key = "rag-timeline:t-gpt-4o"
    pair = [x for x in grounded_retrieval_citations(snapshot) if x.claim.id == key]
    assert len(pair) == 2
    assert {x.claim.entity_id for x in pair} == {"e-gpt", "e-gpt-4o"}
    assert pair[0].evidence == pair[1].evidence
    report = ResearchView(
        id="timeline",
        question="GPT-4o",
        summary="Release",
        claim_ids=[key],
        steps=[],
        status="ready",
        created_at=datetime.now(UTC),
    )
    return snapshot, report, pair


def test_shared_timeline_matches_either_publication_in_both_orders(shared_timeline):
    from app.engagement import revalidate_research

    snapshot, report, pair = shared_timeline
    reversed_snapshot = snapshot.model_copy(
        update={"timeline": dict(reversed(snapshot.timeline.items()))}
    )
    for item in pair:
        saved = report.model_copy(update={"citations": [item]})
        for current in (snapshot, reversed_snapshot):
            reopened = revalidate_research(saved, current)
            assert reopened.status == "ready"
            assert reopened.citation_states == {item.claim.id: "current"}
            assert reopened.citations == [item]


def test_shared_timeline_changed_saved_copy(shared_timeline):
    from app.engagement import revalidate_research

    snapshot, report, pair = shared_timeline
    changed = pair[0].model_copy(deep=True)
    changed.claim.text.zh += " (edited)"
    reopened = revalidate_research(report.model_copy(update={"citations": [changed]}), snapshot)
    assert reopened.citation_states == {changed.claim.id: "updated"}
    assert reopened.status == "insufficient-evidence"


def test_shared_timeline_conflicting_saved_copies(shared_timeline):
    from app.engagement import revalidate_research

    snapshot, report, pair = shared_timeline
    reopened = revalidate_research(report.model_copy(update={"citations": pair}), snapshot)
    assert reopened.citation_states == {pair[0].claim.id: "updated"}
    assert reopened.status == "insufficient-evidence"
