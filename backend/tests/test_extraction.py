import json
from datetime import UTC, datetime

import httpx
import pytest

from app.database import DocumentSnapshotRecord, SourceRecord
from app.extraction import (
    EXTRACTION_PIPELINE_VERSION,
    ExtractionUnavailableError,
    StructuredExtractionService,
    extraction_audit_is_current,
    is_low_value_fact,
    locate_source_excerpt,
)
from app.schemas import Entity, LocalizedText


def _catalog_entity(entity_id: str, name: str) -> Entity:
    return Entity(
        id=entity_id,
        type="model",
        slug=name.casefold().replace(" ", "-"),
        name=LocalizedText(zh=name, en=name),
        summary=LocalizedText(zh=f"{name} 摘要", en=f"{name} summary"),
        status="active",
        tags=[],
        last_updated_at="2026-08-30",
    )


def test_structured_extraction_is_strict_unverified_and_evidence_linked():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer test-secret"
        request_json = json.loads(request.content)
        assert request_json["response_format"]["type"] == "json_schema"
        prompt = "\n".join(message["content"] for message in request_json["messages"])
        assert "canonical predicates" in prompt
        assert "Known catalog entities" in prompt
        assert "Priority entities with incomplete relation coverage" in prompt
        assert "Claims remaining: 128" in prompt
        assert "Core relation links remaining: 49" in prompt
        assert "distinct, directly supported atomic claims" in prompt
        assert "both appear verbatim in one source segment" in prompt
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                '{"facts":[{"subject":"GPT","predicate":"context-window",'
                                '"objectOrValue":"2M","textZh":"GPT 上下文为 2M。",'
                                '"textEn":"GPT has a 2M context window.",'
                                '"validFrom":"2026-07-29","validTo":null}]}'
                            )
                        }
                    }
                ]
            },
        )

    source = SourceRecord(
        id="source-test",
        url="https://example.com/spec",
        title="Official specification",
        publisher="Example",
        active=True,
        fetch_enabled=False,
        fetch_interval_minutes=240,
        created_at=datetime.now(UTC),
    )
    snapshot = DocumentSnapshotRecord(
        id="snapshot-test",
        source_id=source.id,
        content_hash="hash",
        content_text="GPT has a 2M context window.",
        observed_at=datetime.now(UTC),
    )
    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        transport=httpx.MockTransport(handler),
    )

    result = service.extract(
        source,
        snapshot,
        5,
        priority_entity_ids=["e-gpt"],
        claims_remaining=128,
        relation_deficit=49,
    )

    assert len(result) == 1
    assert result[0].claim.confidence == "unverified"
    assert result[0].claim.subject == "GPT"
    assert result[0].claim.object_or_value == "2M"
    assert result[0].claim.source_ids == [result[0].evidence[0].id]
    assert result[0].evidence[0].url == source.url
    assert result[0].evidence[0].source_excerpt == "GPT has a 2M context window."


def test_structured_extraction_drops_fact_without_verbatim_evidence_anchor():
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                '{"facts":[{"subject":"GPT","predicate":"context-window",'
                                '"objectOrValue":"2M","textZh":"GPT 上下文为 2M。",'
                                '"textEn":"GPT has a 2M context window.",'
                                '"validFrom":null,"validTo":null}]}'
                            )
                        }
                    }
                ]
            },
        )

    source = SourceRecord(
        id="source-unanchored",
        url="https://example.com/spec",
        title="Official specification",
        publisher="Example",
        active=True,
        fetch_enabled=False,
        fetch_interval_minutes=240,
        created_at=datetime.now(UTC),
    )
    snapshot = DocumentSnapshotRecord(
        id="snapshot-unanchored",
        source_id=source.id,
        content_hash="hash",
        content_text="The official specification describes a large context window.",
        observed_at=datetime.now(UTC),
    )
    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        transport=httpx.MockTransport(handler),
    )

    assert service.extract(source, snapshot, 5) == []


