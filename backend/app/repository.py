from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from .catalog_changes import catalog_changes
from .change_classification import change_kind_for_predicate, claim_change_detail
from .database import (
    EntityAliasRecord,
    KnowledgeEntityRecord,
    KnowledgeRelationRecord,
    KnowledgeTimelineRecord,
    PublicationRecordRow,
    ReviewJobRecord,
    SourceRecord,
)
from .entity_aliases import (
    EntityAliasDefinition,
    apply_entity_aliases,
    load_entity_alias_catalog,
    normalize_entity_alias,
)
from .ingestion import DELETED_SOURCE_IDS
from .quality import resolve_claim_entity_reference
from .reviewed_claims import apply_reviewed_claims
from .schemas import (
    ChangeEvent,
    Claim,
    Entity,
    Evidence,
    GraphEdge,
    GraphNode,
    KnowledgeSnapshot,
    LocalizedText,
    PublicationRecord,
    RelationKind,
    ReviewCandidate,
    ReviewQueueItem,
    TimelineEntry,
)

OPEN_REVIEW_STATUSES = {"pending", "needs-more-evidence"}
logger = logging.getLogger(__name__)

# A validity date on a static capability or price does not make it a change.
# Only predicates that state an event or an availability transition enter the feed.
RELATION_PREDICATES: dict[str, RelationKind] = {
    "developed-by": "developed-by",
    "developed by": "developed-by",
    "由其开发": "developed-by",
    "开发方": "developed-by",
    "based-on": "based-on",
    "based on": "based-on",
    "基于": "based-on",
    "competes-with": "competes-with",
    "competes with": "competes-with",
    "竞争": "competes-with",
    "benchmarked-on": "benchmarked-on",
    "benchmarked on": "benchmarked-on",
    "评测于": "benchmarked-on",
    "uses": "uses",
    "use": "uses",
    "使用": "uses",
    "采用": "uses",
    "cited-by": "cited-by",
    "cited by": "cited-by",
    "被引用": "cited-by",
    "part-of": "part-of",
    "part of": "part-of",
    "属于": "part-of",
    "successor-of": "successor-of",
    "successor of": "successor-of",
    "继任": "successor-of",
    "integrates-with": "integrates-with",
    "integrates with": "integrates-with",
    "集成": "integrates-with",
    "兼容": "integrates-with",
}


def _reference_key(value: str | None) -> str:
    return " ".join((value or "").casefold().replace("_", " ").split())


# 这些条目来自随应用发布的官方目录。映射仅处理已经确认迁移或会因尾斜杠
# 规范化而被上游拦截的旧网址，不触碰管理员自行登记的信源。
CANONICAL_SOURCE_URL_MIGRATIONS = {
    "s-openai-about": "https://openai.com/our-structure/",
    "s-cursor-docs": "https://cursor.com/docs",
    "s-qwen-models": "https://raw.githubusercontent.com/QwenLM/Qwen3/main/README.md",
    "s-swebench": (
        "https://raw.githubusercontent.com/swe-bench/swe-bench.github.io/"
        "master/data/info_for_leaderboard.json"
    ),
    # ai.google.dev/gemini-api/docs/changelog now answers 301 to AI Studio, which
    # serves the same official changelog as Markdown (checked 2026-11-27).
    "s-google-gemini-api-changelog": "https://aistudio.google.com/docs/changelog",
    # Seeded on 2026-11-25 at a URL that redirects off the allow-listed host.
    "s-volcengine-ark-model-releases": (
        "https://docs.volcengine.com/docs/ark/model-release-announcement?lang=zh"
    ),
    # docs.x.ai now answers 301 to docs.grok.com, off the allow-list (checked 2026-12-02).
    "s-grok-release-notes": "https://docs.grok.com/developers/release-notes",
    # Every ernie.baidu.com path now serves the same 1,376-character script shell. The
    # Qianfan model list names each ERNIE model with its context and output limits
    # (checked 2026-12-11; the page says it was updated 2026-12-09).
    "s-ernie-models": "https://cloud.baidu.com/doc/qianfan-docs/s/7m95lyy43",
    # The Hy4 API page is about 6 MB, over AI_RADAR_FETCH_MAX_BYTES. The TokenHub model
    # list (19,718 readable characters) gives hy4, hy4-flash and hy3 limits and notes
    # that hy4-preview went offline on 2026-12-07 (checked 2026-12-11).
    "s-tencent-hunyuan-models": "https://cloud.tencent.com/document/product/1823/130051",
}

# Catalog timeline rows withdrawn from the shipped catalog. A database seeded
# earlier still holds them; they are removed unless an administrator edited them.
WITHDRAWN_CATALOG_TIMELINE = (
    # Replaced on 2026-12-11 by one verified release per preview: the changelog
    # date is the release date, the deprecations-table date is kept as a note.
    ("t-history-discrepancy-gemini-31-flash-live", "e-gemini-31-flash-live"),
    ("t-history-discrepancy-gemini-31-flash-tts", "e-gemini-31-flash-tts"),
)

# Collection entries that now only redirect to a page another source already
# collects. The rows stay for history; they are taken off collection unless an
# administrator has since pointed them somewhere else.
RETIRED_COLLECTION_SOURCES = {
    # Answers 200 only after redirecting to the Claude deprecations list, which
    # s-claude-lifecycle-20261001 already cites (checked 2026-12-11).
    "s-specs-e-claude-45": "https://platform.claude.com/docs/en/models/sonnet-4-5/overview.md",
    # About 6 MB, over AI_RADAR_FETCH_MAX_BYTES, so every fetch fails. The TokenHub
    # model list carries the same Hy4 limits (checked 2026-12-11).
    "s-hunyuan-hy4-api": "https://cloud.tencent.com/document/product/1823/132252",
    # Section anchors on pages that s-google-gemini-api-changelog and
    # s-tencent-hunyuan-models already collect. They stay as cited evidence only;
    # collecting them would fetch the same page twice (checked 2026-12-12).
    "s-gemini-31-flash-tts-launch-20260415": (
        "https://aistudio.google.com/docs/changelog.md#04-15-2026"
    ),
    "s-gemini-31-flash-live-launch-20260326": (
        "https://aistudio.google.com/docs/changelog.md#03-26-2026"
    ),
    "s-gemini-38-flash-lite-tts-replaces-31-20260922": (
        "https://aistudio.google.com/docs/changelog.md#09-22-2026"
    ),
    "s-tokenhub-hy4-preview-offline-20261211": (
        "https://cloud.tencent.com/document/product/1823/130051#hy4-preview"
    ),
}

