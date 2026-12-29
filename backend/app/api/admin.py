import json
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from ..application_rules import RELATION_CLAIM_PREDICATES
from ..database import (
    EntryRequestRecord,
    ReviewJobRecord,
)
from ..decision_evidence_requests import (
    require_completed_evidence,
)
from ..email_delivery import EmailDeliveryUnavailableError
from ..entity_editor import EntityCreate, EntityEdit, new_entry, save_edit
from ..entry_request_models import (
    EntryEntityCreate,
    EntryModelCreate,
    EntryModelDraft,
    create_requested_entity,
    create_requested_model,
    model_draft,
)
from ..entry_requests import (
    EntryRequestDecision,
    EntryRequestRetry,
    EntryRequestStatus,
    EntryRequestView,
    count_entry_requests,
    decide_entry_request,
    list_entry_requests,
    retry_entry_request,
)
from ..entry_requests import view as entry_request_view
from ..lifecycle_sync import REVERTED_ACTION
from ..model_placement import (
    ModelPlacementChange,
    ModelPlacementOptions,
    change_placement,
    placement_options,
)
from ..rag import LexicalRagRetriever
from ..schemas import (
    AuditLogView,
    Claim,
    DataQualityReport,
    DigestRunSummary,
    EmailDeliverySummary,
    EmailOutboxRetryRequest,
    EmailOutboxView,
    Entity,
    ExtractionProbeResult,
    GoldenQuestionReport,
    GraphEdge,
    IntegrationStatus,
    OperationsDiagnostics,
    ProductionReadiness,
    ReleaseBaseline,
    ReleaseClaimMetrics,
    TimelineEntry,
)
from ..user_management import (
    AdminUserCreate,
    ManagedUser,
    PasswordReset,
    UserPage,
    UserUpdate,
    lock_account_changes,
    managed_user,
    reset_user_password,
    update_user,
    user_page,
)
from ..verification_parts import VerificationPartsUpdate, save_parts
from .dependencies import AdminDependency, ReviewerDependency, ServicesDependency, SessionDependency

router = APIRouter()


@router.post("/api/v2/admin/users", response_model=ManagedUser, status_code=status.HTTP_201_CREATED)
def create_user(
    services: ServicesDependency,
    payload: AdminUserCreate,
    principal: AdminDependency,
    session: SessionDependency,
) -> ManagedUser:
    try:
        lock_account_changes(session, principal)
        user = services.auth.create_user(session, payload, commit=False)
    except IntegrityError as error:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A user with this email already exists.",
        ) from error
    services.audit.record(session, principal, "user.create", "user", user.id, {"role": user.role})
    session.commit()
    return managed_user(services, user)