def test_extraction_uses_all_slots_for_relations_after_claim_threshold_is_met():
    def handler(request: httpx.Request) -> httpx.Response:
        prompt = "\n".join(
            message["content"] for message in json.loads(request.content)["messages"]
        )
        assert "Claims remaining: 0" in prompt
        assert "First, extract up to 5 directly stated canonical relations" in prompt
        assert "This is a relation-focused pass" in prompt
        assert "return fewer facts" in prompt
        assert "do not backfill unused slots with generic claims" in prompt
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"facts":[]}'}}]})

    source = SourceRecord(
        id="source-relation-focus",
        url="https://example.com/claude",
        title="Claude official documentation",
        publisher="Example",
        active=True,
        fetch_enabled=False,
        fetch_interval_minutes=240,
        created_at=datetime.now(UTC),
    )
    snapshot = DocumentSnapshotRecord(
        id="snapshot-relation-focus",
        source_id=source.id,
        content_hash="relation-focus-hash",
        content_text="Claude is developed by Anthropic.",
        observed_at=datetime.now(UTC),
    )
    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        transport=httpx.MockTransport(handler),
    )

    result = service.extract(
        source,
        snapshot,
        5,
        catalog_entities=[
            _catalog_entity("e-claude", "Claude"),
            _catalog_entity("e-anthropic", "Anthropic"),
        ],
        priority_entity_ids=["e-claude"],
        priority_entity_deficits={"e-claude": 3},
        claims_remaining=0,
        relation_deficit=46,
    )

    assert result == []


def test_extraction_keeps_balanced_allocation_before_claim_threshold_is_met():
    def handler(request: httpx.Request) -> httpx.Response:
        prompt = "\n".join(
            message["content"] for message in json.loads(request.content)["messages"]
        )
        assert "First, extract up to 2 directly stated canonical relations" in prompt
        assert "fill the remaining available fact slots" in prompt
        assert "This is a relation-focused pass" not in prompt
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"facts":[]}'}}]})

    source = SourceRecord(
        id="source-balanced-focus",
        url="https://example.com/claude",
        title="Claude official documentation",
        publisher="Example",
        active=True,
        fetch_enabled=False,
        fetch_interval_minutes=240,
        created_at=datetime.now(UTC),
    )
    snapshot = DocumentSnapshotRecord(
        id="snapshot-balanced-focus",
        source_id=source.id,
        content_hash="balanced-focus-hash",
        content_text="Claude is developed by Anthropic.",
        observed_at=datetime.now(UTC),
    )
    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        transport=httpx.MockTransport(handler),
    )

    result = service.extract(
        source,
        snapshot,
        5,
        catalog_entities=[_catalog_entity("e-claude", "Claude")],
        priority_entity_ids=["e-claude"],
        claims_remaining=10,
        relation_deficit=46,
    )

    assert result == []


def test_extraction_audit_does_not_treat_legacy_head_only_runs_as_full_coverage():
    assert extraction_audit_is_current(json.dumps({"pipelineVersion": EXTRACTION_PIPELINE_VERSION}))
    assert not extraction_audit_is_current(
        json.dumps({"pipelineVersion": "2026-10-verbatim-contiguous-evidence-v15"})
    )
    assert not extraction_audit_is_current(
        json.dumps({"pipelineVersion": "2026-10-reserved-document-budget-v16"})
    )
    assert not extraction_audit_is_current(
        json.dumps({"pipelineVersion": "2026-10-product-license-scope-v17"})
    )
    assert not extraction_audit_is_current(
        json.dumps({"pipelineVersion": "2026-10-complete-effective-dates-v18"})
    )
    assert not extraction_audit_is_current(
        json.dumps({"pipelineVersion": "2026-10-visible-claim-evidence-v19"})
    )
    assert not extraction_audit_is_current(
        json.dumps({"pipelineVersion": "2026-10-independent-evidence-anchors-v20"})
    )
    assert (
        extraction_audit_is_current(
            json.dumps({"pipelineVersion": "2026-08-symmetric-relation-dedup-v7"})
        )
        is False
    )
    assert (
        extraction_audit_is_current(json.dumps({"pipelineVersion": "2026-08-relation-ontology-v8"}))
        is False
    )
    assert (
        extraction_audit_is_current(
            json.dumps({"pipelineVersion": "2026-10-document-coverage-v10"})
        )
        is False
    )
    assert extraction_audit_is_current(json.dumps({"pipelineVersion": "retired-pipeline"})) is False
    assert extraction_audit_is_current("{}") is False
    assert extraction_audit_is_current("not-json") is False


