import json
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import create_engine, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from app.database import Base, KnowledgeEntityRecord, SourceRecord
from app.ingestion import DELETED_SOURCE_IDS
from app.quality import (
    KnowledgeQualityGate,
    claim_semantic_fingerprint,
    relation_semantic_fingerprint,
    resolve_unique_entity_reference,
)
from app.repository import (
    CANONICAL_SOURCE_URL_MIGRATIONS,
    MACHINE_SOURCE_CATALOG,
    KnowledgeRepository,
)
from app.schemas import CandidateCreate, Entity, LocalizedText

SEED_PATH = Path(__file__).resolve().parents[1] / "data" / "demo_snapshot.json"


def test_rag_fulltext_index_compiles_with_postgresql_literal_binds():
    index = next(
        index
        for index in Base.metadata.tables["rag_claim_documents"].indexes
        if index.name == "ix_rag_claim_documents_search_fts"
    )

    expression = index.expressions[0].compile(
        dialect=postgresql.dialect(),
        compile_kwargs={"literal_binds": True},
    )

    assert str(expression) == "to_tsvector('simple', search_text)"
    assert index.dialect_options["postgresql"]["using"] == "gin"


def _candidate(value: str) -> CandidateCreate:
    return CandidateCreate.model_validate(
        {
            "id": f"review-context-{value.casefold()}",
            "claim": {
                "id": f"claim-context-{value.casefold()}",
                "text": {"zh": f"上下文为 {value}", "en": f"Context is {value}"},
                "confidence": "verified",
                "sourceIds": ["evidence-context"],
                "updatedAt": "2026-07-29",
                "subject": "GPT",
                "predicate": "context-window",
                "objectOrValue": value,
                "validFrom": "2026-07-29",
            },
            "evidence": [
                {
                    "id": "evidence-context",
                    "title": {"zh": "官方规格", "en": "Official specification"},
                    "url": "https://example.com/spec",
                    "publisher": "Example",
                    "publishedAt": "2026-07-29",
                    "collectedAt": "2026-07-29",
                    "type": "official",
                }
            ],
        }
    )


def test_resolves_alias_and_detects_overlapping_structured_conflict():
    snapshot = KnowledgeRepository(SEED_PATH).load_seed()
    existing = _candidate("1M").claim
    existing.id = "existing-context"
    snapshot.claims.append(existing)

    assessment = KnowledgeQualityGate().assess(_candidate("2M"), snapshot)

    assert assessment.resolution == "resolved"
    assert assessment.resolved_entity_id == "e-gpt"
    assert assessment.conflicting_claim_ids == ["existing-context"]
    assert assessment.queue_status == "needs-more-evidence"


def test_event_facts_conflict_only_on_a_different_date():
    snapshot = KnowledgeRepository(SEED_PATH).load_seed()
    existing = _candidate("claude-api").claim
    existing.id = "published-retirement"
    existing.predicate = "deprecated-on"
    snapshot.claims.append(existing)
    beta = _candidate("1m-context-beta")
    beta.claim.predicate = "deprecated-on"
    assert KnowledgeQualityGate().assess(beta, snapshot).conflicting_claim_ids == []
    existing.object_or_value = "2026-11-30"
    dated = _candidate("2026-04-30")
    dated.claim.predicate = "deprecated-on"
    assert KnowledgeQualityGate().assess(dated, snapshot).conflicting_claim_ids == [
        "published-retirement"
    ]


def test_non_overlapping_fact_does_not_conflict():
    snapshot = KnowledgeRepository(SEED_PATH).load_seed()
    existing = _candidate("1M").claim
    existing.id = "historical-context"
    existing.valid_from = "2025-01-01"
    existing.valid_to = "2025-12-31"
    snapshot.claims.append(existing)
    incoming = _candidate("2M")
    incoming.claim.valid_from = "2026-01-01"

    assessment = KnowledgeQualityGate().assess(incoming, snapshot)

    assert assessment.conflicting_claim_ids == []
    assert assessment.queue_status == "pending"


def test_quality_gate_resolves_known_entity_mentioned_in_candidate_text():
    snapshot = KnowledgeRepository(SEED_PATH).load_seed()
    incoming = _candidate("live-switches")
    incoming.claim.subject = "3.5 Transcribe"
    incoming.claim.object_or_value = "live language switches"
    incoming.claim.text.zh = "Gemini 3.5 Transcribe 能处理实时语言切换。"
    incoming.claim.text.en = "Gemini 3.5 Transcribe handles live language switches."

    assessment = KnowledgeQualityGate().assess(incoming, snapshot)

    assert assessment.resolution == "resolved"
    assert assessment.resolved_entity_id == "e-gemini-35-transcribe"