@router.get("/api/v2/admin/users", response_model=UserPage)
def list_users(
    services: ServicesDependency,
    session: SessionDependency,
    _: AdminDependency,
    response: Response,
    q: Annotated[str, Query(max_length=320)] = "",
    role: Annotated[Literal["viewer", "reviewer", "admin"] | None, Query()] = None,
    account_status: Annotated[Literal["all", "active", "disabled"], Query(alias="status")] = "all",
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> UserPage:
    response.headers["Cache-Control"] = "no-store"
    return user_page(services, session, q, role, account_status, offset, limit)


@router.patch("/api/v2/admin/users/{user_id}", response_model=ManagedUser)
def change_user(
    user_id: str,
    payload: UserUpdate,
    services: ServicesDependency,
    session: SessionDependency,
    principal: AdminDependency,
) -> ManagedUser:
    try:
        return update_user(services, session, principal, user_id, payload)
    except IntegrityError as error:
        session.rollback()
        raise HTTPException(409, "该邮箱已被其他账户使用。") from error


@router.post("/api/v2/admin/users/{user_id}/reset-password", response_model=ManagedUser)
def reset_account_password(
    user_id: str,
    payload: PasswordReset,
    services: ServicesDependency,
    session: SessionDependency,
    principal: AdminDependency,
) -> ManagedUser:
    return reset_user_password(services, session, principal, user_id, payload)


@router.get("/api/v2/admin/audit-log", response_model=list[AuditLogView])
def audit_log(
    services: ServicesDependency,
    _: AdminDependency,
    session: SessionDependency,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[AuditLogView]:
    return services.audit.list(session, limit)


@router.get("/api/v2/admin/data-quality", response_model=DataQualityReport)
def data_quality(
    services: ServicesDependency,
    _: ReviewerDependency,
    session: SessionDependency,
) -> DataQualityReport:
    return services.get_quality_report(session, include_retrieval=False)


@router.get(
    "/api/v2/admin/golden-questions",
    response_model=GoldenQuestionReport,
)
def golden_question_report(
    services: ServicesDependency,
    _: ReviewerDependency,
    session: SessionDependency,
) -> GoldenQuestionReport:
    return services.get_golden_question_report(session)


@router.get("/api/v2/admin/integrations", response_model=IntegrationStatus)
def integration_status(
    services: ServicesDependency,
    _: AdminDependency,
    session: SessionDependency,
) -> IntegrationStatus:
    return services.integration_status(_, session)


@router.post(
    "/api/v2/admin/integrations/extraction/probe",
    response_model=ExtractionProbeResult,
)
def probe_extraction_integration(
    services: ServicesDependency,
    principal: AdminDependency,
    session: SessionDependency,
) -> ExtractionProbeResult:
    result = services.extraction.probe()
    services.audit.record(
        session,
        principal,
        "integration.extraction.probe",
        "integration",
        "extraction",
        {
            "passed": result.passed,
            "errorCode": result.error_code,
            "endpointHost": result.endpoint_host,
            "model": result.model,
            "latencyMs": result.latency_ms,
            "providerCall": services.extraction.call_metadata(),
        },
    )
    session.commit()
    return result


@router.get("/api/v2/admin/operations", response_model=OperationsDiagnostics)
def operations_status(
    services: ServicesDependency,
    response: Response,
    _: AdminDependency,
    session: SessionDependency,
    recent_limit: Annotated[int, Query(alias="recentLimit", ge=1, le=100)] = 20,
) -> OperationsDiagnostics:
    response.headers["Cache-Control"] = "no-store"
    return services.operations.diagnostics(
        session,
        services.app_settings.worker_id,
        run_limit=recent_limit,
    )


@router.get(
    "/api/v2/admin/production-readiness",
    response_model=ProductionReadiness,
)
def production_readiness(
    services: ServicesDependency,
    response: Response,
    _: AdminDependency,
    session: SessionDependency,
) -> ProductionReadiness:
    return services.production_readiness(response, _, session)


@router.post("/api/v2/admin/digests/run", response_model=DigestRunSummary)
def run_daily_digests(
    services: ServicesDependency,
    principal: AdminDependency,
    session: SessionDependency,
) -> DigestRunSummary:
    result = services.engagement.queue_daily_digests(session)
    services.audit.record(
        session,
        principal,
        "digest.run",
        "email_outbox",
        "daily",
        result.model_dump(by_alias=True),
    )
    session.commit()
    return result


@router.get("/api/v2/admin/email-outbox", response_model=list[EmailOutboxView])
def email_outbox(
    services: ServicesDependency,
    _: AdminDependency,
    session: SessionDependency,
    limit: Annotated[int, Query(ge=1, le=500)] = 200,
) -> list[EmailOutboxView]:
    return services.engagement.list_outbox(session, limit)


@router.post(
    "/api/v2/admin/email-outbox/send",
    response_model=EmailDeliverySummary,
)
def send_email_outbox(
    services: ServicesDependency,
    principal: AdminDependency,
    session: SessionDependency,
) -> EmailDeliverySummary:
    try:
        result = services.email_delivery.send_queued(session)
    except EmailDeliveryUnavailableError as error:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(error),
        ) from error
    services.audit.record(
        session,
        principal,
        "email_outbox.send",
        "email_outbox",
        "queued",
        result.model_dump(by_alias=True),
    )
    session.commit()
    return result


@router.post(
    "/api/v2/admin/email-outbox/{outbox_id}/retry",
    response_model=EmailOutboxView,
)
def retry_email_outbox(
    services: ServicesDependency,
    outbox_id: str,
    payload: EmailOutboxRetryRequest,
    principal: AdminDependency,
    session: SessionDependency,
) -> EmailOutboxView:
    try:
        row = services.email_delivery.requeue_failed(
            session,
            outbox_id,
            payload.expected_attempt_count,
        )
    except ValueError as error:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(error),
        ) from error
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Outbox message not found.",
        )
    services.audit.record(
        session,
        principal,
        "email_outbox.retry",
        "email_outbox",
        row.id,
        {"attemptCount": row.attempt_count},
    )
    session.commit()
    return services.engagement.to_outbox_view(row)


