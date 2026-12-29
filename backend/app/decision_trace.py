"""Request-local, allowlisted diagnostics. Never serialize a request or a response."""

import json
import re
from contextlib import contextmanager
from contextvars import ContextVar

from sqlalchemy import select

from .database import ResearchDecisionTraceRecord, ResearchRecord

MAX_BYTES = 65536
_VERSION = {"schemaVersion": 1, "ruleVersion": "citation-scope-2"}
_CURRENT: ContextVar = ContextVar("decision_trace", default=None)
_STAGES = ("initial", "expanded", "merged", "top40", "fitted", "legacy")
_CODES = frozenset(
    [
        "model-led-invalid",
        "incomplete:no-follow-up",
        "incomplete:no-first-step",
        "incomplete:step-not-about-condition",
        "added:missing-key-condition",
        "model-led-too-large",
        "model-led-busy",
        "model-led-unavailable",
        "model-led-provider-error",
        "generation-not-entitled",
        "generation-unavailable",
        "generation-disabled",
        "insufficient-evidence",
        "generation-provider-error",
        "generation-invalid",
        "generation-insufficient-evidence",
        "hybrid-disabled",
        "vector-unavailable",
        "embedding-unavailable",
        "embedding-failed",
        "hybrid-unavailable",
        "hybrid-provider-error",
        "output-not-json",
        "output-not-object",
        "refused",
        "unknown-entity",
        "evidence-volume-ranking",
        "model-knowledge-cited",
        "model-knowledge-specific-value",
        "unverified-free",
        "verified-without-citation",
        "unknown-claim",
        "claim-without-evidence",
        "value-absent-from-claims",
        "citation-owner-unknown",
        "citation-owner-mismatch",
        "comparison-unresolved",
        "condition-unsupported",
        "repeats-rejected",
        "recommends-unsupported",
        "no-safe-primary",
        "transport:unfinished-response",
        "transport:content-blocks",
        "transport:usage-receipt",
        "transport:allocation-closed",
        "transport:response-too-long",
        "transport:invalid-structure",
    ]
)


def code(value):
    if not value:
        return None
    if value in _CODES:
        return value
    for prefix in (
        "schema",
        "recommends-excluded",
        "hard-requirement",
        "summary",
        "headline",
        "provider",
    ):
        if value.startswith(prefix + ":"):
            return prefix
    return "other"


def _identifier(key, allowed):
    return (
        isinstance(key, str)
        and key in allowed
        and key.isprintable()
        and 0 < len(key.encode()) <= 192
    )


def _ids(keys, allowed, limit=128):
    keys = list(keys)
    ids = [key for key in keys[:limit] if _identifier(key, allowed)]
    omitted = len(keys) - len(ids)
    return {
        "status": "observed",
        "total": len(keys),
        "ids": ids,
        "omitted": omitted,
        "truncated": bool(omitted),
    }


def _missing(reason="not-applicable", status="not-run"):
    return {"status": status, "total": None, "reason": reason}


def _position(section, index=0, candidate=None):
    return {"section": section, "candidateIndex": candidate, "index": index}


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _groups(value):
    if isinstance(value, list):
        for item in value:
            yield from _groups(item)
    elif isinstance(value, dict):
        if "ids" in value:
            yield value
        for name, item in value.items():
            if name != "ids":
                yield from _groups(item)


def _bounded(data):
    groups = list(_groups(data))
    data["truncated"] = data["validation"].get("truncated", False) or any(
        g["truncated"] for g in groups
    )
    raw = _encode(data)
    if len(raw.encode()) <= MAX_BYTES:
        return raw
    data.update(truncated=True, reason=data.get("reason") or "trace-size-limit")
    # Stages precede attempts, validation and the final evidence in removal order.
    stages = data["stages"]
    for group in [stages["initial"], stages["merged"], *groups]:
        if not group.get("ids"):
            continue
        group.update(ids=[], truncated=True, omitted=group["total"])
        raw = _encode(data)
        if len(raw.encode()) <= MAX_BYTES:
            return raw
    return _encode(
        {
            **_VERSION,
            "reason": "trace-size-limit",
            "path": data["path"],
            "truncated": True,
            "stages": {
                name: {"status": stage["status"], "total": stage["total"]}
                for name, stage in stages.items()
            },
        }
    )


@contextmanager
def collect(enabled, snapshot):
    recorder = DecisionTrace() if enabled else None
    token = _CURRENT.set(recorder)
    try:
        observe("start", snapshot)
        yield recorder
    finally:
        _CURRENT.reset(token)