def test_unresolved_model_subject_does_not_attach_to_reporting_vendor():
    snapshot = KnowledgeRepository(SEED_PATH).load_seed()
    incoming = _candidate("unknown-model-score")
    incoming.claim.subject = "Unknown Model 9"
    incoming.claim.text.en = "Anthropic reports Unknown Model 9 scored 74.9%."
    incoming.claim.text.zh = "Anthropic reports Unknown Model 9 scored 74.9%."
    assessment = KnowledgeQualityGate().assess(incoming, snapshot)
    assert assessment.resolved_entity_id is None


def test_versioned_model_subject_does_not_attach_to_family_in_prose():
    snapshot = KnowledgeRepository(SEED_PATH).load_seed()
    incoming = _candidate("unknown-version-context")
    incoming.claim.subject = "Gemini 999 models"
    incoming.claim.text.en = "Gemini 999 models provide a 1M token context window."
    incoming.claim.text.zh = incoming.claim.text.en
    assessment = KnowledgeQualityGate().assess(incoming, snapshot)
    assert assessment.resolved_entity_id is None


def test_semantic_fingerprint_ignores_snapshot_ids_and_text_wording():
    first = _candidate("1M").claim
    repeated = _candidate("1m").claim
    repeated.id = "claim-from-a-new-snapshot"
    repeated.text.zh = "另一种中文表述"
    repeated.text.en = "Different English wording"
    repeated.updated_at = "2026-08-13"
    repeated.observed_at = "2026-08-13"

    assert claim_semantic_fingerprint(first, "e-gpt") == claim_semantic_fingerprint(
        repeated,
        "e-gpt",
    )


def test_relation_fingerprint_normalizes_unique_entity_references():
    snapshot = KnowledgeRepository(SEED_PATH).load_seed()
    claim = _candidate("OpenAI").claim
    claim.predicate = "developed-by"

    target_id = resolve_unique_entity_reference(
        claim.object_or_value,
        snapshot.entities,
    )

    assert target_id == "e-openai"
    assert claim_semantic_fingerprint(
        claim,
        "e-gpt",
        target_id,
    ) == ("e-gpt", "developed-by", "e-openai", "2026-07-29", "")


def test_competition_fingerprint_is_direction_independent():
    assert relation_semantic_fingerprint(
        "e-gpt",
        "competes-with",
        "e-claude",
    ) == relation_semantic_fingerprint(
        "e-claude",
        "competes-with",
        "e-gpt",
    )
    assert relation_semantic_fingerprint("e-gpt", "uses", "e-mcp") != (
        relation_semantic_fingerprint("e-mcp", "uses", "e-gpt")
    )