@router.get("/api/v2/admin/entry-requests", response_model=list[EntryRequestView])
def entry_requests(
    services: ServicesDependency,
    session: SessionDependency,
    _: ReviewerDependency,
    response: Response,
    status: EntryRequestStatus | None = None,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
    q: str | None = Query(default=None, max_length=120),
    kind: str | None = None,
):
    # Finished requests stay in the list; the page total lets the UI show five at a time.
    response.headers["X-Total-Count"] = str(count_entry_requests(session, status, q, kind))
    rows = list_entry_requests(session, status, offset, limit, q, kind)
    from ..database import DecisionEvidenceRequestRecord
    from ..decision_evidence_requests import evidence_progress

    for item in rows:
        if item.kind == "evidence":
            link = session.get(DecisionEvidenceRequestRecord, item.id)
            if link:
                progress = evidence_progress(session, link, services.get_public_snapshot(session))
                item.context.update(
                    dimensions=progress["remaining_dimensions"],
                    progress=progress["verification_state"],
                )
    return rows


@router.get("/api/v2/admin/entry-requests/inventory")
def inventory_preview(
    services: ServicesDependency, session: SessionDependency, _: ReviewerDependency
):
    from ..model_inventory import report, scan

    return report(scan(session, services))


@router.post("/api/v2/admin/entry-requests/inventory/{key}")
def inventory_confirm(
    key: str,
    snapshot_id: str,
    services: ServicesDependency,
    session: SessionDependency,
    principal: ReviewerDependency,
):
    from ..database import InventoryRecord
    from ..model_inventory import scan

    item = next(
        (r for r in scan(session, services) if r["key"] == key and r["snapshotId"] == snapshot_id),
        None,
    )
    if not item or item["state"] != "确认缺条目":
        raise HTTPException(409, "依据或任务状态已变化，请重新预览")
    rec = session.get(InventoryRecord, key, with_for_update=True)
    if not rec:
        rec = InventoryRecord(key=key)
        session.add(rec)
    rec.details = json.dumps(item)
    rec.updated_at = datetime.now(UTC)
    rec.confirmed = True
    services.audit.record(
        session,
        principal,
        "entry-request.inventory.confirm",
        "inventory",
        key,
        {"snapshot": snapshot_id},
    )
    try:
        session.commit()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(409, "已由其他审核人确认") from exc
    return {"confirmed": True}


@router.get("/api/v2/admin/entry-requests/audit")
def request_audit(
    services: ServicesDependency,
    session: SessionDependency,
    _: ReviewerDependency,
    offset: int = Query(0, ge=0),
):
    from ..request_audit import audit_page

    return audit_page(session, services.get_public_snapshot(session), offset)


