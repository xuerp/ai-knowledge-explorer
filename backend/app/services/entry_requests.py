import json
from datetime import UTC, datetime

from sqlalchemy.orm import Session

from ..auth import Principal
from ..database import DocumentSnapshotRecord, EntryRequestRecord
from ..entry_request_automation import (
    automation_candidates,
    clear_budget_wait,
    close_reviewed_requests,
    collection_url,
    mark_budget_wait,
    record_outcome,
    reopen_allowed_skips,
    request_kind,
    request_source,
    skip_reason,
)
from ..extraction import ExtractionBudgetUnavailable
from ..schemas import DocumentIngestRequest

AUTOMATION = Principal(subject="automation", email="automation@ai-radar.local", role="admin")


class EntryRequestServices:
    def run_entry_request_automation(
        self, session: Session, slots: int, *, now: datetime | None = None
    ) -> dict[str, object]:
        """Fetch and extract open entry requests within the given daily slots.

        Each attempted request uses one slot, like a scheduled snapshot. Requests
        that cannot be handled (no official page, host not allow-listed) are
        marked skipped without using a slot.
        """
        current = now or datetime.now(UTC)
        summary: dict[str, object] = {
            "attempted": 0,
            "candidatesCreated": 0,
            "noEvidence": 0,
            "skipped": 0,
            "failed": 0,
            "closed": close_reviewed_requests(
                session, current, {e.id for e in self.get_public_snapshot(session).entities}
            ),
        }
        allowed = self.fetcher.allowed_hosts
        clear_budget_wait(session)
        for row in reopen_allowed_skips(session, allowed):
            # The host was added to the allow-list after the skip: retry now.
            row.auto_state = None
            row.auto_detail = None
        session.commit()
        for row in automation_candidates(session, current, slots + 20):
            reason = skip_reason(row, allowed)
            if reason:
                record_outcome(row, "skipped", reason, current)
                session.commit()
                summary["skipped"] = int(summary["skipped"]) + 1
                continue
            if int(summary["attempted"]) >= slots:
                break
            if not self.attempt_entry_request(session, row, current, summary):
                break
        return summary

    def create_requested_entry(
        self,
        session: Session,
        row: EntryRequestRecord,
        source,
        snapshot: DocumentSnapshotRecord,
    ) -> None:
        """Add the agent, app or framework a visitor asked for, before its facts.

        Models keep their own rule (a release fact adds them). Any other category
        is added when its official page names it verbatim and the catalog has no
        entry of that name; facts from the page then attach to it. It can be
        withdrawn like a model added from review.
        """
        from fastapi import HTTPException

        from ..entity_aliases import normalize_entity_alias
        from ..entity_editor import EntityCreate, EntityEditFields, new_entry
        from ..entry_request_models import request_category
        from ..schemas import EntityKnowledge, LocalizedText

        if json.loads(row.context_json or "{}").get("directoryIntent"):
            return
        category = request_category(row.entity_type)
        name = " ".join((row.name or "").split())
        if not category or category == "model" or row.target_id or len(name) < 2:
            return
        from ..request_identity import matches

        if (
            request_kind(row) not in {"visitor", "release"}
            or row.origin == "unknown"
            or matches(session, name)
        ):
            return
        if name.casefold() not in " ".join((snapshot.content_text or "").split()).casefold():
            return
        entities = self.get_catalog_snapshot(session).entities
        key = normalize_entity_alias(name)
        if any(
            key in {normalize_entity_alias(value) for value in (e.name.en, e.name.zh, e.slug)}
            or key in {normalize_entity_alias(value) for value in e.aliases or []}
            for e in entities
        ):
            return
        try:
            entry = new_entry(
                entities,
                EntityCreate(
                    fields=EntityEditFields(name_en=name, name_zh=name, category=category)
                ),
                datetime.now(UTC).date().isoformat(),
            )
        except HTTPException:
            return  # A name that cannot become an entry stays with staff.
        entry.summary = LocalizedText(
            zh=f"{name}，按访客请求从官方页面收录，资料待审核补充。",
            en=f"{name}, added from its official page on request; details pending review.",
        )
        entry.knowledge = EntityKnowledge(
            introduction=[],
            significance=LocalizedText(zh="", en=""),
            key_points=[],
            use_cases=[],
            limitations=[],
            official_url=source.url,
        )
        created = self.repository.upsert_entity(session, entry)
        row.target_id = row.entity_id = created.id
        self.audit.record(
            session,
            AUTOMATION,
            # Same action as review-created models, so the existing withdraw works.
            "catalog.entity.created-from-review",
            "entity",
            created.id,
            {"entryRequestId": row.id, "category": category, "name": name},
        )
        session.flush()

    def attempt_entry_request(
        self,
        session: Session,
        row: EntryRequestRecord,
        current: datetime,
        summary: dict[str, object],
    ) -> bool:
        """Handle one request. Returns False when the budget stops the cycle."""
        request_id = row.id
        kind = request_kind(row)
        summary["attempted"] = int(summary["attempted"]) + 1
        try:
            source = request_source(session, row, current)

            def reserve():
                # The same reservation as scheduled extraction, so daily slots are shared.
                self.audit.record(
                    session,
                    AUTOMATION,
                    "extraction.reserved",
                    "entry_request",
                    request_id,
                    {"sourceId": source.id, "kind": kind},
                )
                session.commit()
                self.create_requested_entry(session, row, source, snapshot)

            document = self.fetcher.fetch(collection_url(row.source_url))
            if not document.content.strip():
                record_outcome(row, "failed", "正文不可用，请核实页面。", current)
                session.commit()
                summary["failed"] = int(summary["failed"]) + 1
                return True
            ingested = self.ingestion.ingest_document(
                session, source.id, DocumentIngestRequest(content=document.content)
            )
            snapshot = session.get(DocumentSnapshotRecord, ingested.snapshot_id)
            stats = {}
            created, duplicates = self.create_extraction_candidates(
                session,
                source,
                snapshot,
                self.app_settings.auto_extraction_max_candidates_per_snapshot,
                requested=True,
                reserve=reserve,
                actor=AUTOMATION,
                stats=stats,
                now=current,
                requested_model=row.name if row.entity_type == "model" else None,
            )
        except ExtractionBudgetUnavailable as error:
            session.rollback()
            summary["attempted"] = int(summary["attempted"]) - 1
            summary["pausedReason"] = "monetary-budget-unavailable"
            summary["budgetReason"] = error.reason
            self.audit.record(
                session,
                AUTOMATION,
                "entry-request.auto-failed",
                "entry_request",
                request_id,
                {"kind": kind, "error": str(error)[:300]},
            )
            mark_budget_wait(session, error.reason)
            session.commit()
            return False
        except Exception as error:  # noqa: BLE001 - keep the request for a later retry
            session.rollback()
            row = session.get(EntryRequestRecord, request_id)
            record_outcome(row, "failed", "自动处理失败：" + str(error)[:300], current)
            self.audit.record(
                session,
                AUTOMATION,
                "entry-request.auto-failed",
                "entry_request",
                request_id,
                {"kind": kind, "error": str(error)[:300]},
            )
            session.commit()
            summary["failed"] = int(summary["failed"]) + 1
            return True
        row = session.get(EntryRequestRecord, request_id)
        ids = [item.id for item in created]
        if stats["avoided"]:
            summary["attempted"] = int(summary["attempted"]) - 1
            summary["skipped"] = int(summary["skipped"]) + 1
        if not ids:
            row.context_json = json.dumps(
                {**json.loads(row.context_json or "{}"), "manualReview": True}
            )
        if not ids and (stats["removed"] or stats["details"]):
            record_outcome(
                row, "no-evidence", "命中过滤规则，未新增候选，请人工核对。", current, []
            )
        elif ids:
            detail = f"已从官方页面生成 {len(ids)} 条待审事实，审核通过后会进入知识库。"
            record_outcome(row, "candidates", detail, current, ids)
            summary["candidatesCreated"] = int(summary["candidatesCreated"]) + len(ids)
        else:
            detail = (
                "官方页面里的事实都已收录或已在审核中，没有新增内容。"
                if duplicates
                else "官方页面里没有找到能逐字核对的事实，需要人工确认。"
            )
            record_outcome(row, "no-evidence", detail, current, [])
            summary["noEvidence"] = int(summary["noEvidence"]) + 1
        self.audit.record(
            session,
            AUTOMATION,
            "entry-request.filtered" if stats["avoided"] else "entry-request.auto-handled",
            "entry_request",
            request_id,
            {
                "kind": kind,
                "sourceId": source.id,
                "candidateIds": ids,
                "duplicatesSkipped": duplicates,
                "providerCall": self.extraction.call_metadata(),
            },
        )
        session.commit()
        return True
