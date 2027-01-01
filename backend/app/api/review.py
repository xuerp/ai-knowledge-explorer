import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select, update

from .. import extraction_filter as feedback
from ..application_rules import review_decision_note, review_item_is_deterministically_invalid
from ..auto_approval_shadow import auto_approval_shadow_report
from ..database import (
    AuditLogRecord,
    DocumentSnapshotRecord,
    PublicationRecordRow,
    ReviewJobRecord,
)
from ..entity_linkage import audit_claim_entity_links, classify_unlinked_claim
from ..lifecycle_sync import revert_lifecycle_update
from ..model_lifecycle import (
    RETIRED_MODEL_REASON,
    is_retired_model_outdated_fact,
    retired_entity_ids,
)
from ..quality import (
    AMBIGUOUS_ENTITY_REASON,
    claim_semantic_fingerprint,
    conflict_review_reason,
)
from ..rag import (
    LexicalRagRetriever,
)
from ..repository import OPEN_REVIEW_STATUSES
from ..review_feedback import disputed, policy
from ..review_revision import create_revision
from ..schemas import (
    AutoApprovalShadowReport,
    CandidateAssessment,
    CandidateCreate,
    Claim,
    ClaimEntityAuditReport,
    ClaimEntityRepairItem,
    ClaimEntityRepairReport,
    ClaimEntityRepairRequest,
    ClaimEntityResolutionRequest,
    ClaimEntityResolutionResult,
    Entity,
    LocalizedText,
    PublicationRecord,
    RelationClaimAuditReport,
    RelationClaimRepairItem,
    RelationClaimRepairReport,
    RelationClaimRepairRequest,
    ReviewBatchApproval,
    ReviewBatchDecision,
    ReviewDecision,
    ReviewInventoryReport,
    ReviewLifecycleDecision,
    ReviewPublicationStateRequest,
    ReviewQueueItem,
    ReviewRevisionRequest,
    SpecAdoption,
    SpecUpdateCandidate,
)
from ..spec_verification import (
    adopt_spec,
    card_value,
    spec_field_for,
    spec_update_candidates,
)
from .dependencies import AdminDependency, ReviewerDependency, ServicesDependency, SessionDependency

router = APIRouter()


@router.post(
    "/api/v2/admin/review-candidates/assess",
    response_model=CandidateAssessment,
)
def assess_review_candidate(
    services: ServicesDependency,
    payload: CandidateCreate,
    _: ReviewerDependency,
    session: SessionDependency,
) -> CandidateAssessment:
    return services.quality_gate.assess(payload, services.get_catalog_snapshot(session))


@router.post(
    "/api/v2/admin/review-candidates",
    response_model=ReviewQueueItem,
    status_code=status.HTTP_201_CREATED,
)
def submit_review_candidate(
    services: ServicesDependency,
    payload: CandidateCreate,
    principal: ReviewerDependency,
    session: SessionDependency,
) -> ReviewQueueItem:
    evidence_ids = {item.id for item in payload.evidence}
    if not set(payload.claim.source_ids).issubset(evidence_ids):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Every claim source id must be included in the submitted evidence.",
        )
    snapshot = services.get_catalog_snapshot(session)
    assessment = services.quality_gate.assess(payload, snapshot)
    if assessment.resolved_entity_id and not payload.entity_id:
        payload = payload.model_copy(update={"entity_id": assessment.resolved_entity_id})
    reason = None
    if assessment.conflicting_claim_ids:
        reason = conflict_review_reason(assessment.conflicting_claim_ids, snapshot)
    elif assessment.resolution == "ambiguous":
        reason = AMBIGUOUS_ENTITY_REASON
    row = services.ingestion.submit_candidate(
        session,
        payload,
        queue_status=assessment.queue_status,
        conflict_claim_ids=assessment.conflicting_claim_ids,
        review_reason=reason,
    )
    if not row:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A review candidate with this id already exists.",
        )
    services.audit.record(
        session,
        principal,
        "review.candidate.create",
        "review_job",
        row.id,
        {"claimId": row.claim_id},
    )
    session.commit()
    return services.repository.to_queue_item(row)


@router.post("/api/v2/admin/review-queue/{review_id}/revise", response_model=ReviewQueueItem)
def revise_review_candidate(
    services: ServicesDependency,
    review_id: str,
    payload: ReviewRevisionRequest,
    principal: ReviewerDependency,
    session: SessionDependency,
) -> ReviewQueueItem:
    feedback.serialize_writes(session)
    return create_revision(
        review_id,
        payload,
        principal,
        session,
        services.repository,
        services.quality_gate,
        services.audit,
        services.get_catalog_snapshot(session),
    )


@router.get("/api/v2/admin/review-queue", response_model=list[ReviewQueueItem])
def review_queue(
    services: ServicesDependency,
    response: Response,
    _: ReviewerDependency,
    session: SessionDependency,
    scope: Annotated[Literal["open", "history", "all", "disputed"], Query()] = "all",
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=500)] = 500,
) -> list[ReviewQueueItem]:
    response.headers["Cache-Control"] = "no-store"
    items = services.repository.queue(session, scope=scope, limit=limit, offset=offset)
    if any(item.conflict_claim_ids for item in items):
        snapshot = services.get_catalog_snapshot(session)
        claims = {c.id: c for c in snapshot.claims}
        evidence = {e.id: e for e in snapshot.evidence}
        for item in items:
            item.opposing_claims = [claims[i] for i in item.conflict_claim_ids if i in claims]
            item.opposing_evidence = [
                evidence[i] for c in item.opposing_claims for i in c.source_ids if i in evidence
            ]
    return items


class ConflictAction(BaseModel):
    expectedVersion: int = Field(ge=1)
    action: Literal["dispute", "resolve"]
    basis: str = Field(default="", max_length=500)
    idempotencyKey: str = Field(min_length=8, max_length=128)