def test_source_excerpt_requires_subject_and_object_in_the_same_segment():
    content = (
        "Overview without the target.\n"
        "GPT uses MCP to connect external tools.\n"
        "MCP is described elsewhere."
    )

    assert locate_source_excerpt(content, "GPT", "MCP") == (
        "GPT uses MCP to connect external tools."
    )
    assert locate_source_excerpt(content, "GPT", "OpenAI") is None


def test_source_excerpt_splits_chinese_sentences_without_spaces():
    content = "前一段不相关。MCP 使用 JSON-RPC 传输消息。后一段不相关。"

    # The neighbouring sentences on the same line are kept, so a dropped condition
    # or subject stays visible to the reviewer.
    assert locate_source_excerpt(content, "MCP", "JSON-RPC") == content
    assert locate_source_excerpt(
        "前一段不相关。\nMCP 使用 JSON-RPC 传输消息。\n后一段不相关。", "MCP", "JSON-RPC"
    ) == ("MCP 使用 JSON-RPC 传输消息。")


def test_source_excerpt_preserves_verbatim_spacing_and_table_rows():
    paragraph = "- DeepSeek-V3   uses  MLA for inference."
    assert locate_source_excerpt(paragraph, "DeepSeek-V3", "MLA") == paragraph
    table = (
        "| Model | Arena-Hard | AlpacaEval 2.0 |\r\n"
        "| --- | --- | --- |\r\n"
        "| Other model | 80.4 | 51.1 |\r\n"
        "| DeepSeek-V3 | **85.5** | **70.0** |"
    )
    excerpt = locate_source_excerpt(table, "DeepSeek-V3", "85.5")
    assert excerpt == table
    assert excerpt in table
    # Never remove another model's row to squeeze a numerical quote into the limit.
    assert locate_source_excerpt(table, "DeepSeek-V3", "85.5", max_characters=90) is None


def test_source_excerpt_keeps_both_anchors_when_trimming_long_text():
    content = f"{'前置内容' * 200} GPT uses MCP to connect tools."

    excerpt = locate_source_excerpt(content, "GPT", "MCP", max_characters=80)

    assert excerpt is not None
    assert len(excerpt) <= 80
    assert "GPT" in excerpt
    assert "MCP" in excerpt


def test_extraction_probe_checks_authentication_and_json_schema_support():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer test-secret"
        request_json = json.loads(request.content)
        assert request_json["response_format"]["type"] == "json_schema"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"facts":[]}'}}]},
        )

    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        transport=httpx.MockTransport(handler),
    )

    result = service.probe()

    assert result.configured is True
    assert result.passed is True
    assert result.endpoint_host == "extractor.example"
    assert result.model == "structured-model"
    assert result.error_code is None
    assert "JSON Schema" in result.detail


def test_extraction_probe_classifies_provider_failures_without_exposing_response_body():
    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "secret-that-must-not-leak",
        "unsupported-model",
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(400, text="sensitive provider response")
        ),
    )

    result = service.probe()

    assert result.passed is False
    assert result.error_code == "invalid_request"
    assert "sensitive" not in result.detail
    assert "secret" not in result.model