MACHINE_SOURCE_CATALOG = (
    {
        "id": "s-moonshot-research-index",
        "url": "https://www.moonshot.ai/",
        "title": "Moonshot AI 官方研究目录",
        "publisher": "Moonshot AI",
        "fetch_interval_minutes": 240,
    },
    {
        "id": "s-openai-api-changelog",
        "url": "https://developers.openai.com/api/docs/changelog.md",
        "title": "OpenAI API 更新日志",
        "publisher": "OpenAI",
        "fetch_interval_minutes": 120,
    },
    {
        "id": "s-openai-models",
        "url": "https://developers.openai.com/api/docs/models.md",
        "title": "OpenAI 模型目录",
        "publisher": "OpenAI",
        "fetch_interval_minutes": 240,
    },
    {
        "id": "s-openai-deprecations",
        "url": "https://developers.openai.com/api/docs/deprecations.md",
        "title": "OpenAI 弃用与下线记录",
        "publisher": "OpenAI",
        "fetch_interval_minutes": 1440,
    },
    {
        "id": "s-google-gemini-api-changelog",
        "url": "https://aistudio.google.com/docs/changelog",
        "title": "Gemini API 官方更新日志",
        "publisher": "Google",
        "fetch_interval_minutes": 240,
    },
    {
        "id": "s-anthropic-api-release-notes",
        "url": "https://platform.claude.com/docs/en/release-notes/overview.md",
        "title": "Anthropic Claude API 更新日志",
        "publisher": "Anthropic",
        "fetch_interval_minutes": 240,
    },
    {
        "id": "s-alibaba-bailian-model-updates",
        "url": "https://www.alibabacloud.com/help/zh/model-studio/newly-released-models",
        "title": "阿里云百炼模型上架与更新",
        "publisher": "阿里云",
        "fetch_interval_minutes": 1440,
    },
    {
        "id": "s-qoder-ide-changelog",
        "url": "https://changelog.qoder.com/zh/ide",
        "title": "Qoder IDE 官方更新日志",
        "publisher": "Qoder",
        "fetch_interval_minutes": 1440,
    },
    # Official dated changelogs for vendors with no collected source, checked on
    # 2026-11-25 to return dated text through the site's own text extraction.
    {
        # Live catalogs already register this page as reviewed evidence under this id.
        "id": "s-deepseek-history-reviewed",
        "url": "https://api-docs.deepseek.com/updates",
        "title": "DeepSeek API 更新日志",
        "publisher": "DeepSeek",
        "fetch_interval_minutes": 240,
    },
    {
        "id": "s-kimi-platform-changelog",
        "url": "https://platform.kimi.com/docs/changelog/index.md",
        "title": "Kimi 开放平台更新日志",
        "publisher": "Moonshot AI",
        "fetch_interval_minutes": 240,
    },
    {
        "id": "s-zhipu-new-releases",
        "url": "https://docs.bigmodel.cn/cn/update/new-releases.md",
        "title": "智谱开放平台新品发布",
        "publisher": "Zhipu AI",
        "fetch_interval_minutes": 240,
    },
    {
        "id": "s-minimax-model-release-notes",
        "url": "https://platform.minimax.io/docs/release-notes/models.md",
        "title": "MiniMax 模型发布说明",
        "publisher": "MiniMax",
        "fetch_interval_minutes": 240,
    },
    {
        "id": "s-grok-release-notes",
        "url": "https://docs.grok.com/developers/release-notes",
        "title": "xAI 开发者发布说明",
        "publisher": "SpaceXAI",
        "fetch_interval_minutes": 240,
    },
    {
        "id": "s-volcengine-ark-model-releases",
        # www.volcengine.com redirects twice to this page on docs.volcengine.com.
        "url": "https://docs.volcengine.com/docs/ark/model-release-announcement?lang=zh",
        "title": "火山方舟模型发布公告",
        "publisher": "ByteDance Seed",
        "fetch_interval_minutes": 1440,
    },
    # Release notes for a vendor with models in the catalog and no source, and
    # current model lists that state ids, limits and prices beside each model.
    # Each was checked on 2026-12-02 to return the current models as text.
    {
        "id": "s-mistral-release-notes",
        "url": "https://docs.mistral.ai/resources/release-notes",
        "title": "Mistral AI 发布说明",
        "publisher": "Mistral AI",
        "fetch_interval_minutes": 240,
    },
    {
        "id": "s-ernie-models",
        # ernie.baidu.com only serves a script shell; see CANONICAL_SOURCE_URL_MIGRATIONS.
        "url": "https://cloud.baidu.com/doc/qianfan-docs/s/7m95lyy43",
        "title": "百度文心模型列表",
        "publisher": "Baidu",
        "fetch_interval_minutes": 1440,
    },
    {
        "id": "s-anthropic-models-overview",
        "url": "https://platform.claude.com/docs/en/models/overview.md",
        "title": "Anthropic Claude 模型总览",
        "publisher": "Anthropic",
        "fetch_interval_minutes": 1440,
    },
    {
        "id": "s-google-gemini-models",
        "url": "https://aistudio.google.com/docs/models.md",
        "title": "Gemini API 模型列表",
        "publisher": "Google",
        "fetch_interval_minutes": 1440,
    },
    {
        "id": "s-zhipu-model-overview",
        "url": "https://docs.bigmodel.cn/cn/guide/start/model-overview.md",
        "title": "智谱开放平台模型概览",
        "publisher": "Zhipu AI",
        "fetch_interval_minutes": 1440,
    },
    {
        "id": "s-minimax-models-intro",
        "url": "https://platform.minimax.io/docs/guides/models-intro.md",
        "title": "MiniMax 模型介绍",
        "publisher": "MiniMax",
        "fetch_interval_minutes": 1440,
    },
    {
        "id": "s-grok-models",
        "url": "https://docs.grok.com/developers/models",
        "title": "xAI 模型与价格",
        "publisher": "SpaceXAI",
        "fetch_interval_minutes": 1440,
    },
    {
        # TokenHub model list: hy4, hy4-flash and hy3 with context and output limits
        # (checked 2026-12-11). hunyuan.tencent.com only serves a script shell and the
        # Hy4 API page is over the fetch size limit.
        "id": "s-tencent-hunyuan-models",
        "url": "https://cloud.tencent.com/document/product/1823/130051",
        "title": "腾讯混元语言模型列表",
        "publisher": "Tencent",
        "fetch_interval_minutes": 1440,
    },
)