@router.post("/api/v2/admin/review-queue/{review_id}/conflict")
def change_conflict(
    services: ServicesDependency,
    session: SessionDependency,
    actor: ReviewerDependency,
    review_id: str,
    payload: ConflictAction,
):
    row = session.scalar(
        select(ReviewJobRecord).where(ReviewJobRecord.id == review_id).with_for_update()
    )
    if not row:
        raise HTTPException(404, "Review job not found.")
    for raw in session.scalars(
        select(AuditLogRecord.detail_json).where(
            AuditLogRecord.target_id == review_id,
            AuditLogRecord.action.in_(("review.dispute", "review.resolve")),
        )
    ):
        previous = json.loads(raw)
        if previous.get("idempotencyKey") == payload.idempotencyKey:
            if previous != payload.model_dump():
                raise HTTPException(409, "操作内容已变更，请刷新。")
            return {
                "id": review_id,
                "version": payload.expectedVersion + 1,
                "disputed": payload.action == "dispute",
            }
    if payload.action == "resolve" and len(payload.basis.strip()) < 3:
        raise HTTPException(422, "请填写核验依据，至少 3 个字符。")
    if bool(disputed(session, [review_id])) == (payload.action == "dispute"):
        raise HTTPException(409, "核验状态已变更，请刷新。")
    changed = session.execute(
        update(ReviewJobRecord)
        .where(
            ReviewJobRecord.id == review_id,
            ReviewJobRecord.status.in_(OPEN_REVIEW_STATUSES),
            ReviewJobRecord.version == payload.expectedVersion,
        )
        .values(version=ReviewJobRecord.version + 1)
    )
    if not changed.rowcount:
        raise HTTPException(409, "审核任务已变更，请刷新。")
    services.audit.record(
        session, actor, "review." + payload.action, "review_job", review_id, payload.model_dump()
    )
    session.commit()
    return {
        "id": review_id,
        "version": payload.expectedVersion + 1,
        "disputed": payload.action == "dispute",
    }


def suggestions(services, session, rows, lock=False):
    held = disputed(session)
    snapshot = services.get_catalog_snapshot(session)
    history = feedback.load_history(session, {row.entity_id for row in rows}, lock)
    retired = retired_entity_ids(snapshot.entities)
    result = []
    now = datetime.now(UTC)
    for row in rows:
        item = services.repository.to_queue_item(row)
        claim = item.claim
        anchors = feedback.excerpt(item.evidence_items)
        outcome, match = feedback.decision(
            history, row.entity_id, claim, item.evidence_items, retired
        )
        reason = None
        basis = "证据或适用条件不足，请逐条核对"
        if row.dedup_status == "needs-check":
            basis = "待核日期、条件或新增来源"
        elif row.id in held or item.conflict_claim_ids or outcome == "dispute":
            basis = "待冲突核验"
        elif feedback.protected(claim) or (match and match.reason_category == "retired_model"):
            basis = "保留历史或生命周期事实"
        elif anchors and row.entity_id:
            if outcome == "rejected" and match.reason_category not in (None, "conflict"):
                reason = policy(match.reason_category)
                basis = "原文与历史驳回一致，未发现实质变化"
            else:
                rule = feedback.exclusion(claim.text.zh, now) or feedback.exclusion(
                    claim.text.en, now
                )
                replacement = feedback.replacement(claim, row.entity_id, snapshot, now)
                if replacement:
                    reason = "outdated"
                    basis = f"已生效的官方替代依据 {replacement}"
                elif rule and all(feedback.exclusion(a, now) == rule for a in anchors):
                    reason = rule
                    basis = "领取期限已过" if rule == "outdated" else "仅有推广内容"
        result.append(
            {
                "id": row.id,
                "version": row.version,
                "evidenceVersion": hashlib.sha256(
                    json.dumps(
                        [
                            row.evidence_json,
                            row.claim_json,
                            match.id if match else None,
                            match.version if match else None,
                            basis,
                        ]
                    ).encode()
                ).hexdigest(),
                "text": claim.text.zh,
                "reason": reason,
                "basis": basis,
                "match": match.id if match else None,
                "reviewedAt": match.reviewed_at if match else None,
                "dates": [claim.valid_from, claim.valid_to],
                "priorDates": [match_claim.valid_from, match_claim.valid_to]
                if match and (match_claim := Claim.model_validate_json(match.claim_json))
                else [],
                "sources": [
                    {"url": e.url, "excerpt": (e.source_excerpt or "")[:600]}
                    for e in item.evidence_items[:4]
                ],
            }
        )
    return result


