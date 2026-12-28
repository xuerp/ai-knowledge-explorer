from __future__ import annotations

import hashlib
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from .database import DocumentSnapshotRecord, IngestionRunRecord, SourceFetchAttempt, SourceRecord
from .fetching import (
    PERMANENT_FETCH_FAILURE_KINDS,
    FetchPolicyError,
    SafeHttpFetcher,
    classify_fetch_failure,
)
from .ingestion import IngestionService, normalize_source_url, source_fetch_urls
from .release_discovery import discover_release_leads
from .schemas import DocumentIngestRequest, SchedulerRunSummary


class IngestionScheduler:
    def __init__(
        self,
        fetcher: SafeHttpFetcher,
        ingestion: IngestionService,
        *,
        retry_base_minutes: int = 15,
        retry_max_minutes: int = 360,
        lease_minutes: int = 5,
    ):
        self.fetcher = fetcher
        self.ingestion = ingestion
        self.retry_base_minutes = retry_base_minutes
        self.retry_max_minutes = retry_max_minutes
        self.lease_minutes = lease_minutes

    def run_due(
        self,
        session: Session,
        *,
        now: datetime | None = None,
        limit: int = 20,
        progress: Callable[[], None] | None = None,
        source_id: str | None = None,
        force: bool = False,
    ) -> SchedulerRunSummary:
        current = now or datetime.now(UTC)
        requested_source_id = source_id
        due = succeeded = unchanged = failed = 0
        failed_source_ids: list[str] = []
        for _ in range(limit):
            claim_time = datetime.now(UTC)
            conditions = [
                SourceRecord.active.is_(True),
                SourceRecord.fetch_enabled.is_(True),
                SourceRecord.auto_paused_at.is_(None),
                or_(
                    SourceRecord.fetch_lease_token.is_(None),
                    SourceRecord.fetch_lease_expires_at.is_(None),
                    SourceRecord.fetch_lease_expires_at <= claim_time,
                ),
            ]
            if not force:
                conditions.append(
                    or_(
                        SourceRecord.next_fetch_at.is_(None),
                        SourceRecord.next_fetch_at <= current,
                    )
                )
            if requested_source_id is not None:
                conditions.append(SourceRecord.id == requested_source_id)
            source = session.scalars(
                select(SourceRecord)
                .where(*conditions)
                .order_by(SourceRecord.next_fetch_at.asc().nullsfirst())
                .limit(1)
                .with_for_update(skip_locked=True)
            ).first()
            if source is None:
                break
            lease_token = str(uuid4())
            claimed_source_id = source.id
            fetch_urls = source_fetch_urls(source)
            etag = source.etag
            last_modified = source.last_modified
            last_successful_fetch_url = source.last_successful_fetch_url
            source.fetch_lease_token = lease_token
            source.fetch_lease_expires_at = claim_time + timedelta(minutes=self.lease_minutes)
            session.commit()
            due += 1

            primary = normalize_source_url(source.fetch_url or source.url)
            attempts = []

            def record(
                url,
                outcome,
                code=None,
                final=None,
                *,
                attempts=attempts,
                claimed_source_id=claimed_source_id,
                last_successful_fetch_url=last_successful_fetch_url,
                primary=primary,
            ):
                parts = urlsplit(url)
                attempts.append(
                    {
                        "source_id": claimed_source_id,
                        "position": len(attempts) + 1,
                        "role": "last-success"
                        if url == last_successful_fetch_url
                        else "primary"
                        if url == primary
                        else "fallback",
                        "entry_key": hashlib.sha256(url.encode()).hexdigest(),
                        "sanitized_url": f"{parts.scheme}://{parts.hostname}{parts.path}",
                        "http_status": code,
                        "outcome": outcome,
                        "final_host": urlsplit(final).hostname if final else None,
                        "parsed": None
                        if outcome in ("unchanged", "not-checked")
                        else outcome == "updated",
                        "adopted": outcome in ("unchanged", "updated"),
                        "attempted_at": datetime.now(UTC),
                    }
                )

            def persist(run_id, attempts=attempts):
                session.flush()
                for item in attempts:
                    session.add(SourceFetchAttempt(run_id=run_id, **item))

            run_id = str(uuid4())
            started = current
            try:
                document = None
                successful_fetch_url = None
                last_error: Exception | None = None
                for fetch_url in fetch_urls:
                    try:
                        document = self.fetcher.fetch(
                            fetch_url,
                            etag=etag if fetch_url == last_successful_fetch_url else None,
                            last_modified=(
                                last_modified if fetch_url == last_successful_fetch_url else None
                            ),
                        )
                        successful_fetch_url = document.final_url or fetch_url
                        text = document.content.strip().lower()[:120]
                        if text.startswith(
                            (
                                "404 not found",
                                "page not found",
                                "410 gone",
                                "页面已下线",
                                "sign in to continue",
                                "请登录后继续",
                            )
                        ):
                            document = None
                            successful_fetch_url = None
                            raise FetchPolicyError(
                                "blocked" if text.startswith(("sign in", "请登录")) else "not-found"
                            )
                        record(
                            fetch_url,
                            "unchanged" if document.not_modified else "updated",
                            304 if document.not_modified else 200,
                            successful_fetch_url,
                        )
                        if primary not in fetch_urls[: len(attempts)]:
                            record(primary, "not-checked")
                        break
                    except Exception as error:  # noqa: BLE001 - try vetted fallback entrypoints
                        kind = classify_fetch_failure(error)
                        code = getattr(getattr(error, "response", None), "status_code", None)
                        record(
                            fetch_url,
                            {
                                "timeout": "network",
                                "unknown": "network",
                                "blocked": "access-restricted",
                                "content": "content-invalid",
                            }.get(kind, kind),
                            code or (200 if str(error) in ("blocked", "not-found") else None),
                        )
                        last_error = error
                if document is None or successful_fetch_url is None:
                    raise last_error or RuntimeError("Source has no configured collection URL.")
                source = session.scalars(
                    select(SourceRecord)
                    .where(
                        SourceRecord.id == claimed_source_id,
                        SourceRecord.fetch_lease_token == lease_token,
                    )
                    .with_for_update()
                ).first()
                if source is None:
                    session.rollback()
                    failed += 1
                    if progress:
                        progress()
                    continue
                source.etag = document.etag
                source.last_modified = document.last_modified
                source.last_successful_fetch_url = successful_fetch_url
                if document.not_modified:
                    snapshot = session.scalars(
                        select(DocumentSnapshotRecord)
                        .where(DocumentSnapshotRecord.source_id == source.id)
                        .order_by(
                            DocumentSnapshotRecord.observed_at.desc(),
                            DocumentSnapshotRecord.id.desc(),
                        )
                        .limit(1)
                    ).first()
                    session.add(
                        IngestionRunRecord(
                            id=run_id,
                            source_id=source.id,
                            started_at=started,
                            finished_at=datetime.now(UTC),
                            status="succeeded",
                            change_type="unchanged",
                            snapshot_id=snapshot.id if snapshot else None,
                        )
                    )
                    unchanged += 1
                else:
                    result = self.ingestion.ingest_document(
                        session,
                        source.id,
                        DocumentIngestRequest(content=document.content),
                        commit=False,
                    )
                    run_id = result.run_id
                    if result.change_type == "unchanged":
                        next(a for a in attempts if a["adopted"])["outcome"] = "unchanged"
                    if result and result.change_type == "unchanged":
                        unchanged += 1
                    else:
                        succeeded += 1
                    discovery = discover_release_leads(session, source, document, current)
                    if discovery.deferred:
                        from .database import AuditLogRecord

                        session.add(
                            AuditLogRecord(
                                actor="system@ai-radar.local",
                                action="discovery.deferred",
                                target_type="document_snapshot",
                                target_id=result.snapshot_id,
                                detail_json="{}",
                                created_at=datetime.now(UTC),
                            )
                        )
                        # The next scheduled fetch needs links from the body to
                        # review deferred leads, even if the index is unchanged.
                        source.etag = None
                        source.last_modified = None
                persist(run_id)
                source.last_seen_at = datetime.now(UTC)
                source.consecutive_failures = 0
                source.last_fetch_error = None
                source.failure_kind = None
                source.auto_paused_at = None
                source.next_fetch_at = current + timedelta(minutes=source.fetch_interval_minutes)
                source.fetch_lease_token = None
                source.fetch_lease_expires_at = None
                session.commit()
            except Exception as error:  # noqa: BLE001 - one failed source must not stop the batch
                session.rollback()
                source = session.scalars(
                    select(SourceRecord)
                    .where(
                        SourceRecord.id == claimed_source_id,
                        SourceRecord.fetch_lease_token == lease_token,
                    )
                    .with_for_update()
                ).first()
                if source is not None:
                    source.consecutive_failures += 1
                    source.last_fetch_error = str(error)[:2000]
                    source.failure_kind = classify_fetch_failure(error)
                    retry_minutes = min(
                        self.retry_base_minutes * (2 ** (source.consecutive_failures - 1)),
                        self.retry_max_minutes,
                        source.fetch_interval_minutes,
                    )
                    if (
                        source.failure_kind in PERMANENT_FETCH_FAILURE_KINDS
                        and source.consecutive_failures >= 3
                    ):
                        source.auto_paused_at = datetime.now(UTC)
                        source.next_fetch_at = None
                    else:
                        source.next_fetch_at = current + timedelta(minutes=retry_minutes)
                    source.fetch_lease_token = None
                    source.fetch_lease_expires_at = None
                    session.add(
                        IngestionRunRecord(
                            id=run_id,
                            source_id=claimed_source_id,
                            started_at=started,
                            finished_at=datetime.now(UTC),
                            status="failed",
                            change_type="failed",
                            error=str(error)[:2000],
                        )
                    )
                    persist(run_id)
                    session.commit()
                else:
                    session.rollback()
                failed += 1
                failed_source_ids.append(claimed_source_id)
            if progress:
                progress()
            if requested_source_id is not None:
                break
        return SchedulerRunSummary(
            due=due,
            succeeded=succeeded,
            unchanged=unchanged,
            failed=failed,
            failed_source_ids=failed_source_ids,
        )
