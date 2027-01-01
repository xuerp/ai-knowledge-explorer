"""Append-only evidence handling shared by extraction and confirmed cleanup."""

import json


def attach(target, evidence, candidate_id, source_id, audit, session, actor):
    existing = json.loads(target.evidence_json or "[]")
    urls = {e["url"] for e in existing}
    claim = json.loads(target.claim_json)
    ids = list(claim.get("sourceIds", claim.get("source_ids", [])))
    reserved = set(ids) | {e["id"] for e in existing}
    appended = []
    for e in evidence:
        if e.url in urls:
            continue
        if not e.url or e.id in reserved:
            return False
        reserved.add(e.id)
        urls.add(e.url)
        ids.append(e.id)
        appended.append(e)
        existing.append(
            e.model_copy(update={"supports_claim_ids": [target.claim_id]}).model_dump(
                mode="json", by_alias=True
            )
        )
    if not appended:
        return True
    claim["source_ids" if "source_ids" in claim else "sourceIds"] = ids
    target.claim_json = json.dumps(claim, ensure_ascii=False)
    target.evidence_json = json.dumps(existing, ensure_ascii=False)
    target.evidence_ids_json = json.dumps(
        list(dict.fromkeys([*json.loads(target.evidence_ids_json), *(e.id for e in appended)]))
    )
    target.version += 1
    audit.record(
        session,
        actor,
        "claim.evidence-merged",
        "review_job",
        target.id,
        {
            "claimId": target.claim_id,
            "candidateId": candidate_id,
            "sourceId": source_id,
            "urls": [e.url for e in appended],
            "evidenceIds": [e.id for e in appended],
        },
    )
    return True


from collections import defaultdict
from datetime import UTC, datetime

from sqlalchemy import select

from . import extraction_filter as feedback
from .application_rules import RELATION_CLAIM_PREDICATES
from .database import ReviewJobRecord as Job
from .quality import claim_semantic_fingerprint
from .review_feedback import disputed
from .schemas import Claim, Evidence


def evidence_of(row):
    return [Evidence.model_validate(x) for x in json.loads(row.evidence_json or "[]")]


def match(row, target):
    if not row.entity_id or target.entity_id != row.entity_id:
        return
    a, b = (Claim.model_validate_json(r.claim_json) for r in (row, target))
    left, right = evidence_of(row), evidence_of(target)
    if not left or not right or not a.predicate or not a.object_or_value:
        return
    if a.predicate in RELATION_CLAIM_PREDICATES or feedback.OFFER.search(
        " ".join([a.predicate, *feedback.excerpt(left)])
    ):
        return
    exact = claim_semantic_fingerprint(a, row.entity_id) == claim_semantic_fingerprint(
        b, target.entity_id
    )
    if not feedback.same_fact(
        a, left, b, right, exact, entity=row.entity_id, previous_entity=target.entity_id
    ):
        return
    urls = {e.url for e in right}
    additions = [e for e in left if e.url not in urls]
    if any(e.id in {old.id for old in right} for e in additions):
        return
    return {
        "id": row.id,
        "version": row.version,
        "claimId": target.claim_id,
        "pending": a.text.zh,
        "approved": b.text.zh,
        "basis": "同一实体、字段、值和有效期一致"
        if exact
        else "同一实体、值与正文或证据匹配，未发现日期和范围冲突",
        "urls": sorted({e.url for e in additions}),
    }


def cleanup(session, items=(), *, confirm=False, actor=None, audit=None):
    requested = {i.id: i for i in items}
    if confirm and not requested:
        return []
    query = (
        select(Job)
        .where(Job.id.in_(requested) if requested else Job.status == "pending")
        .order_by(Job.id)
    )
    rows = list(session.scalars(query.with_for_update() if confirm else query))
    targets = defaultdict(list)
    approved = (
        select(Job)
        .where(
            Job.entity_id.in_({r.entity_id for r in rows if r.entity_id}),
            Job.status == "approved",
            Job.lifecycle_status == "current",
            Job.publication_action != "merged-evidence",
        )
        .order_by(Job.id)
    )
    if confirm:
        approved = approved.where(Job.claim_id.in_([i.claimId for i in items])).with_for_update()
    for t in session.scalars(approved):
        targets[t.entity_id].append(t)
    held = disputed(session)
    results = [{"id": k, "skip": "记录不存在"} for k in requested.keys() - {r.id for r in rows}]
    for row in rows:
        item = requested.get(row.id)
        skip = None
        if row.status != "pending" or (item and row.version != item.version):
            skip = "状态或版本已变化"
        elif row.id in held or json.loads(row.conflict_ids_json or "[]"):
            skip = "存在争议或冲突"
        else:
            matches = [
                (target, m)
                for target in targets[row.entity_id]
                if (not item or target.claim_id == item.claimId) and (m := match(row, target))
            ]
            if len(matches) != 1:
                skip = "无唯一匹配或证据条件不符"
        if skip:
            if item:
                results.append({"id": row.id, "skip": skip})
            continue
        target, result = matches[0]
        if confirm:
            if not attach(target, evidence_of(row), row.id, "review-queue", audit, session, actor):
                results.append({"id": row.id, "skip": "证据编号冲突"})
                continue
            row.status = "rejected"
            row.reason_category = "duplicate"
            row.reviewed_by = actor.email
            row.reviewed_at = datetime.now(UTC)
            row.review_reason = result["basis"]
            row.version += 1
            audit.record(
                session,
                actor,
                "review.duplicate-cleanup",
                "review_job",
                row.id,
                {"claimId": target.claim_id, "version": item.version, "urls": result["urls"]},
            )
        results.append(result)
    return results