@router.get("/api/v2/admin/review-feedback")
def preview(
    services: ServicesDependency,
    session: SessionDependency,
    _: ReviewerDependency,
    response: Response,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    response.headers["Cache-Control"] = "no-store"
    rows = session.scalars(
        select(ReviewJobRecord)
        .where(ReviewJobRecord.status.in_(OPEN_REVIEW_STATUSES))
        .order_by(ReviewJobRecord.created_at, ReviewJobRecord.id)
        .offset(offset)
        .limit(21)
    ).all()
    return {"items": suggestions(services, session, rows[:20]), "more": len(rows) > 20}


class FilterSelection(ReviewBatchDecision):
    evidence_version: str = Field(min_length=64, max_length=64)


class FilterBatch(BaseModel):
    items: list[FilterSelection] = Field(min_length=1, max_length=50)


@router.post("/api/v2/admin/review-queue/batch-reject")
def reject_selected(
    services: ServicesDependency,
    session: SessionDependency,
    actor: ReviewerDependency,
    payload: FilterBatch,
):
    selected = {i.id: i for i in payload.items}
    if len(selected) != len(payload.items) or len({i.reason_category for i in payload.items}) != 1:
        raise HTTPException(422, "请选择同一原因的不同任务。")
    feedback.serialize_writes(session)
    key = hashlib.sha256(payload.model_dump_json().encode()).hexdigest()
    replay = session.scalar(
        select(AuditLogRecord).where(
            AuditLogRecord.action == "review.filtered-batch", AuditLogRecord.target_id == key
        )
    )
    rows = session.scalars(
        select(ReviewJobRecord)
        .where(ReviewJobRecord.id.in_(selected))
        .order_by(ReviewJobRecord.id)
        .with_for_update()
    ).all()
    if replay:
        return [services.repository.to_queue_item(row) for row in rows]
    if len(rows) != len(selected) or any(
        row.status not in OPEN_REVIEW_STATUSES or row.version != selected[row.id].expected_version
        for row in rows
    ):
        raise HTTPException(409, "审核版本已变更，请刷新。")
    for item in suggestions(services, session, rows, True):
        if (
            not item["reason"]
            or item["reason"] != selected[item["id"]].reason_category
            or item["evidenceVersion"] != selected[item["id"]].evidence_version
        ):
            raise HTTPException(409, "过滤依据已变更，请刷新。")
    result = [
        services.decide_review(
            item.id,
            ReviewDecision(**item.model_dump(exclude={"id", "evidence_version"})),
            "rejected",
            actor,
            session,
            commit=False,
        )
        for item in payload.items
    ]
    services.audit.record(
        session, actor, "review.filtered-batch", "review_batch", key, {"ids": list(selected)}
    )
    session.commit()
    return result


@router.get("/api/v2/admin/review-feedback/runs")
def runs(
    session: SessionDependency,
    _: ReviewerDependency,
    response: Response,
    offset: Annotated[int, Query(ge=0)] = 0,
):
    response.headers["Cache-Control"] = "no-store"
    rows = session.scalars(
        select(AuditLogRecord)
        .where(AuditLogRecord.action == "extraction.feedback")
        .order_by(AuditLogRecord.id.desc())
        .offset(offset)
        .limit(11)
    ).all()
    results = []
    for row in rows[:10]:
        data = json.loads(row.detail_json)
        for detail in data["details"]:
            candidate = detail.pop("candidate", None)
            detail["text"] = (
                (candidate["claim"]["text"]["zh"] or candidate["claim"]["text"]["en"] or "原文候选")
                if candidate
                else None
            )
        results.append({"id": row.id, "at": row.created_at, **data})
    return {"items": results, "more": len(rows) > 10}


@router.post("/api/v2/admin/review-feedback/{run_id}/{index}/restore")
def restore(
    services: ServicesDependency,
    session: SessionDependency,
    actor: ReviewerDependency,
    run_id: int,
    index: int,
):
    feedback.serialize_writes(session)
    run = session.get(AuditLogRecord, run_id)
    if not run or run.action != "extraction.feedback":
        raise HTTPException(404, "未找到过滤记录。")
    details = json.loads(run.detail_json)["details"]
    if not 0 <= index < len(details) or "candidate" not in details[index]:
        raise HTTPException(422, "该段落仅支持人工核对。")
    detail = details[index]
    doc = session.get(DocumentSnapshotRecord, run.target_id)
    if not doc:
        raise HTTPException(409, "缺少原始快照。")
    start = detail["offset"]
    anchor = doc.content_text[start : start + detail["length"]]
    for lang in ("zh", "en"):
        if detail["candidate"]["claim"]["text"][lang] is None:
            detail["candidate"]["claim"]["text"][lang] = anchor
    original = CandidateCreate.model_validate(detail["candidate"])
    original.evidence[0].source_excerpt = anchor
    candidate = feedback.revision(original, "restore:" + original.model_dump_json() + ":" + doc.id)
    existing = session.get(ReviewJobRecord, candidate.id)
    if existing:
        return services.repository.to_queue_item(existing)
    snapshot = services.get_catalog_snapshot(session)
    assessment = services.quality_gate.assess(candidate, snapshot)
    fp = claim_semantic_fingerprint(candidate.claim, candidate.entity_id)
    if any(
        claim_semantic_fingerprint(c) == fp
        and feedback.same_fact(
            candidate.claim,
            candidate.evidence,
            c,
            [e for e in snapshot.evidence if e.id in c.source_ids],
            True,
        )
        for c in snapshot.claims
    ):
        raise HTTPException(409, "该事实已有发布记录，请核对。")
    for row in session.scalars(
        select(ReviewJobRecord).where(
            ReviewJobRecord.status.in_(OPEN_REVIEW_STATUSES),
            ReviewJobRecord.entity_id == candidate.entity_id,
        )
    ):
        old = Claim.model_validate_json(row.claim_json)
        if claim_semantic_fingerprint(old, row.entity_id)[:2] == fp[:2] and feedback.same_fact(
            candidate.claim,
            candidate.evidence,
            old,
            services.repository.approved_evidence(row),
            fp == claim_semantic_fingerprint(old, row.entity_id),
        ):
            return services.repository.to_queue_item(row)
    row = services.ingestion.submit_candidate(
        session,
        candidate,
        queue_status=assessment.queue_status,
        conflict_claim_ids=assessment.conflicting_claim_ids,
        review_reason="误过滤复核，请人工核实依据。",
        commit=False,
    )
    services.audit.record(
        session,
        actor,
        "review.filter-restore",
        "review_job",
        row.id,
        {"run": run_id, "index": index, "snapshotId": doc.id},
    )
    session.commit()
    return services.repository.to_queue_item(row)


@router.get(
    "/api/v2/admin/review-queue-inventory",
    response_model=ReviewInventoryReport,
)
def review_queue_inventory(
    services: ServicesDependency,
    _: ReviewerDependency,
    session: SessionDependency,
) -> ReviewInventoryReport:
    return services.review_queue_inventory(_, session)


@router.get(
    "/api/v2/admin/claim-entity-audit",
    response_model=ClaimEntityAuditReport,
)
def claim_entity_audit(
    services: ServicesDependency,
    response: Response,
    _: ReviewerDependency,
    session: SessionDependency,
) -> ClaimEntityAuditReport:
    response.headers["Cache-Control"] = "no-store"
    report = audit_claim_entity_links(services.get_catalog_snapshot(session))
    claim_ids = [item.claim_id for item in report.items]
    rows = session.scalars(
        select(ReviewJobRecord)
        .where(
            ReviewJobRecord.claim_id.in_(claim_ids),
            ReviewJobRecord.status == "approved",
            ReviewJobRecord.lifecycle_status == "current",
            ReviewJobRecord.publication_action != "merged-evidence",
        )
        .order_by(ReviewJobRecord.created_at.desc(), ReviewJobRecord.id.desc())
    ).all()
    row_by_claim_id: dict[str, ReviewJobRecord] = {}
    for row in rows:
        row_by_claim_id.setdefault(row.claim_id, row)
    return report.model_copy(
        update={
            "items": [
                item.model_copy(
                    update={
                        "review_job_id": row_by_claim_id[item.claim_id].id,
                        "version": row_by_claim_id[item.claim_id].version,
                    }
                )
                if item.claim_id in row_by_claim_id
                else item
                for item in report.items
            ]
        }
    )


@router.get(
    "/api/v2/admin/relation-claim-audit",
    response_model=RelationClaimAuditReport,
)
def relation_claim_audit(
    services: ServicesDependency,
    response: Response,
    _: ReviewerDependency,
    session: SessionDependency,
) -> RelationClaimAuditReport:
    response.headers["Cache-Control"] = "no-store"
    snapshot = services.get_catalog_snapshot(session)
    items = [
        services.assess_historical_relation_claim(session, row, snapshot)[0]
        for row in services.approved_relation_rows(session)
    ]
    return RelationClaimAuditReport(
        generated_at=datetime.now(UTC),
        total_relation_claims=len(items),
        linked_count=sum(item.status == "linked" for item in items),
        repairable_count=sum(item.status == "repairable" for item in items),
        manual_review_count=sum(item.status in {"review-required", "invalid"} for item in items),
        items=items,
    )


@router.post(
    "/api/v2/admin/relation-claim-repair",
    response_model=RelationClaimRepairReport,
)
def repair_historical_relations(
    services: ServicesDependency,
    payload: RelationClaimRepairRequest,
    principal: AdminDependency,
    session: SessionDependency,
) -> RelationClaimRepairReport:
    if payload.mode == "apply" and not payload.claim_ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Apply mode requires an explicit list of at most 50 relation claim ids.",
        )

    snapshot = services.get_catalog_snapshot(session)
    rows = services.approved_relation_rows(session, payload.claim_ids or None)
    items: list[RelationClaimRepairItem] = []
    repairable_count = 0
    repaired_count = 0
    for row in rows:
        assessment, proposed = services.assess_historical_relation_claim(session, row, snapshot)
        if assessment.status != "repairable" or proposed is None:
            items.append(
                RelationClaimRepairItem(
                    review_job_id=row.id,
                    claim_id=row.claim_id,
                    relation_id=assessment.relation_id,
                    status="skipped",
                    reason=assessment.reason,
                )
            )
            continue

        repairable_count += 1
        item_status: Literal["repairable", "repaired"] = "repairable"
        if payload.mode == "apply":
            services.repository.upsert_relation(session, proposed)
            services.audit.record(
                session,
                principal,
                "relation.claim.repair",
                "review_job",
                row.id,
                {
                    "claimId": row.claim_id,
                    "relationId": proposed.id,
                    "fromId": proposed.from_id,
                    "toId": proposed.to_id,
                    "kind": proposed.kind,
                    "method": "deterministic-history-repair",
                },
            )
            repaired_count += 1
            item_status = "repaired"
        items.append(
            RelationClaimRepairItem(
                review_job_id=row.id,
                claim_id=row.claim_id,
                relation_id=proposed.id,
                status=item_status,
                reason=assessment.reason,
            )
        )

    if payload.mode == "apply":
        session.commit()
    return RelationClaimRepairReport(
        generated_at=datetime.now(UTC),
        mode=payload.mode,
        total=len(items),
        repairable_count=repairable_count,
        repaired_count=repaired_count,
        items=items,
    )