@router.post("/api/v2/admin/entry-requests/{request_id}/reopen")
def reopen_request(
    request_id: str,
    payload: EntryRequestDecision,
    services: ServicesDependency,
    session: SessionDependency,
    principal: ReviewerDependency,
):
    from ..entry_request_automation import request_kind

    row = session.get(EntryRequestRecord, request_id, with_for_update=True)
    if not row:
        raise HTTPException(404, "请求不存在")
    if row.version != payload.version or row.status not in ("resolved", "rejected"):
        raise HTTPException(409, "请刷新后重试")
    if (
        request_kind(row) not in ("visitor", "release")
        or not payload.reviewer_note
        or payload.status != "in-review"
        or payload.conclusion != "确认重开"
        or payload.entity_id
    ):
        raise HTTPException(422, "重开仅适用于收录和发现，请确认并说明理由")
    before = {
        "status": row.status,
        "entityId": row.entity_id,
        "targetId": row.target_id,
        "conclusion": row.conclusion,
        "note": row.reviewer_note,
        "version": row.version,
    }
    if row.kind == "release":
        from ..request_identity import in_flight, stable_key

        vendor = json.loads(row.context_json or "{}").get("vendor")
        if in_flight(session, row.name, vendor):
            raise HTTPException(409, "已有在途请求")
        row.active_key = stable_key(vendor, row.name)
    row.status = "in-review"
    row.entity_id = row.target_id = row.conclusion = None
    row.auto_state = "no-evidence"
    row.auto_detail = "人工重开，待复核"
    row.origin = "unknown" if not row.origin else row.origin
    row.reviewer_note = payload.reviewer_note
    row.reviewed_by = principal.email
    row.reviewed_at = datetime.now(UTC)
    row.version += 1
    row.context_json = json.dumps({**json.loads(row.context_json or "{}"), "manualReview": True})
    services.audit.record(
        session,
        principal,
        "entry-request.reopen",
        "entry-request",
        request_id,
        {
            "before": before,
            "after": {"status": row.status, "entityId": None, "version": row.version},
            "reason": row.reviewer_note,
        },
    )
    session.commit()
    return entry_request_view(row, session)


@router.patch("/api/v2/admin/entry-requests/{request_id}", response_model=EntryRequestView)
def review_entry_request(
    services: ServicesDependency,
    request_id: str,
    payload: EntryRequestDecision,
    session: SessionDependency,
    principal: ReviewerDependency,
):
    current = session.get(EntryRequestRecord, request_id, with_for_update=True)
    if current and current.version != payload.version:
        raise HTTPException(409, "请求版本过期")
    if payload.status == "resolved":
        from ..entry_request_automation import request_kind
        from ..request_identity import matches

        if current and request_kind(current) in ("visitor", "release"):
            target = payload.entity_id
            candidates = {
                m["id"]
                for m in matches(session, current.name, include_pending=False)
                if m["reliable"]
            }
            if (current.target_id and current.target_id != target) or (
                candidates and target not in candidates
            ):
                raise HTTPException(422, "关联对象与申请目标不一致")
            if request_kind(current) == "release" and current.entity_type == "model":
                entity = next(
                    (e for e in services.get_public_snapshot(session).entities if e.id == target),
                    None,
                )
                if (
                    not entity
                    or entity.type != "model"
                    or not entity.family_id
                    or target not in candidates
                ):
                    raise HTTPException(422, "请核对独立型号、所属系列及公开状态")
        require_completed_evidence(
            session, request_id, payload.entity_id, services.get_public_snapshot(session)
        )
    if (
        payload.status == "resolved"
        and payload.entity_id
        and not any(
            e.id == payload.entity_id for e in services.get_public_snapshot(session).entities
        )
    ):
        raise HTTPException(422, "关联知识对象不存在或不可访问。")
    result = decide_entry_request(session, request_id, payload, principal.email)
    services.audit.record(
        session,
        principal,
        "entry-request.review",
        "entry-request",
        request_id,
        {"status": result.status, "entityId": result.entity_id},
    )
    session.commit()
    return result


@router.post("/api/v2/admin/entry-requests/{request_id}/retry", response_model=EntryRequestView)
def retry_entry_request_endpoint(
    services: ServicesDependency,
    request_id: str,
    payload: EntryRequestRetry,
    session: SessionDependency,
    principal: ReviewerDependency,
):
    previous = session.get(EntryRequestRecord, request_id)
    previous_url = previous.source_url if previous else None
    result = retry_entry_request(session, request_id, payload, principal.email)
    services.audit.record(
        session,
        principal,
        "entry-request.retry",
        "entry-request",
        request_id,
        {"sourceUrl": result.source_url, "previousSourceUrl": previous_url},
    )
    session.commit()
    return result