def test_extraction_probe_falls_back_to_strictly_validated_json_object():
    formats: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request_json = json.loads(request.content)
        response_format = request_json["response_format"]["type"]
        formats.append(response_format)
        if response_format == "json_schema":
            return httpx.Response(
                400, json={"error": {"param": "response_format", "message": "unsupported"}}
            )
        prompt = " ".join(message["content"] for message in request_json["messages"])
        assert "objectOrValue" in prompt
        assert "validFrom" in prompt
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                '{"facts":[{"subject":"AI Radar","predicate":"probe",'
                                '"objectOrValue":"ok","textZh":"连接正常",'
                                '"textEn":"Connection works.","validFrom":null,'
                                '"validTo":null}]}'
                            )
                        }
                    }
                ]
            },
        )

    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        transport=httpx.MockTransport(handler),
    )

    result = service.probe()

    assert result.passed is True
    assert formats == ["json_schema", "json_object"]
    assert "JSON Object 兼容模式" in result.detail


def test_extraction_json_object_fallback_remains_schema_strict():
    def handler(request: httpx.Request) -> httpx.Response:
        request_json = json.loads(request.content)
        if request_json["response_format"]["type"] == "json_schema":
            return httpx.Response(
                422, json={"error": {"param": "response_format", "message": "unsupported"}}
            )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"facts":[],"unsafe":true}'}}]},
        )

    source = SourceRecord(
        id="source-test",
        url="https://example.com/spec",
        title="Official specification",
        publisher="Example",
        active=True,
        fetch_enabled=False,
        fetch_interval_minutes=240,
        created_at=datetime.now(UTC),
    )
    snapshot = DocumentSnapshotRecord(
        id="snapshot-test",
        source_id=source.id,
        content_hash="hash",
        content_text="Official source text.",
        observed_at=datetime.now(UTC),
    )
    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        transport=httpx.MockTransport(handler),
    )

    with pytest.raises(ExtractionUnavailableError, match="invalid structured response"):
        service.extract(source, snapshot, 5)


def test_extraction_classifies_provider_failure_without_leaking_response_body():
    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "secret-that-must-not-leak",
        "structured-model",
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(500, text="sensitive provider response")
        ),
    )
    source = SourceRecord(
        id="source-test",
        url="https://example.com/spec",
        title="Official specification",
        publisher="Example",
        active=True,
        fetch_enabled=False,
        fetch_interval_minutes=240,
        created_at=datetime.now(UTC),
    )
    snapshot = DocumentSnapshotRecord(
        id="snapshot-test",
        source_id=source.id,
        content_hash="hash",
        content_text="Official source text.",
        observed_at=datetime.now(UTC),
    )

    with pytest.raises(ExtractionUnavailableError) as caught:
        service.extract(source, snapshot, 5)

    assert "HTTP 500" in str(caught.value)
    assert "retry later" in str(caught.value)
    assert "sensitive" not in str(caught.value)
    assert "secret" not in str(caught.value)


def test_extraction_retries_transient_provider_failure_once():
    attempts = 0

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503, text="temporary overload")
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"facts":[]}'}}]},
        )

    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        transport=httpx.MockTransport(handler),
    )
    source = SourceRecord(
        id="source-test",
        url="https://example.com/spec",
        title="Official specification",
        publisher="Example",
        active=True,
        fetch_enabled=False,
        fetch_interval_minutes=240,
        created_at=datetime.now(UTC),
    )
    snapshot = DocumentSnapshotRecord(
        id="snapshot-test",
        source_id=source.id,
        content_hash="hash",
        content_text="Official source text.",
        observed_at=datetime.now(UTC),
    )

    assert service.extract(source, snapshot, 5) == []
    assert attempts == 2


