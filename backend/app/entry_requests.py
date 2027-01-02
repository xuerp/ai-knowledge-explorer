"""Visitor suggestions remain outside published knowledge until staff review."""

import json
from datetime import UTC, datetime
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import Field, HttpUrl, field_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .database import EntryRequestRecord, ReviewJobRecord
from .request_identity import matches
from .schemas import CamelModel

EntryRequestStatus = Literal["pending", "in-review", "resolved", "rejected"]


class DirectoryIntent(CamelModel):
    directory_id: str | None = None
    subtype_id: str | None = None


class EntryRequestCreate(CamelModel):
    directory_intent: DirectoryIntent | None = None

    @field_validator("directory_intent")
    @classmethod
    def valid_intent(cls, value):
        from .entity_directory import definition

        if value and (value.directory_id or value.subtype_id):
            definition(value.directory_id, value.subtype_id)
        return value

    request_id: UUID
    name: str = Field(min_length=2, max_length=120)
    # One of entity_taxonomy.v1.json "requestKinds"; the older kinds stay accepted
    # so a page loaded before the change can still submit.
    entity_type: Literal[
        "model",
        "coding",
        "work",
        "builder",
        "infrastructure",
        "research",
        "organizations",
        "other",
        "product",
        "organization",
        "tool",
        "paper",
        "benchmark",
    ]
    source_url: HttpUrl = Field(max_length=2048)
    # Optional: automation reads the official page itself; a note only helps review.
    reason: str = Field(default="", max_length=2000)

    @field_validator("name", "reason", mode="before")
    @classmethod
    def trim_text(cls, value, info):
        if info.field_name == "name" and isinstance(value, str):
            return " ".join(value.split())
        return value.strip() if isinstance(value, str) else value

    @field_validator("source_url")
    @classmethod
    def require_https(cls, value):
        if value.scheme != "https" or value.username or value.password:
            raise ValueError("请填写不含登录凭据的 HTTPS 官方来源。")
        return value


class EntryRequestReceipt(CamelModel):
    id: str
    status: EntryRequestStatus
    created_at: datetime
    existing_ids: list[str] = Field(default_factory=list, exclude_if=lambda v: not v)


class EntryRequestView(EntryRequestReceipt):
    name: str
    entity_type: str
    source_url: str
    reason: str
    reviewed_at: datetime | None
    reviewed_by: str | None
    reviewer_note: str | None
    entity_id: str | None
    version: int
    kind: Literal["release", "verification", "evidence", "visitor"] = "visitor"
    origin: str | None = None
    original: dict = Field(default_factory=dict)
    context: dict = Field(default_factory=dict)
    target_id: str | None = None
    conclusion: str | None = None
    auto_state: Literal["candidates", "no-evidence", "failed", "skipped"] | None = None
    auto_detail: str | None = None
    auto_attempted_at: datetime | None = None
    candidate_ids: list[str] = Field(default_factory=list)
    # Of candidate_ids: still open, approved, rejected. Lets staff see progress.
    candidates_open: int = 0
    candidates_approved: int = 0
    candidates_rejected: int = 0
    # Verification requests only: the claim split into separately judged parts.
    verification_parts: list[dict] = Field(default_factory=list)


class EntryRequestDecision(CamelModel):
    status: Literal["in-review", "resolved", "rejected"]
    version: int = Field(ge=1)
    # Optional; an empty note is replaced by a default describing the action.
    reviewer_note: str = Field(default="", max_length=2000)
    entity_id: str | None = Field(default=None, max_length=128)

    @field_validator("reviewer_note", mode="before")
    @classmethod
    def trim_note(cls, value):
        return value.strip() if isinstance(value, str) else value

    conclusion: str | None = None


class EntryRequestRetry(CamelModel):
    version: int = Field(ge=1)
    # Optional; an empty note is replaced by a default describing the action.
    reviewer_note: str = Field(default="", max_length=2000)
    # Optional replacement: the official page that actually has readable text.
    source_url: HttpUrl | None = Field(default=None, max_length=2048)
    # Optional corrections, e.g. a visitor picked an old kind or a loose name.
    name: str | None = Field(default=None, min_length=2, max_length=120)
    entity_type: (
        Literal["model", "coding", "work", "builder", "infrastructure", "research", "organizations"]
        | None
    ) = None

    @field_validator("name", "reviewer_note", mode="before")
    @classmethod
    def trim_note(cls, value):
        return " ".join(value.split()) if isinstance(value, str) else value

    @field_validator("source_url")
    @classmethod
    def require_https(cls, value):
        if value is not None and (value.scheme != "https" or value.username or value.password):
            raise ValueError("请填写不含登录凭据的 HTTPS 官方来源。")
        return value


