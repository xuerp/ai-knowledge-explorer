from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from .database import (
    AuditLogRecord,
    DocumentSnapshotRecord,
    IngestionRunRecord,
    ResearchRecord,
    ReviewJobRecord,
    SourceDispositionEvent,
    SourceFetchAttempt,
    SourceRecord,
)
from .fetching import PERMANENT_FETCH_FAILURE_KINDS, classify_fetch_failure_message
from .schemas import (
    CandidateCreate,
    DocumentIngestRequest,
    Entity,
    IngestionResult,
    IngestionRunView,
    SourceCreate,
    SourceUpdate,
    SourceView,
)

AUTOMATIC_SOURCE_IDS = {
    "s-openai-api-changelog",
    "s-openai-models",
    "s-openai-deprecations",
    "s-google-gemini-api-changelog",
    "s-anthropic-api-release-notes",
    "s-mcp-architecture",
    "s-langchain-overview",
    "s-anthropic-company",
    "s-cursor-docs",
    "s-qwen-models",
    "s-swebench",
}

MANUAL_SOURCE_IDS = {
    "s-ernie-51",
    "s-openai-about",
    "s-openai-gpt5",
    "s-openai-codex",
}

ARCHIVED_LOW_VALUE_SOURCE_IDS = {
    "s-community-rumor",
}

# Approved for deletion on 2026-11-27: a Hacker News rumor feed, the withdrawn
# openai.com homepage placeholder and a model-card index that never collected.
# None backs a published fact; the row is kept if anything references it.
DELETED_SOURCE_IDS = (
    "s-community-rumor",
    "s-openai-gpt5",
    "s-google-model-card-index",
)


def source_collection_policy(source_id: str) -> tuple[str, str]:
    if source_id in AUTOMATIC_SOURCE_IDS:
        return "automatic", "已验证为体积可控、无需凭据的官方机器入口。"
    if source_id in MANUAL_SOURCE_IDS:
        return "manual", "目标官网拒绝 Render 云服务器访问，保留人工采集与审核。"
    return "unverified", "尚未完成自动采集入口验证，需先核验域名、体积与内容稳定性。"


def _load_fallback_urls(row: SourceRecord) -> list[str]:
    try:
        raw_urls = json.loads(row.fallback_urls_json or "[]")
    except json.JSONDecodeError:
        return []
    return [str(url) for url in raw_urls if isinstance(url, str) and url]


def source_fetch_urls(row: SourceRecord) -> list[str]:
    candidates = [
        row.last_successful_fetch_url,
        row.fetch_url or row.url,
        *_load_fallback_urls(row),
    ]
    urls: list[str] = []
    for candidate in candidates:
        if not candidate:
            continue
        normalized = normalize_source_url(candidate)
        if normalized not in urls:
            urls.append(normalized)
    return urls


def source_collection_policy_for_record(row: SourceRecord) -> tuple[str, str]:
    effective_url = row.fetch_url or row.url
    if row.id in MANUAL_SOURCE_IDS and normalize_source_url(effective_url) == normalize_source_url(
        row.url
    ):
        return source_collection_policy(row.id)
    if row.id in AUTOMATIC_SOURCE_IDS:
        return source_collection_policy(row.id)
    if row.last_probe_status == "passed":
        return "automatic", "连接预检已通过，入口可按安全采集策略自动运行。"
    return source_collection_policy(row.id)


def normalize_source_url(value: str) -> str:
    parsed = urlsplit(value)
    path = parsed.path.rstrip("/") or "/"
    return urlunsplit(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            path,
            parsed.query,
            "",
        )
    )


def normalize_content(value: str) -> str:
    return "\n".join(line.rstrip() for line in value.replace("\r\n", "\n").split("\n")).strip()