def test_extraction_compatibility_normalizes_fenced_top_level_array():
    def handler(request: httpx.Request) -> httpx.Response:
        request_json = json.loads(request.content)
        if request_json["response_format"]["type"] == "json_schema":
            return httpx.Response(
                400, json={"error": {"param": "response_format", "message": "unsupported"}}
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": (
                                "```json\n"
                                '[{"subject":"MCP","predicate":"uses","objectOrValue":"JSON-RPC",'
                                '"textZh":"MCP 使用 JSON-RPC。","textEn":"MCP uses JSON-RPC.",'
                                '"validFrom":null,"validTo":null}]\n'
                                "```"
                            )
                        }
                    }
                ]
            },
        )

    source = SourceRecord(
        id="source-test",
        url="https://example.com/spec",
        title="Official specification",
        publisher="Example",
        active=True,
        fetch_enabled=False,
        fetch_interval_minutes=240,
        created_at=datetime.now(UTC),
    )
    snapshot = DocumentSnapshotRecord(
        id="snapshot-test",
        source_id=source.id,
        content_hash="hash",
        content_text="MCP uses JSON-RPC.",
        observed_at=datetime.now(UTC),
    )
    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        transport=httpx.MockTransport(handler),
    )

    result = service.extract(source, snapshot, 5)

    assert len(result) == 1
    assert result[0].claim.subject == "MCP"
    assert result[0].claim.object_or_value == "JSON-RPC"


def test_extraction_probe_reports_incomplete_configuration_without_network():
    result = StructuredExtractionService(None, None, None).probe()

    assert result.configured is False
    assert result.passed is False
    assert result.error_code == "not_configured"


def test_extraction_probe_distinguishes_connection_timeout():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("connection timed out", request=request)

    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        transport=httpx.MockTransport(handler),
    )

    result = service.probe()

    assert result.error_code == "connection_timeout"
    assert "Render" in result.detail


def test_excerpt_does_not_use_faq_question_as_an_assertion():
    question = "- [Is CrewAI open-source?](#q-is-crewai-open-source)"
    answer = "A: Yes, CrewAI is open-source and actively encourages community contributions."
    assert locate_source_excerpt(question, "CrewAI", "open-source") is None
    assert (
        locate_source_excerpt(
            question + "\n" + answer,
            "CrewAI",
            "open-source",
            claim_text="CrewAI is open-source.",
        )
        == answer
    )
    assert locate_source_excerpt("### CrewAI支持人在环？", "CrewAI", "人在环") is None


def test_excerpt_requires_answer_anchors_after_a_question_heading():
    content = "### Q: Does CrewAI support human-in-the-loop workflows?\nA: Yes."
    assert locate_source_excerpt(content, "CrewAI", "human-in-the-loop workflows") is None
    answer = "CrewAI supports human-in-the-loop workflows."
    assert (
        locate_source_excerpt(content + "\n" + answer, "CrewAI", "human-in-the-loop workflows")
        == answer
    )


def test_extraction_probe_distinguishes_dns_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("getaddrinfo failed", request=request)

    service = StructuredExtractionService(
        "https://missing.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        transport=httpx.MockTransport(handler),
    )

    result = service.probe()

    assert result.error_code == "dns_resolution_failed"
    assert "域名" in result.detail