def observe(event, *args):
    """All projection and counting, including fault handling, stays inside this boundary."""
    recorder = _CURRENT.get()
    if recorder is not None and not recorder.failed:
        try:
            getattr(recorder, event)(*args)
        except Exception:  # noqa: BLE001 -- diagnostics must not interrupt a provider or ledger
            recorder.failed = True


class DecisionTrace:
    def __init__(self):
        self.failed = False
        self.stages = {name: _missing() for name in _STAGES}
        self.attempts = []
        self.validation = _missing()
        self.entities = set()
        self.known = set()
        self.supplied = set()
        self.sources = {}
        self.clips = {}
        self.summary_ids = None

    def start(self, snapshot):
        self.entities = {e.id for e in snapshot.entities}

    def facts(self, citations):
        keys = [item.claim.id for item in citations]
        self.known.update(keys)
        return _ids(keys, self.known)

    def initial(self, citations, requested):
        self.stages["initial"] = self.facts(citations) | {
            "entities": _ids(requested, self.entities)
        }

    def expanded(self, result):
        if result is None:
            self.stages["expanded"] = _missing("fallback-initial", "failed")
            return
        mode = result.retrieval_mode
        self.stages["expanded"] = self.facts(result.citations) | {
            "mode": mode if mode in ("lexical", "hybrid", "semantic", "vector") else "other",
            "reason": code(result.diagnostics.fallback_reason),
        }

    def merged(self, merged, unavailable, duplicates, conflicts):
        group = self.facts(merged)
        self.stages["merged"] = group | {
            "inputs": len(merged) + len(unavailable) + len(duplicates) + len(conflicts),
            "conflicts": self.facts(conflicts),
            "unavailable": self.facts(unavailable),
            "duplicates": self.facts(duplicates),
            "overflow": self.facts(merged[40:]),
        }
        self.stages["top40"] = self.facts(merged[:40])

    def fitted(self, original, original_catalog, citations, catalog, size, limit):
        remaining = {row["entityId"] for row in catalog}
        self.stages["fitted"] = self.facts(citations) | {
            "removed": self.facts(original[len(citations) :]),
            "catalog": _ids((row["entityId"] for row in catalog), self.entities),
            "catalogRemoved": _ids(
                (row["entityId"] for row in original_catalog if row["entityId"] not in remaining),
                self.entities,
            ),
            "bytes": size,
            "limit": limit,
            "overLimit": size > limit,
        }

    def attempt(self, citations):
        if len(self.attempts) >= 2:
            self.failed = True
            return
        self.clips.clear()
        self.supplied = {c.claim.id for c in citations}
        self.attempts.append(
            {
                "number": len(self.attempts) + 1,
                "provided": self.facts(citations),
                "evidence": _missing("unobserved", "unknown"),
                "preflight": "unknown",
                "reserved": None,
                "adapter": None,
                "httpStatus": None,
                "sent": None,
                "parsed": False,
                "validated": False,
                "accepted": False,
            }
        )

    def invocation(self, purpose, request):
        if purpose == "analysis":
            if not self.attempts:
                return
            attempt = self.attempts[-1]
            keys = [e["claimId"] for e in request["evidence"]]
            attempt["evidence"] = _ids(keys, self.supplied)
        elif purpose == "answer":
            keys = [e["claim"]["id"] for e in request["evidence"]]
            attempt = self.stages["legacy"] = _ids(keys, self.known)
        else:
            return
        attempt.update(
            preflight="failed", reserved=False, adapter=False, sent=False, httpStatus=None
        )

    def transport(self, purpose):
        if purpose == "analysis" and self.attempts:
            return self.attempts[-1]
        if purpose == "answer":
            return self.stages["legacy"]
        return None

    def preflight(self, purpose):
        if (attempt := self.transport(purpose)) is not None:
            attempt["preflight"] = "observed"

    def reserved(self, purpose):
        if (attempt := self.transport(purpose)) is not None:
            attempt.update(reserved=True, adapter=True, sent=None)

    def response(self, purpose, adapter, validated):
        if (attempt := self.transport(purpose)) is not None:
            status = adapter.last_exchange.get("httpStatus")
            if type(status) is int and 100 <= status <= 599:
                attempt.update(sent=True, httpStatus=status)
            attempt["transportValid"] = validated

    def result(self, reason, accepted=False):
        if self.attempts:
            if (
                reason in ("model-led-too-large", "model-led-unavailable", "model-led-busy")
                and self.attempts[-1]["adapter"] is None
            ):
                self.attempts[-1].update(adapter=False, reserved=False, sent=False)
            self.attempts[-1].update(reason=code(reason), accepted=accepted)

    def adopted_summary(self, keys):
        self.summary_ids = tuple(keys)

    def clipped(self, section, candidate, index, total, reason):
        self.clips[section, candidate, index] = (min(total, 64), reason)

    def parsed(self, trims):
        if not self.attempts:
            return
        self.attempts[-1]["parsed"] = True
        self.validation = {
            "status": "observed",
            "total": 0,
            "omitted": 0,
            "truncated": False,
            "trims": len(trims),
            "items": [],
        }

    def position(self, section, candidate, index, point, owner, reason, action, line=None):
        if "items" not in self.validation:
            return
        validation = self.validation
        validation["total"] += 1
        if len(validation["items"]) >= 32:
            validation["omitted"] += 1
            validation["truncated"] = True
            return
        source = _position(section, index, candidate)
        item = {"source": source, "action": action, "reason": code(reason)}
        if _identifier(owner, self.entities):
            item["entityId"] = owner
        if point is not None:
            item.update(
                basis=point.basis,
                claimIds=_ids(point.claim_ids, self.supplied, 4),
                claimTotal=len(point.claim_ids),
            )
            if clip := self.clips.get((section, candidate, index)):
                item["claimTotal"], item["clip"] = clip
        if line is not None:
            if action == "replaced":
                item["from"] = self.sources.get(id(line), {}).get("source")
            else:
                self.sources[id(line)] = item
        validation["items"].append(item)

    def validated(self):
        if self.attempts:
            self.attempts[-1]["validated"] = True

    def displayed(self, analysis):
        lines = []
        cited = []

        def display(line, section, index=0, candidate=None):
            cited.extend(line.claim_ids)
            position = _position(section, index, candidate)
            lines.append({"position": position, "claimIds": _ids(line.claim_ids, self.supplied, 4)})
            if section != "summary" and id(line) in self.sources:
                self.sources[id(line)]["final"] = position

        display(analysis.summary, "summary")
        for i, option in enumerate(analysis.candidates):
            for j, line in enumerate(option.points):
                display(line, "candidates", j, i)
        for section in ("tradeoffs", "gaps", "first_steps"):
            for i, line in enumerate(getattr(analysis, section)):
                display(line, section, i)
        for item in self.validation.get("items", []):
            if item["source"]["section"] in {"headline", "summary"}:
                item["final"] = item["source"]
        return lines, cited

    def finish(self, outcome, answer, citations, fingerprint):
        saved = self.facts(citations)
        reason = code(outcome.fallback_reason if outcome else answer.fallback_reason)
        path = "rules"
        lines = []
        cited = []
        if outcome:
            path = "model" if outcome.analysis else "model-fallback"
            if self.attempts:
                self.result(outcome.detail or reason, bool(outcome.analysis))
            else:
                self.stages["fitted"] = _missing(reason)
            if not self.attempts or "items" not in self.validation:
                self.validation = _missing(reason or "unobserved")
            if outcome.analysis:
                lines, cited = self.displayed(outcome.analysis)
        elif (
            self.stages["legacy"]["status"] == "observed"
            or answer.answer_mode == "generated"
            or reason
            in {
                "generation-invalid",
                "generation-provider-error",
                "generation-insufficient-evidence",
            }
        ):
            path = "legacy"
            if self.stages["legacy"]["status"] != "observed":
                self.stages["legacy"] = _missing("unobserved", "unknown")
            self.stages["legacy"].update(reason=reason, accepted=answer.answer_mode == "generated")
            if self.summary_ids is not None:
                lines.append(
                    {
                        "position": _position("summary"),
                        "claimIds": _ids(self.summary_ids, self.known, 4),
                    }
                )
                cited.extend(self.summary_ids)
            for index, statement in enumerate(answer.statements or []):
                lines.append(
                    {
                        "position": _position("reasons", index),
                        "claimIds": _ids(statement.claim_ids, self.known, 4),
                    }
                )
                cited.extend(statement.claim_ids)
        return _bounded(
            {
                **_VERSION,
                "path": path,
                "reason": reason,
                "catalogFingerprint": fingerprint
                if re.fullmatch("[a-f0-9]{32}", fingerprint or "")
                else None,
                "stages": self.stages,
                "attempts": self.attempts,
                "validation": self.validation,
                "final": {"saved": saved, "cited": _ids(cited, self.known), "lines": lines},
            }
        )