def test_demo_data_quality_report_does_not_claim_formal_acceptance():
    snapshot = KnowledgeRepository(SEED_PATH).load_seed()

    report = KnowledgeQualityGate().report(
        snapshot,
        now=datetime(2026, 11, 7, tzinfo=UTC),
    )

    assert report.live_ready is False
    assert report.entity_count >= 28
    assert report.claim_count == len(snapshot.claims)
    assert report.claims_required == 150
    assert report.claims_remaining == max(0, 150 - report.claim_count)
    assert report.claims_with_missing_evidence == []
    # Source presence is structural coverage, not verification of the relation.
    # Keep all original rows: three sourced inferences and unresolved succession.
    withdrawn = {"r3", "r19", "r30", "r43"}
    assert report.relations_with_missing_evidence == []
    edges = {edge.id: edge for edge in snapshot.graph.edges}
    assert withdrawn <= edges.keys()
    assert all(edges[key].confidence == "inferred" for key in withdrawn - {"r19"})
    assert edges["r19"].confidence == "unverified"
    assert all(edges[key].source_ids for key in withdrawn)
    assert report.timeline_entries_with_missing_evidence == []
    reference_records = (
        len(snapshot.claims)
        + len(snapshot.graph.edges)
        + sum(len(entries) for entries in snapshot.timeline.values())
    )
    assert report.evidence_reference_coverage == 1
    # Removing the newly reviewed sources must restore the same four gaps;
    # neither the audit denominator nor the gate may be reduced to pass.
    unsupported = snapshot.model_copy(deep=True)
    for edge in unsupported.graph.edges:
        if edge.id in withdrawn:
            edge.source_ids = []
    negative_control = KnowledgeQualityGate().report(
        unsupported, now=datetime(2026, 11, 7, tzinfo=UTC)
    )
    assert set(negative_control.relations_with_missing_evidence) == withdrawn
    assert negative_control.evidence_reference_coverage == round(
        1 - len(withdrawn) / reference_records, 4
    )
    assert report.official_evidence_ratio >= 0.6
    assert report.reviewed_evidence_ratio >= 0.9
    assert report.fresh_evidence_ratio >= 0.8
    assert report.evidence_domain_count >= 8
    assert report.verified_content_ratio >= 0.8
    # The Gemini 3.1 Flash preview date conflicts were resolved on 2026-12-11
    # (changelog date is the release date). Facts without an effective date still
    # keep the demo snapshot out of live acceptance.
    assert report.conflict_content_count == 0
    assert report.claims_with_missing_fact_date
    assert report.claims_with_missing_entity == []
    assert any("effective date" in issue for issue in report.issues)
    assert not any("exactly one knowledge entity" in issue for issue in report.issues)
    assert "e-gpt-4o" not in report.core_entities_below_five_relations
    assert set(report.core_entity_relation_counts) == set(report.core_entities_below_five_relations)
    assert set(report.core_entity_relation_labels) == set(report.core_entities_below_five_relations)
    assert all(count < 5 for count in report.core_entity_relation_counts.values())
    assert report.core_relation_deficit == sum(
        5 - count for count in report.core_entity_relation_counts.values()
    )


def test_quality_report_blocks_stale_unreviewed_non_official_evidence():
    snapshot = KnowledgeRepository(SEED_PATH).load_seed()
    for evidence in snapshot.evidence:
        evidence.type = "community"
        evidence.verified_at = None
        evidence.collected_at = "2025-01-01"

    report = KnowledgeQualityGate().report(
        snapshot,
        now=datetime(2026, 8, 12, tzinfo=UTC),
    )

    assert report.official_evidence_ratio == 0
    assert report.reviewed_evidence_ratio == 0
    assert report.fresh_evidence_ratio == 0
    assert any("official first-party" in issue for issue in report.issues)
    assert any("human verification" in issue for issue in report.issues)
    assert any("within 180 days" in issue for issue in report.issues)


def test_admin_missing_date_list_counts_only_events():
    snapshot = KnowledgeRepository(SEED_PATH).load_seed()
    report = KnowledgeQualityGate().report(snapshot)
    # Seed facts without a date are all prices and limits: the gate still counts them,
    # the admin list does not.
    assert len(report.claims_with_missing_fact_date) == 61
    assert report.events_with_missing_fact_date == []
    claim = next(c for c in snapshot.claims if c.id == report.claims_with_missing_fact_date[0])
    claim.predicate = "deprecated-on"
    report = KnowledgeQualityGate().report(snapshot)
    assert report.events_with_missing_fact_date == [claim.id]


def test_core_relation_coverage_ignores_edges_without_resolved_evidence():
    snapshot = KnowledgeRepository(SEED_PATH).load_seed()
    baseline = KnowledgeQualityGate().report(snapshot)
    relation = next(
        edge
        for edge in snapshot.graph.edges
        if edge.from_id == "e-manus" or edge.to_id == "e-manus"
    )
    relation.source_ids = []

    report = KnowledgeQualityGate().report(snapshot)

    assert relation.id in report.relations_with_missing_evidence
    assert "e-manus" not in baseline.core_entity_relation_counts
    assert report.core_entity_relation_counts["e-manus"] == 4
    assert report.core_relation_deficit == baseline.core_relation_deficit + 1


def test_public_snapshot_resolves_legacy_claim_entities_and_reports_fact_time():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    repository = KnowledgeRepository(SEED_PATH)
    with Session(engine) as session:
        repository.seed_catalog(session)
        snapshot = repository.public_snapshot(session)

    gpt_claim = next(claim for claim in snapshot.claims if claim.id == "c-gpt5-swe")
    assert gpt_claim.entity_id == "e-gpt-5"
    report = KnowledgeQualityGate().report(snapshot)
    assert "c-gpt5-swe" not in report.claims_with_missing_entity
    assert "c-gpt5-swe" not in report.claims_with_missing_fact_date