@router.post(
    "/api/v2/admin/claim-entity-repair",
    response_model=ClaimEntityRepairReport,
)
def repair_claim_entities(
    services: ServicesDependency,
    payload: ClaimEntityRepairRequest,
    principal: AdminDependency,
    session: SessionDependency,
) -> ClaimEntityRepairReport:
    if payload.mode == "apply" and not payload.claim_ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Apply mode requires an explicit list of at most 50 claim ids.",
        )

    snapshot = services.get_catalog_snapshot(session)
    entity_ids = {entity.id for entity in snapshot.entities}
    statement = select(ReviewJobRecord).where(
        ReviewJobRecord.status == "approved",
        ReviewJobRecord.publication_action != "merged-evidence",
    )
    if payload.claim_ids:
        statement = statement.where(ReviewJobRecord.claim_id.in_(payload.claim_ids))
    rows = session.scalars(
        statement.order_by(ReviewJobRecord.created_at, ReviewJobRecord.id).limit(500)
    ).all()
    explicit_selection = bool(payload.claim_ids)
    items: list[ClaimEntityRepairItem] = []
    repairable_count = 0
    repaired_count = 0
    for row in rows:
        if row.entity_id in entity_ids:
            if explicit_selection:
                items.append(
                    ClaimEntityRepairItem(
                        review_job_id=row.id,
                        claim_id=row.claim_id,
                        previous_entity_id=row.entity_id,
                        proposed_entity_id=row.entity_id,
                        status="skipped",
                        reason="该 Claim 已关联合法实体，无需修复。",
                    )
                )
            continue
        try:
            claim = Claim.model_validate_json(row.claim_json)
        except (ValueError, TypeError, json.JSONDecodeError):
            items.append(
                ClaimEntityRepairItem(
                    review_job_id=row.id,
                    claim_id=row.claim_id,
                    previous_entity_id=row.entity_id,
                    status="skipped",
                    reason="Claim 结构无效，必须人工修复原始记录。",
                )
            )
            continue

        proposed_entity_id = claim.entity_id if claim.entity_id in entity_ids else None
        repair_reason = (
            "Claim 载荷已经包含合法实体，可以确定性同步到审核记录。"
            if proposed_entity_id
            else "主体精确命中唯一实体，允许确定性回填。"
        )
        classification = classify_unlinked_claim(
            claim.model_copy(update={"entity_id": None}),
            snapshot.entities,
        )
        if proposed_entity_id is None and classification.resolution == "deterministic":
            proposed_entity_id = classification.proposed_entity_id
        if proposed_entity_id is None:
            items.append(
                ClaimEntityRepairItem(
                    review_job_id=row.id,
                    claim_id=row.claim_id,
                    previous_entity_id=row.entity_id,
                    proposed_entity_id=classification.proposed_entity_id,
                    status="skipped",
                    reason=classification.reason,
                )
            )
            continue

        repairable_count += 1
        item_status: Literal["repairable", "repaired"] = "repairable"
        previous_entity_id = row.entity_id
        if payload.mode == "apply":
            row.entity_id = proposed_entity_id
            row.claim_json = claim.model_copy(
                update={"entity_id": proposed_entity_id}
            ).model_dump_json(by_alias=True)
            row.version += 1
            services.audit.record(
                session,
                principal,
                "claim.entity.repair",
                "review_job",
                row.id,
                {
                    "claimId": row.claim_id,
                    "previousEntityId": previous_entity_id,
                    "entityId": proposed_entity_id,
                    "method": "deterministic",
                },
            )
            if row.lifecycle_status == "current":
                session.add(
                    PublicationRecordRow(
                        review_job_id=row.id,
                        claim_id=row.claim_id,
                        published_at=datetime.now(UTC),
                        actor=principal.email,
                    )
                )
            repaired_count += 1
            item_status = "repaired"
        items.append(
            ClaimEntityRepairItem(
                review_job_id=row.id,
                claim_id=row.claim_id,
                previous_entity_id=previous_entity_id,
                proposed_entity_id=proposed_entity_id,
                status=item_status,
                reason=repair_reason,
            )
        )

    if payload.mode == "apply":
        session.commit()
    return ClaimEntityRepairReport(
        generated_at=datetime.now(UTC),
        mode=payload.mode,
        total=len(items),
        repairable_count=repairable_count,
        repaired_count=repaired_count,
        items=items,
    )


