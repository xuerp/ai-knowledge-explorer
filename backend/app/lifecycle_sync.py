"""Write approved official deprecation and shutdown facts back to the model record.

The catalog stage (stable / deprecated / retired) and the shutdown date used to
come only from the seed catalog or a hand-edited JSON record, so an approved
"deprecated" fact left the version page saying "stable". This module applies
such a fact to the concrete model it is about, once, and keeps the previous
values so an administrator can undo the change.

Rules, kept deliberately narrow:
- the fact is approved, current and backed by an official source;
- it is about one concrete model release, not a family or another snapshot ID;
- a deprecation notice sets "deprecated"; only a shutdown record sets "retired".
  A passed shutdown date alone does not retire a model;
- a stage never moves backwards (retired stays retired).
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from .auth import AuditService, Principal
from .database import AuditLogRecord, KnowledgeEntityRecord, ReviewJobRecord
from .schemas import Claim, Entity, Evidence, ModelLifecycleUpdate

APPLIED_ACTION = "catalog.lifecycle.applied"
REVERTED_ACTION = "catalog.lifecycle.reverted"
AUTOMATION = Principal(subject="automation", email="automation@ai-radar.local", role="admin")
_STAGE_RANK = {"pending": 0, "preview": 0, "stable": 0, "deprecated": 1, "retired": 2}

_DEPRECATION = re.compile(r"deprecat|scheduled-for-retirement|sunset|end-of-life|discontinu")
_SHUTDOWN = re.compile(r"shutdown|shut-down|retired-on|retirement-record")
_ISO = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_MONTHS = "january|february|march|april|may|june|july|august|september|october|november|december"
_LONG = re.compile(rf"\b({_MONTHS})\s+(\d{{1,2}}),\s*(\d{{4}})\b", re.IGNORECASE)
_SHUTDOWN_CUE = re.compile(
    r"shutdown|shut down|shuts down|retire|下线|退役|停止服务", re.IGNORECASE
)
# The fact is about part of the model or one way of calling it, not the model:
# "fast mode for Claude Opus 4.8", "GPT-5.2 with EU data residency and
# service_tier: fast". Those never change the whole model's stage.
_FEATURE_PREDICATE = re.compile(r"feature|mode|parameter|tool|tier|endpoint|region|capabilit")
_PARTIAL_SCOPE = re.compile(
    r"(?:deprecat\w*|retir\w*|shut\w* down|remov\w*)\s+(?:the\s+)?(?:\[)?[\w -]{0,30}"
    r"\b(?:mode|feature|parameter|tool|endpoint|header|beta)s?\b"
    r"|\b(?:mode|feature|parameter|tool|endpoint)s?\b[^.;|]{0,40}\bdeprecat"
    r"|data residency|service[_ ]tier|priority processing"
    r"|弃用了?[^。；]{0,20}(?:模式|功能|参数|工具)|数据驻留|服务等级",
    re.IGNORECASE,
)
_REPLACEMENT = re.compile(
    r"(?:recommended replacement|replacement|replaced by|migrate to|successor)\s*(?:is|:)?\s*",
    re.IGNORECASE,
)


def _key(value: str | None) -> str:
    return re.sub(r"[\s_]+", "-", (value or "").casefold().strip())


def _identifiers(entity: Entity) -> set[str]:
    names = {entity.id, entity.slug, entity.name.zh, entity.name.en, *(entity.aliases or [])}
    if entity.release:
        names |= {entity.release.release_id, *entity.release.api_model_ids}
    return {_key(name) for name in names if name}


def _dates(text: str) -> list[tuple[int, str]]:
    found = [(match.start(), match.group(1)) for match in _ISO.finditer(text)]
    for match in _LONG.finditer(text):
        try:
            day = datetime.strptime(" ".join(match.groups()), "%B %d %Y").replace(tzinfo=UTC).date()
        except ValueError:
            continue
        found.append((match.start(), day.isoformat()))
    return sorted(found)


def shutdown_date(text: str) -> str | None:
    """The date the text names as the shutdown, not the announcement date."""
    previous_end = 0
    for start, value in _dates(text):
        # Only the words since the previous date or clause: in "retired; announcement
        # 2026-04-22; shutdown 2026-10-23" the first date is the announcement.
        window = re.split(r"[;.。；]\s", text[max(previous_end, start - 40) : start])[-1]
        if _SHUTDOWN_CUE.search(window):
            return value
        previous_end = start + 10
    return None


def _replacement_id(text: str, entity: Entity, entities: list[Entity]) -> str | None:
    """The catalog model named right after a replacement cue; the longest name wins.

    Matching known names avoids reading "GPT-5.6 Terra" as "GPT-5".
    """
    match = _REPLACEMENT.search(text)
    if not match:
        return None
    after = _key(text[match.end() : match.end() + 80])
    best: tuple[int, str] | None = None
    for item in entities:
        if item.id == entity.id or item.release is None:
            continue
        for name in _identifiers(item):
            if len(name) < 4 or not after.startswith(name):
                continue
            # The name must end at a word boundary: "gpt-5" is not "gpt-5.6".
            rest = after[len(name) : len(name) + 1]
            if rest and (
                rest.isalnum() or rest == "." and after[len(name) + 1 : len(name) + 2].isdigit()
            ):
                continue
            if best is None or len(name) > best[0]:
                best = (len(name), item.id)
    return best[1] if best else None


def is_partial_scope(claim: Claim, evidence: list[Evidence], names: set[str]) -> bool:
    """The notice covers a feature, mode, tier or condition, not the whole model.

    The claim text can drop the condition, so the official excerpt is read too,
    but only its sentences or table rows that name this model: a changelog quote
    often carries unrelated entries.
    """
    parts = [claim.object_or_value, claim.text.en, claim.text.zh]
    for item in evidence:
        if item.type != "official" or not item.source_excerpt:
            continue
        for part in re.split(r"(?<=[.。;；!?！？])\s+|\n", item.source_excerpt):
            visible = _key(re.sub(r"[*`\[\]]", " ", part))
            if any(len(name) >= 4 and name in visible for name in names):
                parts.append(part)
    return any(_PARTIAL_SCOPE.search(part) for part in parts if part)


def lifecycle_change(
    claim: Claim, evidence: list[Evidence], entity: Entity, entities: list[Entity]
) -> dict[str, object] | None:
    """What an approved fact implies for this model's stage, or None when it implies nothing.

    Returns the target stage, shutdown date and replacement. A family-level notice
    (no release metadata) or a fact about another snapshot ID is ignored.
    """
    release = entity.release
    if release is None or entity.type != "model":
        return None
    if not any(item.type == "official" for item in evidence):
        return None
    predicate = _key(claim.predicate)
    if not (_DEPRECATION.search(predicate) or _SHUTDOWN.search(predicate)):
        return None
    if _FEATURE_PREDICATE.search(predicate) or is_partial_scope(
        claim, evidence, _identifiers(entity)
    ):
        return None
    subject = _key(claim.subject)
    if subject and subject not in _identifiers(entity):
        # e.g. the gpt-4o-2024-05-13 snapshot shutting down is not GPT-4o retiring.
        return None
    text = " ".join(part for part in (claim.object_or_value, claim.text.en, claim.text.zh) if part)
    value = (claim.object_or_value or "").strip().casefold()
    # A shutdown record says the model is gone; a scheduled shutdown only deprecates it.
    shut_down = bool(_SHUTDOWN.search(predicate)) and (value.startswith(("retired", "shut down")))
    stage = "retired" if shut_down else "deprecated"
    return {
        "stage": stage,
        "retirement": shutdown_date(text),
        "replacement": _replacement_id(text, entity, entities),
    }


def apply_lifecycle_fact(
    session: Session,
    row: ReviewJobRecord,
    claim: Claim,
    evidence: list[Evidence],
    audit: AuditService,
    actor: Principal = AUTOMATION,
) -> Entity | None:
    """Update the model's stage and shutdown date from one approved fact.

    Returns the updated entity, or None when the fact changes nothing.
    """
    if not row.entity_id:
        return None
    record = session.get(KnowledgeEntityRecord, row.entity_id)
    if record is None:
        return None
    entity = Entity.model_validate_json(record.payload_json)
    entities = [
        Entity.model_validate_json(payload)
        for payload in session.scalars(
            select(KnowledgeEntityRecord.payload_json).where(
                KnowledgeEntityRecord.entity_type == "model"
            )
        )
    ]
    change = lifecycle_change(claim, evidence, entity, entities)
    if change is None or entity.release is None:
        return None
    release = entity.release
    stage = str(change["stage"])
    if _STAGE_RANK[stage] < _STAGE_RANK[release.stage]:
        stage = release.stage
    retirement = change["retirement"] or release.retirement_not_before
    if stage == release.stage and retirement == release.retirement_not_before:
        return None
    source = next((item.url for item in evidence if item.type == "official"), None)
    previous = release.lifecycle_update
    update = ModelLifecycleUpdate(
        claim_id=claim.id,
        source_url=source,
        applied_at=datetime.now(UTC).date().isoformat(),
        replacement_id=change["replacement"] or (previous.replacement_id if previous else None),
        # The first automatic change keeps the original values, so undo restores them.
        previous_stage=previous.previous_stage if previous else release.stage,
        previous_retirement_not_before=(
            previous.previous_retirement_not_before if previous else release.retirement_not_before
        ),
        previous_status=previous.previous_status if previous else entity.status,
    )
    entity = entity.model_copy(
        update={
            "status": "deprecated",
            "release": release.model_copy(
                update={
                    "stage": stage,
                    "retirement_not_before": retirement,
                    "lifecycle_update": update,
                }
            ),
        }
    )
    record.payload_json = entity.model_dump_json(by_alias=True)
    record.updated_at = datetime.now(UTC)
    audit.record(
        session,
        actor,
        APPLIED_ACTION,
        "entity",
        entity.id,
        {
            "reviewId": row.id,
            "claimId": claim.id,
            "fromStage": release.stage,
            "toStage": stage,
            "fromRetirement": release.retirement_not_before,
            "toRetirement": retirement,
            "sourceUrl": source,
        },
    )
    return entity


def revert_lifecycle_update(
    session: Session, entity_id: str, audit: AuditService, actor: Principal
) -> Entity:
    """Restore the stage and date the model had before automatic lifecycle updates."""
    record = session.get(KnowledgeEntityRecord, entity_id)
    if record is None:
        raise LookupError("Entity not found.")
    entity = Entity.model_validate_json(record.payload_json)
    update = entity.release.lifecycle_update if entity.release else None
    if entity.release is None or update is None:
        raise ValueError("This model has no automatic lifecycle update to undo.")
    restored = entity.model_copy(
        update={
            "status": update.previous_status,
            "release": entity.release.model_copy(
                update={
                    "stage": update.previous_stage,
                    "retirement_not_before": update.previous_retirement_not_before,
                    "lifecycle_update": None,
                }
            ),
        }
    )
    record.payload_json = restored.model_dump_json(by_alias=True)
    record.updated_at = datetime.now(UTC)
    # Every fact applied so far stays undone; backfill must not apply them again.
    applied = applied_claim_ids(session, entity_id)
    audit.record(
        session,
        actor,
        REVERTED_ACTION,
        "entity",
        entity_id,
        {
            "claimIds": applied,
            "restoredStage": update.previous_stage,
            "restoredRetirement": update.previous_retirement_not_before,
        },
    )
    return restored


def applied_claim_ids(session: Session, entity_id: str) -> list[str]:
    """Lifecycle facts ever written to this model, oldest first."""
    ids = [
        json.loads(detail).get("claimId")
        for detail in session.scalars(
            select(AuditLogRecord.detail_json)
            .where(
                AuditLogRecord.action == APPLIED_ACTION,
                AuditLogRecord.target_id == entity_id,
            )
            .order_by(AuditLogRecord.id)
        )
    ]
    return list(dict.fromkeys(claim_id for claim_id in ids if claim_id))


def reverted_claim_ids(session: Session) -> set[str]:
    return {
        claim_id
        for detail in session.scalars(
            select(AuditLogRecord.detail_json).where(AuditLogRecord.action == REVERTED_ACTION)
        )
        for claim_id in json.loads(detail).get("claimIds", [])
    }


WITHDRAWN_ACTION = "catalog.lifecycle.withdrawn"
RULE_AUDIT = Principal(subject="lifecycle-rule", email="automation@ai-radar.local", role="admin")


def withdraw_invalid_updates(session: Session, repository, audit: AuditService) -> list[str]:
    """Undo automatic stage changes that the current rule no longer supports.

    An earlier rule read "fast mode deprecated" or "deprecated with EU data
    residency and priority processing" as the whole model being deprecated. Each
    model whose applied fact is now rejected gets its previous stage back, with
    an audit entry naming the fact; backfill then skips that fact.
    """
    withdrawn: list[str] = []
    records = session.scalars(
        select(KnowledgeEntityRecord).where(KnowledgeEntityRecord.entity_type == "model")
    ).all()
    entities = [Entity.model_validate_json(record.payload_json) for record in records]
    for record, entity in zip(records, entities, strict=True):
        update = entity.release.lifecycle_update if entity.release else None
        if update is None:
            continue
        rows = session.scalars(
            select(ReviewJobRecord).where(
                ReviewJobRecord.claim_id == update.claim_id,
                ReviewJobRecord.status == "approved",
            )
        ).all()
        # Without the approved fact there is nothing to re-check: leave the model as is.
        if not rows or any(
            lifecycle_change(
                repository.approved_claim(row), repository.approved_evidence(row), entity, entities
            )
            is not None
            for row in rows
        ):
            continue
        revert_lifecycle_update(session, entity.id, audit, RULE_AUDIT)
        audit.record(
            session,
            RULE_AUDIT,
            WITHDRAWN_ACTION,
            "entity",
            entity.id,
            {"claimId": update.claim_id, "restoredStage": update.previous_stage},
        )
        withdrawn.append(entity.id)
    return withdrawn


def backfill_lifecycle(session: Session, repository, audit: AuditService) -> list[str]:
    """Apply already approved lifecycle facts that predate this rule. Idempotent."""
    withdraw_invalid_updates(session, repository, audit)
    skipped = reverted_claim_ids(session)
    updated: list[str] = []
    rows = session.scalars(
        select(ReviewJobRecord).where(
            ReviewJobRecord.status == "approved",
            ReviewJobRecord.lifecycle_status == "current",
            ReviewJobRecord.publication_action != "merged-evidence",
            ReviewJobRecord.entity_id.is_not(None),
        )
    ).all()
    for row in sorted(rows, key=lambda item: item.reviewed_at or item.created_at):
        claim = repository.approved_claim(row)
        if claim.id in skipped:
            continue
        predicate = _key(claim.predicate)
        if not (_DEPRECATION.search(predicate) or _SHUTDOWN.search(predicate)):
            continue
        entity = apply_lifecycle_fact(session, row, claim, repository.approved_evidence(row), audit)
        if entity is not None:
            updated.append(entity.id)
    return updated