def test_catalog_extension_includes_core_agents_frameworks_and_evidence():
    snapshot = KnowledgeRepository(SEED_PATH).load_seed()
    entity_ids = {entity.id for entity in snapshot.entities}
    evidence_ids = {evidence.id for evidence in snapshot.evidence}

    assert {
        "e-codex",
        "e-claude-code",
        "e-gemini-cli",
        "e-manus",
        "e-devin",
        "e-langgraph",
        "e-autogen",
        "e-crewai",
        "e-openai-agents-sdk",
    }.issubset(entity_ids)
    assert {
        "s-openai-codex",
        "s-anthropic-claude-code",
        "s-google-gemini-cli",
        "s-manus-docs",
        "s-devin-intro",
        "s-langgraph-overview",
        "s-autogen-install",
        "s-crewai-docs",
        "s-openai-agents-sdk",
    }.issubset(evidence_ids)
    assert all(
        snapshot.timeline.get(entity_id)
        for entity_id in (
            "e-codex",
            "e-claude-code",
            "e-gemini-cli",
            "e-manus",
            "e-devin",
            "e-langgraph",
            "e-autogen",
            "e-crewai",
            "e-openai-agents-sdk",
        )
    )
    report = KnowledgeQualityGate().report(snapshot)
    assert report.core_entities_below_five_relations == []
    assert report.core_relation_deficit == 0
    assert report.verified_content_ratio >= 0.8


def test_seed_catalog_migrates_only_legacy_country_labels():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    repository = KnowledgeRepository(SEED_PATH)
    try:
        with Session(engine) as session:
            repository.seed_catalog(session)
            # Approved deletions are never re-registered from the shipped seed.
            # A migrated id keeps one row, at its canonical URL.
            expected_source_urls = {
                source.url.rstrip("/")
                for source in repository.load_seed().evidence
                if source.id not in DELETED_SOURCE_IDS
                and CANONICAL_SOURCE_URL_MIGRATIONS.get(source.id, source.url).rstrip("/")
                == source.url.rstrip("/")
            } | {str(source["url"]).rstrip("/") for source in MACHINE_SOURCE_CATALOG}
            assert len(session.scalars(select(SourceRecord)).all()) == len(expected_source_urls)
            assert session.get(SourceRecord, "s-openai-api-changelog") is not None
            assert session.get(SourceRecord, "s-openai-models") is not None
            assert session.get(SourceRecord, "s-openai-deprecations") is not None
            assert all(session.get(SourceRecord, item) is None for item in DELETED_SOURCE_IDS)
            row = session.get(KnowledgeEntityRecord, "e-gpt")
            assert row is not None
            legacy = Entity.model_validate_json(row.payload_json)
            legacy.origin = LocalizedText(zh="美国", en="United States")
            row.payload_json = legacy.model_dump_json(by_alias=True)
            openai_source = session.get(SourceRecord, "s-openai-about")
            cursor_source = session.get(SourceRecord, "s-cursor-docs")
            qwen_source = session.get(SourceRecord, "s-qwen-models")
            swebench_source = session.get(SourceRecord, "s-swebench")
            assert openai_source is not None
            assert cursor_source is not None
            assert qwen_source is not None
            assert swebench_source is not None
            openai_source.url = "https://openai.com/about"
            openai_source.last_probe_status = "failed"
            openai_source.last_probe_error = "legacy path rejected"
            cursor_source.url = "https://docs.cursor.com/chat/overview"
            cursor_source.last_probe_status = "failed"
            cursor_source.last_probe_error = "legacy path redirected"
            qwen_source.url = "https://qwenlm.ai/"
            qwen_source.last_probe_status = "failed"
            qwen_source.last_probe_error = "legacy host rejected"
            swebench_source.url = "https://www.swebench.com/"
            swebench_source.last_probe_status = "failed"
            swebench_source.last_probe_error = "legacy document too large"
            session.commit()

            repository.seed_catalog(session)

            updated = Entity.model_validate_json(
                session.get(KnowledgeEntityRecord, "e-gpt").payload_json  # type: ignore[union-attr]
            )
            assert updated.origin == LocalizedText(zh="海外", en="Overseas")
            assert openai_source.url == "https://openai.com/our-structure/"
            assert cursor_source.url == "https://cursor.com/docs"
            assert (
                qwen_source.url == "https://raw.githubusercontent.com/QwenLM/Qwen3/main/README.md"
            )
            assert swebench_source.url == (
                "https://raw.githubusercontent.com/swe-bench/swe-bench.github.io/"
                "master/data/info_for_leaderboard.json"
            )
            assert openai_source.last_probe_status is None
            assert cursor_source.last_probe_status is None
            assert qwen_source.last_probe_status is None
            assert swebench_source.last_probe_status is None
    finally:
        engine.dispose()