@router.put(
    "/api/v2/admin/entry-requests/{request_id}/verification-parts", response_model=EntryRequestView
)
def entry_request_verification_parts(
    services: ServicesDependency,
    request_id: str,
    payload: VerificationPartsUpdate,
    session: SessionDependency,
    principal: ReviewerDependency,
):
    """Save the parts a verification request was split into, with each verdict."""
    row = save_parts(session, request_id, payload, principal.email)
    services.audit.record(
        session,
        principal,
        "entry-request.verification-parts",
        "entry-request",
        request_id,
        {"parts": len(payload.parts), "verdicts": [part.verdict for part in payload.parts]},
    )
    session.commit()
    return entry_request_view(row, session)


@router.get("/api/v2/admin/entry-requests/{request_id}/model-draft", response_model=EntryModelDraft)
def entry_request_model_draft(
    services: ServicesDependency,
    request_id: str,
    session: SessionDependency,
    _: ReviewerDependency,
):
    return model_draft(session, request_id, services.get_catalog_snapshot(session).entities)


@router.post(
    "/api/v2/admin/entry-requests/{request_id}/create-model", response_model=EntryRequestView
)
def entry_request_create_model(
    services: ServicesDependency,
    request_id: str,
    payload: EntryModelCreate,
    session: SessionDependency,
    principal: AdminDependency,
):
    """Create the requested model from its checked draft and resolve the request."""
    entity, result = create_requested_model(
        session,
        services.repository,
        request_id,
        payload,
        services.get_catalog_snapshot(session).entities,
        principal.email,
    )
    services.audit.record(
        session,
        principal,
        "catalog.entity.created-from-request",
        "entity",
        entity.id,
        {"requestId": request_id, "familyId": entity.family_id, "name": entity.name.en},
    )
    services.audit.record(
        session,
        principal,
        "entry-request.review",
        "entry-request",
        request_id,
        {"status": result.status, "entityId": entity.id},
    )
    session.flush()
    LexicalRagRetriever(include_derived_knowledge=False).sync_snapshot(
        session, services.repository.public_snapshot(session)
    )
    session.commit()
    return result


@router.post(
    "/api/v2/admin/entry-requests/{request_id}/create-entity", response_model=EntryRequestView
)
def entry_request_create_entity(
    services: ServicesDependency,
    request_id: str,
    payload: EntryEntityCreate,
    session: SessionDependency,
    principal: AdminDependency,
):
    """Create a non-model entry (app, framework, benchmark, organization...) from a request."""
    entity, result = create_requested_entity(
        session,
        services.repository,
        request_id,
        payload,
        services.get_catalog_snapshot(session).entities,
        principal.email,
    )
    services.audit.record(
        session,
        principal,
        "catalog.entity.created-from-request",
        "entity",
        entity.id,
        {"requestId": request_id, "category": payload.category, "name": entity.name.en},
    )
    services.audit.record(
        session,
        principal,
        "entry-request.review",
        "entry-request",
        request_id,
        {"status": result.status, "entityId": entity.id},
    )
    _sync_public_index(services, session)
    session.commit()
    return result


@router.get("/api/v2/admin/entities/{entity_id}/placement", response_model=ModelPlacementOptions)
def model_placement_options(
    services: ServicesDependency,
    entity_id: str,
    session: SessionDependency,
    _: AdminDependency,
):
    return placement_options(services.get_catalog_snapshot(session).entities, entity_id)