@router.post(
    "/api/v2/admin/claim-entity-resolution",
    response_model=ClaimEntityResolutionResult,
)
def resolve_claim_entity_manually(
    services: ServicesDependency,
    payload: ClaimEntityResolutionRequest,
    principal: AdminDependency,
    session: SessionDependency,
) -> ClaimEntityResolutionResult:
    row = session.scalars(
        select(ReviewJobRecord)
        .where(
            ReviewJobRecord.claim_id == payload.claim_id,
            ReviewJobRecord.status == "approved",
            ReviewJobRecord.lifecycle_status == "current",
            ReviewJobRecord.publication_action != "merged-evidence",
        )
        .order_by(ReviewJobRecord.created_at.desc(), ReviewJobRecord.id.desc())
        .with_for_update()
    ).first()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Current approved claim not found.",
        )
    if row.version != payload.expected_version:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Review job version is {row.version}; refresh before correcting it.",
        )

    snapshot = services.get_catalog_snapshot(session)
    entity_ids = {entity.id for entity in snapshot.entities}
    if row.entity_id in entity_ids:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This claim already has a valid entity and cannot use the unlinked-claim correction flow.",
        )
    try:
        claim = Claim.model_validate_json(row.claim_json)
    except (ValueError, TypeError, json.JSONDecodeError) as error:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Claim structure is invalid and must be repaired before entity resolution.",
        ) from error

    previous_entity_id = row.entity_id
    now = datetime.now(UTC)
    relation_id: str | None = None
    if payload.action == "assign":
        if payload.entity_id not in entity_ids:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Assign mode requires an existing target entity id.",
            )
        row.entity_id = payload.entity_id
        row.claim_json = claim.model_copy(update={"entity_id": payload.entity_id}).model_dump_json(
            by_alias=True
        )
        audit_action = "claim.entity.manual-assign"
        result_status: Literal["assigned", "retracted"] = "assigned"
        lifecycle_status: Literal["current", "retracted"] = "current"
    else:
        if payload.entity_id is not None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="Retract mode does not accept an entity id.",
            )
        row.lifecycle_status = "retracted"
        audit_action = "claim.entity.retract-unlinked"
        result_status = "retracted"
        lifecycle_status = "retracted"

    row.review_reason = payload.reason
    row.reviewed_at = now
    row.reviewed_by = principal.email
    row.version += 1
    if payload.action == "assign":
        relation = services.repository.relation_from_approved_claim(session, row)
        if relation is not None:
            services.repository.upsert_relation(session, relation)
            relation_id = relation.id
    services.audit.record(
        session,
        principal,
        audit_action,
        "review_job",
        row.id,
        {
            "claimId": row.claim_id,
            "previousEntityId": previous_entity_id,
            "entityId": row.entity_id,
            "lifecycleStatus": row.lifecycle_status,
            "reason": payload.reason,
            "relationId": relation_id,
        },
    )
    session.add(
        PublicationRecordRow(
            review_job_id=row.id,
            claim_id=row.claim_id,
            published_at=now,
            actor=principal.email,
        )
    )
    session.commit()
    return ClaimEntityResolutionResult(
        review_job_id=row.id,
        claim_id=row.claim_id,
        status=result_status,
        previous_entity_id=previous_entity_id,
        entity_id=row.entity_id,
        lifecycle_status=lifecycle_status,
        version=row.version,
    )


@router.post(
    "/api/v2/admin/review-queue/batch-approve",
    response_model=list[ReviewQueueItem],
)
def batch_approve_reviews(
    services: ServicesDependency,
    approval: ReviewBatchApproval,
    actor: ReviewerDependency,
    session: SessionDependency,
) -> list[ReviewQueueItem]:
    item_ids = [item.id for item in approval.items]
    if len(item_ids) != len(set(item_ids)):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="A review job can appear only once in a batch.",
        )
    decisions: list[ReviewQueueItem] = []
    try:
        for item in approval.items:
            decisions.append(
                services.decide_review(
                    item.id,
                    ReviewDecision(
                        expected_version=item.expected_version,
                        reason=item.reason,
                    ),
                    "approved",
                    actor,
                    session,
                    commit=False,
                    batch_safe_only=True,
                )
            )
        session.commit()
    except Exception:
        session.rollback()
        raise
    return decisions