def test_catalog_context_lists_aliases_and_requires_catalog_entity_subjects():
    captured: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        request_json = json.loads(request.content)
        captured["prompt"] = "\n".join(m["content"] for m in request_json["messages"])
        return httpx.Response(200, json={"choices": [{"message": {"content": '{"facts":[]}'}}]})

    source = SourceRecord(
        id="source-alias",
        url="https://example.com/alias",
        title="Alias source",
        publisher="Example",
        active=True,
        fetch_enabled=False,
        fetch_interval_minutes=240,
        created_at=datetime.now(UTC),
    )
    snapshot = DocumentSnapshotRecord(
        id="snapshot-alias",
        source_id=source.id,
        content_hash="hash",
        content_text="Claude 3.7 Sonnet supports extended thinking.",
        observed_at=datetime.now(UTC),
    )
    entity = _catalog_entity("e-claude-sonnet-37", "Claude Sonnet 3.7")
    entity.aliases = ["Claude 3.7 Sonnet"]
    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        transport=httpx.MockTransport(handler),
    )

    assert service.extract(source, snapshot, 5, catalog_entities=[entity]) == []
    assert (
        "- e-claude-sonnet-37: Claude Sonnet 3.7 | Claude Sonnet 3.7 | aliases: Claude 3.7 Sonnet"
        in (captured["prompt"])
    )
    assert "must be one listed catalog entity" in captured["prompt"]
    # A release of a model the catalog does not list yet is still reported for review.
    assert "a model which is not listed was released" in captured["prompt"]
    assert "'will introduce'" in captured["prompt"]


def test_record_rejected_fact_counts_only_inside_an_active_call():
    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions", "test-secret", "structured-model"
    )
    service.record_rejected_fact("our model", "achieves", "28.4 BLEU", "entity-unresolved")
    assert service.call_metadata() is None

    service._call_metadata.set({"rejectedFacts": []})
    service.record_rejected_fact("CrewAI", "requires", "Python", "entity-ambiguous")
    metadata = service.call_metadata()
    assert metadata["rejectedUnresolvedEntities"] == 1
    assert metadata["rejectedFacts"] == [
        {
            "subject": "CrewAI",
            "predicate": "requires",
            "objectOrValue": "Python",
            "reason": "entity-ambiguous",
        }
    ]


def test_budgeted_extraction_reports_provider_http_status_not_invalid_response(tmp_path):
    from app.database import Database, ModelBudgetRecord
    from app.generation_runtime import BudgetedAnswerGenerator, GenerationConfig

    database = Database(f"sqlite:///{(tmp_path / 'budget-404.db').as_posix()}")
    database.create_all()
    cfg = GenerationConfig(
        endpoint="https://provider.example/v1/chat/completions",
        api_key="test-secret",
        model="gpt-6.1-sol",
        budget_id="extraction-test",
        month=datetime.now(UTC).strftime("%Y-%m"),
        currency="CNY",
        limit_units=5_000_000,
        input_rate=600_000,
        output_rate=3_000_000,
        max_calls=100,
        user_daily_calls=20,
        user_ids=("automation",),
        max_output_tokens=8192,
        billable_input_tokens=120_000,
        billable_output_tokens=8192,
    )
    generator = BudgetedAnswerGenerator(
        database, cfg, transport=httpx.MockTransport(lambda _: httpx.Response(404))
    )
    service = StructuredExtractionService(
        cfg.endpoint,
        cfg.api_key,
        cfg.model,
        budgeted_generator=generator,
        budgeted_source_ids=("source-test",),
    )
    source = SourceRecord(
        id="source-test",
        url="https://example.com/spec",
        title="Spec",
        publisher="Example",
        active=True,
        fetch_enabled=False,
        fetch_interval_minutes=240,
        created_at=datetime.now(UTC),
    )
    snapshot = DocumentSnapshotRecord(
        id="snapshot-test",
        source_id=source.id,
        content_hash="hash",
        content_text="GPT supports tools.",
        observed_at=datetime.now(UTC),
    )

    with pytest.raises(
        ExtractionUnavailableError, match="endpoint or configured model was not found"
    ):
        service.extract(source, snapshot, 5)

    segment = service.call_metadata()["segments"][0]["providerCall"]
    assert segment["requestCount"] == 1
    assert segment["responses"][0]["httpStatus"] == 404
    with database.session() as session:
        # No usage receipt: the allocation stays closed until a new budget id is approved.
        assert session.get(ModelBudgetRecord, cfg.budget_id).blocked is True