def test_freshness_counts_past_collection_window_without_future_dates():
    snapshot = KnowledgeRepository(SEED_PATH).load_seed()
    now = datetime(2026, 11, 7, tzinfo=UTC)
    dates = ["2026-11-06", "2026-05-12", "2026-05-10", "2026-11-08"]
    snapshot.evidence = [
        snapshot.evidence[0].model_copy(update={"id": f"fresh-{i}", "collected_at": date})
        for i, date in enumerate(dates)
    ]
    report = KnowledgeQualityGate().report(snapshot, now=now)
    assert report.fresh_evidence_count == 2
    assert report.fresh_evidence_ratio == 0.5


def test_vendor_changelog_sources_are_catalogued_and_allowed():
    """Vendors with models in the catalog but no collected source get an official changelog."""
    import yaml

    blueprint = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "render.yaml").read_text(encoding="utf-8")
    )
    allowed = next(
        item["value"]
        for group in blueprint["envVarGroups"]
        for item in group["envVars"]
        if item["key"] == "AI_RADAR_FETCH_ALLOWED_HOSTS"
    ).split(",")
    by_id = {str(item["id"]): item for item in MACHINE_SOURCE_CATALOG}
    expected = {
        "s-deepseek-history-reviewed": "DeepSeek",
        "s-kimi-platform-changelog": "Moonshot AI",
        "s-zhipu-new-releases": "Zhipu AI",
        "s-minimax-model-release-notes": "MiniMax",
        "s-grok-release-notes": "SpaceXAI",
        "s-volcengine-ark-model-releases": "ByteDance Seed",
        "s-mistral-release-notes": "Mistral AI",
        "s-ernie-models": "Baidu",
        # Current model lists, so new versions and their limits are read directly.
        "s-anthropic-models-overview": "Anthropic",
        "s-google-gemini-models": "Google",
        "s-zhipu-model-overview": "Zhipu AI",
        "s-minimax-models-intro": "MiniMax",
        "s-grok-models": "SpaceXAI",
        "s-tencent-hunyuan-models": "Tencent",
    }
    for source_id, publisher in expected.items():
        source = by_id[source_id]
        assert source["publisher"] == publisher
        host = urlsplit(str(source["url"])).hostname
        assert str(source["url"]).startswith("https://")
        assert host in allowed, host


def test_volcengine_source_migrates_to_its_final_page_without_undoing_an_admin_fix():
    final_url = "https://docs.volcengine.com/docs/ark/model-release-announcement?lang=zh"
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    repository = KnowledgeRepository(SEED_PATH)
    with Session(engine) as session:
        repository.seed_catalog(session)
        row = session.get(SourceRecord, "s-volcengine-ark-model-releases")
        assert row is not None and row.url == final_url

        # Simulate the row seeded at the old redirecting URL, then fixed by an admin.
        row.url = "https://www.volcengine.com/docs/82379/1159178"
        row.fetch_url = final_url
        row.fetch_enabled = True
        row.last_probe_status = "passed"
        session.commit()
        repository.seed_catalog(session)
        session.refresh(row)
        assert row.url == final_url
        assert row.fetch_enabled is True
        assert row.last_probe_status == "passed"

        # Without the admin fix the old URL is corrected and collection waits for a probe.
        row.url = "https://www.volcengine.com/docs/82379/1159178"
        row.fetch_url = None
        session.commit()
        repository.seed_catalog(session)
        session.refresh(row)
        assert row.url == final_url
        assert row.fetch_enabled is False
        assert row.last_probe_status is None