@router.post(
    "/api/v2/admin/review-queue/batch-merge-duplicates",
    response_model=list[ReviewQueueItem],
)
def batch_merge_duplicate_reviews(
    services: ServicesDependency,
    actor: ReviewerDependency,
    session: SessionDependency,
    limit: Annotated[int, Query(ge=1, le=50)] = 50,
) -> list[ReviewQueueItem]:
    target_rows = session.scalars(
        select(ReviewJobRecord)
        .where(
            ReviewJobRecord.status == "approved",
            ReviewJobRecord.lifecycle_status == "current",
            ReviewJobRecord.publication_action != "merged-evidence",
        )
        .order_by(ReviewJobRecord.reviewed_at.desc())
    ).all()
    targets_by_fingerprint: dict[tuple[str, str, str, str, str], ReviewJobRecord] = {}
    for target in target_rows:
        fingerprint = claim_semantic_fingerprint(
            services.repository.approved_claim(target),
            target.entity_id,
        )
        targets_by_fingerprint.setdefault(fingerprint, target)

    open_rows = session.scalars(
        select(ReviewJobRecord)
        .where(ReviewJobRecord.status.in_(OPEN_REVIEW_STATUSES))
        .order_by(ReviewJobRecord.created_at.desc())
    ).all()
    merged: list[ReviewQueueItem] = []
    held = disputed(session)
    try:
        for row in open_rows:
            if row.id in held:
                continue
            item = services.repository.to_queue_item(row)
            target = targets_by_fingerprint.get(
                claim_semantic_fingerprint(item.claim, item.entity_id)
            )
            if (
                target is None
                or target.id == row.id
                or not feedback.same_fact(
                    item.claim,
                    item.evidence_items,
                    services.repository.approved_claim(target),
                    services.repository.approved_evidence(target),
                    True,
                )
            ):
                continue
            digest = hashlib.sha256(f"{row.id}:{row.version}".encode()).hexdigest()[:32]
            merged.append(
                services.decide_claim_lifecycle(
                    row.id,
                    ReviewLifecycleDecision(
                        expected_version=row.version,
                        target_claim_id=target.claim_id,
                        expected_target_version=target.version,
                        idempotency_key=f"queue-deduplicate-{digest}",
                        reason="确定性队列治理：语义完全相同，已将新证据合并到当前事实。",
                    ),
                    "merged-evidence",
                    actor,
                    session,
                    commit=False,
                )
            )
            if len(merged) >= limit:
                break
        session.commit()
    except Exception:
        session.rollback()
        raise
    return merged


@router.post(
    "/api/v2/admin/review-queue/batch-reject-invalid",
    response_model=list[ReviewQueueItem],
)
def batch_reject_invalid_reviews(
    services: ServicesDependency,
    actor: ReviewerDependency,
    session: SessionDependency,
    limit: Annotated[int, Query(ge=1, le=50)] = 50,
) -> list[ReviewQueueItem]:
    open_rows = session.scalars(
        select(ReviewJobRecord)
        .where(ReviewJobRecord.status.in_(OPEN_REVIEW_STATUSES))
        .order_by(ReviewJobRecord.created_at.asc())
    ).all()
    rejected: list[ReviewQueueItem] = []
    held = disputed(session)
    try:
        for row in open_rows:
            if row.id in held:
                continue
            item = services.repository.to_queue_item(row)
            if not review_item_is_deterministically_invalid(item):
                continue
            rejected.append(
                services.decide_review(
                    row.id,
                    ReviewDecision(
                        expected_version=row.version,
                        reason_category=(
                            "entity_issue" if not item.entity_id else "unsupported_evidence"
                        ),
                        reason="确定性队列治理：候选缺少可发布实体或直接证据。",
                    ),
                    "rejected",
                    actor,
                    session,
                    commit=False,
                )
            )
            if len(rejected) >= limit:
                break
        session.commit()
    except Exception:
        session.rollback()
        raise
    return rejected


@router.post(
    "/api/v2/admin/review-queue/batch-reject-retired",
    response_model=list[ReviewQueueItem],
)
def batch_reject_retired_model_reviews(
    services: ServicesDependency,
    actor: ReviewerDependency,
    session: SessionDependency,
    limit: Annotated[int, Query(ge=1, le=50)] = 50,
) -> list[ReviewQueueItem]:
    """Reject open facts about retired models, keeping their lifecycle facts."""
    retired_ids = retired_entity_ids(services.get_catalog_snapshot(session).entities)
    open_rows = session.scalars(
        select(ReviewJobRecord)
        .where(ReviewJobRecord.status.in_(OPEN_REVIEW_STATUSES))
        .order_by(ReviewJobRecord.created_at.asc())
    ).all()
    rejected: list[ReviewQueueItem] = []
    held = disputed(session)
    try:
        for row in open_rows:
            if row.id in held:
                continue
            claim = Claim.model_validate_json(row.claim_json)
            if not is_retired_model_outdated_fact(row.entity_id, claim.predicate, retired_ids):
                continue
            rejected.append(
                services.decide_review(
                    row.id,
                    ReviewDecision(
                        expected_version=row.version,
                        reason_category="outdated",
                        reason=RETIRED_MODEL_REASON,
                    ),
                    "rejected",
                    actor,
                    session,
                    commit=False,
                )
            )
            if len(rejected) >= limit:
                break
        session.commit()
    except Exception:
        session.rollback()
        raise
    return rejected


@router.post(
    "/api/v2/admin/review-queue/batch-verify-automation",
    response_model=list[ReviewQueueItem],
)
def batch_verify_automation_reviews(
    services: ServicesDependency,
    verification: ReviewBatchApproval,
    actor: ReviewerDependency,
    session: SessionDependency,
) -> list[ReviewQueueItem]:
    item_ids = [item.id for item in verification.items]
    if len(item_ids) != len(set(item_ids)):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="A review job can appear only once in a batch.",
        )
    verified: list[ReviewQueueItem] = []
    try:
        for item in verification.items:
            row = session.scalar(
                select(ReviewJobRecord).where(ReviewJobRecord.id == item.id).with_for_update()
            )
            if row is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Review job not found.",
                )
            if (
                row.status == "approved"
                and row.reviewed_by
                and row.reviewed_by != "automation@ai-radar.local"
            ):
                verified.append(services.repository.to_queue_item(row))
                continue
            if row.status != "approved" or row.reviewed_by != "automation@ai-radar.local":
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=("Only an approved automation review can receive human verification."),
                )
            if row.version != item.expected_version:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Review job version is {row.version}; refresh before verifying.",
                )
            if not services.repository.to_queue_item(row).evidence_ids:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="An approved claim cannot be verified without evidence.",
                )
            row.reviewed_at = datetime.now(UTC)
            row.reviewed_by = actor.email
            row.reason_category = None
            note = review_decision_note(item)
            row.review_reason = note
            row.version += 1
            services.repository.persist_approved_verification(row)
            services.audit.record(
                session,
                actor,
                "review.human_verified",
                "review_job",
                row.id,
                {"claimId": row.claim_id, "reason": note, "reasonNote": note},
            )
            verified.append(services.repository.to_queue_item(row))
        session.commit()
    except Exception:
        session.rollback()
        raise
    return verified