@router.post("/api/v2/admin/entities/{entity_id}/placement", response_model=Entity)
def change_model_placement(
    services: ServicesDependency,
    entity_id: str,
    payload: ModelPlacementChange,
    session: SessionDependency,
    principal: AdminDependency,
):
    """Move a model to another family or product line, for new and old entries alike."""
    entity, detail = change_placement(
        session,
        services.repository,
        services.get_catalog_snapshot(session).entities,
        entity_id,
        payload,
    )
    services.audit.record(
        session,
        principal,
        "catalog.entity.placement",
        "entity",
        entity.id,
        {**detail, "reason": payload.reason},
    )
    session.flush()
    LexicalRagRetriever(include_derived_knowledge=False).sync_snapshot(
        session, services.repository.public_snapshot(session)
    )
    session.commit()
    return entity


def _sync_public_index(services, session) -> None:
    session.flush()
    LexicalRagRetriever(include_derived_knowledge=False).sync_snapshot(
        session, services.repository.public_snapshot(session)
    )


@router.patch("/api/v2/admin/entities/{entity_id}", response_model=Entity)
def edit_catalog_entity(
    services: ServicesDependency,
    entity_id: str,
    payload: EntityEdit,
    session: SessionDependency,
    principal: AdminDependency,
) -> Entity:
    """Change form fields of one entry; unsent fields and published facts stay."""
    entity, changes, overridden = save_edit(
        session,
        services.repository,
        services.get_catalog_snapshot(session).entities,
        entity_id,
        payload,
    )
    services.audit.record(
        session,
        principal,
        "catalog.entity.edit",
        "entity",
        entity.id,
        {"changes": changes, "reason": payload.reason},
    )
    if overridden:
        # Recorded like an undo, so startup backfill leaves the manual stage alone.
        services.audit.record(
            session,
            principal,
            REVERTED_ACTION,
            "entity",
            entity.id,
            {"claimIds": overridden, "manual": True},
        )
    _sync_public_index(services, session)
    session.commit()
    return entity


@router.post(
    "/api/v2/admin/entities/new",
    response_model=Entity,
    status_code=status.HTTP_201_CREATED,
)
def create_catalog_entity(
    services: ServicesDependency,
    payload: EntityCreate,
    session: SessionDependency,
    principal: AdminDependency,
) -> Entity:
    """Create a minimal entry of any category from the form."""
    entities = services.get_catalog_snapshot(session).entities
    entry = new_entry(entities, payload, datetime.now(UTC).date().isoformat())
    try:
        entity = services.repository.upsert_entity(session, entry)
    except ValueError as error:
        session.rollback()
        raise HTTPException(422, f"无法新建：{error}") from error
    services.audit.record(
        session,
        principal,
        "catalog.entity.create",
        "entity",
        entity.id,
        {"type": entity.type, "category": entity.category, "reason": payload.reason},
    )
    _sync_public_index(services, session)
    session.commit()
    return entity


@router.post(
    "/api/v2/admin/entities",
    response_model=Entity,
    status_code=status.HTTP_201_CREATED,
)
def upsert_catalog_entity(
    services: ServicesDependency,
    payload: Entity,
    principal: AdminDependency,
    session: SessionDependency,
) -> Entity:
    if "directory" in payload.model_fields_set:
        raise HTTPException(422, "目录变更请通过条目编辑提交版本和审核理由。")
    try:
        entity = services.repository.upsert_entity(session, payload)
        services.audit.record(
            session,
            principal,
            "catalog.entity.upsert",
            "entity",
            entity.id,
            {"slug": entity.slug, "familyId": entity.family_id},
        )
        session.commit()
        return entity
    except ValueError as error:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(error),
        ) from error
    except IntegrityError as error:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Entity id or slug conflicts with an existing catalog record.",
        ) from error


@router.post(
    "/api/v2/admin/relations",
    response_model=GraphEdge,
    status_code=status.HTTP_201_CREATED,
)
def upsert_catalog_relation(
    services: ServicesDependency,
    payload: GraphEdge,
    principal: AdminDependency,
    session: SessionDependency,
) -> GraphEdge:
    try:
        edge = services.repository.upsert_relation(session, payload)
        services.audit.record(
            session,
            principal,
            "catalog.relation.upsert",
            "relation",
            edge.id,
            {"fromId": edge.from_id, "toId": edge.to_id, "kind": edge.kind},
        )
        session.commit()
        return edge
    except ValueError as error:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(error),
        ) from error