def serialize(recorder, outcome, answer, citations, fingerprint):
    if recorder is None:
        return None
    if not recorder.failed:
        try:
            return recorder.finish(outcome, answer, citations, fingerprint)
        except Exception:  # noqa: BLE001 -- never copy an exception into storage
            recorder.failed = True
    return '{"schemaVersion":1,"ruleVersion":"citation-scope-2","path":"unknown","reason":"trace-failed","truncated":true}'


# Match the writer exactly. In particular, bool is not an integer count.
_REASONS = _CODES | {
    None,
    "other",
    "schema",
    "recommends-excluded",
    "hard-requirement",
    "summary",
    "headline",
    "provider",
    "trace-size-limit",
    "unobserved",
    "not-applicable",
    "fallback-initial",
}
_MISSING = {"not-run", "failed", "unknown"}
_FIELDS = {"status", "total", "omitted", "truncated", "ids"}
_TRANSPORT = {"preflight", "reserved", "adapter", "sent", "httpStatus"}
_LIMITS = {
    "summary": 1,
    "headline": 1,
    "candidates": 3,
    "tradeoffs": 3,
    "gaps": 4,
    "first_steps": 3,
}


def _shape(value, required, optional=()):
    return isinstance(value, dict) and required <= value.keys() <= required.union(optional)


