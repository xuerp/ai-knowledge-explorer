import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Literal
from urllib.parse import urlsplit

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import extraction_filter as feedback
from ..application_rules import RELATION_CLAIM_PREDICATES, RELATION_PREDICATE_ANCHORS
from ..auth import Principal
from ..claim_normalization import is_other_model_spec, page_owner_entity_id
from ..database import (
    AuditLogRecord,
    DocumentSnapshotRecord,
    ExtractionContinuation,
    ReviewJobRecord,
    SourceRecord,
)
from ..document_delta import DocumentDelta, changed_text
from ..entity_aliases import normalize_entity_alias
from ..entry_request_automation import mark_budget_wait
from ..extraction import (
    AUTOMATIC_EXTRACTION_EXCLUDED_SOURCE_IDS,
    EXTRACTION_PIPELINE_VERSION,
    REQUEST_SOURCE_PREFIX,
    CoverageIncomplete,
    ExtractionBudgetUnavailable,
    entity_reference_appears,
    extraction_audit_is_current,
)
from ..model_lifecycle import is_retired_model_outdated_fact, retired_entity_ids
from ..new_models import (
    build_new_model,
    is_release_predicate,
    model_id_from,
    place_new_model,
    source_vendor,
)
from ..quality import (
    CORE_ENTITY_RELATION_REQUIREMENT,
    claim_semantic_fingerprint,
    conflict_review_reason,
    relation_semantic_fingerprint,
    resolve_unique_entity_reference,
)
from ..release_discovery import MAX_UNPLACED_RELEASE_LEADS, queue_unplaced_release
from ..repository import OPEN_REVIEW_STATUSES
from ..request_identity import classify, matches
from ..schemas import (
    CandidateCreate,
    Claim,
    Entity,
    RelationBackfillStatus,
    ReviewDecision,
    ReviewQueueItem,
)


