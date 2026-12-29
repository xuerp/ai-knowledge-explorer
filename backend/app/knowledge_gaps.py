"""Read-only staff inventory. Exclude all private report and legacy free text."""

import json

from sqlalchemy import select

from .database import DecisionEvidenceRequestRecord, EntryRequestRecord, ReviewJobRecord
from .decision_evidence_requests import evidence_progress
from .entry_request_automation import request_kind
from .verification_parts import stored_parts


def scan(session, snapshot):
    names = {e.id: e.name.zh for e in snapshot.entities}
    links = {r.id: r for r in session.scalars(select(DecisionEvidenceRequestRecord))}
    result = []
    for row in session.scalars(select(EntryRequestRecord).order_by(EntryRequestRecord.id)):
        link = links.get(row.id)
        if row.status == "rejected" or (not link and row.status == "resolved"):
            continue
        kind = request_kind(row)
        target = link.candidate_id if link else row.target_id or row.entity_id
        # Visitor and discovery names identify the proposed entry even before linking.
        # Legacy verification names can contain a private task.
        label = names.get(target)
        if (
            not label
            and not link
            and kind in {"visitor", "release"}
            and not row.name.lstrip().startswith("核验")
            and not row.reason.startswith("核验：")
        ):
            label = row.name.strip()
        ids = json.loads(row.candidate_ids_json or "[]")
        reviews = (
            list(
                session.scalars(
                    select(ReviewJobRecord.id)
                    .where(ReviewJobRecord.id.in_(ids), ReviewJobRecord.entity_id == target)
                    .order_by(ReviewJobRecord.id)
                )
            )
            if ids
            else []
        )
        dims = [("目录收录" if kind == "release" else "未归类", "")]
        if link:
            remaining = evidence_progress(session, link, snapshot, public_only=True)[
                "remaining_dimensions"
            ]
            dims = [
                (label, "")
                for d in remaining
                for label in {
                    "api-price": ["输入价", "输出价"],
                    "input-price": ["输入价"],
                    "output-price": ["输出价"],
                    "cache-price": ["缓存价"],
                    "tools": ["工具调用"],
                    "context": ["上下文窗口"],
                }.get(d, [d])
            ]
        elif kind == "verification":
            parts = stored_parts(row)
            if parts:
                dims = [
                    ("未归类", str(i + 1)) for i, p in enumerate(parts) if p.verdict == "pending"
                ]
        for dimension, sub in dims:
            result.append(
                {
                    "key": [target, dimension, sub, row.id],
                    "object": label or "未关联对象",
                    "dimension": dimension,
                    "part": sub,
                    "confirmed": dimension != "未归类",
                    "requests": [row.id],
                    "reviews": reviews,
                    "state": "已有候选待核" if reviews else "缺少可核实依据",
                    "next": "核对候选" if reviews else "查看请求",
                }
            )
    return result