def _count(value):
    return type(value) is int and value >= 0


def _totals(group, items, limit):
    return (
        isinstance(items, list)
        and len(items) <= limit
        and _count(group["total"])
        and _count(group["omitted"])
        and group["total"] == len(items) + group["omitted"]
        and group["truncated"] is bool(group["omitted"])
    )


def _id(value):
    return isinstance(value, str) and value.isprintable() and 0 < len(value.encode()) <= 192


def _group(group, limit=128, extra=frozenset()):
    return (
        _shape(group, _FIELDS | extra)
        and group["status"] == "observed"
        and _totals(group, group["ids"], limit)
        and all(map(_id, group["ids"]))
    )


def _missing_group(group, extra=frozenset()):
    return (
        _shape(group, {"status", "total", "reason"} | extra)
        and group["status"] in _MISSING
        and group["total"] is None
        and group["reason"] in _REASONS
    )


def _transport(value):
    status = value["httpStatus"]
    return (
        value["preflight"] in ("observed", "failed", "unknown")
        and all(value[k] is None or type(value[k]) is bool for k in ("reserved", "adapter", "sent"))
        and ("transportValid" not in value or type(value["transportValid"]) is bool)
        and (
            (status is None and value["sent"] is not True)
            or (type(status) is int and 100 <= status <= 599 and value["sent"] is True)
        )
    )


def _attempt(value, number):
    required = _TRANSPORT | {
        "number",
        "provided",
        "evidence",
        "parsed",
        "validated",
        "accepted",
        "reason",
    }
    return (
        _shape(value, required, {"transportValid"})
        and _count(value["number"])
        and value["number"] == number
        and value["reason"] in _REASONS
        and _transport(value)
        and all(type(value[key]) is bool for key in ("parsed", "validated", "accepted"))
        and _group(value["provided"])
        and (_group(value["evidence"]) or _missing_group(value["evidence"]))
    )


def _stage(name, group):
    if _missing_group(group):
        return True
    if name == "legacy":
        if type(group.get("accepted")) is not bool or group["reason"] not in _REASONS:
            return False
        if _missing_group(group, {"accepted"}):
            return True
        fields = _TRANSPORT | {"accepted", "reason"} | ({"transportValid"} & group.keys())
        return _group(group, extra=fields) and _transport(group)
    if name == "initial":
        return _group(group, extra={"entities"}) and _group(group["entities"])
    if name == "expanded":
        return (
            _group(group, extra={"mode", "reason"})
            and group["reason"] in _REASONS
            and group["mode"] in ("lexical", "hybrid", "semantic", "vector", "other")
        )
    if name == "merged":
        losses = {"duplicates", "unavailable", "conflicts"}
        return (
            _group(group, extra=losses | {"inputs", "overflow"})
            and all(_group(group[k]) for k in losses | {"overflow"})
            and _count(group["inputs"])
            and group["inputs"] == group["total"] + sum(group[k]["total"] for k in losses)
            and group["overflow"]["total"] == max(0, group["total"] - 40)
        )
    if name == "fitted":
        details = {"removed", "catalog", "catalogRemoved"}
        return (
            _group(group, extra=details | {"bytes", "limit", "overLimit"})
            and all(_group(group[k]) for k in details)
            and _count(group["bytes"])
            and _count(group["limit"])
            and group["overLimit"] is (group["bytes"] > group["limit"])
        )
    return _group(group) and group["total"] <= 40


