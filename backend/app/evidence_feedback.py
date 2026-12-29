"""Compare public evidence for a single owner's decision, without re-running it."""

import hashlib
import json
from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .database import ResearchActions, ResearchEvidenceNotice, ResearchRecord
from .decision_comparison import fields_for_claim
from .decision_constraints import current_claims


def conditions(decision, context):
    keys = {}
    if not decision or not context:
        return keys
    owners = set(context.candidate_entity_ids)
    owners.update(c.entity_id for c in decision.candidates)
    if decision.model_led:
        owners.update(c.entity_id for c in decision.model_led.candidates)
    for owner in sorted(owners):
        dims = {"input-modalities:" + m for m in context.input_modalities}
        if context.commercial_use_required:
            dims.add("commercial-use")
        if context.budget.mode != "unknown":
            dims.add("api-price")
        if context.deployment != "undecided":
            dims.add("deployment")
        if context.service_access:
            dims.add("product-entry")
        if context.minimum_context_tokens:
            dims.add("context")
        for candidate in decision.candidates:
            if candidate.entity_id == owner:
                dims.update(g.dimension for g in candidate.gaps)
        keys[owner] = dims
    return keys


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def evidence_state(snapshot, keys, cited):
    result = {}
    if not keys:
        return result
    sources = {s.id: s for s in snapshot.evidence}
    candidates = [c for c in snapshot.claims if c.entity_id in keys]
    for c in [
        *current_claims(candidates, snapshot),
        *(c for c in candidates if c.confidence == "conflict"),
    ]:
        dims = {d for d, _ in fields_for_claim(c, official_specs=True)}
        if c.predicate == "input_modality":
            dims.add("input-modalities:" + str(c.object_or_value))
        elif "input-modalities" in dims:
            from .decision_facts import fact_values

            dims.update("input-modalities:" + str(m) for m in fact_values([c], "input-modalities"))
        if any(d.startswith("input-modalities:") for d in dims & keys[c.entity_id]):
            dims.discard("input-modalities")
        if c.predicate and c.predicate.replace("_", "-") in keys[c.entity_id]:
            dims.add(c.predicate.replace("_", "-"))
        if c.id in cited and not dims:
            dims.add(c.predicate or "evidence")
        for d in dims:
            if d not in keys[c.entity_id] and c.id not in cited:
                continue
            key = json.dumps([c.entity_id, d], ensure_ascii=False)
            result.setdefault(key, {})[c.id] = digest(
                [
                    c.model_dump(mode="json"),
                    [sources[s].source_excerpt for s in c.source_ids if s in sources],
                ]
            )
    return result


def notices(session, view, snapshot, user_id):
    row = session.scalar(
        select(ResearchRecord).where(
            ResearchRecord.id == view.id, ResearchRecord.user_id == user_id
        )
    )
    if not row or not view.decision or not view.decision_context:
        return []
    data = json.loads(row.actions.payload_json) if row.actions else {}
    before = data.get("lastSeen", data.get("baseline"))
    after = evidence_state(
        snapshot, conditions(view.decision, view.decision_context), set(view.claim_ids)
    )
    if before is None:
        # Legacy reports have no historical scan. Start observing now.
        data["baseline"] = after
        encoded = json.dumps(data, ensure_ascii=False)
        if row.actions:
            row.actions.payload_json = encoded
        else:
            row.actions = ResearchActions(payload_json=encoded)
        try:
            session.commit()
        except IntegrityError:
            session.rollback()
        return []
    changes = []
    claims = {c.id: c for c in snapshot.claims}
    names = {e.id: e.name.zh for e in snapshot.entities}
    for key in sorted(before.keys() | after.keys()):
        old, new = before.get(key, {}), after.get(key, {})
        if old == new:
            continue
        owner, dimension = json.loads(key)
        version = digest(new)
        if session.scalar(
            select(ResearchEvidenceNotice.id).where(
                ResearchEvidenceNotice.research_id == row.id,
                ResearchEvidenceNotice.condition_key == key,
                ResearchEvidenceNotice.evidence_version == version,
            )
        ):
            continue
        try:
            with session.begin_nested():
                session.add(
                    ResearchEvidenceNotice(
                        research_id=row.id,
                        condition_key=key,
                        evidence_version=version,
                        seen_at=datetime.now(UTC),
                    )
                )
                session.flush()
        except IntegrityError:
            continue
        for cid in sorted(old.keys() | new.keys()):
            if old.get(cid) == new.get(cid):
                continue
            claim = claims.get(cid) if cid in new else None
            kind = (
                "撤回"
                if not claim
                else "冲突"
                if claim.confidence == "conflict"
                else "更新"
                if cid in old
                else "新增"
            )
            changes.append(
                {
                    "object": names.get(owner, owner),
                    "condition": dimension,
                    "kind": kind,
                    "id": cid,
                    "text": claim.text.zh if claim else "",
                }
            )
    if before != after:
        data["lastSeen"] = after
        row.actions.payload_json = json.dumps(data, ensure_ascii=False)
        session.commit()
    return changes