class IngestionService:
    PROBE_VALID_HOURS = 24

    def __init__(self, allowed_hosts: tuple[str, ...] = ()) -> None:
        self.allowed_hosts = tuple(host.casefold() for host in allowed_hosts)

    def _validate_fetch_enabled(self, url: str, fetch_enabled: bool) -> None:
        if not fetch_enabled:
            return
        parsed = urlsplit(url)
        host = (parsed.hostname or "").casefold()
        if parsed.scheme != "https" or not host:
            raise ValueError("Automatic collection requires a valid HTTPS source URL.")
        if not any(
            host == allowed or host.endswith(f".{allowed}") for allowed in self.allowed_hosts
        ):
            raise ValueError(
                "Add the source hostname to AI_RADAR_FETCH_ALLOWED_HOSTS before enabling "
                "automatic collection."
            )

    def _validate_collection_policy(self, source_id: str, fetch_enabled: bool) -> None:
        if not fetch_enabled:
            return
        strategy, reason = source_collection_policy(source_id)
        if strategy == "manual":
            raise ValueError(reason)

    def _validate_record_collection_policy(
        self,
        record: SourceRecord,
        fetch_enabled: bool,
    ) -> None:
        if not fetch_enabled:
            return
        strategy, reason = source_collection_policy_for_record(record)
        if strategy == "manual":
            raise ValueError(reason)

    def create_source(self, session: Session, payload: SourceCreate) -> SourceView:
        now = datetime.now(UTC)
        normalized_url = normalize_source_url(str(payload.url))
        if payload.fetch_enabled:
            raise ValueError(
                "Register the source first, run a successful connection preflight, then enable "
                "automatic collection."
            )
        record = SourceRecord(
            id=payload.id,
            url=normalized_url,
            title=payload.title.strip(),
            publisher=payload.publisher.strip(),
            fetch_url=(
                normalize_source_url(str(payload.fetch_url))
                if payload.fetch_url is not None
                else None
            ),
            fallback_urls_json=json.dumps(
                [normalize_source_url(str(url)) for url in payload.fallback_urls],
                ensure_ascii=False,
            ),
            active=True,
            fetch_enabled=payload.fetch_enabled,
            fetch_interval_minutes=payload.fetch_interval_minutes,
            # A newly enabled source is intentionally unscheduled so the next
            # scheduler tick treats it as immediately due, independent of
            # sub-millisecond clock ordering between API and worker processes.
            next_fetch_at=None,
            created_at=now,
        )
        session.add(record)
        session.commit()
        return self.to_source_view(record)

    def list_sources(self, session: Session) -> list[SourceView]:
        rows = session.scalars(select(SourceRecord).order_by(SourceRecord.created_at)).all()
        return [self.to_source_view(row) for row in rows]

    def reconcile_historical_permanent_failures(self, session: Session) -> int:
        """将旧版本遗留的永久失败信源纳入熔断，避免继续无限退避。"""
        rows = session.scalars(
            select(SourceRecord).where(
                SourceRecord.disposition.is_(None),
                SourceRecord.fetch_enabled.is_(True),
                SourceRecord.auto_paused_at.is_(None),
                SourceRecord.consecutive_failures >= 3,
                SourceRecord.last_fetch_error.is_not(None),
            )
        ).all()
        paused = 0
        current = datetime.now(UTC)
        for row in rows:
            failure_kind = classify_fetch_failure_message(row.last_fetch_error or "")
            row.failure_kind = failure_kind
            if failure_kind not in PERMANENT_FETCH_FAILURE_KINDS:
                continue
            row.auto_paused_at = current
            row.next_fetch_at = None
            paused += 1
        if rows:
            session.commit()
        return paused

    def reconcile_misclassified_not_modified_failures(self, session: Session) -> int:
        """恢复旧版把带缓存验证器的 HTTP 304 误判成重定向的信源。"""
        rows = session.scalars(
            select(SourceRecord).where(
                SourceRecord.disposition.is_(None),
                SourceRecord.active.is_(True),
                SourceRecord.fetch_enabled.is_(True),
                SourceRecord.auto_paused_at.is_not(None),
                SourceRecord.last_fetch_error == "Redirect was returned without a canonical URL.",
                or_(SourceRecord.etag.is_not(None), SourceRecord.last_modified.is_not(None)),
            )
        ).all()
        for row in rows:
            row.next_fetch_at = None
            row.fetch_lease_token = None
            row.fetch_lease_expires_at = None
            row.auto_paused_at = None
            row.failure_kind = None
            row.consecutive_failures = 0
            row.last_fetch_error = None
        if rows:
            session.commit()
        return len(rows)

    def reconcile_source_portfolio(self, session: Session) -> dict[str, int]:
        """收敛已知低价值与人工信源，避免部署后继续产生无效任务。"""
        archived = 0
        manualized = 0

        for source_id in ARCHIVED_LOW_VALUE_SOURCE_IDS:
            row = session.get(SourceRecord, source_id)
            if row is None or row.disposition:
                continue
            if (
                row.active
                or row.fetch_enabled
                or row.next_fetch_at is not None
                or row.fetch_lease_token is not None
                or row.fetch_lease_expires_at is not None
            ):
                archived += 1
            row.active = False
            row.fetch_enabled = False
            row.next_fetch_at = None
            row.fetch_lease_token = None
            row.fetch_lease_expires_at = None

        for source_id in MANUAL_SOURCE_IDS:
            row = session.get(SourceRecord, source_id)
            if row is None or row.disposition:
                continue
            effective_url = row.fetch_url or row.url
            # 管理员若已配置并预检了替代入口，则不覆盖该人工修复。
            if normalize_source_url(effective_url) != normalize_source_url(row.url):
                continue
            if (
                row.fetch_enabled
                or row.next_fetch_at is not None
                or row.fetch_lease_token is not None
                or row.fetch_lease_expires_at is not None
            ):
                manualized += 1
            row.fetch_enabled = False
            row.next_fetch_at = None
            row.fetch_lease_token = None
            row.fetch_lease_expires_at = None

        if archived or manualized:
            session.commit()
        return {"archived": archived, "manualized": manualized}

    def delete_retired_sources(
        self, session: Session, referenced_ids: set[str], *, preserve_history: bool = False
    ) -> list[str]:
        """Delete approved dead sources with their snapshots and run history.

        A source still cited by published evidence or by any review job is kept.
        """
        review_refs = {
            source_id
            for evidence_ids in session.scalars(select(ReviewJobRecord.evidence_ids_json))
            for source_id in json.loads(evidence_ids or "[]")
        }
        deleted: list[str] = []
        for source_id in DELETED_SOURCE_IDS:
            row = session.get(SourceRecord, source_id)
            if row is None or row.disposition:
                continue
            referenced = source_id in referenced_ids or source_id in review_refs
            if preserve_history:
                # Older reports have no complete source projection. Absence of a
                # direct source ID cannot rule out an indirect citation.
                uncertain = session.scalar(select(ResearchRecord.id).limit(1)) is not None
                history = any(
                    session.scalar(select(model.id).where(model.source_id == source_id).limit(1))
                    is not None
                    for model in (
                        DocumentSnapshotRecord,
                        IngestionRunRecord,
                        SourceDispositionEvent,
                    )
                )
                if referenced or history or uncertain:
                    if uncertain:
                        import logging

                        logging.getLogger(__name__).warning(
                            "Indirect research reference possible for %s", source_id
                        )
                    disposition(
                        session, row, "archive", "approved-retired-source", "system@ai-radar.local"
                    )
                    continue
            if referenced:
                continue
            session.execute(
                delete(IngestionRunRecord).where(IngestionRunRecord.source_id == source_id)
            )
            snapshot_ids = select(DocumentSnapshotRecord.id).where(
                DocumentSnapshotRecord.source_id == source_id
            )
            session.execute(
                update(DocumentSnapshotRecord)
                .where(DocumentSnapshotRecord.previous_snapshot_id.in_(snapshot_ids))
                .values(previous_snapshot_id=None)
            )
            session.execute(
                delete(DocumentSnapshotRecord).where(DocumentSnapshotRecord.source_id == source_id)
            )
            session.add(
                AuditLogRecord(
                    actor="system@ai-radar.local",
                    action="source.deleted",
                    target_type="source",
                    target_id=source_id,
                    detail_json=json.dumps(
                        {"url": row.url, "title": row.title, "reason": "approved-retired-source"},
                        ensure_ascii=False,
                    ),
                    created_at=datetime.now(UTC),
                )
            )
            session.delete(row)
            deleted.append(source_id)
        if deleted or preserve_history:
            session.commit()
        return deleted

    def update_source(
        self,
        session: Session,
        source_id: str,
        payload: SourceUpdate,
    ) -> SourceView | None:
        record = session.get(SourceRecord, source_id)
        if not record:
            return None

        if record.disposition == "archived" and (payload.active or payload.fetch_enabled):
            raise ValueError("Restore this source before enabling it")
        record.revision = (record.revision or 0) + 1
        was_fetch_enabled = record.fetch_enabled
        endpoint_changed = False
        if "fetch_url" in payload.model_fields_set:
            next_fetch_url = (
                normalize_source_url(str(payload.fetch_url))
                if payload.fetch_url is not None
                else None
            )
            endpoint_changed = next_fetch_url != record.fetch_url
            record.fetch_url = next_fetch_url
        if "fallback_urls" in payload.model_fields_set:
            next_fallback_urls = [
                normalize_source_url(str(url)) for url in (payload.fallback_urls or [])
            ]
            endpoint_changed = endpoint_changed or next_fallback_urls != _load_fallback_urls(record)
            record.fallback_urls_json = json.dumps(next_fallback_urls, ensure_ascii=False)
        if endpoint_changed:
            record.etag = None
            record.last_modified = None
            record.last_successful_fetch_url = None
            record.consecutive_failures = 0
            record.last_fetch_error = None
            record.failure_kind = None
            record.auto_paused_at = None
            record.last_probe_at = None
            record.last_probe_status = None
            record.last_probe_error = None
            record.fetch_enabled = False
            record.next_fetch_at = None
        if payload.fetch_enabled:
            self._validate_record_collection_policy(record, True)
            for source_url in source_fetch_urls(record):
                self._validate_fetch_enabled(source_url, True)
            probe_at = record.last_probe_at
            if probe_at and probe_at.tzinfo is None:
                probe_at = probe_at.replace(tzinfo=UTC)
            if (
                record.last_probe_status != "passed"
                or probe_at is None
                or probe_at < datetime.now(UTC) - timedelta(hours=self.PROBE_VALID_HOURS)
            ):
                raise ValueError(
                    "Run a successful source connection preflight within 24 hours before "
                    "enabling automatic collection."
                )
        if payload.active is not None:
            record.active = payload.active
        if payload.fetch_enabled is not None:
            record.fetch_enabled = payload.fetch_enabled
        if payload.fetch_interval_minutes is not None:
            record.fetch_interval_minutes = payload.fetch_interval_minutes

        # A disabled source must never remain schedulable. Newly enabling a
        # source clears its schedule so the next worker tick picks it up now.
        if not record.active:
            record.fetch_enabled = False
            record.next_fetch_at = None
            record.fetch_lease_token = None
            record.fetch_lease_expires_at = None
        elif record.fetch_enabled and not was_fetch_enabled:
            record.next_fetch_at = None

        session.commit()
        return self.to_source_view(record)

    def queue_source_retry(
        self,
        session: Session,
        source_id: str,
        expected_failure_count: int,
    ) -> SourceView | None:
        current = datetime.now(UTC)
        statement = (
            update(SourceRecord)
            .where(
                SourceRecord.id == source_id,
                SourceRecord.active.is_(True),
                SourceRecord.fetch_enabled.is_(True),
                SourceRecord.consecutive_failures == expected_failure_count,
                or_(
                    SourceRecord.fetch_lease_token.is_(None),
                    SourceRecord.fetch_lease_expires_at.is_(None),
                    SourceRecord.fetch_lease_expires_at <= current,
                ),
            )
            .values(
                next_fetch_at=None,
                fetch_lease_token=None,
                fetch_lease_expires_at=None,
                auto_paused_at=None,
                failure_kind=None,
                consecutive_failures=0,
                last_fetch_error=None,
            )
            .returning(SourceRecord)
        )
        record = session.scalars(statement.execution_options(populate_existing=True)).first()
        if record is None:
            existing = session.get(SourceRecord, source_id)
            if existing is None:
                return None
            raise ValueError("The source state changed and it can no longer be requeued.")
        session.flush()
        return self.to_source_view(record)

    def ingest_document(
        self,
        session: Session,
        source_id: str,
        payload: DocumentIngestRequest,
        *,
        commit: bool = True,
    ) -> IngestionResult | None:
        source = session.get(SourceRecord, source_id)
        if not source:
            return None
        started_at = datetime.now(UTC)
        content = normalize_content(payload.content)
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        previous = session.scalars(
            select(DocumentSnapshotRecord)
            .where(DocumentSnapshotRecord.source_id == source_id)
            .order_by(
                DocumentSnapshotRecord.observed_at.desc(),
                DocumentSnapshotRecord.id.desc(),
            )
            .limit(1)
        ).first()

        if previous and previous.content_hash == content_hash:
            snapshot = previous
            change_type = "unchanged"
        else:
            observed_at = started_at
            if previous:
                previous_observed_at = previous.observed_at
                if previous_observed_at.tzinfo is None:
                    previous_observed_at = previous_observed_at.replace(tzinfo=UTC)
                if observed_at <= previous_observed_at:
                    observed_at = previous_observed_at + timedelta(microseconds=1)
            snapshot = DocumentSnapshotRecord(
                id=str(uuid4()),
                source_id=source_id,
                content_hash=content_hash,
                content_text=content,
                observed_at=observed_at,
                published_at=payload.published_at,
                previous_snapshot_id=previous.id if previous else None,
            )
            session.add(snapshot)
            change_type = "updated" if previous else "created"

        finished_at = datetime.now(UTC)
        run = IngestionRunRecord(
            id=str(uuid4()),
            source_id=source_id,
            started_at=started_at,
            finished_at=finished_at,
            status="succeeded",
            change_type=change_type,
            snapshot_id=snapshot.id,
        )
        source.last_seen_at = finished_at
        session.add(run)
        if commit:
            session.commit()
        else:
            session.flush()
        return IngestionResult(
            run_id=run.id,
            source_id=source_id,
            change_type=change_type,
            snapshot_id=snapshot.id,
            content_hash=content_hash,
            previous_snapshot_id=previous.id if previous and change_type == "updated" else None,
        )

    def list_runs(
        self,
        session: Session,
        source_id: str | None = None,
        limit: int = 200,
    ) -> list[IngestionRunView]:
        statement = select(IngestionRunRecord).order_by(
            IngestionRunRecord.started_at.desc(),
            IngestionRunRecord.id.desc(),
        )
        if source_id:
            statement = statement.where(IngestionRunRecord.source_id == source_id)
        rows = session.scalars(statement.limit(limit)).all()
        outcomes = {}
        for event in session.scalars(
            select(AuditLogRecord)
            .where(
                AuditLogRecord.action.in_(("extraction.run", "extraction.failed")),
                AuditLogRecord.target_id.in_([r.snapshot_id for r in rows if r.snapshot_id]),
            )
            .order_by(AuditLogRecord.id)
        ):
            d = json.loads(event.detail_json)
            if event.action == "extraction.failed":
                label = (
                    "预算等待"
                    if any(x in str(d.get("error")).lower() for x in ("budget", "预算"))
                    else "调用失败"
                )
            elif d.get("candidatesCreated"):
                label = "新增事实"
            elif d.get("duplicatesSkipped"):
                label = "全部重复"
            else:
                label = "没新事实"
            outcomes[event.target_id] = label
        attempts = {}
        for a in session.scalars(
            select(SourceFetchAttempt)
            .where(SourceFetchAttempt.run_id.in_([r.id for r in rows]))
            .order_by(SourceFetchAttempt.position)
        ):
            attempts.setdefault(a.run_id, []).append(
                {
                    "position": a.position,
                    "role": a.role,
                    "entryKey": a.entry_key,
                    "sanitizedUrl": a.sanitized_url,
                    "httpStatus": a.http_status,
                    "outcome": a.outcome,
                    "finalHost": a.final_host,
                    "parsed": a.parsed,
                    "adopted": a.adopted,
                    "attemptedAt": a.attempted_at,
                }
            )
        return [
            IngestionRunView(
                attempts=attempts.get(row.id, []),
                result_label="没变化"
                if row.change_type == "unchanged"
                else (
                    "没正文"
                    if any(x["outcome"] == "content-invalid" for x in attempts.get(row.id, []))
                    else "采集失败"
                )
                if row.status == "failed"
                else outcomes.get(row.snapshot_id, "待抽取"),
                id=row.id,
                source_id=row.source_id,
                started_at=row.started_at,
                finished_at=row.finished_at,
                status=row.status,
                change_type=row.change_type,
                snapshot_id=row.snapshot_id,
                error=row.error,
            )
            for row in rows
        ]

    def submit_candidate(
        self,
        session: Session,
        payload: CandidateCreate,
        *,
        queue_status: str = "pending",
        conflict_claim_ids: list[str] | None = None,
        review_reason: str | None = None,
        proposed_entity: Entity | None = None,
        commit: bool = True,
    ) -> ReviewJobRecord | None:
        if session.get(ReviewJobRecord, payload.id):
            return None
        created_at = payload.created_at or datetime.now(UTC)
        row = ReviewJobRecord(
            id=payload.id,
            entity_id=payload.entity_id,
            claim_id=payload.claim.id,
            claim_json=payload.claim.model_dump_json(by_alias=True),
            evidence_ids_json=json.dumps([item.id for item in payload.evidence]),
            evidence_json=json.dumps(
                [item.model_dump(mode="json", by_alias=True) for item in payload.evidence],
                ensure_ascii=False,
            ),
            conflict_ids_json=json.dumps(conflict_claim_ids or []),
            status=queue_status,
            created_at=created_at,
            review_reason=review_reason,
            version=1,
            proposed_entity_json=(
                proposed_entity.model_dump_json(by_alias=True) if proposed_entity else None
            ),
        )
        session.add(row)
        if commit:
            session.commit()
        else:
            session.flush()
        return row

    def to_source_view(self, row: SourceRecord) -> SourceView:
        strategy, reason = source_collection_policy_for_record(row)
        fallback_urls = _load_fallback_urls(row)
        if strategy == "manual":
            health_state = "manual"
        elif row.auto_paused_at is not None:
            health_state = "paused"
        elif row.consecutive_failures > 0:
            health_state = "retrying"
        elif strategy == "unverified":
            health_state = "unverified"
        else:
            health_state = "healthy"
        conflict = False
        try:
            self._validate_fetch_enabled(row.fetch_url or row.url, row.fetch_enabled)
        except ValueError:
            conflict = True
        if row.disposition == "archived" or (
            not row.disposition and row.id in ARCHIVED_LOW_VALUE_SOURCE_IDS
        ):
            state = "archived"
        elif row.auto_paused_at or conflict or not row.active:
            state = "needs-action"
        elif row.disposition == "manual" or (not row.disposition and row.id in MANUAL_SOURCE_IDS):
            state = "manual"
        elif not row.fetch_enabled or not row.last_seen_at:
            state = "pending"
        else:
            state = "active"
        return SourceView(
            primary_state=state,
            waiting_retry=bool(
                row.consecutive_failures and row.next_fetch_at and not row.auto_paused_at
            ),
            revision=row.revision or 0,
            purpose=row.purpose,
            disposition=row.disposition,
            disposition_reason=row.disposition_reason,
            id=row.id,
            url=row.url,
            title=row.title,
            publisher=row.publisher,
            fetch_url=row.fetch_url,
            effective_fetch_url=row.fetch_url or row.url,
            fallback_urls=fallback_urls,
            last_successful_fetch_url=row.last_successful_fetch_url,
            active=row.active,
            fetch_enabled=row.fetch_enabled,
            fetch_interval_minutes=row.fetch_interval_minutes,
            next_fetch_at=row.next_fetch_at,
            created_at=row.created_at,
            last_seen_at=row.last_seen_at,
            consecutive_failures=row.consecutive_failures,
            last_fetch_error=row.last_fetch_error,
            failure_kind=row.failure_kind,
            auto_paused_at=row.auto_paused_at,
            health_state=health_state,
            fetch_lease_expires_at=row.fetch_lease_expires_at,
            last_probe_at=row.last_probe_at,
            last_probe_status=row.last_probe_status,
            last_probe_error=row.last_probe_error,
            last_probe_content_type=row.last_probe_content_type,
            last_probe_readable_characters=row.last_probe_readable_characters,
            collection_strategy=strategy,
            collection_reason=reason,
        )