DEFAULT_DECISION_NOTES = {
    "in-review": "开始处理。",
    "resolved": "已核对并收录。",
    "rejected": "已核对，不收录。",
}

VERIFICATION_DECISION_NOTES = {
    "in-review": "开始核验。",
    "resolved": "核验成立。",
    "rejected": "无法核实。",
}

# Automation outcomes a person may send back for another automatic attempt.
RETRYABLE_AUTO_STATES = {"no-evidence", "failed", "skipped"}


def receipt(row: EntryRequestRecord) -> EntryRequestReceipt:
    return EntryRequestReceipt(
        id=row.id,
        status=row.status,
        created_at=row.created_at.replace(tzinfo=UTC)
        if row.created_at.tzinfo is None
        else row.created_at,
    )


STORED_VIEW_FIELDS = (
    "id",
    "status",
    "created_at",
    "name",
    "entity_type",
    "source_url",
    "reason",
    "reviewed_at",
    "reviewed_by",
    "reviewer_note",
    "entity_id",
    "version",
    "auto_state",
    "auto_detail",
    "auto_attempted_at",
)


def view(row: EntryRequestRecord, session: Session | None = None) -> EntryRequestView:
    from .entry_request_automation import request_kind
    from .verification_parts import stored_parts

    values = {key: getattr(row, key) for key in STORED_VIEW_FIELDS}
    for key in ("created_at", "reviewed_at", "auto_attempted_at"):
        if values[key] is not None and values[key].tzinfo is None:
            values[key] = values[key].replace(tzinfo=UTC)
    candidate_ids = json.loads(row.candidate_ids_json or "[]")
    context = json.loads(row.context_json or "{}")
    if session:
        from .database import DecisionEvidenceRequestRecord

        link = session.get(DecisionEvidenceRequestRecord, row.id)
        if link:
            context.update(
                candidateId=link.candidate_id, dimensions=json.loads(link.dimensions_json)
            )
        context["facts"] = [
            {
                "id": j.id,
                "entityId": j.entity_id,
                "status": j.status,
                "group": "目标" if row.target_id and j.entity_id == row.target_id else "其他",
            }
            for j in session.scalars(
                select(ReviewJobRecord).where(ReviewJobRecord.id.in_(candidate_ids))
            )
        ]
    counts = {"open": 0, "approved": 0, "rejected": 0}
    if session is not None and candidate_ids:
        for status in session.scalars(
            select(ReviewJobRecord.status).where(ReviewJobRecord.id.in_(candidate_ids))
        ):
            bucket = status if status in {"approved", "rejected"} else "open"
            counts[bucket] += 1
    return EntryRequestView(
        **values,
        existing_ids=[],
        kind=request_kind(row),
        origin=row.origin,
        original=json.loads(row.original_json or "{}"),
        context={
            **context,
            "matches": matches(session, row.name)
            if session and request_kind(row) in {"visitor", "release"}
            else [],
        },
        target_id=row.target_id,
        conclusion=row.conclusion,
        candidate_ids=candidate_ids,
        candidates_open=counts["open"],
        candidates_approved=counts["approved"],
        candidates_rejected=counts["rejected"],
        verification_parts=[
            part.model_dump(mode="json", by_alias=True) for part in stored_parts(row)
        ],
    )


def create_entry_request(session: Session, payload: EntryRequestCreate) -> EntryRequestReceipt:
    request_id = str(payload.request_id)
    values = {
        "name": payload.name,
        "entity_type": payload.entity_type,
        "source_url": str(payload.source_url),
        "reason": payload.reason,
    }
    existing = session.get(EntryRequestRecord, request_id)
    if not existing:
        row = EntryRequestRecord(
            id=request_id, **values, status="pending", created_at=datetime.now(UTC), version=1
        )
        context = {}
        if payload.directory_intent:
            intent = payload.directory_intent.model_dump(by_alias=True)
            context["directoryIntent"] = intent
            if (
                intent["directoryId"] != "models"
                or row.entity_type != "model"
                or intent["subtypeId"] == "family"
            ):
                context["manualReview"] = True
                row.auto_state = "no-evidence"
                row.auto_detail = "请人工确认目录及可兼容的实体类型"
        session.add(row.remember("visitor", "visitor", **context))
        try:
            session.commit()
            return receipt(row).model_copy(
                update={
                    "existing_ids": [
                        m["id"] for m in matches(session, row.name) if not m["pending"]
                    ]
                }
            )
        except IntegrityError:
            session.rollback()
            existing = session.get(EntryRequestRecord, request_id)
            if not existing:
                raise
    if existing.kind and existing.kind != "visitor":
        raise HTTPException(409, "请求编号已使用")
    original = json.loads(existing.original_json or "{}")
    intent = payload.directory_intent
    if json.loads(existing.context_json or "{}").get("directoryIntent") != (
        intent.model_dump(by_alias=True) if intent else None
    ):
        raise HTTPException(409, "请求编号已用于其他目录意向")
    if any(
        original.get(
            {"source_url": "sourceUrl", "entity_type": "entityType"}.get(key, key),
            getattr(existing, key),
        )
        != value
        for key, value in values.items()
    ):
        raise HTTPException(409, "该请求编号已用于其他内容，请重新提交。")
    return receipt(existing).model_copy(
        update={
            "existing_ids": [m["id"] for m in matches(session, existing.name) if not m["pending"]]
        }
    )


