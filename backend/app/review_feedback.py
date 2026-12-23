import json

from sqlalchemy import select

from .database import AuditLogRecord

LEGACY_REASONS = {
    "low_confidence": "unsupported_evidence",
    "schema_error": "fact_error",
    "entity_unresolved": "entity_issue",
    "retired_model": "outdated",
}


def policy(reason):
    return LEGACY_REASONS.get(reason, reason)


def disputed(session, ids=None):
    query = select(AuditLogRecord.target_id, AuditLogRecord.action).where(
        AuditLogRecord.target_type == "review_job",
        AuditLogRecord.action.in_(("review.dispute", "review.resolve")),
    )
    if ids is not None:
        query = query.where(AuditLogRecord.target_id.in_(ids))
    latest = dict(session.execute(query.order_by(AuditLogRecord.id)).all())
    return {key for key, value in latest.items() if value == "review.dispute"}


def revised_sources(session):
    return {
        json.loads(entry)["sourceReviewId"]
        for entry in session.scalars(
            select(AuditLogRecord.detail_json).where(AuditLogRecord.action == "review.revision")
        )
    }