def test_shell_and_oversized_model_lists_move_to_readable_official_pages():
    """ERNIE's site is a script shell and the Hy4 API page is over the size limit."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    repository = KnowledgeRepository(SEED_PATH)
    ernie = "https://cloud.baidu.com/doc/qianfan-docs/s/7m95lyy43"
    tokenhub = "https://cloud.tencent.com/document/product/1823/130051"
    with Session(engine) as session:
        repository.seed_catalog(session)
        row = session.get(SourceRecord, "s-ernie-models")
        assert row.url == ernie
        # The oversized Hy4 API page leaves collection; the TokenHub list, already
        # registered from its evidence, is the row that collects Hy4 limits.
        api = session.get(SourceRecord, "s-hunyuan-hy4-api")
        assert api.active is False and api.fetch_enabled is False
        owner = session.scalar(select(SourceRecord).where(SourceRecord.url == tokenhub))
        assert owner is not None and owner.active is True
        hunyuan = session.get(SourceRecord, "s-tencent-hunyuan-models")
        assert hunyuan is None or not hunyuan.active or hunyuan.url == tokenhub

        # A database seeded before the move keeps the old ERNIE address and probe.
        row.url = "https://ernie.baidu.com"
        row.last_probe_status = "failed"
        session.commit()
        repository.seed_catalog(session)
        session.refresh(row)
        assert row.url == ernie
        assert row.fetch_enabled is False and row.last_probe_status is None
        assert "cloud.baidu.com" in _render_allowed_hosts()


def test_claude_spec_page_that_redirects_to_the_deprecations_list_stops_collecting():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    repository = KnowledgeRepository(SEED_PATH)
    with Session(engine) as session:
        repository.seed_catalog(session)
        row = session.get(SourceRecord, "s-specs-e-claude-45")
        assert row is not None
        assert row.active is False and row.fetch_enabled is False

        # An administrator who points it at another page keeps it.
        row.active = True
        row.fetch_url = "https://platform.claude.com/docs/en/models/overview.md"
        session.commit()
        repository.seed_catalog(session)
        session.refresh(row)
        assert row.active is True


def test_section_anchor_evidence_on_collected_pages_stays_out_of_collection():
    """Anchors on pages another source already collects are evidence, not collectors."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    repository = KnowledgeRepository(SEED_PATH)
    anchors = {
        "s-gemini-31-flash-tts-launch-20260415": "s-google-gemini-api-changelog",
        "s-gemini-31-flash-live-launch-20260326": "s-google-gemini-api-changelog",
        "s-gemini-38-flash-lite-tts-replaces-31-20260922": "s-google-gemini-api-changelog",
        "s-tokenhub-hy4-preview-offline-20261211": "s-tencent-hunyuan-models",
    }
    with Session(engine) as session:
        repository.seed_catalog(session)
        for anchor_id, collector_id in anchors.items():
            anchor = session.get(SourceRecord, anchor_id)
            assert anchor is not None
            assert anchor.active is False and anchor.fetch_enabled is False
            assert session.get(SourceRecord, collector_id).active is True


def _render_allowed_hosts() -> list[str]:
    import yaml

    blueprint = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "render.yaml").read_text(encoding="utf-8")
    )
    return next(
        item["value"]
        for group in blueprint["envVarGroups"]
        for item in group["envVars"]
        if item["key"] == "AI_RADAR_FETCH_ALLOWED_HOSTS"
    ).split(",")


def test_withdrawn_gemini_conflict_rows_leave_a_seeded_database():
    from app.database import KnowledgeTimelineRecord

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    repository = KnowledgeRepository(SEED_PATH)
    key = ("t-history-discrepancy-gemini-31-flash-tts", "e-gemini-31-flash-tts")
    payload = {"id": key[0], "date": "2026-02-26", "kind": "update", "confidence": "conflict"}
    with Session(engine) as session:
        repository.seed_catalog(session)
        assert session.get(KnowledgeTimelineRecord, key) is None
        # As written by an earlier release (catalog-owned, with its seed hash).
        session.add(
            KnowledgeTimelineRecord(
                id=key[0],
                entity_id=key[1],
                event_date="2026-02-26",
                payload_json=repository._catalog_seed_payload(None, payload, None),
                updated_at=datetime.now(UTC),
            )
        )
        session.commit()
        repository.seed_catalog(session)
        assert session.get(KnowledgeTimelineRecord, key) is None

        # An administrator's own edit of the row is kept.
        session.add(
            KnowledgeTimelineRecord(
                id=key[0],
                entity_id=key[1],
                event_date="2026-02-26",
                payload_json=json.dumps(payload),
                updated_at=datetime.now(UTC),
            )
        )
        session.commit()
        repository.seed_catalog(session)
        assert session.get(KnowledgeTimelineRecord, key) is not None