def _entry_request_filters(status: EntryRequestStatus | None, search: str | None, kind=None):
    clauses = []
    if kind == "open-release":
        clauses.extend(
            [
                EntryRequestRecord.kind == "release",
                EntryRequestRecord.status.in_(("pending", "in-review")),
            ]
        )
    elif kind == "action":
        from .entry_request_automation import MAX_AUTO_ATTEMPTS

        clauses.extend(
            [
                EntryRequestRecord.status.in_(("pending", "in-review")),
                EntryRequestRecord.auto_state.in_(("skipped", "no-evidence", "candidates"))
                | (
                    (EntryRequestRecord.auto_state == "failed")
                    & (EntryRequestRecord.auto_attempts >= MAX_AUTO_ATTEMPTS)
                ),
            ]
        )
    elif kind:
        clauses.append(EntryRequestRecord.kind == kind)
    if status:
        clauses.append(EntryRequestRecord.status == status)
    if search and search.strip():
        clauses.append(
            or_(
                EntryRequestRecord.name.icontains(search.strip(), autoescape=True),
                EntryRequestRecord.id.icontains(search.strip(), autoescape=True),
            )
        )
    return clauses


def count_entry_requests(
    session: Session,
    status: EntryRequestStatus | None,
    search: str | None = None,
    kind=None,
) -> int:
    query = select(func.count()).select_from(EntryRequestRecord)
    for clause in _entry_request_filters(status, search, kind):
        query = query.where(clause)
    return int(session.scalar(query) or 0)


def list_entry_requests(
    session: Session,
    status: EntryRequestStatus | None,
    offset: int,
    limit: int,
    search: str | None = None,
    kind=None,
):
    query = select(EntryRequestRecord)
    for clause in _entry_request_filters(status, search, kind):
        query = query.where(clause)
    return [
        view(row, session)
        for row in session.scalars(
            query.order_by(EntryRequestRecord.created_at.desc(), EntryRequestRecord.id)
            .offset(offset)
            .limit(limit)
        )
    ]


def decide_entry_request(
    session: Session, request_id: str, payload: EntryRequestDecision, actor: str
):
    from .entry_request_automation import request_kind

    row = session.get(EntryRequestRecord, request_id, with_for_update=True, populate_existing=True)
    if not row:
        raise HTTPException(404, "收录请求不存在。")
    from .database import DecisionEvidenceRequestRecord
    from .request_audit import finish
    from .verification_parts import require_parts_judged, stored_parts

    if row.version != payload.version or row.status not in ("pending", "in-review"):
        raise HTTPException(409, "版本过期或请求已结束")
    kind = request_kind(row)
    status = payload.status
    note = payload.reviewer_note
    target = payload.entity_id
    conclusion = payload.conclusion
    if status == "in-review":
        if target or conclusion:
            raise HTTPException(422, "处理中不能提交结论")
        target = row.target_id
    elif kind == "verification":
        require_parts_judged(row)
        parts = stored_parts(row)
        if not parts and not note:
            raise HTTPException(422, "需要填写整项核验依据")
        positives = sum(p.verdict in ("stated", "inferred") for p in parts)
        if parts:
            expected = (
                "成立"
                if positives == len(parts)
                else "部分成立"
                if positives
                else "不成立"
                if any(p.verdict == "contradicted" for p in parts)
                else "证据不足"
            )
            if conclusion and conclusion != expected:
                raise HTTPException(422, "结论与逐项判断不符")
            conclusion = expected
        conclusion = conclusion or ("成立" if status == "resolved" else "证据不足")
        if conclusion not in ("成立", "部分成立", "不成立", "证据不足") or (
            status == "resolved"
        ) != (conclusion in ("成立", "部分成立")):
            raise HTTPException(422, "核验结论不符")
        note = note or "逐项核验：" + conclusion
    elif kind == "evidence":
        if status == "resolved" and not session.get(DecisionEvidenceRequestRecord, request_id):
            raise HTTPException(422, "缺少原候选关联")
        conclusion = "已补齐" if status == "resolved" else "暂无法补齐"
    elif status == "rejected":
        if target or (
            conclusion and (kind != "release" or conclusion not in ("误报", "非独立对象"))
        ):
            raise HTTPException(422, "无效的不收录结论")
        conclusion = conclusion or "不收录"
    else:
        if conclusion and conclusion != "已关联":
            raise HTTPException(422, "请使用创建入口")
        conclusion = "已关联"
    finish(
        session,
        row,
        status,
        target,
        conclusion,
        note or (DEFAULT_DECISION_NOTES[status] if status != "rejected" else ""),
        actor,
        datetime.now(UTC),
    )
    return view(row, session)


