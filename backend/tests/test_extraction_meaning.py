import json

import httpx
import pytest

from app.extraction import StructuredExtractionService
from app.extraction_filter import same_fact

from . import test_api
from .test_extraction_coverage import fact, records, response

client = test_api.client


def part(predicate, value, zh, en):
    return {**fact("GPT-5", value), "predicate": predicate, "textZh": zh, "textEn": en}


FEATURE = part("supports", "图片输入", "支持图片输入。", "Supports image input.")
CHANNEL = part("access-channel", "API", "仅限 API。", "API only.")
SOURCE = "GPT-5 仅 API 入口支持图片输入，128K 上下文，最高输出 32K。"


def extract(source, *parts):
    def handle(req):
        messages = json.loads(req.content)["messages"]
        assert "Keep the subject" in messages[0]["content"]
        assert "ceiling" in messages[1]["content"]
        return response(parts)

    service = StructuredExtractionService(
        "https://example.invalid", "key", "test", transport=httpx.MockTransport(handle)
    )
    return service.extract(*records(source), 5)


def test_split_repaired_without_losing_independent_specs():
    result = extract(
        SOURCE,
        FEATURE,
        CHANNEL,
        fact("GPT-5"),
        part("max-output-tokens", "32K", "最高输出 32K", "Maximum output 32K"),
    )
    assert len(result) == 3
    assert result[0].claim.text.zh == "GPT-5 仅在 API 入口支持图片输入。"
    assert result[0].claim.text.en == "GPT-5 supports image input only via API."
    assert result[0].evidence[0].source_excerpt == SOURCE
    assert [x.claim.object_or_value for x in result] == ["图片输入", "128K", "32K"]


def test_english_and_ambiguous_scope():
    feature = {**FEATURE, "objectOrValue": "image input"}
    one = extract("GPT-5 supports image input via API only.", CHANNEL, feature)
    assert len(one) == 1 and "仅在 API" in one[0].claim.text.zh
    for line in [
        "GPT-5 supports image input and API tools.",
        "GPT-5 does not support image input via API only.",
    ]:
        results = extract(line, CHANNEL, feature)
        assert len(results) == 2 and results[1].claim.text.zh == FEATURE["textZh"]
    assert len(extract(SOURCE, FEATURE, {**CHANNEL, "validFrom": "2026-11-01"})) == 2


@pytest.mark.parametrize(
    "text", ["GPT-5 不支持图片输入", "GPT-5 仅支持图片输入", "GPT-5 聊天端支持图片输入"]
)
def test_opposite_or_different_scope_not_collapsed(text):
    old = extract("GPT-5 支持图片输入。", FEATURE)[0]
    changed = old.claim.model_copy(update={"text": old.claim.text.model_copy(update={"zh": text})})
    assert not same_fact(changed, old.evidence, old.claim, old.evidence, True)


@pytest.mark.parametrize("approve", [False, True])
def test_replay_renamed_predicate_does_not_requeue(client, monkeypatch, approve):
    versions = iter(["supports", "supports-feature"])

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
    if approve:
        post(
            "review-queue/" + items[0]["id"] + "/approve",
            {"expectedVersion": items[0]["version"], "reason": "Test source"},
        )
    post(base + "snapshots", {"content": SOURCE + "\nUpdated footer"})
    extra = post(base + "extract", {"maxCandidates": 5})
    assert extra == []


def test_only_redundant_plan_fragment_disappears():
    text = "GPT-5 supports document upload only on Enterprise."
    capability = part("supports", "document upload", "GPT-5 仅限企业版上传文档。", text)
    plan = part("plan", "Enterprise", "仅限企业版。", "Only on Enterprise.")
    assert len(extract(text, plan, capability)) == 1
    other = {
        **plan,
        "textZh": "仅限企业版管理员。",
        "textEn": "Only on Enterprise for administrators.",
    }
    assert len(extract(text, other, capability)) == 2
