import json

from fastapi import HTTPException
from sqlalchemy import select

from .database import AuditLogRecord, EntryRequestRecord, KnowledgeEntityRecord, ReviewJobRecord
from .entry_request_automation import request_kind
from .request_identity import matches


def finish(session, row, status, target, conclusion, note, actor, now):
    kind = request_kind(row)
    if row.status not in ("pending", "in-review"):
        raise HTTPException(409, "请求已结单")
    if target and not session.get(KnowledgeEntityRecord, target):
        raise HTTPException(422, "关联知识对象不存在，请先完成目录收录。")
    if status == "rejected" and target:
        raise HTTPException(422, "驳回不能关联目标")
    if status == "resolved" and kind in ("visitor", "release"):
        from .entry_request_models import request_category

        if target:
            entity = session.get(KnowledgeEntityRecord, target)
            category = request_category(row.entity_type)
            if (entity.entity_type == "model") != (category == "model") or (
                entity.entity_type == "company"
            ) != (category == "organizations"):
                raise HTTPException(422, "对象类型与分类不符")
        if (
            not target
            or not request_category(row.entity_type)
            or conclusion not in ("已关联", "已新建")
        ):
            raise HTTPException(422, "必须确认分类和有效目标")
    if status == "rejected" and not note.strip():
        raise HTTPException(422, "请填写处理依据")
    before = [row.status, row.entity_id, row.conclusion, row.version]
    row.entity_id = row.target_id = target
    row.conclusion = conclusion
    row.status = status
    row.reviewer_note = note
    row.reviewed_by = actor
    row.reviewed_at = now
    row.version += 1
    if status != "in-review":
        row.active_key = None
    session.add(
        AuditLogRecord(
            actor=actor,
            action="entry-request.transition",
            target_type="entry-request",
            target_id=row.id,
            detail_json=json.dumps(
                {
                    "before": before,
                    "after": [status, target, conclusion, row.version],
                    "reason": note,
                }
            ),
            created_at=now,
        )
    )
    session.flush()


def inspect_closed(session, row, snapshot):
    from .database import DecisionEvidenceRequestRecord
    from .decision_evidence_requests import evidence_progress
    from .verification_parts import open_parts

    kind = request_kind(row)
    issues = []
    certain = False
    target = row.target_id or row.entity_id
    if kind in ("visitor", "release") and row.status == "resolved":
        if not target or not session.get(KnowledgeEntityRecord, target):
            issues.append("目标缺失")
            certain = True
        if not row.target_id or target not in {x["id"] for x in matches(session, row.name)}:
            issues.append("历史关联待核实")
        ids = json.loads(row.candidate_ids_json or "[]")
        approved = set(
            session.scalars(
                select(ReviewJobRecord.entity_id).where(
                    ReviewJobRecord.id.in_(ids), ReviewJobRecord.status == "approved"
                )
            )
        )
        if approved and target not in approved:
            issues.append("仅其他对象事实获批")
        if row.entity_type in ("product", "tool", "organization", "other"):
            issues.append("历史分类")
    if kind == "verification" and (open_parts(row) or not row.conclusion):
        issues.append("核验判断未确认")
    if kind == "evidence":
        link = session.get(DecisionEvidenceRequestRecord, row.id)
        if (
            not link
            or evidence_progress(session, link, snapshot)["verification_state"] != "evidence-ready"
        ):
            issues.append("补证缺口待核对")
    return {
        "id": row.id,
        "name": row.name,
        "kind": kind,
        "state": "确凿不符" if certain else "待核实" if issues else "正常",
        "basis": "、".join(issues) or "未发现异常",
        "next": "逐条核实依据" if issues else "保留",
    }


def audit_page(session, snapshot, offset):
    rows = session.scalars(
        select(EntryRequestRecord)
        .where(EntryRequestRecord.status.in_(("resolved", "rejected")))
        .order_by(EntryRequestRecord.id)
        .offset(offset)
        .limit(50)
    )
    return [inspect_closed(session, row, snapshot) for row in rows]