def retry_entry_request(
    session: Session, request_id: str, payload: EntryRequestRetry, actor: str
) -> EntryRequestView:
    """Send an open request back to automation, optionally on a better official page.

    Clears the previous outcome and attempt count, so the next cycle fetches and
    extracts again. Nothing is published by this step; facts still go to review.
    """
    row = session.get(EntryRequestRecord, request_id, with_for_update=True, populate_existing=True)
    if not row:
        raise HTTPException(404, "收录请求不存在。")
    if row.status not in {"pending", "in-review"}:
        raise HTTPException(409, "该请求已结束处理。")
    from .entry_request_automation import request_kind

    if request_kind(row) not in ("release", "visitor") or (
        row.auto_state not in RETRYABLE_AUTO_STATES
        and not (payload.name or payload.source_url or payload.entity_type)
    ):
        raise HTTPException(409, "只有自动处理失败、跳过或没找到事实的请求可以重新处理。")
    if row.version != payload.version:
        raise HTTPException(409, "请求已被其他审核人更新，请刷新后重试。")
    from .database import AuditLogRecord

    session.add(
        AuditLogRecord(
            actor=actor,
            action="entry-request.revision",
            target_type="entry-request",
            target_id=request_id,
            detail_json=json.dumps(
                {
                    "before": {
                        "name": row.name,
                        "category": row.entity_type,
                        "url": row.source_url,
                        "target": row.target_id,
                        "candidates": json.loads(row.candidate_ids_json or "[]"),
                    },
                    "after": payload.model_dump(mode="json", exclude_none=True),
                }
            ),
            created_at=datetime.now(UTC),
        )
    )
    if payload.source_url is not None:
        row.source_url = str(payload.source_url)
    if payload.name is not None:
        row.target_id = row.entity_id = None
        row.name = " ".join(payload.name.split())
    if payload.entity_type is not None:
        row.entity_id = row.target_id = None
        row.entity_type = payload.entity_type
    context = json.loads(row.context_json or "{}")
    context.pop("manualReview", None)
    if row.kind == "release":
        from .request_identity import in_flight, stable_key

        existing = in_flight(session, row.name, context.get("vendor"), exclude=row.id)
        if existing and existing.id != row.id:
            raise HTTPException(409, "该对象已有在途请求")
        row.active_key = stable_key(context.get("vendor"), row.name)
    intent = context.get("directoryIntent")
    if matches(session, row.name) or (
        intent
        and (
            intent.get("directoryId") != "models"
            or row.entity_type != "model"
            or intent.get("subtypeId") == "family"
        )
    ):
        context["manualReview"] = True
    row.context_json = json.dumps(context)
    row.status = "pending"
    row.auto_state = "no-evidence" if context.get("manualReview") else None
    row.auto_detail = "请先核对已有对象" if context.get("manualReview") else None
    row.auto_attempts = 0
    row.candidate_ids_json = "[]"
    row.reviewer_note = payload.reviewer_note or (
        "已换官方页重新自动处理。" if payload.source_url is not None else "已重新自动处理。"
    )
    row.reviewed_at = datetime.now(UTC)
    row.reviewed_by = actor
    row.version += 1
    try:
        session.flush()
    except IntegrityError as exc:
        session.rollback()
        raise HTTPException(409, "对象已在处理中") from exc
    return view(row, session)