@router.post(
    "/api/v2/admin/review-queue/{review_id}/approve",
    response_model=ReviewQueueItem,
)
def approve_review(
    services: ServicesDependency,
    review_id: str,
    decision: ReviewDecision,
    actor: ReviewerDependency,
    session: SessionDependency,
) -> ReviewQueueItem:
    return services.decide_review(review_id, decision, "approved", actor, session)


@router.post(
    "/api/v2/admin/review-queue/{review_id}/merge-evidence",
    response_model=ReviewQueueItem,
)
def merge_review_evidence(
    services: ServicesDependency,
    review_id: str,
    decision: ReviewLifecycleDecision,
    actor: ReviewerDependency,
    session: SessionDependency,
) -> ReviewQueueItem:
    return services.decide_claim_lifecycle(
        review_id,
        decision,
        "merged-evidence",
        actor,
        session,
    )


@router.post(
    "/api/v2/admin/review-queue/{review_id}/approve-superseding",
    response_model=ReviewQueueItem,
)
def approve_superseding_review(
    services: ServicesDependency,
    review_id: str,
    decision: ReviewLifecycleDecision,
    actor: ReviewerDependency,
    session: SessionDependency,
) -> ReviewQueueItem:
    return services.decide_claim_lifecycle(
        review_id,
        decision,
        "superseding",
        actor,
        session,
    )


@router.post(
    "/api/v2/admin/review-queue/{review_id}/publication-state",
    response_model=ReviewQueueItem,
)
def change_review_publication_state(
    services: ServicesDependency,
    review_id: str,
    payload: ReviewPublicationStateRequest,
    actor: ReviewerDependency,
    session: SessionDependency,
) -> ReviewQueueItem:
    row = session.scalar(
        select(ReviewJobRecord).where(ReviewJobRecord.id == review_id).with_for_update()
    )
    if row is None:
        raise HTTPException(status_code=404, detail="Review job not found.")
    if row.version != payload.expected_version:
        raise HTTPException(status_code=409, detail="Review version changed; refresh first.")
    if row.status != "approved" or row.publication_action == "merged-evidence":
        raise HTTPException(
            status_code=409,
            detail="Only approved standalone claims can change publication state.",
        )
    expected_state = "current" if payload.action == "retract" else "retracted"
    target_state = "retracted" if payload.action == "retract" else "current"
    if row.lifecycle_status != expected_state:
        raise HTTPException(status_code=409, detail="This lifecycle state cannot use this action.")
    reason = payload.reason.strip()
    if len(reason) < 3:
        raise HTTPException(status_code=422, detail="A meaningful reason is required.")
    if payload.action == "restore":
        services.require_publishable_entity(row, session)
        queue_item = services.repository.to_queue_item(row)
        # Human-reviewed claims can synthesize several source excerpts; the
        # literal subject/value rule is only appropriate for automatic approval.
        evidence_by_id = {item.id: item for item in queue_item.evidence_items}
        if not queue_item.claim.source_ids or any(
            source_id not in evidence_by_id
            or not evidence_by_id[source_id].url.strip()
            or not (evidence_by_id[source_id].source_excerpt or "").strip()
            for source_id in queue_item.claim.source_ids
        ):
            raise HTTPException(
                status_code=422, detail="Restoring requires reviewed source excerpts."
            )
    changed = session.execute(
        update(ReviewJobRecord)
        .where(
            ReviewJobRecord.id == review_id,
            ReviewJobRecord.version == payload.expected_version,
            ReviewJobRecord.status == "approved",
            ReviewJobRecord.lifecycle_status == expected_state,
        )
        .values(
            lifecycle_status=target_state,
            version=ReviewJobRecord.version + 1,
            review_reason=reason,
            reviewed_by=actor.email,
            reviewed_at=datetime.now(UTC),
        )
    )
    if changed.rowcount != 1:
        raise HTTPException(status_code=409, detail="Review changed concurrently; refresh first.")
    session.expire(row)
    session.refresh(row)
    services.audit.record(
        session,
        actor,
        f"review.{payload.action}",
        "review_job",
        row.id,
        {
            "claimId": row.claim_id,
            "reason": reason,
            "lifecycleStatus": target_state,
            "previousLifecycleStatus": expected_state,
            "version": row.version,
        },
    )
    session.add(
        PublicationRecordRow(
            review_job_id=row.id,
            claim_id=row.claim_id,
            published_at=row.reviewed_at,
            actor=actor.email,
        )
    )
    # Synchronize local documents only; lifecycle changes must not invoke an embedding API.
    LexicalRagRetriever(include_derived_knowledge=False).sync_snapshot(
        session, services.repository.public_snapshot(session)
    )
    session.commit()
    return services.repository.to_queue_item(row)


class EntityWithdrawal(BaseModel):
    reason: str = Field(min_length=3, max_length=500)


@router.post("/api/v2/admin/entities/{entity_id}/withdraw")
def withdraw_review_created_entity(
    services: ServicesDependency,
    entity_id: str,
    payload: EntityWithdrawal,
    actor: AdminDependency,
    session: SessionDependency,
) -> dict[str, int]:
    """Remove a model that was added from review, e.g. one added automatically by mistake."""
    counts = services.withdraw_created_entity(entity_id, payload.reason.strip(), session, actor)
    session.flush()
    LexicalRagRetriever(include_derived_knowledge=False).sync_snapshot(
        session, services.repository.public_snapshot(session)
    )
    session.commit()
    return counts