@router.post(
    "/api/v2/admin/entities/{entity_id}/timeline",
    response_model=TimelineEntry,
    status_code=status.HTTP_201_CREATED,
)
def upsert_catalog_timeline(
    services: ServicesDependency,
    entity_id: str,
    payload: TimelineEntry,
    principal: AdminDependency,
    session: SessionDependency,
) -> TimelineEntry:
    try:
        entry = services.repository.upsert_timeline(session, entity_id, payload)
        services.audit.record(
            session,
            principal,
            "catalog.timeline.upsert",
            "timeline",
            entry.id,
            {"entityId": entity_id, "date": entry.date},
        )
        session.commit()
        return entry
    except ValueError as error:
        session.rollback()
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(error),
        ) from error


@router.get(
    "/api/v2/admin/release-baseline",
    response_model=ReleaseBaseline,
)
def release_baseline(
    services: ServicesDependency,
    response: Response,
    principal: AdminDependency,
    session: SessionDependency,
) -> ReleaseBaseline:
    response.headers["Cache-Control"] = "no-store"
    snapshot = services.get_catalog_snapshot(session)
    entity_ids = {entity.id for entity in snapshot.entities}
    approved_rows = session.scalars(
        select(ReviewJobRecord).where(
            ReviewJobRecord.status == "approved",
            ReviewJobRecord.publication_action != "merged-evidence",
        )
    ).all()
    auto_approved_relation_claim_count = 0
    for row in approved_rows:
        if row.reviewed_by != "automation@ai-radar.local":
            continue
        try:
            predicate = Claim.model_validate_json(row.claim_json).predicate
        except (ValueError, TypeError, json.JSONDecodeError):
            continue
        auto_approved_relation_claim_count += int(predicate in RELATION_CLAIM_PREDICATES)

    quality = services.get_quality_report(session)
    golden = quality.golden_questions or services.get_golden_question_report(session)
    sources = services.ingestion.list_sources(session)
    source_health = {
        state: sum(source.health_state == state for source in sources)
        for state in ("healthy", "retrying", "paused", "manual", "unverified")
    }
    return ReleaseBaseline(
        generated_at=datetime.now(UTC),
        build=services.health(),
        claims=ReleaseClaimMetrics(
            public_claim_count=len(snapshot.claims),
            entity_linked_public_claim_count=sum(
                claim.entity_id in entity_ids for claim in snapshot.claims
            ),
            approved_claim_count=len(approved_rows),
            human_reviewed_claim_count=sum(
                bool(row.reviewed_by) and row.reviewed_by != "automation@ai-radar.local"
                for row in approved_rows
            ),
            auto_approved_relation_claim_count=auto_approved_relation_claim_count,
            current_claim_count=len(snapshot.claims),
            historical_claim_count=sum(
                row.lifecycle_status in {"historical", "superseded", "retracted"}
                for row in approved_rows
            ),
        ),
        quality=quality,
        golden_questions=golden,
        review_queue=services.review_queue_inventory(principal, session),
        operations=services.operations.diagnostics(
            session,
            services.app_settings.worker_id,
            run_limit=20,
        ),
        source_health=source_health,
        integrations=services.integration_status(principal, session),
        readiness=services.production_readiness(Response(), principal, session),
    )


@router.get("/api/v2/admin/knowledge-gaps")
def knowledge_gaps(
    services: ServicesDependency,
    session: SessionDependency,
    _: ReviewerDependency,
    response: Response,
):
    from ..knowledge_gaps import scan

    response.headers["Cache-Control"] = "no-store"
    return scan(session, services.get_public_snapshot(session))


@router.get("/api/v2/admin/public-coverage")
def public_coverage(
    services: ServicesDependency,
    session: SessionDependency,
    _: ReviewerDependency,
    response: Response,
):
    from ..public_coverage import coverage

    response.headers["Cache-Control"] = "no-store"
    return coverage(session, services.get_public_snapshot(session))
