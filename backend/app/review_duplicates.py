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