@pytest.mark.parametrize(
    ("active", "fetch_enabled", "paused", "allowed"),
    [
        (True, True, False, True),
        (True, False, False, False),
        (False, True, False, False),
        (True, True, True, False),
    ],
)
def test_wildcard_budget_scope_covers_only_live_automatic_sources(
    active, fetch_enabled, paused, allowed
):
    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        budgeted_generator=object(),
        budgeted_source_ids=("*",),
    )
    source = SourceRecord(
        id="any-source",
        url="https://example.com/changelog",
        title="Changelog",
        publisher="Example",
        active=active,
        fetch_enabled=fetch_enabled,
        auto_paused_at=datetime.now(UTC) if paused else None,
        fetch_interval_minutes=240,
        created_at=datetime.now(UTC),
    )
    assert service.source_in_budget_scope(source) is allowed


def test_named_budget_scope_is_unchanged():
    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        budgeted_generator=object(),
        budgeted_source_ids=("source-a",),
    )
    named = SourceRecord(
        id="source-a",
        url="https://example.com/a",
        title="A",
        publisher="Example",
        active=True,
        fetch_enabled=False,
        fetch_interval_minutes=240,
        created_at=datetime.now(UTC),
    )
    other = SourceRecord(
        id="source-b",
        url="https://example.com/b",
        title="B",
        publisher="Example",
        active=True,
        fetch_enabled=True,
        fetch_interval_minutes=240,
        created_at=datetime.now(UTC),
    )
    assert service.source_in_budget_scope(named) is True
    assert service.source_in_budget_scope(other) is False


def test_requested_page_passes_a_named_budget_scope():
    service = StructuredExtractionService(
        "https://extractor.example/v1/chat/completions",
        "test-secret",
        "structured-model",
        budgeted_generator=object(),
        budgeted_source_ids=("source-a",),
    )
    manual = SourceRecord(
        id="manual-page",
        url="https://example.com/manual",
        title="Manual",
        publisher="Example",
        active=True,
        fetch_enabled=False,
        fetch_interval_minutes=240,
        created_at=datetime.now(UTC),
    )
    snapshot = DocumentSnapshotRecord(
        id="snap-manual",
        source_id="manual-page",
        content_hash="0" * 64,
        content_text="Example text long enough.",
        observed_at=datetime.now(UTC),
    )
    with pytest.raises(ExtractionUnavailableError, match="outside the approved"):
        service.extract(manual, snapshot, 5)
    # The scope check passes; the next guard (candidate limit) is what fails.
    with pytest.raises(ExtractionUnavailableError, match="Candidate limit"):
        service.extract(manual, snapshot, 0, requested=True)


@pytest.mark.parametrize(
    ("text_en", "value", "reason"),
    [
        (
            "SWE-bench records a cost of 0.0219864 for GPT-5 mini on pytest-dev__pytest-10356.",
            "0.0219864",
            "benchmark-task-record",
        ),
        (
            "SWE-bench reports that GPT-5 resolved pytest-dev__pytest-10356.",
            "resolved",
            "benchmark-task-record",
        ),
        (
            "The Qwen documentation covers using Qwen with frameworks for agent applications.",
            "Agent",
            "documentation-description",
        ),
        (
            "The Qwen documentation shows how to deploy Qwen with TGI.",
            "TGI",
            "documentation-description",
        ),
    ],
)
def test_low_value_facts_are_recognised(text_en, value, reason):
    assert is_low_value_fact(text_en, value) == reason


@pytest.mark.parametrize(
    ("text_en", "value"),
    [
        ("GPT-5 costs $10 per million output tokens.", "$10"),
        ("GPT-5 scores 74.9% on SWE-bench Verified.", "74.9%"),
        ("Qwen1.5-MoE-A2.7B is Qwen's first mixture-of-experts model.", "Qwen1.5-MoE-A2.7B"),
        ("Claude supports a 1M token context window.", "1M"),
    ],
)
def test_ordinary_facts_are_kept(text_en, value):
    assert is_low_value_fact(text_en, value) is None