def _parse_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _fact_date(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        try:
            return datetime.fromisoformat(value).date().isoformat()
        except ValueError:
            return None


_CHANGE_TIMELINE_KIND = {"new": "release", "deprecated": "deprecation"}


def project_claim_timeline(snapshot: KnowledgeSnapshot) -> None:
    """Show approved dated facts on the version and family timelines.

    /updates already lists them (change-claim-*); without this the entity pages
    showed an empty timeline for models added from review. An entry with the same
    date on the same version is kept as is, so curated history is never doubled.
    """
    entities = {entity.id: entity for entity in snapshot.entities}
    for change in snapshot.changes:
        entity = entities.get(change.entity_id)
        if not change.id.startswith("change-claim-") or entity is None:
            continue
        owners = [entity.id] + ([entity.family_id] if entity.family_id else [])
        for owner in owners:
            entries = snapshot.timeline.setdefault(owner, [])
            if any(
                item.date == change.date and (item.release_entity_id or owner) == entity.id
                for item in entries
            ):
                continue
            entries.append(
                TimelineEntry(
                    id=f"t-{change.id}",
                    date=change.date,
                    date_kind="release" if change.kind == "new" else "announcement",
                    release_entity_id=entity.id if owner != entity.id else None,
                    change_kind=change.kind,
                    detail=change.detail,
                    title=change.summary,
                    summary=change.summary,
                    kind=_CHANGE_TIMELINE_KIND.get(change.kind, "update"),
                    source_ids=list(change.source_ids or []),
                    confidence="verified",
                )
            )


def _traceable_evidence(evidence: Evidence) -> bool:
    try:
        url = urlparse(evidence.url)
        return bool(
            evidence.id
            and evidence.source_excerpt
            and evidence.source_excerpt.strip()
            and url.scheme == "https"
            and url.hostname
        )
    except ValueError:
        return False


class KnowledgeRepository:
    def __init__(
        self,
        seed_snapshot_path: Path,
        data_mode: Literal["demo", "live"] = "demo",
    ):
        self.seed_snapshot_path = seed_snapshot_path
        self.alias_catalog_path = seed_snapshot_path.with_name("entity_aliases_v1.json")
        self.data_mode = data_mode
        self._seed: KnowledgeSnapshot | None = None
        self.alias_catalog_version: str | None = None
        self.alias_catalog_sha256: str | None = None
        self._alias_definitions: tuple[EntityAliasDefinition, ...] = ()
        self._frontier_entity_ids: set[str] = set()
        self._frontier_timeline_keys: set[tuple[str, str]] = set()
        self._frontier_relation_ids: set[str] = set()
        self._baseline_timeline: dict[tuple[str, str], dict] = {}
        self._legacy_timeline_fingerprints: dict[tuple[str, str], set[str]] = {}
        self._baseline_relations: dict[str, dict] = {}

    def load_seed(self) -> KnowledgeSnapshot:
        if self._seed is None:
            payload = json.loads(self.seed_snapshot_path.read_text(encoding="utf-8"))
            extension_path = self.seed_snapshot_path.with_name("catalog_extension.json")
            if extension_path.exists():
                extension = json.loads(extension_path.read_text(encoding="utf-8"))
                if verified_at := extension.get("meta", {}).get("verifiedAt"):
                    payload["meta"]["retrievedAt"] = f"{verified_at}T00:00:00Z"
                for key in ("entities", "evidence", "claims"):
                    existing_ids = {item["id"] for item in payload.get(key, [])}
                    payload.setdefault(key, []).extend(
                        item for item in extension.get(key, []) if item["id"] not in existing_ids
                    )
                known_edge_ids = {item["id"] for item in payload["graph"].get("edges", [])}
                payload["graph"].setdefault("edges", []).extend(
                    item
                    for item in extension.get("relations", [])
                    if item["id"] not in known_edge_ids
                )
                known_node_entity_ids = {
                    item["entityId"] for item in payload["graph"].get("nodes", [])
                }
                payload["graph"].setdefault("nodes", []).extend(
                    {
                        "id": f"node-{entity['id']}",
                        "entityId": entity["id"],
                        "type": entity["type"],
                        "importance": 0.82,
                    }
                    for entity in extension.get("entities", [])
                    if entity["id"] not in known_node_entity_ids
                )
                for entity_id, entries in extension.get("timeline", {}).items():
                    known_entry_ids = {
                        item["id"] for item in payload.setdefault("timeline", {}).get(entity_id, [])
                    }
                    payload["timeline"].setdefault(entity_id, []).extend(
                        item for item in entries if item["id"] not in known_entry_ids
                    )
            frontier_path = self.seed_snapshot_path.with_name("frontier_catalog_v1.json")
            if frontier_path.exists():
                frontier = json.loads(frontier_path.read_text(encoding="utf-8"))
                if catalog_date := max(
                    payload["meta"].get("retrievedAt", "")[:10],
                    frontier.get("meta", {}).get("updatedAt", ""),
                    frontier.get("meta", {}).get("verifiedAt", ""),
                    frontier.get("meta", {}).get("changeEventsVerifiedAt", ""),
                ):
                    payload["meta"]["retrievedAt"] = f"{catalog_date}T00:00:00Z"
                self._baseline_timeline = {
                    (entry["id"], entity_id): TimelineEntry.model_validate(entry).model_dump(
                        mode="json", by_alias=True
                    )
                    for entity_id, entries in payload.get("timeline", {}).items()
                    for entry in entries
                }
                self._baseline_relations = {
                    entry["id"]: GraphEdge.model_validate(entry).model_dump(
                        mode="json", by_alias=True
                    )
                    for entry in payload["graph"].get("edges", [])
                }
                self._frontier_timeline_keys = {
                    (entry["id"], entity_id)
                    for entity_id, entries in frontier.get("timeline", {}).items()
                    for entry in entries
                }
                legacy_path = self.seed_snapshot_path.with_name(
                    "catalog_legacy_fingerprints.v1.json"
                )
                if legacy_path.exists():
                    legacy = json.loads(legacy_path.read_text(encoding="utf-8"))
                    for entry in legacy.get("timeline", []):
                        self._legacy_timeline_fingerprints.setdefault(
                            (entry["id"], entry["entityId"]), set()
                        ).add(entry["sha256"])
                self._frontier_relation_ids = {
                    entry["id"] for entry in frontier.get("relations", [])
                }
                superseded_changes = set(frontier.get("supersededChangeIds", []))
                payload["changes"] = [
                    entry
                    for entry in payload.get("changes", [])
                    if entry["id"] not in superseded_changes
                ]
                self._frontier_entity_ids = {item["id"] for item in frontier.get("entities", [])}

                def merge_dict(base: dict, overlay: dict) -> dict:
                    merged = dict(base)
                    for key, value in overlay.items():
                        if isinstance(value, dict) and isinstance(merged.get(key), dict):
                            merged[key] = merge_dict(merged[key], value)
                        else:
                            merged[key] = value
                    return merged

                for key in ("entities", "evidence", "claims"):
                    items = payload.setdefault(key, [])
                    positions = {item["id"]: index for index, item in enumerate(items)}
                    for item in frontier.get(key, []):
                        index = positions.get(item["id"])
                        if index is None:
                            positions[item["id"]] = len(items)
                            items.append(item)
                        else:
                            items[index] = merge_dict(items[index], item)

                edges = payload["graph"].setdefault("edges", [])
                edge_positions = {item["id"]: index for index, item in enumerate(edges)}
                for item in frontier.get("relations", []):
                    index = edge_positions.get(item["id"])
                    if index is None:
                        edge_positions[item["id"]] = len(edges)
                        edges.append(item)
                    else:
                        edges[index] = merge_dict(edges[index], item)

                known_node_entity_ids = {
                    item["entityId"] for item in payload["graph"].setdefault("nodes", [])
                }
                payload["graph"]["nodes"].extend(
                    {
                        "id": f"node-{entity['id']}",
                        "entityId": entity["id"],
                        "type": entity.get("type", "model"),
                        "importance": 0.9,
                    }
                    for entity in frontier.get("entities", [])
                    if entity["id"] not in known_node_entity_ids
                )

                for entity_id, entries in frontier.get("timeline", {}).items():
                    timeline = payload.setdefault("timeline", {}).setdefault(entity_id, [])
                    positions = {item["id"]: index for index, item in enumerate(timeline)}
                    for item in entries:
                        index = positions.get(item["id"])
                        if index is None:
                            positions[item["id"]] = len(timeline)
                            timeline.append(item)
                        else:
                            timeline[index] = merge_dict(timeline[index], item)
            # Editorial navigation prompts are not popularity statistics or user answers.
            prompt_path = Path(__file__).resolve().parents[2] / "product/research-prompts.v1.json"
            if prompt_path.exists():
                payload["researchQuestions"] = json.loads(prompt_path.read_text(encoding="utf-8"))
            self._seed = KnowledgeSnapshot.model_validate(payload)
            changes = {change.id: change for change in self._seed.changes}
            changes.update({change.id: change for change in catalog_changes(self._seed)})
            self._seed.changes = sorted(
                changes.values(), key=lambda change: (change.date, change.id), reverse=True
            )
            if self.alias_catalog_path.exists():
                (
                    self.alias_catalog_version,
                    self._alias_definitions,
                    self.alias_catalog_sha256,
                ) = load_entity_alias_catalog(self.alias_catalog_path)
                apply_entity_aliases(self._seed.entities, self._alias_definitions)
        return self._seed.model_copy(deep=True)

    def seed_catalog(self, session: Session) -> None:
        seed = self.load_seed()
        now = datetime.now(UTC)
        known_entity_ids = set(session.scalars(select(KnowledgeEntityRecord.id)).all())
        families = [entity for entity in seed.entities if entity.family_id is None]
        versions = [entity for entity in seed.entities if entity.family_id is not None]
        for entity in [*families, *versions]:
            if entity.id not in known_entity_ids:
                session.add(self._entity_record(entity, now))
        session.flush()

        known_source_ids = set(session.scalars(select(SourceRecord.id)).all())
        known_source_urls = set(session.scalars(select(SourceRecord.url)).all())
        # Stable collector IDs win URL deduplication; adding a public evidence
        # fragment must not remove a scheduled collector on a fresh database.
        # Deleted sources must not be re-registered from the shipped seed.
        known_source_ids |= set(DELETED_SOURCE_IDS)
        for machine_source in MACHINE_SOURCE_CATALOG:
            normalized_url = str(machine_source["url"]).rstrip("/")
            source_id = str(machine_source["id"])
            if source_id in known_source_ids or normalized_url in known_source_urls:
                continue
            session.add(
                SourceRecord(
                    id=source_id,
                    url=normalized_url,
                    title=str(machine_source["title"]),
                    publisher=str(machine_source["publisher"]),
                    active=True,
                    fetch_enabled=False,
                    fetch_interval_minutes=int(machine_source["fetch_interval_minutes"]),
                    next_fetch_at=None,
                    created_at=now,
                )
            )
            known_source_ids.add(source_id)
            known_source_urls.add(normalized_url)

        for evidence in seed.evidence:
            normalized_url = evidence.url.rstrip("/")
            if evidence.id in known_source_ids or normalized_url in known_source_urls:
                continue
            session.add(
                SourceRecord(
                    id=evidence.id,
                    url=normalized_url,
                    title=evidence.title.zh,
                    publisher=evidence.publisher,
                    active=True,
                    fetch_enabled=False,
                    fetch_interval_minutes=240,
                    next_fetch_at=None,
                    created_at=now,
                )
            )
            known_source_ids.add(evidence.id)
            known_source_urls.add(normalized_url)

        for source_id, canonical_url in CANONICAL_SOURCE_URL_MIGRATIONS.items():
            row = session.get(SourceRecord, source_id)
            if row is None or row.url == canonical_url:
                continue
            owner = session.scalar(
                select(SourceRecord).where(
                    SourceRecord.url == canonical_url, SourceRecord.id != source_id
                )
            )
            if owner is not None:
                # The page already has its own row (URLs are unique). That row
                # becomes the collector and this one leaves collection.
                if not row.fetch_url:
                    self._retire_collection(row)
                continue
            # An administrator who already pointed collection at the canonical page
            # keeps the probe and schedule; only the evidence URL is corrected.
            if row.fetch_url and row.fetch_url.rstrip("/") == canonical_url.rstrip("/"):
                row.url = canonical_url
                continue
            row.url = canonical_url
            row.fetch_enabled = False
            row.next_fetch_at = None
            row.last_probe_at = None
            row.last_probe_status = None
            row.last_probe_error = None
            row.last_probe_content_type = None
            row.last_probe_readable_characters = None

        for source_id, retired_url in RETIRED_COLLECTION_SOURCES.items():
            row = session.get(SourceRecord, source_id)
            if row is not None and row.url == retired_url and not row.fetch_url:
                self._retire_collection(row)

        # Retain the original source row for audit history, but never schedule
        # collection from the withdrawn demo homepage. Administrator edits win.
        placeholder = session.get(SourceRecord, "s-openai-gpt5")
        if (
            placeholder is not None
            and placeholder.url.rstrip("/") == "https://openai.com"
            and placeholder.title == "OpenAI 发布 GPT-5（演示）"
        ):
            placeholder.title = "已撤回的 GPT-5 演示占位来源"
            placeholder.active = False
            placeholder.fetch_enabled = False
            placeholder.next_fetch_at = None

        # The old LangGraph site is a migration page. Keep its row as history;
        # the canonical overview is independently seeded under its reviewed ID.
        legacy_langgraph = session.get(SourceRecord, "s-langgraph-overview")
        if (
            legacy_langgraph is not None
            and legacy_langgraph.url == "https://langchain-ai.github.io/langgraph/index.html"
            and legacy_langgraph.title == "LangGraph 官方概览"
        ):
            legacy_langgraph.active = False
            legacy_langgraph.fetch_enabled = False
            legacy_langgraph.next_fetch_at = None

        # These are narrow, one-way migrations for locally seeded records. They
        # never overwrite administrator-maintained fields or aliases.
        legacy_origins = {("美国", "United States"), ("中国", "China")}
        for entity in seed.entities:
            row = session.get(KnowledgeEntityRecord, entity.id)
            if row is None:
                continue
            stored = Entity.model_validate_json(row.payload_json)
            changed = False
            stored_origin = stored.origin
            if (
                entity.origin is not None
                and stored_origin is not None
                and (stored_origin.zh, stored_origin.en) in legacy_origins
            ):
                stored.origin = entity.origin
                changed = True
            aliases = {
                normalize_entity_alias(value): value
                for value in stored.aliases or []
                if value.strip()
            }
            for value in entity.aliases or []:
                aliases.setdefault(normalize_entity_alias(value), value)
            merged_aliases = list(aliases.values()) or None
            if stored.aliases != merged_aliases:
                stored.aliases = merged_aliases
                changed = True
            # Curated frontier records are versioned official-source overlays. Apply a
            # newer overlay to an older local seed record, while preserving records that
            # an administrator has already advanced beyond the bundled catalog date.
            if (
                entity.id in self._frontier_entity_ids
                and stored.last_updated_at <= entity.last_updated_at
                and (
                    stored.last_updated_at < entity.last_updated_at
                    or stored.release != entity.release
                    or stored.specs != entity.specs
                    or stored.capabilities != entity.capabilities
                    or stored.metrics != entity.metrics
                    or stored.knowledge != entity.knowledge
                    or stored.latest_version != entity.latest_version
                    or stored.status != entity.status
                )
            ):
                stored.name = entity.name
                stored.summary = entity.summary
                stored.vendor = entity.vendor
                stored.origin = entity.origin
                stored.status = entity.status
                stored.tags = entity.tags
                stored.latest_version = entity.latest_version
                stored.first_released_at = entity.first_released_at
                stored.last_updated_at = entity.last_updated_at
                stored.aliases = entity.aliases
                stored.release = entity.release
                stored.specs = entity.specs
                stored.capabilities = entity.capabilities
                stored.metrics = entity.metrics
                stored.knowledge = entity.knowledge
                row.entity_type = entity.type
                row.slug = entity.slug
                row.family_id = entity.family_id
                changed = True
            if changed:
                row.payload_json = stored.model_dump_json(by_alias=True)
                row.updated_at = now
            self._sync_entity_aliases(session, stored)

        known_timeline_ids = set(
            session.execute(
                select(KnowledgeTimelineRecord.id, KnowledgeTimelineRecord.entity_id)
            ).all()
        )
        for entity_id, entries in seed.timeline.items():
            for entry in entries:
                key = (entry.id, entity_id)
                row = (
                    session.get(KnowledgeTimelineRecord, key) if key in known_timeline_ids else None
                )
                payload = entry.model_dump(mode="json", by_alias=True)
                if key in self._frontier_timeline_keys:
                    # Catalog ownership is tracked separately from event dates. A
                    # corrected release date can move backward. Admin upserts remove
                    # this marker, and changed admin payloads must remain untouched.
                    serialized = self._catalog_seed_payload(
                        row,
                        payload,
                        self._baseline_timeline.get(key),
                        self._legacy_timeline_fingerprints.get(key, set()),
                    )
                else:
                    serialized = entry.model_dump_json(by_alias=True) if row is None else None
                if row is None:
                    session.add(
                        KnowledgeTimelineRecord(
                            id=entry.id,
                            entity_id=entity_id,
                            event_date=entry.date,
                            payload_json=serialized,
                            updated_at=now,
                        )
                    )
                elif serialized is not None and row.payload_json != serialized:
                    row.event_date = entry.date
                    row.payload_json = serialized
                    row.updated_at = now

        for key in WITHDRAWN_CATALOG_TIMELINE:
            row = session.get(KnowledgeTimelineRecord, key)
            if row is not None and self._catalog_owned(row.payload_json):
                session.delete(row)

        known_relation_ids = set(session.scalars(select(KnowledgeRelationRecord.id)).all())
        for edge in seed.graph.edges:
            row = (
                session.get(KnowledgeRelationRecord, edge.id)
                if edge.id in known_relation_ids
                else None
            )
            payload = edge.model_dump(mode="json", by_alias=True)
            if edge.id in self._frontier_relation_ids:
                serialized = self._catalog_seed_payload(
                    row, payload, self._baseline_relations.get(edge.id)
                )
            else:
                serialized = edge.model_dump_json(by_alias=True) if row is None else None
            if row is None:
                session.add(
                    KnowledgeRelationRecord(
                        id=edge.id,
                        from_id=edge.from_id,
                        to_id=edge.to_id,
                        kind=edge.kind,
                        payload_json=serialized,
                        updated_at=now,
                    )
                )
            elif serialized is not None and row.payload_json != serialized:
                row.from_id, row.to_id, row.kind = edge.from_id, edge.to_id, edge.kind
                row.payload_json = serialized
                row.updated_at = now
        session.commit()

    @staticmethod
    def _catalog_owned(payload_json: str) -> bool:
        stored = json.loads(payload_json)
        previous_hash = stored.pop("_catalogSeedHash", None)
        digest = hashlib.sha256(
            json.dumps(stored, sort_keys=True, ensure_ascii=False).encode()
        ).hexdigest()
        return previous_hash is not None and previous_hash == digest

    @staticmethod
    def _retire_collection(row: SourceRecord) -> None:
        row.active = False
        row.fetch_enabled = False
        row.next_fetch_at = None

    @staticmethod
    def _catalog_seed_payload(
        row,
        payload: dict,
        baseline: dict | None,
        legacy_fingerprints: set[str] | None = None,
    ) -> str | None:
        def fingerprint(value: dict) -> str:
            return hashlib.sha256(
                json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
            ).hexdigest()

        def without_null_fields(value):
            # Older serializers omitted optional null fields. This is a format
            # difference, not evidence that an administrator changed the record.
            if isinstance(value, dict):
                return {
                    key: without_null_fields(item)
                    for key, item in value.items()
                    if item is not None
                }
            if isinstance(value, list):
                return [without_null_fields(item) for item in value]
            return value

        if row is not None:
            stored = json.loads(row.payload_json)
            previous_hash = stored.pop("_catalogSeedHash", None)
            catalog_owned = previous_hash is not None and previous_hash == fingerprint(stored)
            historical_seed_match = not {"dateKind", "releaseEntityId"}.intersection(
                stored
            ) and fingerprint(without_null_fields(stored)) in (legacy_fingerprints or set())
            baseline_match = baseline is not None and without_null_fields(
                stored
            ) == without_null_fields(baseline)
            payload_match = without_null_fields(stored) == without_null_fields(payload)
            # Pre-anchor release rows have no dateKind/releaseEntityId keys at
            # all. Upgrade only when every existing fact, source and date exactly
            # matches the reviewed release. Current admin writes serialize these
            # keys (including explicit null), so an intentionally unanchored
            # admin event is not silently promoted to a catalog release.
            legacy_release_match = (
                payload.get("kind") == "release"
                and not {"dateKind", "releaseEntityId"}.intersection(stored)
                and without_null_fields(stored)
                == without_null_fields(
                    {
                        key: value
                        for key, value in payload.items()
                        if key not in {"dateKind", "releaseEntityId"}
                    }
                )
            )
            if not (
                catalog_owned
                or historical_seed_match
                or baseline_match
                or payload_match
                or legacy_release_match
            ):
                return None
        return json.dumps({**payload, "_catalogSeedHash": fingerprint(payload)}, ensure_ascii=False)

    @staticmethod
    def _public_catalog_payload(payload_json: str) -> dict:
        payload = json.loads(payload_json)
        payload.pop("_catalogSeedHash", None)
        return payload

    @staticmethod
    def _entity_record(entity: Entity, updated_at: datetime) -> KnowledgeEntityRecord:
        return KnowledgeEntityRecord(
            id=entity.id,
            entity_type=entity.type,
            slug=entity.slug,
            family_id=entity.family_id,
            payload_json=entity.model_dump_json(by_alias=True),
            updated_at=updated_at,
        )

    def _sync_entity_aliases(self, session: Session, entity: Entity) -> None:
        session.execute(delete(EntityAliasRecord).where(EntityAliasRecord.entity_id == entity.id))
        catalog_types = {
            normalize_entity_alias(item.alias): item.alias_type
            for item in self._alias_definitions
            if item.entity_id == entity.id
        }
        seen: set[str] = set()
        for alias in entity.aliases or []:
            alias_key = normalize_entity_alias(alias)
            if not alias_key or alias_key in seen:
                continue
            seen.add(alias_key)
            session.add(
                EntityAliasRecord(
                    entity_id=entity.id,
                    alias_key=alias_key,
                    alias=alias.strip(),
                    alias_type=catalog_types.get(alias_key, "other"),
                )
            )

    def upsert_entity(self, session: Session, entity: Entity) -> Entity:
        if entity.family_id == entity.id:
            raise ValueError("An entity cannot be its own model family.")
        if entity.release and not entity.family_id:
            raise ValueError("Model release metadata requires a concrete model family release.")
        if entity.release and entity.type != "model":
            raise ValueError("Only model entities can declare release metadata.")
        if entity.family_id:
            if entity.type != "model":
                raise ValueError("Only model entities can belong to a model family.")
            if entity.latest_version:
                raise ValueError("Concrete model versions cannot declare latestVersion.")
            family_row = session.get(KnowledgeEntityRecord, entity.family_id)
            if family_row is None:
                raise ValueError(f"Unknown model family: {entity.family_id}")
            family = Entity.model_validate_json(family_row.payload_json)
            if family.type != "model" or family.family_id is not None:
                raise ValueError("familyId must reference a top-level model family.")
        elif entity.type != "model" and entity.latest_version:
            raise ValueError("Only model families can declare latestVersion.")

        now = datetime.now(UTC)
        row = session.get(
            KnowledgeEntityRecord, entity.id, with_for_update=True, populate_existing=True
        )
        if row is None:
            session.add(self._entity_record(entity, now))
        else:
            if "directory" not in entity.model_fields_set:
                previous = Entity.model_validate_json(row.payload_json)
                if previous.directory is not None:
                    from .entity_directory import check_fields

                    check_fields(entity, previous.directory)
                    entity.directory = previous.directory
            row.entity_type = entity.type
            row.slug = entity.slug
            row.family_id = entity.family_id
            row.payload_json = entity.model_dump_json(by_alias=True)
            row.updated_at = now
        session.flush()
        self._sync_entity_aliases(session, entity)
        session.flush()
        return entity

    def upsert_relation(self, session: Session, edge: GraphEdge) -> GraphEdge:
        if edge.from_id == edge.to_id:
            raise ValueError("A relation must connect two different entities.")
        if edge.confidence == "verified" and not edge.source_ids:
            raise ValueError("Verified relations must include at least one sourceId.")
        known_evidence = {item.id for item in self.public_snapshot(session).evidence}
        unknown_sources = sorted(set(edge.source_ids) - known_evidence)
        if unknown_sources:
            raise ValueError(f"Unknown relation sourceId(s): {', '.join(unknown_sources)}")
        missing = [
            entity_id
            for entity_id in (edge.from_id, edge.to_id)
            if session.get(KnowledgeEntityRecord, entity_id) is None
        ]
        if missing:
            raise ValueError(f"Unknown relation endpoint(s): {', '.join(missing)}")

        now = datetime.now(UTC)
        row = session.get(KnowledgeRelationRecord, edge.id)
        if row is None:
            row = KnowledgeRelationRecord(
                id=edge.id,
                from_id=edge.from_id,
                to_id=edge.to_id,
                kind=edge.kind,
                payload_json=edge.model_dump_json(by_alias=True),
                updated_at=now,
            )
            session.add(row)
        else:
            row.from_id = edge.from_id
            row.to_id = edge.to_id
            row.kind = edge.kind
            row.payload_json = edge.model_dump_json(by_alias=True)
            row.updated_at = now
        session.flush()
        return edge

    def relation_from_approved_claim(
        self,
        session: Session,
        row: ReviewJobRecord,
        snapshot: KnowledgeSnapshot | None = None,
    ) -> GraphEdge | None:
        claim = self.approved_claim(row)
        kind = RELATION_PREDICATES.get(_reference_key(claim.predicate))
        if not kind or not row.entity_id or not claim.object_or_value:
            return None
        snapshot = snapshot or self.public_snapshot(session)
        target_key = _reference_key(claim.object_or_value)
        targets = [
            entity
            for entity in snapshot.entities
            if target_key
            in {
                _reference_key(entity.id),
                _reference_key(entity.slug),
                _reference_key(entity.name.zh),
                _reference_key(entity.name.en),
                *(_reference_key(alias) for alias in entity.aliases or []),
            }
        ]
        if len(targets) != 1 or targets[0].id == row.entity_id:
            return None
        target_id = targets[0].id
        existing = next(
            (
                edge
                for edge in snapshot.graph.edges
                if edge.kind == kind
                and (
                    (edge.from_id == row.entity_id and edge.to_id == target_id)
                    or (
                        kind == "competes-with"
                        and edge.from_id == target_id
                        and edge.to_id == row.entity_id
                    )
                )
            ),
            None,
        )
        source_ids = list(dict.fromkeys(claim.source_ids))
        if existing:
            return existing.model_copy(
                update={
                    "confidence": "verified",
                    "source_ids": list(dict.fromkeys([*existing.source_ids, *source_ids])),
                }
            )
        from_id, to_id = row.entity_id, target_id
        if kind == "competes-with":
            from_id, to_id = sorted((from_id, to_id))
        digest = hashlib.sha256(f"{from_id}|{kind}|{to_id}".encode()).hexdigest()[:16]
        return GraphEdge(
            id=f"edge-reviewed-{digest}",
            from_id=from_id,
            to_id=to_id,
            kind=kind,
            confidence="verified",
            source_ids=source_ids,
            valid_from=claim.valid_from,
            valid_to=claim.valid_to,
        )

    def upsert_timeline(
        self,
        session: Session,
        entity_id: str,
        entry: TimelineEntry,
    ) -> TimelineEntry:
        if session.get(KnowledgeEntityRecord, entity_id) is None:
            raise ValueError(f"Unknown timeline entity: {entity_id}")
        if entry.confidence == "verified" and not entry.source_ids:
            raise ValueError("Verified timeline entries must include at least one sourceId.")
        known_evidence = {item.id for item in self.public_snapshot(session).evidence}
        unknown_sources = sorted(set(entry.source_ids) - known_evidence)
        if unknown_sources:
            raise ValueError(f"Unknown timeline sourceId(s): {', '.join(unknown_sources)}")

        now = datetime.now(UTC)
        row = session.get(KnowledgeTimelineRecord, (entry.id, entity_id))
        if row is None:
            row = KnowledgeTimelineRecord(
                id=entry.id,
                entity_id=entity_id,
                event_date=entry.date,
                payload_json=entry.model_dump_json(by_alias=True),
                updated_at=now,
            )
            session.add(row)
        else:
            row.entity_id = entity_id
            row.event_date = entry.date
            row.payload_json = entry.model_dump_json(by_alias=True)
            row.updated_at = now
        session.flush()
        return entry

    def seed_review_jobs(self, session: Session) -> None:
        seed = self.load_seed()
        for candidate in seed.review_candidates:
            if session.get(ReviewJobRecord, candidate.id):
                continue
            session.add(
                ReviewJobRecord(
                    id=candidate.id,
                    entity_id=candidate.entity_id,
                    claim_id=candidate.claim.id,
                    claim_json=candidate.claim.model_dump_json(by_alias=True),
                    evidence_ids_json=json.dumps(candidate.evidence_ids),
                    evidence_json=json.dumps(
                        [
                            evidence.model_dump(mode="json", by_alias=True)
                            for evidence in seed.evidence
                            if evidence.id in candidate.evidence_ids
                        ],
                        ensure_ascii=False,
                    ),
                    conflict_ids_json="[]",
                    status=candidate.status,
                    created_at=_parse_datetime(candidate.created_at),
                    reviewed_at=(
                        _parse_datetime(candidate.reviewed_at) if candidate.reviewed_at else None
                    ),
                    version=1,
                )
            )
        session.commit()

    def public_snapshot(self, session: Session) -> KnowledgeSnapshot:
        snapshot = self.load_seed()
        entity_rows = session.scalars(
            select(KnowledgeEntityRecord).order_by(
                KnowledgeEntityRecord.entity_type,
                KnowledgeEntityRecord.id,
            )
        ).all()
        if entity_rows:
            from .entity_directory import read_entry

            snapshot.entities = [read_entry(row.payload_json) for row in entity_rows]
            previous_importance = {node.entity_id: node.importance for node in snapshot.graph.nodes}
            snapshot.graph.nodes = [
                GraphNode(
                    id=f"node-{entity.id}",
                    entity_id=entity.id,
                    type=entity.type,
                    importance=previous_importance.get(
                        entity.id,
                        1.0 if entity.family_id is None else 0.72,
                    ),
                )
                for entity in snapshot.entities
            ]

            timeline_rows = session.scalars(
                select(KnowledgeTimelineRecord).order_by(
                    KnowledgeTimelineRecord.event_date,
                    KnowledgeTimelineRecord.id,
                )
            ).all()
            timeline: dict[str, list[TimelineEntry]] = {}
            for row in timeline_rows:
                timeline.setdefault(row.entity_id, []).append(
                    TimelineEntry.model_validate(self._public_catalog_payload(row.payload_json))
                )
            snapshot.timeline = timeline

            relation_rows = session.scalars(
                select(KnowledgeRelationRecord).order_by(KnowledgeRelationRecord.id)
            ).all()
            snapshot.graph.edges = [
                GraphEdge.model_validate(self._public_catalog_payload(row.payload_json))
                for row in relation_rows
            ]
            snapshot.graph.captured_at = datetime.now(UTC).isoformat()

        jobs = session.scalars(select(ReviewJobRecord)).all()
        blocked_claim_ids = {
            job.claim_id
            for job in jobs
            if job.status in OPEN_REVIEW_STATUSES | {"rejected"}
            or job.lifecycle_status != "current"
            or job.publication_action == "merged-evidence"
        }
        snapshot.claims = [claim for claim in snapshot.claims if claim.id not in blocked_claim_ids]
        claim_ids = {claim.id for claim in snapshot.claims}
        evidence_ids = {evidence.id for evidence in snapshot.evidence}
        for job in jobs:
            if (
                job.status != "approved"
                or job.publication_action == "merged-evidence"
                or job.lifecycle_status != "current"
            ):
                continue
            claim = self.approved_claim(job)
            if job.claim_id in claim_ids:
                snapshot.claims = [
                    claim if existing.id == job.claim_id else existing
                    for existing in snapshot.claims
                ]
            else:
                snapshot.claims.append(claim)
                claim_ids.add(job.claim_id)
            for evidence in self.approved_evidence(job):
                if evidence.id in evidence_ids:
                    snapshot.evidence = [
                        evidence if existing.id == evidence.id else existing
                        for existing in snapshot.evidence
                    ]
                else:
                    snapshot.evidence.append(evidence)
                    evidence_ids.add(evidence.id)
        apply_reviewed_claims(
            snapshot, self.seed_snapshot_path.with_name("reviewed_claim_corrections.v1.json")
        )
        active_source_ids = {
            source_id for claim in snapshot.claims for source_id in claim.source_ids
        }
        inactive_source_ids = {
            source_id
            for job in jobs
            if job.claim_id in blocked_claim_ids
            for source_id in json.loads(job.evidence_ids_json)
        } - active_source_ids
        # Relations retain their stored provenance, so restoration is reversible.
        # Shared evidence used by a current claim remains eligible.
        snapshot.graph.edges = [
            edge.model_copy(update={"source_ids": eligible})
            for edge in snapshot.graph.edges
            if (eligible := [sid for sid in edge.source_ids if sid not in inactive_source_ids])
            or not edge.source_ids
        ]
        snapshot.claims = [
            claim.model_copy(update={"entity_id": resolved_entity_id})
            if not claim.entity_id
            and (resolved_entity_id := resolve_claim_entity_reference(claim, snapshot.entities))
            else claim
            for claim in snapshot.claims
        ]
        # Changes project the reviewed catalog's anchored release timelines and
        # approved event claims, never the seed's editorial change cards.
        # A review date is not the date of the fact.
        entity_ids = {entity.id for entity in snapshot.entities}
        entity_names = {entity.id: entity.name for entity in snapshot.entities}
        public_evidence = {evidence.id: evidence for evidence in snapshot.evidence}
        blocked_release_entities = {
            claim.entity_id
            for job in jobs
            if job.claim_id in blocked_claim_ids
            and (claim := Claim.model_validate_json(job.claim_json)).predicate
            in {"release", "released-on"}
        }
        today = datetime.now(UTC).date().isoformat()
        changes = [
            change
            for change in catalog_changes(snapshot)
            if change.entity_id not in blocked_release_entities and change.date <= today
        ]
        for job in jobs:
            if (
                job.status != "approved"
                or job.lifecycle_status != "current"
                or job.publication_action == "merged-evidence"
            ):
                continue
            claim = self.approved_claim(job)
            entity_id = claim.entity_id or resolve_claim_entity_reference(claim, snapshot.entities)
            fact_date = _fact_date(claim.valid_from)
            if (
                not entity_id
                or entity_id not in entity_ids
                or not fact_date
                or fact_date > today
                or not (kind := change_kind_for_predicate(claim.predicate))
            ):
                continue
            approved_evidence_ids = {item.id for item in self.approved_evidence(job)}
            source_ids = list(
                dict.fromkeys(
                    source_id
                    for source_id in claim.source_ids
                    if source_id in approved_evidence_ids
                    and source_id in public_evidence
                    and _traceable_evidence(public_evidence[source_id])
                )
            )
            if not source_ids:
                continue
            changes = [
                change
                for change in changes
                if not (
                    change.entity_id == entity_id
                    and change.date == fact_date
                    and change.kind == kind
                )
            ]
            changes.append(
                ChangeEvent(
                    id=f"change-claim-{claim.id}",
                    entity_id=entity_id,
                    date=fact_date,
                    summary=LocalizedText(zh=claim.text.zh, en=claim.text.en),
                    kind=kind,
                    detail=claim_change_detail(claim, kind, entity_names[entity_id]),
                    confidence="verified",
                    source_ids=source_ids,
                )
            )
        snapshot.changes = sorted(
            changes, key=lambda change: (change.date, change.id), reverse=True
        )
        project_claim_timeline(snapshot)
        snapshot.review_candidates = []
        snapshot.sync_runs = []
        # User-owned activity belongs to authenticated endpoints, not public seeds.
        snapshot.following = []
        snapshot.interest_profile = []
        snapshot.research_answers = []
        snapshot.notifications = []
        snapshot.meta.mode = self.data_mode
        snapshot.meta.freshness = "cached" if self.data_mode == "demo" else "fresh"
        snapshot.meta.retrieved_at = datetime.now(UTC).isoformat()
        snapshot.meta.message = LocalizedText(
            zh=(
                "来自本地 API 的明确标记演示种子；待审核内容已从公共快照隔离。"
                if self.data_mode == "demo"
                else "来自可信 API；待审核内容已从公共快照隔离。"
            ),
            en=(
                "Explicitly labelled demo seed served by the local API; pending review data is isolated."
                if self.data_mode == "demo"
                else "Served by the trusted API; pending review data is isolated."
            ),
        )
        return snapshot

    def queue(
        self,
        session: Session,
        *,
        scope: Literal["open", "history", "all", "disputed"] = "all",
        offset: int = 0,
        limit: int = 500,
    ) -> list[ReviewQueueItem]:
        from .review_feedback import disputed

        held = disputed(session)
        statement = select(ReviewJobRecord)
        if scope == "disputed":
            statement = statement.where(
                ReviewJobRecord.id.in_(held), ReviewJobRecord.status.in_(OPEN_REVIEW_STATUSES)
            )
        if scope == "open":
            statement = statement.where(ReviewJobRecord.status.in_(OPEN_REVIEW_STATUSES))
        elif scope == "history":
            statement = statement.where(ReviewJobRecord.status.not_in(OPEN_REVIEW_STATUSES))
        rows = session.scalars(
            statement.order_by(ReviewJobRecord.created_at.desc(), ReviewJobRecord.id)
            .offset(offset)
            .limit(limit)
        ).all()
        from .database import AuditLogRecord

        origins = {}
        if rows and scope != "history":
            ids = {r.id for r in rows}
            logs = session.execute(
                select(AuditLogRecord.target_id, AuditLogRecord.detail_json)
                .where(
                    AuditLogRecord.action == "extraction.run",
                    AuditLogRecord.created_at >= min(r.created_at for r in rows),
                )
                .order_by(AuditLogRecord.id.desc())
            ).yield_per(200)
            for target, detail in logs:
                try:
                    for key in json.loads(detail).get("candidateIds", []):
                        if key in ids:
                            origins.setdefault(key, target)
                except (ValueError, AttributeError, TypeError):
                    continue
        items: list[ReviewQueueItem] = []
        for row in rows:
            try:
                items.append(
                    self.to_queue_item(row).model_copy(
                        update={"disputed": row.id in held, "snapshot_id": origins.get(row.id)}
                    )
                )
            except (ValueError, TypeError, json.JSONDecodeError) as error:
                logger.warning(
                    "Skipping malformed review row %s while loading %s queue: %s",
                    row.id,
                    scope,
                    error,
                )
        return items

    def approved_claim(self, row: ReviewJobRecord) -> Claim:
        claim = Claim.model_validate_json(row.claim_json)
        # A reviewer-derived fact stays "inferred"; it is not shown as a stated fact.
        basis = getattr(row, "approval_basis", None) or "stated"
        updates: dict[str, object] = {
            "confidence": "inferred" if basis == "inferred" else "verified"
        }
        if row.entity_id:
            updates["entity_id"] = row.entity_id
        if row.reviewed_at:
            updates["updated_at"] = row.reviewed_at.date().isoformat()
        return claim.model_copy(update=updates)

    def approved_evidence(self, row: ReviewJobRecord) -> list[Evidence]:
        verified_at = (
            row.reviewed_at.isoformat()
            if row.reviewed_at
            and row.reviewed_by
            and row.reviewed_by != "automation@ai-radar.local"
            else None
        )
        evidence_items: list[Evidence] = []
        for raw_evidence in json.loads(row.evidence_json or "[]"):
            evidence = Evidence.model_validate(raw_evidence)
            evidence = evidence.model_copy(update={"verified_at": verified_at})
            evidence_items.append(evidence)
        return evidence_items

    def persist_approved_verification(self, row: ReviewJobRecord) -> None:
        row.claim_json = self.approved_claim(row).model_dump_json(by_alias=True)
        row.evidence_json = json.dumps(
            [item.model_dump(mode="json", by_alias=True) for item in self.approved_evidence(row)],
            ensure_ascii=False,
        )

    def to_queue_item(self, row: ReviewJobRecord) -> ReviewQueueItem:
        claim = (
            self.approved_claim(row)
            if row.status == "approved"
            else Claim.model_validate_json(row.claim_json)
        )
        candidate = ReviewCandidate.model_validate(
            {
                "id": row.id,
                "entityId": row.entity_id,
                "claim": claim.model_dump(mode="json", by_alias=True),
                "evidenceIds": json.loads(row.evidence_ids_json),
                "status": row.status,
                "createdAt": row.created_at.isoformat(),
                "reviewedAt": row.reviewed_at.isoformat() if row.reviewed_at else None,
            }
        )
        return ReviewQueueItem(
            **candidate.model_dump(),
            version=row.version,
            dedup_status=row.dedup_status,
            related_claim_id=row.related_claim_id,
            reason_category=row.reason_category,
            reason_note=row.review_reason,
            review_reason=row.review_reason,
            review_method=(
                "automation"
                if row.reviewed_by == "automation@ai-radar.local"
                else "human"
                if row.reviewed_by
                else None
            ),
            evidence_items=self.approved_evidence(row),
            conflict_claim_ids=json.loads(row.conflict_ids_json or "[]"),
            lifecycle_status=row.lifecycle_status,
            publication_action=row.publication_action,
            approval_basis=getattr(row, "approval_basis", None) or "stated",
            inference_note=getattr(row, "inference_note", None),
            target_claim_id=row.target_claim_id,
            superseded_by_claim_id=row.superseded_by_claim_id,
        )

    def publication_history(self, session: Session) -> list[PublicationRecord]:
        rows = session.scalars(
            select(PublicationRecordRow).order_by(PublicationRecordRow.published_at.desc())
        ).all()
        return [
            PublicationRecord(
                id=row.id,
                review_job_id=row.review_job_id,
                claim_id=row.claim_id,
                published_at=row.published_at,
                actor=row.actor,
            )
            for row in rows
        ]