def _location(value, whole=False):
    if not _shape(value, {"section", "index", "candidateIndex"}):
        return False
    section, index, candidate = value["section"], value["index"], value["candidateIndex"]
    if section == "candidates":
        if not _count(candidate) or candidate >= 3:
            return False
    elif candidate is not None or whole:
        return False
    if whole:
        return index is None
    return _count(index) and (section == "reasons" or index < _LIMITS.get(section, 0))


def _item(value):
    required = {"source", "action", "reason"}
    if not _shape(
        value, required, {"final", "entityId", "from", "basis", "claimIds", "claimTotal", "clip"}
    ):
        return False
    action = value["action"]
    whole = action in ("removed", "skipped")
    if (
        action not in ("removed", "skipped", "kept", "pruned", "replaced", "rejected")
        or value["reason"] not in _REASONS
        or not _location(value["source"], whole)
        or any(not _location(value[k]) for k in ("final", "from") if k in value)
        or ("entityId" in value and not _id(value["entityId"]))
    ):
        return False
    section = value["source"]["section"]
    if section == "reasons" or ("from" in value) != (section == "summary" and action == "replaced"):
        return False
    if whole or section == "headline":
        return not (value.keys() & {"claimTotal", "claimIds", "basis", "clip"})
    ids = value["claimIds"]
    count = value["claimTotal"]
    if (
        value["basis"] not in ("verified", "model-knowledge")
        or not _group(ids, 4)
        or ids["total"] > 4
        or not _count(count)
        or count > 64
    ):
        return False
    if "clip" not in value:
        return count == ids["total"]
    return value["clip"] == ("citation-limit" if count > 4 else "text-limit") and ids["total"] == (
        0 if value["basis"] == "verified" else min(count, 4)
    )


def _validation(value):
    return _missing_group(value) or (
        _shape(value, {"status", "total", "omitted", "truncated", "trims", "items"})
        and value["status"] == "observed"
        and _count(value["trims"])
        and _totals(value, value["items"], 32)
        and all(map(_item, value["items"]))
    )


def _final(value):
    return (
        _shape(value, {"saved", "cited", "lines"})
        and _group(value["saved"])
        and _group(value["cited"])
        and isinstance(value["lines"], list)
        and all(
            _shape(line, {"position", "claimIds"})
            and _location(line["position"])
            and _group(line["claimIds"], 4)
            for line in value["lines"]
        )
        and value["cited"]["total"] == sum(line["claimIds"]["total"] for line in value["lines"])
    )


def _valid_trace(data):
    base = set(_VERSION) | {"path", "reason", "truncated", "stages"}
    rest = {"catalogFingerprint", "attempts", "validation", "final"}
    if (
        not _shape(data, base, rest)
        or type(data["schemaVersion"]) is not int
        or data.get("schemaVersion") != 1
        or data.get("ruleVersion") not in ("citation-scope-1", "citation-scope-2")
        or data["path"] not in ("rules", "model", "model-fallback", "legacy")
        or data["reason"] not in _REASONS
        or not _shape(data["stages"], set(_STAGES))
    ):
        return False
    stages = data["stages"]
    if set(data) == base:
        return (
            data["reason"] == "trace-size-limit"
            and data["truncated"] is True
            and all(
                _shape(g, {"status", "total"})
                and (
                    _count(g["total"])
                    if g["status"] == "observed"
                    else g["status"] in _MISSING and g["total"] is None
                )
                for g in stages.values()
            )
        )
    if set(data) != base | rest:
        return False
    fingerprint = data["catalogFingerprint"]
    attempts = data["attempts"]
    return (
        (fingerprint is None or re.fullmatch("[a-f0-9]{32}", fingerprint))
        and all(_stage(name, g) for name, g in stages.items())
        and isinstance(attempts, list)
        and len(attempts) <= 2
        and all(_attempt(a, i) for i, a in enumerate(attempts, 1))
        and _validation(data["validation"])
        and _final(data["final"])
        and data["truncated"]
        is (
            data["validation"].get("truncated", False) or any(g["truncated"] for g in _groups(data))
        )
    )


def read_trace(session, research_id, user_id):
    raw = session.scalar(
        select(ResearchDecisionTraceRecord.payload_json)
        .join(ResearchRecord, ResearchRecord.id == ResearchDecisionTraceRecord.research_id)
        .where(ResearchRecord.id == research_id, ResearchRecord.user_id == user_id)
    )
    if raw is None:
        return None
    try:
        data = json.loads(raw) if len(raw.encode()) <= MAX_BYTES else None
        if _valid_trace(data):
            return data
    except (ValueError, TypeError, RecursionError, KeyError, AttributeError):
        pass
    return {"status": "unknown"}