@router.post("/api/v2/admin/entities/{entity_id}/lifecycle/revert", response_model=Entity)
def revert_entity_lifecycle(
    services: ServicesDependency,
    entity_id: str,
    actor: AdminDependency,
    session: SessionDependency,
) -> Entity:
    """Undo the stage and shutdown date an approved lifecycle fact wrote to a model."""
    try:
        entity = revert_lifecycle_update(session, entity_id, services.audit, actor)
    except LookupError as error:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(error)) from error
    except ValueError as error:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(error)) from error
    session.commit()
    return entity


@router.post(
    "/api/v2/admin/review-queue/{review_id}/reject",
    response_model=ReviewQueueItem,
)
def reject_review(
    services: ServicesDependency,
    review_id: str,
    decision: ReviewDecision,
    actor: ReviewerDependency,
    session: SessionDependency,
) -> ReviewQueueItem:
    return services.decide_review(review_id, decision, "rejected", actor, session)


@router.get(
    "/api/v2/admin/publication-history",
    response_model=list[PublicationRecord],
)
def publication_history(
    services: ServicesDependency,
    _: ReviewerDependency,
    session: SessionDependency,
) -> list[PublicationRecord]:
    return services.repository.publication_history(session)


@router.get(
    "/api/v2/admin/auto-approval-shadow",
    response_model=AutoApprovalShadowReport,
)
def auto_approval_shadow(
    services: ServicesDependency,
    response: Response,
    _: AdminDependency,
    session: SessionDependency,
) -> AutoApprovalShadowReport:
    """Read-only: what grounded-relation auto-approval would have done to past decisions."""
    response.headers["Cache-Control"] = "no-store"
    return auto_approval_shadow_report(services, session)


@router.get(
    "/api/v2/admin/spec-update-candidates",
    response_model=list[SpecUpdateCandidate],
)
def spec_update_candidate_list(
    services: ServicesDependency,
    response: Response,
    _: ReviewerDependency,
    session: SessionDependency,
) -> list[SpecUpdateCandidate]:
    """Card fields whose latest reviewed fact differs from the curated value."""
    response.headers["Cache-Control"] = "no-store"
    return [
        SpecUpdateCandidate(
            entity_id=entity.id,
            entity_name=entity.name,
            field=basis.field,
            card_value=basis.card_value,
            fact_value=basis.claim.object_or_value or "",
            claim_id=basis.claim.id,
            claim_text=LocalizedText(zh=basis.claim.text.zh, en=basis.claim.text.en),
            valid_from=basis.claim.valid_from,
            source_ids=list(basis.claim.source_ids),
        )
        for entity, basis in spec_update_candidates(services.get_catalog_snapshot(session))
    ]


@router.post("/api/v2/admin/spec-update-candidates/adopt", response_model=Entity)
def adopt_spec_update(
    services: ServicesDependency,
    payload: SpecAdoption,
    principal: AdminDependency,
    session: SessionDependency,
) -> Entity:
    from ..database import KnowledgeEntityRecord, SpecAdoptionEvent
    from ..spec_verification import normalized_spec, same_spec, spec_basis

    session.scalar(
        select(KnowledgeEntityRecord)
        .where(KnowledgeEntityRecord.id == payload.entity_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    snapshot = services.get_catalog_snapshot(session)
    entity = next((item for item in snapshot.entities if item.id == payload.entity_id), None)
    claim = next((item for item in snapshot.claims if item.id == payload.claim_id), None)
    if entity is None or claim is None or claim.entity_id != entity.id:
        raise HTTPException(status_code=404, detail="Entity or reviewed claim not found.")
    if spec_field_for(claim) != payload.field:
        raise HTTPException(status_code=422, detail="The claim does not describe this field.")
    previous = card_value(entity, payload.field)
    best = next((b for b in spec_basis(entity, snapshot.claims) if b.field == payload.field), None)
    if (
        not best
        or not best.differs
        or best.claim.id != claim.id
        or ("expected_value" in payload.model_fields_set and previous != payload.expected_value)
        or (
            "expected_claim_id" in payload.model_fields_set
            and claim.id != payload.expected_claim_id
        )
    ):
        raise HTTPException(status_code=409, detail="卡片或依据已变化，请刷新后核对。")
    value = (payload.value or claim.object_or_value or "").strip()
    actual = normalized_spec(payload.field, value)
    if actual is None or not same_spec(
        payload.field, actual, normalized_spec(payload.field, claim.object_or_value)
    ):
        raise HTTPException(status_code=422, detail="采纳值与当前依据不一致。")
    session.add(
        SpecAdoptionEvent(
            entity_id=entity.id,
            field=payload.field,
            previous_value=previous,
            new_value=value,
            claim_id=claim.id,
            actor=principal.email,
            created_at=datetime.now(UTC),
        )
    )
    try:
        updated = services.repository.upsert_entity(
            session, adopt_spec(entity, payload.field, value)
        )
    except ValueError as error:
        session.rollback()
        raise HTTPException(status_code=422, detail=str(error)) from error
    services.audit.record(
        session,
        principal,
        "catalog.spec.adopted",
        "entity",
        entity.id,
        {
            "field": payload.field,
            "previous": card_value(entity, payload.field),
            "value": value,
            "claimId": claim.id,
        },
    )
    session.commit()
    return updated


class CleanupSelection(BaseModel):
    id: str
    claimId: str
    version: int


class CleanupRequest(BaseModel):
    items: list[CleanupSelection]
    confirm: bool = False


@router.post("/api/v2/admin/review-jobs/duplicate-cleanup")
def duplicate_cleanup(
    payload: CleanupRequest,
    services: ServicesDependency,
    actor: ReviewerDependency,
    session: SessionDependency,
):
    from ..review_duplicates import cleanup

    results = cleanup(
        session, payload.items, confirm=payload.confirm, actor=actor, audit=services.audit
    )
    if payload.confirm:
        session.commit()
    return results