def disposition(session, row, action, reason, actor, replacement=None):
    def state():
        return json.dumps(
            {
                "active": row.active,
                "fetch_enabled": row.fetch_enabled,
                "disposition": row.disposition,
                "replaced_by_source_id": row.replaced_by_source_id,
            }
        )

    before = state()
    if action == "restore":
        event = session.scalar(
            select(SourceDispositionEvent)
            .where(
                SourceDispositionEvent.source_id == row.id,
                SourceDispositionEvent.action != "restore",
            )
            .order_by(SourceDispositionEvent.id.desc())
            .limit(1)
        )
        if not event:
            raise ValueError("No prior state")
        previous = json.loads(event.previous_state_json)
        row.active = previous["active"]
        row.fetch_enabled = previous["fetch_enabled"]
        row.disposition = "active"
        replacement = previous.get("replaced_by_source_id")
    else:
        row.active = action == "manual"
        row.fetch_enabled = False
        row.disposition = "manual" if row.active else "archived"
    row.fetch_lease_token = row.fetch_lease_expires_at = row.next_fetch_at = None
    row.revision = (row.revision or 0) + 1
    row.disposition_at = datetime.now(UTC)
    row.disposition_by = actor
    row.disposition_reason = reason
    row.replaced_by_source_id = replacement
    session.add(
        SourceDispositionEvent(
            source_id=row.id,
            action=action,
            previous_state_json=before,
            new_state_json=state(),
            actor=actor,
            reason=reason,
            replaced_by_source_id=replacement,
            created_at=row.disposition_at,
        )
    )