class ExtractionServices:
    def build_extraction_plan(
        self,
        session: Session,
        limit: int,
        *,
        automatic_only: bool = False,
        excluded_snapshot_ids: set[str] | None = None,
    ) -> list[tuple[SourceRecord, DocumentSnapshotRecord]]:
        extraction_runs = session.scalars(
            select(AuditLogRecord).where(
                AuditLogRecord.action == "extraction.run",
                AuditLogRecord.target_type == "document_snapshot",
            )
        ).all()
        extracted_snapshot_ids = {
            row.target_id for row in extraction_runs if extraction_audit_is_current(row.detail_json)
        }
        extracted_snapshot_ids.update(excluded_snapshot_ids or set())
        cooling_down_snapshot_ids: set[str] = set()
        if automatic_only:
            retry_after = datetime.now(UTC) - timedelta(
                minutes=self.app_settings.auto_extraction_retry_minutes
            )
            recent_failures = session.scalars(
                select(AuditLogRecord).where(
                    AuditLogRecord.action == "extraction.failed",
                    AuditLogRecord.target_type == "document_snapshot",
                    AuditLogRecord.created_at >= retry_after,
                )
            ).all()
            cooling_down_snapshot_ids = {
                row.target_id
                for row in recent_failures
                if extraction_audit_is_current(row.detail_json)
            }
        snapshots = self._extraction_snapshots(session)
        eligible: list[tuple[SourceRecord, DocumentSnapshotRecord]] = []
        seen_sources: set[str] = set()
        for snapshot_row in snapshots:
            if snapshot_row.source_id in seen_sources:
                continue
            seen_sources.add(snapshot_row.source_id)
            if snapshot_row.id in extracted_snapshot_ids:
                continue
            if snapshot_row.id in cooling_down_snapshot_ids:
                continue
            source = session.get(SourceRecord, snapshot_row.source_id)
            if not source or not source.active or source.id.startswith(REQUEST_SOURCE_PREFIX):
                # Request pages are extracted once by entry-request automation.
                continue
            if automatic_only and source.id in AUTOMATIC_EXTRACTION_EXCLUDED_SOURCE_IDS:
                continue
            eligible.append((source, snapshot_row))

        public_snapshot = self.get_catalog_snapshot(session)
        quality = self.quality_gate.report(public_snapshot)
        priority_ids = set(quality.core_entities_below_five_relations)
        priority_entities = [
            entity for entity in public_snapshot.entities if entity.id in priority_ids
        ]
        priority_weights = {
            entity_id: CORE_ENTITY_RELATION_REQUIREMENT
            - quality.core_entity_relation_counts[entity_id]
            for entity_id in priority_ids
        }

        def priority_mentions(
            item: tuple[SourceRecord, DocumentSnapshotRecord],
        ) -> int:
            return sum(
                priority_weights[entity.id] * entity_reference_appears(item[1].content_text, entity)
                for entity in priority_entities
            )

        eligible.sort(
            key=lambda item: (
                priority_mentions(item),
                item[1].observed_at,
                item[1].id,
            ),
            reverse=True,
        )
        return eligible[:limit]

    def new_model_proposals(
        self,
        candidates: list[CandidateCreate],
        source: SourceRecord,
        snapshot,
        document="",
        requested_model: str | None = None,
    ) -> dict[str, Entity]:
        """Proposed entities for unknown models whose release this batch states.

        ``requested_model`` is the name a model entry request asked for. Its page
        may only list prices or limits, so any fact about that exact name may
        propose it. Such a proposal is never auto-approved: only a release fact is.
        """
        proposals: dict[str, Entity] = {}
        today = datetime.now(UTC).date().isoformat()
        requested_key = normalize_entity_alias(requested_model or "")
        for candidate in candidates:
            claim = candidate.claim
            name = (claim.subject or "").strip()
            key = normalize_entity_alias(name)
            release = is_release_predicate(claim.predicate)
            if not name or key in proposals or not (release or key == requested_key):
                continue
            if self.quality_gate.assess(candidate, snapshot).resolved_entity_id:
                continue
            placement = place_new_model(
                name, source_vendor(source.publisher, source.url), snapshot.entities
            )
            if placement is None:
                continue
            excerpt = candidate.evidence[0].source_excerpt if candidate.evidence else None
            if release and not any(
                classify(name, line) == "独立型号" for line in document.splitlines()
            ):
                continue
            released = (
                claim.valid_from
                if release and claim.valid_from and claim.valid_from <= today
                else None
            )
            proposals[key] = build_new_model(
                placement,
                snapshot.entities,
                released_at=released,
                summary=claim.text.zh,
                model_id=model_id_from(excerpt, name),
                official_url=source.url,
                verified_on=today,
            )
        return proposals

    def extraction_delta(
        self, session: Session, snapshot_row: DocumentSnapshotRecord
    ) -> DocumentDelta | None:
        """Return the changed text when the previous snapshot was fully extracted.

        None means extract the whole document: there is no previous version, or the
        previous version was never extracted under the current pipeline, so its
        facts cannot be assumed to be in the queue or catalog already.
        """
        previous_id = snapshot_row.previous_snapshot_id
        if not previous_id:
            return None
        previous = session.get(DocumentSnapshotRecord, previous_id)
        if previous is None:
            return None
        runs = session.scalars(
            select(AuditLogRecord).where(
                AuditLogRecord.action == "extraction.run",
                AuditLogRecord.target_type == "document_snapshot",
                AuditLogRecord.target_id == previous_id,
            )
        ).all()
        if not any(extraction_audit_is_current(row.detail_json) for row in runs):
            return None
        return changed_text(previous.content_text, snapshot_row.content_text)

    def _extraction_snapshots(self, session: Session):
        """The latest snapshot of each in-scope source, newest first.

        Only ids are read for older snapshots: loading every stored page body
        each cycle exceeded the 512 MB instance memory once history grew.
        """
        statement = select(DocumentSnapshotRecord.id, DocumentSnapshotRecord.source_id).order_by(
            DocumentSnapshotRecord.observed_at.desc(), DocumentSnapshotRecord.id.desc()
        )
        if self.app_settings.extraction_generation:
            if self.app_settings.extraction_all_automatic_sources:
                # Every source an admin has switched to automatic collection is in
                # scope; enabling collection in the admin console is enough.
                statement = statement.join(
                    SourceRecord, SourceRecord.id == DocumentSnapshotRecord.source_id
                ).where(
                    SourceRecord.active.is_(True),
                    SourceRecord.fetch_enabled.is_(True),
                    SourceRecord.auto_paused_at.is_(None),
                )
            else:
                statement = statement.where(
                    DocumentSnapshotRecord.source_id.in_(self.app_settings.extraction_source_ids)
                )
        latest: dict[str, str] = {}
        for snapshot_id, source_id in session.execute(statement):
            latest.setdefault(source_id, snapshot_id)
        if not latest:
            return []
        return session.scalars(
            select(DocumentSnapshotRecord)
            .where(DocumentSnapshotRecord.id.in_(list(latest.values())))
            .order_by(DocumentSnapshotRecord.observed_at.desc(), DocumentSnapshotRecord.id.desc())
        ).all()

    def build_relation_backfill_plan(
        self,
        session: Session,
        limit: int,
        *,
        excluded_snapshot_ids: set[str] | None = None,
    ) -> tuple[list[tuple[SourceRecord, DocumentSnapshotRecord]], int]:
        batch_id = self.app_settings.relation_backfill_batch_id
        budget = self.app_settings.relation_backfill_max_snapshots
        if not batch_id or budget <= 0:
            return [], 0

        audit_state = self.relation_backfill_audit_state(session, batch_id)
        attempted_snapshot_ids = audit_state["attemptedSnapshotIds"]
        attempts = int(audit_state["attempts"])
        remaining = max(0, budget - attempts)
        if remaining == 0 or limit <= 0:
            return [], remaining

        public_snapshot = self.get_catalog_snapshot(session)
        quality = self.quality_gate.report(public_snapshot)
        if quality.core_relation_deficit <= 0:
            return [], remaining
        priority_ids = set(quality.core_entities_below_five_relations)
        priority_entities = [
            entity for entity in public_snapshot.entities if entity.id in priority_ids
        ]
        priority_weights = {
            entity_id: CORE_ENTITY_RELATION_REQUIREMENT
            - quality.core_entity_relation_counts[entity_id]
            for entity_id in priority_ids
        }

        snapshots = self._extraction_snapshots(session)
        excluded = excluded_snapshot_ids or set()
        eligible: list[tuple[int, SourceRecord, DocumentSnapshotRecord]] = []
        seen_sources: set[str] = set()
        for snapshot_row in snapshots:
            if snapshot_row.source_id in seen_sources:
                continue
            seen_sources.add(snapshot_row.source_id)
            if snapshot_row.id in attempted_snapshot_ids or snapshot_row.id in excluded:
                continue
            source = session.get(SourceRecord, snapshot_row.source_id)
            if not source or not source.active:
                continue
            if source.id in AUTOMATIC_EXTRACTION_EXCLUDED_SOURCE_IDS:
                continue
            # 关系补齐只读取已经持久化的不可变快照，不发起采集请求。因此，位于
            # 官方白名单内的人工或熔断信源也可以参与一次性批次，而无需恢复联网采集。
            # 信任边界使用管理员登记的原始官方 URL，不使用为采集兜底准备的镜像地址。
            host = (urlsplit(source.url).hostname or "").lower()
            if host not in self.app_settings.fetch_allowed_hosts:
                continue
            score = sum(
                priority_weights[entity.id]
                for entity in priority_entities
                if entity_reference_appears(snapshot_row.content_text, entity)
            )
            if score <= 0:
                continue
            eligible.append((score, source, snapshot_row))

        eligible.sort(
            key=lambda item: (item[0], item[2].observed_at, item[2].id),
            reverse=True,
        )
        selected = eligible[: min(limit, remaining)]
        return [(source, snapshot) for _, source, snapshot in selected], remaining

    def relation_backfill_audit_state(self, session: Session, batch_id: str) -> dict[str, object]:
        attempt_rows = session.scalars(
            select(AuditLogRecord).where(
                AuditLogRecord.action.in_({"extraction.run", "extraction.failed"}),
                AuditLogRecord.target_type == "document_snapshot",
            )
        ).all()
        attempted_snapshot_ids: set[str] = set()
        state: dict[str, object] = {
            "attempts": 0,
            "succeeded": 0,
            "failed": 0,
            "candidatesCreated": 0,
            "duplicatesSkipped": 0,
            "relationsAutoApproved": 0,
        }
        for row in attempt_rows:
            try:
                detail = json.loads(row.detail_json)
            except (TypeError, ValueError):
                continue
            if detail.get("relationBackfillBatchId") != batch_id:
                continue
            if detail.get("outcome") == "filtered":
                attempted_snapshot_ids.add(row.target_id)
                continue
            state["attempts"] = int(state["attempts"]) + 1
            outcome = "succeeded" if row.action == "extraction.run" else "failed"
            state[outcome] = int(state[outcome]) + 1
            state["candidatesCreated"] = int(state["candidatesCreated"]) + int(
                detail.get("candidatesCreated", 0)
            )
            state["duplicatesSkipped"] = int(state["duplicatesSkipped"]) + int(
                detail.get("duplicatesSkipped", 0)
            )
            state["relationsAutoApproved"] = int(state["relationsAutoApproved"]) + int(
                detail.get("relationsAutoApproved", 0)
            )
            attempted_snapshot_ids.add(row.target_id)
        state["attemptedSnapshotIds"] = attempted_snapshot_ids
        return state

    def get_relation_backfill_status(self, session: Session) -> RelationBackfillStatus:
        batch_id = self.app_settings.relation_backfill_batch_id
        budget = self.app_settings.relation_backfill_max_snapshots
        quality = self.quality_gate.report(self.get_catalog_snapshot(session))
        if not batch_id or budget <= 0:
            return RelationBackfillStatus(
                configured=False,
                status="disabled",
                budget=0,
                attempts=0,
                succeeded=0,
                failed=0,
                candidates_created=0,
                duplicates_skipped=0,
                relations_auto_approved=0,
                attempts_remaining=0,
                eligible_snapshots=0,
                relation_deficit=quality.core_relation_deficit,
                core_entities_below_requirement=len(quality.core_entities_below_five_relations),
            )
        state = self.relation_backfill_audit_state(session, batch_id)
        attempts = int(state["attempts"])
        remaining = max(0, budget - attempts)
        eligible, _ = self.build_relation_backfill_plan(session, remaining)
        complete = (
            quality.core_relation_deficit <= 0 or remaining == 0 or (attempts > 0 and not eligible)
        )
        phase: Literal["waiting", "running", "complete"] = (
            "complete" if complete else "running" if attempts > 0 else "waiting"
        )
        return RelationBackfillStatus(
            configured=True,
            status=phase,
            batch_id=batch_id,
            budget=budget,
            attempts=attempts,
            succeeded=int(state["succeeded"]),
            failed=int(state["failed"]),
            candidates_created=int(state["candidatesCreated"]),
            duplicates_skipped=int(state["duplicatesSkipped"]),
            relations_auto_approved=int(state["relationsAutoApproved"]),
            attempts_remaining=remaining,
            eligible_snapshots=len(eligible),
            relation_deficit=quality.core_relation_deficit,
            core_entities_below_requirement=len(quality.core_entities_below_five_relations),
        )

    def create_extraction_candidates(
        self,
        session: Session,
        source: SourceRecord,
        snapshot_row: DocumentSnapshotRecord,
        max_candidates: int,
        *,
        reserve=None,
        stats=None,
        now=None,
        actor=None,
        requested: bool = False,
        requested_model: str | None = None,
    ) -> tuple[list[ReviewQueueItem], int]:
        now = now or datetime.now(UTC)
        self.extraction.reset_receipt()
        if stats is None:
            stats = {}
        stats.update(
            rule="1.5",
            sourceId=source.id,
            snapshotId=snapshot_row.id,
            checked=0,
            removed=0,
            characters=0,
            avoided=0,
            calls=0,
            total=0,
            rejected=0,
            merged=0,
            published=0,
            other=0,
            created=0,
            details=[],
        )
        delta = self.extraction_delta(session, snapshot_row)
        if delta and delta.mode == "unchanged":
            # Only whitespace or removed lines changed: nothing new to extract or pay for.
            self.extraction.record_document_scope(delta, len(snapshot_row.content_text))
            return [], 0
        scoped_snapshot = (
            DocumentSnapshotRecord(
                id=snapshot_row.id,
                source_id=snapshot_row.source_id,
                content_hash=snapshot_row.content_hash,
                content_text=delta.text,
                observed_at=snapshot_row.observed_at,
                published_at=snapshot_row.published_at,
            )
            if delta and delta.mode == "delta"
            else snapshot_row
        )
        content = feedback.filter_text(
            scoped_snapshot.content_text,
            snapshot_row.content_text,
            now,
            stats,
            feedback.load_history(session, [], url=source.url),
        )
        if stats["removed"]:
            if not content.strip():
                stats["avoided"] = 1
                self.audit.record(
                    session,
                    actor,
                    "extraction.feedback",
                    "document_snapshot",
                    snapshot_row.id,
                    stats,
                )
                return [], 0
            scoped_snapshot = DocumentSnapshotRecord(
                id=snapshot_row.id,
                source_id=source.id,
                content_hash=snapshot_row.content_hash,
                content_text=content,
                observed_at=snapshot_row.observed_at,
                published_at=snapshot_row.published_at,
            )
        continuation = None
        options = {}
        previous = session.scalars(
            select(ExtractionContinuation)
            .join(
                DocumentSnapshotRecord,
                DocumentSnapshotRecord.id == ExtractionContinuation.snapshot_id,
            )
            .where(
                DocumentSnapshotRecord.source_id == source.id,
                ExtractionContinuation.status == "pending",
                DocumentSnapshotRecord.observed_at <= snapshot_row.observed_at,
            )
            .with_for_update()
        ).all()
        digest = hashlib.sha256(content.encode()).hexdigest()
        for item in previous:
            data = json.loads(item.held_candidates_json)
            if item.snapshot_hash != snapshot_row.content_hash or data["scope"] != digest:
                item.status = "discarded"
                item.updated_at = now
                item.held_candidates_json = "[]"
                continue
            continuation = item
            held = tuple(CandidateCreate.model_validate(v) for v in data["candidates"])
            options.update(resume_from=item.completed_segments, held=held)
            pending = session.scalar(
                select(func.count())
                .select_from(ReviewJobRecord)
                .where(ReviewJobRecord.status.in_(OPEN_REVIEW_STATUSES))
            )
            capacity = self.app_settings.auto_extraction_review_backlog_limit - pending - len(held)
            if capacity <= 0:
                item.reason = "审核容量不足"
                item.updated_at = now
                session.commit()
                raise CoverageIncomplete(
                    item.completed_segments, item.planned_segments, held, item.reason
                )
            max_candidates = min(max_candidates, capacity)
        if (
            reserve
            and max_candidates < self.app_settings.auto_extraction_max_candidates_per_snapshot
        ):
            options["capacity_limited"] = True
        if reserve:
            reserve()
        public_snapshot = self.get_catalog_snapshot(session)
        quality = self.quality_gate.report(public_snapshot)
        try:
            candidates = self.extraction.extract(
                source,
                scoped_snapshot,
                max_candidates,
                public_snapshot.entities,
                priority_entity_ids=quality.core_entities_below_five_relations,
                priority_entity_deficits={
                    entity_id: CORE_ENTITY_RELATION_REQUIREMENT
                    - quality.core_entity_relation_counts[entity_id]
                    for entity_id in quality.core_entities_below_five_relations
                },
                claims_remaining=quality.claims_remaining,
                relation_deficit=quality.core_relation_deficit,
                requested=requested,
                requested_model=requested_model,
                **options,
            )
        except CoverageIncomplete as error:
            if continuation is None:
                continuation = ExtractionContinuation(
                    snapshot_id=snapshot_row.id,
                    snapshot_hash=snapshot_row.content_hash,
                    created_at=now,
                )
                session.add(continuation)
            continuation.completed_segments = error.completed
            continuation.planned_segments = error.planned
            continuation.held_candidates_json = json.dumps(
                {
                    "scope": digest,
                    "candidates": [c.model_dump(mode="json", by_alias=True) for c in error.held],
                },
                ensure_ascii=False,
            )
            continuation.reason = error.reason
            continuation.status = "pending"
            continuation.updated_at = now
            # Persist only the checkpoint before callers roll back the failed attempt.
            session.commit()
            raise
        if continuation:
            continuation.status = "completed"
            continuation.held_candidates_json = "[]"
            continuation.completed_segments = continuation.planned_segments
            continuation.updated_at = now
        self.extraction.record_document_scope(delta, len(snapshot_row.content_text))

        receipt = self.extraction.call_metadata() or {}
        receipt.get("documentScope", {})["sentCharacters"] = len(content)
        if receipt.get("segments"):
            stats["calls"] = sum(
                (x.get("providerCall") or {}).get("requestCount", 1) for x in receipt["segments"]
            )
        else:
            stats["calls"] = receipt.get("requestCount", 1)
        stats["total"] = len(candidates) + receipt.get("duplicatesRemoved", 0)
        feedback.serialize_writes(session)
        open_review_rows = session.scalars(
            select(ReviewJobRecord)
            .where(ReviewJobRecord.status.in_(OPEN_REVIEW_STATUSES))
            .order_by(ReviewJobRecord.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
        public_snapshot = self.get_catalog_snapshot(session)

        def semantic_fingerprint(
            claim: Claim,
            entity_id: str | None = None,
        ) -> tuple[str, str, str, str, str]:
            object_entity_id = None
            if claim.predicate in RELATION_CLAIM_PREDICATES:
                object_entity_id = resolve_unique_entity_reference(
                    claim.object_or_value,
                    public_snapshot.entities,
                )
            return claim_semantic_fingerprint(
                claim,
                entity_id,
                object_entity_id,
            )

        evidence_by_key = {e.id: e for e in public_snapshot.evidence}
        published_by_key = {}
        for published in public_snapshot.claims:
            published_by_key.setdefault(
                feedback.comparison_key(semantic_fingerprint(published)), []
            ).append(published)
        published_fingerprints = {semantic_fingerprint(claim) for claim in public_snapshot.claims}
        published_fingerprints.update(
            relation_semantic_fingerprint(
                edge.from_id,
                edge.kind,
                edge.to_id,
                edge.valid_from or "",
                edge.valid_to or "",
            )
            for edge in public_snapshot.graph.edges
            if edge.kind in RELATION_CLAIM_PREDICATES
        )
        open_fingerprints = {}

        def index_open(row):
            claim = Claim.model_validate_json(row.claim_json)
            open_fingerprints.setdefault(
                feedback.comparison_key(semantic_fingerprint(claim, row.entity_id)), []
            ).append(row)

        for row in open_review_rows:
            index_open(row)

        def merge_duplicate_evidence(
            existing_row: ReviewJobRecord,
            candidate: CandidateCreate,
        ) -> None:
            existing_claim = Claim.model_validate_json(existing_row.claim_json)
            evidence_by_id = {
                evidence.id: evidence
                for evidence in self.repository.approved_evidence(existing_row)
            }
            changed = False
            for evidence in candidate.evidence:
                existing_evidence = evidence_by_id.get(evidence.id)
                if existing_evidence is not None:
                    if evidence.source_excerpt and not existing_evidence.source_excerpt:
                        evidence_by_id[evidence.id] = existing_evidence.model_copy(
                            update={"source_excerpt": evidence.source_excerpt}
                        )
                        changed = True
                    continue
                evidence_by_id[evidence.id] = evidence.model_copy(
                    update={"supports_claim_ids": [existing_claim.id]}
                )
                changed = True
            if not changed:
                return
            evidence_items = list(evidence_by_id.values())
            existing_claim = existing_claim.model_copy(
                update={"source_ids": [evidence.id for evidence in evidence_items]}
            )
            existing_row.claim_json = existing_claim.model_dump_json(by_alias=True)
            existing_row.evidence_ids_json = json.dumps(
                [evidence.id for evidence in evidence_items]
            )
            existing_row.evidence_json = json.dumps(
                [evidence.model_dump(mode="json", by_alias=True) for evidence in evidence_items],
                ensure_ascii=False,
            )
            existing_row.version += 1
            if not existing_row.review_reason:
                existing_row.review_reason = "检测到重复事实，已合并新增证据。"

        created: list[ReviewQueueItem] = []
        proposed_entity: dict[str, Entity] = {}
        retired_ids = retired_entity_ids(public_snapshot.entities)
        page_owner = page_owner_entity_id(source.id, source.url, public_snapshot.entities)
        duplicates_skipped = 0
        unplaced_releases = 0
        resolved = [
            self.quality_gate.assess(c, public_snapshot).resolved_entity_id for c in candidates
        ]
        history = feedback.load_history(session, set(resolved), lock=True)
        disputes = {}
        related = {}

        def record_repeat(candidate, claim_id, target=None):
            if target and target.dedup_status is None:
                target.dedup_status = "duplicate"
                target.related_claim_id = claim_id
            self.audit.record(
                session,
                actor,
                "review.duplicate",
                "document_snapshot",
                snapshot_row.id,
                {
                    "candidateId": candidate.id,
                    "relatedClaimId": claim_id,
                    "dedupStatus": "duplicate",
                    "evidenceIds": [e.id for e in candidate.evidence],
                },
            )

        remaining = []

        def exclude(candidate, reason, match=None):
            anchor = next(iter(feedback.excerpt(candidate.evidence)), "")
            loc = feedback.location(snapshot_row.content_text, anchor)
            detail = {"reason": reason, "match": match, **loc}
            if anchor and loc["offset"] >= 0 and len(candidate.evidence) == 1:
                data = candidate.model_dump(mode="json", by_alias=True)
                data["evidence"][0].pop("sourceExcerpt", None)
                for lang in ("zh", "en"):
                    if data["claim"]["text"][lang].strip() == anchor:
                        data["claim"]["text"][lang] = None
                if len(json.dumps(data, ensure_ascii=False)) <= 4096 and not re.search(
                    r"[\w.+-]+@[\w.-]+|(?:api[_-]?key|token|password|signature)=|\bsk-[a-z0-9]{12,}|\b1[3-9]\d{9}\b",
                    json.dumps(data),
                    re.IGNORECASE,
                ):
                    detail["candidate"] = data
            if len(stats["details"]) < 60:
                stats["details"].append(detail)

        def open_match(candidate, fp):
            for prior in open_fingerprints.get(feedback.comparison_key(fp), []):
                old = Claim.model_validate_json(prior.claim_json)
                if feedback.same_fact(
                    candidate.claim,
                    candidate.evidence,
                    old,
                    self.repository.approved_evidence(prior),
                    fp == semantic_fingerprint(old, prior.entity_id),
                    entity=candidate.entity_id,
                    previous_entity=prior.entity_id,
                ):
                    return prior
                if fp[:3] == semantic_fingerprint(old, prior.entity_id)[:3] and (
                    not old.valid_from
                    or not candidate.claim.valid_from
                    or feedback.scope_conflicts(candidate.claim, old)
                ):
                    related[candidate.id] = old.id
            return None

        for candidate, entity in zip(candidates, resolved, strict=True):
            claim = candidate.claim
            candidate = candidate.model_copy(update={"entity_id": entity})
            if stats["removed"] and any(
                a not in snapshot_row.content_text for a in feedback.excerpt(candidate.evidence)
            ):
                exclude(candidate, "unanchored")
                continue
            fp = semantic_fingerprint(claim, entity)
            existing = open_match(candidate, fp)
            if existing:
                record_repeat(candidate, existing.claim_id, existing)
                merge_duplicate_evidence(existing, candidate)
                stats["merged"] += 1
                duplicates_skipped += 1
                continue
            promotion = feedback.OFFER.search(
                " ".join([claim.predicate or "", *feedback.excerpt(candidate.evidence)])
            )
            same = None
            for c in published_by_key.get(feedback.comparison_key(fp), []):
                previous = semantic_fingerprint(c)
                evidence = [evidence_by_key[k] for k in c.source_ids if k in evidence_by_key]
                if feedback.same_fact(
                    claim,
                    candidate.evidence,
                    c,
                    evidence,
                    previous == fp,
                    entity=entity,
                    previous_entity=c.entity_id,
                ):
                    same = c
                    break
                if previous[:3] == fp[:3] and (
                    feedback.date_conflict(claim, c)
                    or not c.valid_from
                    or not claim.valid_from
                    or feedback.scope_conflicts(claim, c)
                ):
                    related[candidate.id] = c.id
            if same:
                target = session.scalar(
                    select(ReviewJobRecord)
                    .where(
                        ReviewJobRecord.claim_id == same.id,
                        ReviewJobRecord.status == "approved",
                        ReviewJobRecord.lifecycle_status == "current",
                    )
                    .with_for_update()
                )
                prior_urls = {
                    evidence_by_key[k].url for k in same.source_ids if k in evidence_by_key
                }
                if (
                    target
                    and prior_urls
                    and any(e.url not in prior_urls for e in candidate.evidence)
                    and not promotion
                    and claim.predicate not in RELATION_CLAIM_PREDICATES
                ):
                    from ..review_duplicates import attach

                    if not attach(
                        target,
                        candidate.evidence,
                        candidate.id,
                        source.id,
                        self.audit,
                        session,
                        actor,
                    ):
                        related[candidate.id] = same.id
                        remaining.append(candidate)
                        continue
                record_repeat(candidate, same.id, target)
            if same or (
                not promotion
                and fp in published_fingerprints
                and claim.predicate in RELATION_CLAIM_PREDICATES
            ):
                stats["published"] += 1
                duplicates_skipped += 1
                continue
            outcome, match = feedback.decision(
                history, entity, claim, candidate.evidence, retired_ids
            )
            if outcome == "dispute":
                disputes[candidate.id] = match.id
            elif outcome == "rejected":
                stats["rejected"] += 1
                duplicates_skipped += 1
                exclude(candidate, "rejected", match.id)
                continue
            elif not feedback.protected(claim):
                rule = feedback.exclusion(claim.text.zh, now) or feedback.exclusion(
                    claim.text.en, now
                )
                anchors = feedback.excerpt(candidate.evidence)
                replacement = feedback.replacement(claim, entity, public_snapshot, now)
                if replacement or (
                    anchors and rule and all(feedback.exclusion(a, now) == rule for a in anchors)
                ):
                    exclude(candidate, "outdated" if replacement else rule, replacement)
                    continue
            remaining.append(candidate)
        candidates = remaining
        # A release of an unknown model proposes a new entity; its other facts in the
        # same batch then attach to that proposal instead of being dropped.
        proposals = self.new_model_proposals(
            candidates,
            source,
            public_snapshot,
            document=snapshot_row.content_text,
            requested_model=requested_model,
        )
        for alias, proposal in list(proposals.items()):
            if matches(session, proposal.name.en, proposal.vendor):
                del proposals[alias]
        for candidate in candidates:
            excerpt = next(
                (
                    item.source_excerpt
                    for item in candidate.evidence
                    if item.source_excerpt and item.source_excerpt in snapshot_row.content_text
                ),
                None,
            )
            assessment = self.quality_gate.assess(candidate, public_snapshot)
            proposed = proposals.get(normalize_entity_alias(candidate.claim.subject or ""))
            if not assessment.resolved_entity_id and proposed is not None:
                assessment = assessment.model_copy(
                    update={"resolved_entity_id": proposed.id, "resolution": "resolved"}
                )
                proposed_entity[candidate.id] = proposed
            if not assessment.resolved_entity_id:
                # 无法唯一归属目录实体的候选不可发布；入队只会产生必然驳回的审核负担。
                reason = f"entity-{assessment.resolution}"
                if (
                    assessment.resolution == "unresolved"
                    and is_release_predicate(candidate.claim.predicate)
                    and unplaced_releases < MAX_UNPLACED_RELEASE_LEADS
                    and not any(
                        normalize_entity_alias(entity.name.en)
                        == normalize_entity_alias(candidate.claim.subject or "")
                        for entity in public_snapshot.entities
                    )
                    and queue_unplaced_release(
                        session,
                        candidate.claim.subject or "",
                        source,
                        datetime.now(UTC),
                        excerpt,
                        snapshot_row.published_at,
                    )
                ):
                    # A new model with no family to join: a person adds it from the request.
                    unplaced_releases += 1
                    reason = "entity-unresolved-release-request-queued"
                self.extraction.record_rejected_fact(
                    candidate.claim.subject,
                    candidate.claim.predicate,
                    candidate.claim.object_or_value,
                    reason,
                )
                continue
            if is_retired_model_outdated_fact(
                assessment.resolved_entity_id, candidate.claim.predicate, retired_ids
            ):
                # A retired model cannot be called; only its lifecycle record is still useful.
                exclude(candidate, "retired-model")
                self.extraction.record_rejected_fact(
                    candidate.claim.subject,
                    candidate.claim.predicate,
                    candidate.claim.object_or_value,
                    "retired-model",
                )
                continue
            if is_other_model_spec(
                candidate.claim.predicate, assessment.resolved_entity_id, page_owner
            ):
                # That model has its own page; this copy only repeats its price or limit.
                self.extraction.record_rejected_fact(
                    candidate.claim.subject,
                    candidate.claim.predicate,
                    candidate.claim.object_or_value,
                    "other-model-spec",
                )
                continue
            candidate = candidate.model_copy(update={"entity_id": assessment.resolved_entity_id})
            fp = semantic_fingerprint(candidate.claim, candidate.entity_id)
            existing_row = open_match(candidate, fp)
            if existing_row:
                record_repeat(candidate, existing_row.claim_id, existing_row)
                merge_duplicate_evidence(existing_row, candidate)
                stats["merged"] += 1
                duplicates_skipped += 1
                continue
            conflict = disputes.get(candidate.id)
            if (
                assessment.conflicting_claim_ids
                and "price" in (candidate.claim.predicate or "").casefold()
            ):
                conflict = assessment.conflicting_claim_ids[0]
            new_entity = proposed_entity.get(candidate.id)
            check_id = related.get(candidate.id)
            original = session.get(ReviewJobRecord, candidate.id)
            if original:
                candidate = feedback.revision(candidate, candidate.model_dump_json())
            reason = None
            if assessment.conflicting_claim_ids:
                reason = conflict_review_reason(assessment.conflicting_claim_ids, public_snapshot)
            if new_entity is not None:
                reason = (
                    f"新模型：批准后自动收录 {new_entity.name.zh}（归入 {new_entity.family_id}）。"
                )
            row = self.ingestion.submit_candidate(
                session,
                candidate,
                queue_status=assessment.queue_status,
                conflict_claim_ids=assessment.conflicting_claim_ids,
                review_reason=reason,
                proposed_entity=new_entity,
                commit=False,
            )
            if row:
                if check_id:
                    row.related_claim_id = check_id
                    row.dedup_status = "needs-check"
                    row.review_reason = reason or "请核对日期、适用范围及新增来源。"
                if conflict:
                    self.audit.record(
                        session,
                        actor,
                        "review.dispute",
                        "review_job",
                        row.id,
                        {"matchedId": conflict, "basis": "存在相互矛盾的依据"},
                    )
                if original:
                    self.audit.record(
                        session,
                        actor,
                        "review.reassessment",
                        "review_job",
                        row.id,
                        {"sourceReviewId": original.id, "sourceVersion": original.version},
                    )
                created.append(
                    self.repository.to_queue_item(row).model_copy(
                        update={"disputed": bool(conflict)}
                    )
                )
                index_open(row)
        stats["created"] = len(created)
        stats["other"] = stats["total"] - sum(
            stats[key] for key in ("created", "merged", "published", "rejected")
        )
        self.audit.record(
            session, actor, "extraction.feedback", "document_snapshot", snapshot_row.id, stats
        )
        session.flush()
        return created, duplicates_skipped

    def is_grounded_relation_auto_approvable(
        self,
        session: Session,
        row: ReviewJobRecord,
        source: SourceRecord,
        snapshot_row: DocumentSnapshotRecord,
    ) -> bool:
        if not self.app_settings.auto_approve_grounded_relations:
            return False
        if row.status != "pending":
            return False
        return self.grounded_relation_rule_passes(session, row, source, snapshot_row)

    def is_new_model_auto_approvable(
        self,
        row: ReviewJobRecord,
        source: SourceRecord,
        snapshot_row: DocumentSnapshotRecord,
    ) -> bool:
        """An official page states, verbatim, the release of a model the catalog lacks.

        Only the release fact itself is approved; the new entity is created on approval.
        Other facts about the new model still go through review.
        """
        if not self.app_settings.auto_create_new_models or row.status != "pending":
            return False
        if not row.proposed_entity_json or not row.entity_id:
            return False
        item = self.repository.to_queue_item(row)
        claim = item.claim
        if item.conflict_claim_ids or not is_release_predicate(claim.predicate):
            return False
        name = " ".join((claim.subject or "").casefold().split())
        document = " ".join((snapshot_row.content_text or "").casefold().split())
        if not name or name not in document:
            return False
        evidence_items = self.repository.approved_evidence(row)
        return bool(evidence_items) and all(
            evidence.type == "official" and str(evidence.url).rstrip("/") == source.url.rstrip("/")
            for evidence in evidence_items
        )

    def grounded_relation_rule_passes(
        self,
        session: Session,
        row: ReviewJobRecord,
        source: SourceRecord,
        snapshot_row: DocumentSnapshotRecord,
    ) -> bool:
        """The auto-approval rule itself, independent of the switch and queue status.

        The offline shadow report replays already-decided candidates through this
        exact check, so its verdict matches what the live switch would have done.
        """
        item = self.repository.to_queue_item(row)
        claim = item.claim
        if (
            item.conflict_claim_ids
            or not item.entity_id
            or claim.predicate not in RELATION_CLAIM_PREDICATES
            or not claim.subject
            or not claim.object_or_value
        ):
            return False

        def reference_key(value: str | None) -> str:
            return " ".join((value or "").casefold().split())

        document = reference_key(snapshot_row.content_text)
        subject_key = reference_key(claim.subject)
        target_key = reference_key(claim.object_or_value)
        if subject_key not in document or target_key not in document:
            return False

        def contains_anchor(anchor: str) -> bool:
            normalized = reference_key(anchor)
            if normalized.isascii():
                return bool(re.search(rf"\b{re.escape(normalized)}\b", document))
            return normalized in document

        if not any(
            contains_anchor(anchor) for anchor in RELATION_PREDICATE_ANCHORS[claim.predicate]
        ):
            return False

        catalog = self.get_catalog_snapshot(session)
        source_entities = [entity for entity in catalog.entities if entity.id == item.entity_id]
        if len(source_entities) != 1:
            return False
        source_entity = source_entities[0]
        source_references = {
            reference_key(source_entity.id),
            reference_key(source_entity.slug),
            reference_key(source_entity.name.zh),
            reference_key(source_entity.name.en),
            *(reference_key(alias) for alias in source_entity.aliases or []),
        }
        if subject_key not in source_references:
            return False
        targets = [
            entity
            for entity in catalog.entities
            if target_key
            in {
                reference_key(entity.id),
                reference_key(entity.slug),
                reference_key(entity.name.zh),
                reference_key(entity.name.en),
                *(reference_key(alias) for alias in entity.aliases or []),
            }
        ]
        if len(targets) != 1 or targets[0].id == item.entity_id:
            return False
        evidence_items = self.repository.approved_evidence(row)
        return bool(evidence_items) and all(
            evidence.type == "official" and str(evidence.url).rstrip("/") == source.url.rstrip("/")
            for evidence in evidence_items
        )

    def automatic_extraction_enabled(self) -> bool:
        return (
            self.extraction.enabled
            and self.app_settings.auto_extraction_max_snapshots_per_cycle > 0
            and (
                self.app_settings.environment != "production"
                or self.extraction.budgeted_generator is not None
            )
        )

    def run_automatic_extraction(self, session: Session) -> dict[str, object]:
        from ..model_inventory import resume

        limit = self.app_settings.auto_extraction_max_snapshots_per_cycle
        summary: dict[str, object] = {
            "configured": self.extraction.enabled,
            "enabled": self.automatic_extraction_enabled(),
            "pipelineVersion": EXTRACTION_PIPELINE_VERSION,
            "planned": 0,
            "processed": 0,
            "candidatesCreated": 0,
            "duplicatesSkipped": 0,
            "relationsAutoApproved": 0,
            "newModelsAutoCreated": 0,
            "failed": 0,
        }
        if not summary["enabled"]:
            resume(session, self, 0)
            if self.extraction.enabled and limit > 0:
                summary["pausedReason"] = "monetary-budget-not-configured"
            return summary
        budget_status = self.extraction_budget_status(session)
        refusal = budget_status.refusal_reason if budget_status is not None else None
        if budget_status is not None and (
            budget_status.blocked or refusal not in (None, "budget-busy")
        ):
            # A closed, expired or spent allocation would refuse every call; do not
            # spend daily slots on reservations that cannot reach the provider.
            summary["pausedReason"] = "monetary-budget-unavailable"
            summary["budgetReason"] = refusal or "budget-locked"
            # Requests would otherwise look as if nobody needed to act.
            resume(session, self, 0)
            mark_budget_wait(session, summary["budgetReason"])
            session.commit()
            return summary
        day_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        attempted = (
            session.scalar(
                select(func.count())
                .select_from(AuditLogRecord)
                .where(
                    AuditLogRecord.action == "extraction.reserved",
                    AuditLogRecord.created_at >= day_start,
                )
            )
            or 0
        )
        pending = (
            session.scalar(
                select(func.count())
                .select_from(ReviewJobRecord)
                .where(
                    ReviewJobRecord.status.in_(OPEN_REVIEW_STATUSES),
                )
            )
            or 0
        )
        remaining = self.app_settings.auto_extraction_max_snapshots_per_day - attempted
        capacity = self.app_settings.auto_extraction_review_backlog_limit - pending
        summary.update({"reviewBacklog": pending, "dailySlotsRemaining": max(0, remaining)})
        resume(
            session,
            self,
            max(
                0,
                min(
                    4,
                    remaining,
                    capacity,
                    limit,
                    self.app_settings.auto_extraction_max_candidates_per_snapshot,
                ),
            ),
        )
        if remaining <= 0 or capacity <= 0:
            summary["pausedReason"] = "daily-limit" if remaining <= 0 else "review-backlog"
            return summary
        regular_limit = limit
        # Conservative bound: each attempted snapshot can create up to this
        # many review jobs. Workers serialize the complete cycle.
        per_snapshot = min(capacity, self.app_settings.auto_extraction_max_candidates_per_snapshot)
        limit = min(limit, remaining, max(1, capacity // per_snapshot))
        backfill_plan, backfill_remaining = self.build_relation_backfill_plan(session, limit)
        planned: list[tuple[SourceRecord, DocumentSnapshotRecord, bool]] = [
            (source, snapshot_row, True) for source, snapshot_row in backfill_plan
        ]
        regular_plan = self.build_extraction_plan(
            session,
            limit - len(planned),
            automatic_only=True,
            excluded_snapshot_ids={snapshot_row.id for _, snapshot_row, _ in planned},
        )
        planned.extend((source, snapshot_row, False) for source, snapshot_row in regular_plan)
        if self.app_settings.relation_backfill_batch_id:
            summary["relationBackfillBatchId"] = self.app_settings.relation_backfill_batch_id
            summary["relationBackfillAttemptsRemaining"] = backfill_remaining
        summary["planned"] = len(planned)
        errors: list[dict[str, str]] = []
        backfill_attempts_this_cycle = 0
        principal = Principal(
            subject="automation",
            email="automation@ai-radar.local",
            role="admin",
        )
        for source, snapshot_row, is_relation_backfill in planned:
            audit_context = (
                {"relationBackfillBatchId": self.app_settings.relation_backfill_batch_id}
                if is_relation_backfill
                else {}
            )

            def reserve(source=source, snapshot_row=snapshot_row):
                self.audit.record(
                    session,
                    principal,
                    "extraction.reserved",
                    "document_snapshot",
                    snapshot_row.id,
                    {"sourceId": source.id, "pipelineVersion": EXTRACTION_PIPELINE_VERSION},
                )
                session.commit()
                summary["dailySlotsRemaining"] = int(summary["dailySlotsRemaining"]) - 1

            try:
                stats = {}
                created, duplicates_skipped = self.create_extraction_candidates(
                    session,
                    source,
                    snapshot_row,
                    per_snapshot,
                    reserve=reserve,
                    stats=stats,
                    actor=principal,
                )
                auto_approved = 0
                models_created = 0
                for item in created:
                    if item.disputed or item.dedup_status == "needs-check":
                        continue
                    row = session.get(ReviewJobRecord, item.id)
                    if row and self.is_grounded_relation_auto_approvable(
                        session,
                        row,
                        source,
                        snapshot_row,
                    ):
                        self.decide_review(
                            row.id,
                            ReviewDecision(
                                expected_version=row.version,
                                reason="自动批准：官方原文逐字锚定主客体与关系语义，且实体唯一、零冲突。",
                            ),
                            "approved",
                            principal,
                            session,
                        )
                        auto_approved += 1
                    elif row and self.is_new_model_auto_approvable(row, source, snapshot_row):
                        # Approving the release fact creates the new model entity.
                        self.decide_review(
                            row.id,
                            ReviewDecision(
                                expected_version=row.version,
                                reason="自动收录新模型：官方原文逐字写明该模型发布，且与现有目录无冲突。",
                            ),
                            "approved",
                            principal,
                            session,
                        )
                        models_created += 1
                self.audit.record(
                    session,
                    principal,
                    "extraction.run",
                    "document_snapshot",
                    snapshot_row.id,
                    {
                        "automatic": True,
                        "outcome": "filtered" if stats["avoided"] else "processed",
                        "candidatesCreated": len(created),
                        # Links each candidate to its snapshot for the offline auto-approval report.
                        "candidateIds": [item.id for item in created],
                        "duplicatesSkipped": duplicates_skipped,
                        "relationsAutoApproved": auto_approved,
                        "newModelsAutoCreated": models_created,
                        "pipelineVersion": EXTRACTION_PIPELINE_VERSION,
                        "sourceId": source.id,
                        "providerCall": self.extraction.call_metadata(),
                        **audit_context,
                    },
                )
                session.commit()
                if stats["avoided"]:
                    summary["filtered"] = summary.get("filtered", 0) + 1
                    continue
                if is_relation_backfill:
                    backfill_attempts_this_cycle += 1
                summary["processed"] = int(summary["processed"]) + 1
                summary["candidatesCreated"] = int(summary["candidatesCreated"]) + len(created)
                summary["duplicatesSkipped"] = (
                    int(summary["duplicatesSkipped"]) + duplicates_skipped
                )
                summary["relationsAutoApproved"] = (
                    int(summary["relationsAutoApproved"]) + auto_approved
                )
                summary["newModelsAutoCreated"] = (
                    int(summary["newModelsAutoCreated"]) + models_created
                )
            except Exception as error:  # noqa: BLE001 - persist diagnostics and retry later
                session.rollback()
                self.audit.record(
                    session,
                    principal,
                    "extraction.failed",
                    "document_snapshot",
                    snapshot_row.id,
                    {
                        "sourceId": source.id,
                        "error": str(error)[:500],
                        "pipelineVersion": EXTRACTION_PIPELINE_VERSION,
                        "providerCall": self.extraction.call_metadata(),
                        **audit_context,
                    },
                )
                session.commit()
                if is_relation_backfill:
                    backfill_attempts_this_cycle += 1
                summary["failed"] = int(summary["failed"]) + 1
                failure = {
                    "sourceId": source.id,
                    "sourceTitle": source.title,
                    "error": str(error)[:500],
                }
                if not is_relation_backfill and not isinstance(error, ExtractionBudgetUnavailable):
                    failure["retryAt"] = (
                        datetime.now(UTC)
                        + timedelta(minutes=self.app_settings.auto_extraction_retry_minutes)
                    ).isoformat()
                errors.append(failure)
                if isinstance(error, ExtractionBudgetUnavailable):
                    summary["pausedReason"] = "monetary-budget-unavailable"
                    summary["budgetReason"] = error.reason
                    break
        if errors:
            summary["errors"] = errors
        # Entry requests get at least one slot per cycle of their own: with a
        # per-cycle limit of 1 scheduled pages took every slot and requests waited
        # for days. The daily limit still covers both. Skipped when the budget stopped.
        request_slots = min(
            int(summary["dailySlotsRemaining"]),
            max(1, regular_limit - int(summary["planned"])),
        )
        if summary.get("pausedReason") is None:
            requests = self.run_entry_request_automation(session, max(0, request_slots))
            if any(requests.values()):
                # Only cycles that touched a request carry the section.
                summary["entryRequests"] = requests
            summary["dailySlotsRemaining"] = int(summary["dailySlotsRemaining"]) - int(
                requests["attempted"]
            )
            summary["candidatesCreated"] = int(summary["candidatesCreated"]) + int(
                requests["candidatesCreated"]
            )
            if requests.get("pausedReason"):
                summary["pausedReason"] = requests["pausedReason"]
                if requests.get("budgetReason"):
                    summary["budgetReason"] = requests["budgetReason"]
        if self.app_settings.relation_backfill_batch_id:
            summary["relationBackfillAttemptsRemaining"] = max(
                0,
                backfill_remaining - backfill_attempts_this_cycle,
            )
        return summary
