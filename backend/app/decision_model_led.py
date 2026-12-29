"""Model-led decision analysis: the model proposes, the host validates.

Hard constraints (docs/HANDOFF_DECISION_MODEL_LED_20261122.md):
1. A `verified` point must cite supplied grounded claims; quoted numbers, dates
   and token counts must appear in those claims.
2. A candidate that violates an explicit hard requirement is pruned.
3. Unknown price is never "free"; evidence volume is never a capability ranking.
4. A `model-knowledge` point carries no citation and no concrete price,
   benchmark score or release date.
"""

from __future__ import annotations

import re
import unicodedata

from pydantic import ValidationError

from .answer_generation import _quoted_values
from .decision_citation_scope import CitationScope, unverified_condition
from .decision_constraints import constraint_failures, is_available_version
from .decision_trace import observe
from .generation_runtime import ANALYSIS_INPUT_LIMIT, ModelInputTooLarge, compact_evidence
from .model_budget import ModelBudgetBusy, ModelBudgetUnavailable
from .schemas import (
    DecisionModelLedCandidate,
    DecisionModelLedLine,
    ModelLedAnalysis,
    ModelLedPayload,
    ModelLedPoint,
    ModelLedPrunedItem,
    ResearchCitation,
)

# Failures that mean the reviewed evidence CONTRADICTS a user requirement, or the
# user excluded the candidate. "Unverified" failures are not violations here:
# the model may still discuss the candidate, labelled as unverified.
VIOLATIONS = frozenset(
    {
        "excluded",
        "data-boundary-violated",
        "commercial-use-prohibited",
        "over-budget",
        "context-too-small",
        "unavailable-version",
        "billing-channel-mismatch",
    }
)

_FREE = re.compile(r"免费|不收费|零成本|\bfree\b|no cost|zero cost", re.IGNORECASE)
_NEGATED_FREE = re.compile(
    r"(?:不|非|并非|未必|不是|不代表|不等于|不能当成|不要当成|别当成)[^，,。；;]{0,4}免费"
    r"|\b(?:not|isn't|is not|never|no)\s+(?:\w+\s+){0,2}free\b",
    re.IGNORECASE,
)
_RANKING = re.compile(
    r"资料最多|证据最多|引用最多|最多的(资料|证据)|more evidence (means|so)|most (cited|evidence)",
    re.IGNORECASE,
)
_PRICE = re.compile(r"[$¥￥€]\s*\d|\d+(?:\.\d+)?\s*(?:元|美元|美金|usd|cny|rmb)", re.IGNORECASE)
_SCORE = re.compile(r"\d+(?:\.\d+)?\s*(?:%|％|分\b|points?\b)", re.IGNORECASE)
_DATE = re.compile(r"\b(?:19|20)\d{2}[-/年.]\s*\d{1,2}|\b(?:19|20)\d{2}\s*年")


def _claims_free(text: str) -> bool:
    """True when text asserts something is free; negated warnings do not count."""
    return bool(_FREE.search(_NEGATED_FREE.sub(" ", text)))


class ModelLedRejected(ValueError):
    """Analysis rejected; `reason` is a short code safe to store and show to staff."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# Output bounds the transport schema cannot express (maxItems/maxLength are
# stripped for the gateway), so oversized model output is trimmed, not rejected.
_LIST_LIMITS = {"candidates": 3, "tradeoffs": 3, "gaps": 4, "firstSteps": 3}
_POINT_LIMIT = 3
_TEXT_LIMITS = {
    "understoodTaskZh": 200,
    "understoodTaskEn": 320,
    "headlineZh": 120,
    "headlineEn": 200,
    "textZh": 240,
    "textEn": 400,
}


def _clip(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 1].rstrip() + "…"


def _trim_point(point, trims, section, index=0, candidate=None):
    if not isinstance(point, dict):
        return point
    original = point
    point = dict(point)
    for key in ("textZh", "textEn"):
        if isinstance(point.get(key), str):
            point[key] = _clip(point[key], _TEXT_LIMITS[key])
    if isinstance(point.get("claimIds"), list):
        point["claimIds"] = point["claimIds"][:4]
    if point != original:
        trims.append("point")
        ids = original.get("claimIds")
        count = len(ids) if isinstance(ids, list) else 0
        observe(
            "clipped",
            section,
            candidate,
            index,
            count,
            "citation-limit" if count > 4 else "text-limit",
        )
        if point.get("basis") == "verified":
            # Never certify a prefix when a subject or conflicting ID was cut off.
            point["claimIds"] = []
    return point


def parse_model_led(raw: str) -> tuple[ModelLedPayload, list[str]]:
    """Strictly validate after trimming over-long lists and text to the limits.

    Returns the payload and the trims applied, so a trim is recorded rather than
    silently changing what the model wrote.
    """
    import json

    try:
        data = json.loads(raw)
    except ValueError as error:
        raise ModelLedRejected("output-not-json") from error
    if not isinstance(data, dict):
        raise ModelLedRejected("output-not-object")
    trims: list[str] = []
    for key, limit in _TEXT_LIMITS.items():
        if isinstance(data.get(key), str) and len(data[key]) > limit:
            data[key] = _clip(data[key], limit)
            trims.append(f"text:{key}")
    if "summary" in data:
        data["summary"] = _trim_point(data["summary"], trims, "summary")
    for key, limit in _LIST_LIMITS.items():
        items = data.get(key)
        if isinstance(items, list):
            if len(items) > limit:
                trims.append(f"list:{key}:{len(items)}>{limit}")
                items = items[:limit]
            if key == "candidates":
                trimmed = []
                for candidate in items:
                    if isinstance(candidate, dict) and isinstance(candidate.get("points"), list):
                        candidate = dict(candidate)
                        if len(candidate["points"]) > _POINT_LIMIT:
                            trims.append("list:candidate.points")
                        candidate["points"] = [
                            _trim_point(point, trims, key, i, len(trimmed))
                            for i, point in enumerate(candidate["points"][:_POINT_LIMIT])
                        ]
                    trimmed.append(candidate)
                items = trimmed
            else:
                section = "first_steps" if key == "firstSteps" else key
                items = [_trim_point(point, trims, section, i) for i, point in enumerate(items)]
            data[key] = items
    try:
        return ModelLedPayload.model_validate(data), trims
    except ValidationError as error:
        first = error.errors()[0] if error.errors() else {}
        location = ".".join(str(part) for part in first.get("loc", ()))[:60]
        raise ModelLedRejected(f"schema:{first.get('type', 'invalid')}:{location}") from error


# A version continues a name when the next character extends it: a digit, a
# point, a hyphen or a letter. "GPT-5" is not mentioned by "GPT-5.4", and
# "Claude Opus 4" is not mentioned by "Claude Opus 4.5"; "GPT-5。" is.
_NAME_CONTINUES = re.compile(r"[0-9A-Za-z.\-_]")
# A space then a version number also extends it: "GPT Realtime 2.1".
_SPACED_VERSION = re.compile(r"\s+v?\d")


def _name_matches(text, name):
    """Yield left-boundary matches, including unrecognized continuations."""
    needle = name.casefold()
    haystack = text.casefold()
    start = haystack.find(needle)
    while start != -1:
        before = haystack[start - 1] if start > 0 else ""
        after_index = start + len(needle)
        after = haystack[after_index] if after_index < len(haystack) else ""
        # ASCII names need a boundary on the left too ("xgpt-5" is another word).
        left_ok = not before or not (needle[:1].isascii() and _NAME_CONTINUES.match(before))
        extended = bool(after and _NAME_CONTINUES.match(after)) or bool(
            _SPACED_VERSION.match(haystack, after_index)
        )
        if left_ok:
            yield start, after_index, extended
        start = haystack.find(needle, start + 1)


def mentions_name(text: str, name: str) -> bool:
    return any(not extended for _, _, extended in _name_matches(text, name))


def _normalized(text):
    return "".join(
        char
        for char in unicodedata.normalize("NFKC", text).casefold()
        if not char.isspace() and unicodedata.category(char)[0] not in "PZ"
    )


_SCOPE_FAILURES = ("citation-", "condition-", "comparison-", "verified-without-citation")


def _texts(point: ModelLedPoint) -> tuple[str, str]:
    return point.text_zh, point.text_en


def point_problem(point: ModelLedPoint, citations: dict[str, ResearchCitation]) -> str | None:
    """Return why a point must be dropped, or None when it may be shown."""
    joined = " ".join(_texts(point))
    if _RANKING.search(joined):
        return "evidence-volume-ranking"
    if point.basis == "model-knowledge":
        if point.claim_ids:
            return "model-knowledge-cited"
        if _PRICE.search(joined) or _SCORE.search(joined) or _DATE.search(joined):
            return "model-knowledge-specific-value"
        if _claims_free(joined):
            return "unverified-free"
        return None
    if not point.claim_ids:
        return "verified-without-citation"
    supported: set[str] = set()
    for claim_id in point.claim_ids:
        citation = citations.get(claim_id)
        if citation is None:
            return "unknown-claim"
        if not citation.evidence:
            return "claim-without-evidence"
        claim = citation.claim
        supported |= _quoted_values(
            claim.text.zh,
            claim.text.en,
            claim.object_or_value or "",
            claim.valid_from or "",
            claim.valid_to or "",
        )
    if _quoted_values(*_texts(point)) - supported:
        return "value-absent-from-claims"
    if _claims_free(joined) and not any(
        _claims_free(citations[key].claim.text.zh + " " + citations[key].claim.text.en)
        for key in point.claim_ids
    ):
        return "unverified-free"
    return None


def _line(point: ModelLedPoint, language: str) -> DecisionModelLedLine:
    return DecisionModelLedLine(
        basis=point.basis,
        text=point.text_zh if language == "zh" else point.text_en,
        claim_ids=list(point.claim_ids),
    )


def validate_model_led(
    payload: ModelLedPayload,
    citations: list[ResearchCitation],
    snapshot,
    context,
    language: str,
    *,
    for_report: bool = False,
) -> ModelLedAnalysis:
    """Prune non-compliant content. Raise ValueError when nothing safe remains."""
    if payload.refused:
        raise ModelLedRejected("refused")
    entities = {entity.id: entity for entity in snapshot.entities}
    scope = CitationScope(entities, citations, context, _name_matches)
    by_claim = scope.citations
    claims_by_entity: dict[str, list] = {}
    for item in citations:
        if item.claim.entity_id:
            claims_by_entity.setdefault(item.claim.entity_id, []).append(item.claim)
    pruned: list[ModelLedPrunedItem] = []

    shared = {item.entity_id for item in payload.candidates}
    rejected_text = set()
    lost_primary = False
    excluded = set()

    def problem_for(point, entity_id, section):
        def check_values(text, ids):
            clause = point.model_copy(update={"text_zh": text, "text_en": text, "claim_ids": ids})
            return point_problem(clause, by_claim)

        return point_problem(point, by_claim) or scope.problem(
            point, _texts(point), entity_id, shared, check_values, section
        )

    def repeats(text):
        normalized = _normalized(text)
        return any(value in normalized for value in rejected_text)

    def excluded_name(text):
        for key in sorted(excluded):
            entity = entities[key]
            if any(
                mentions_name(text, name)
                for name in (entity.name.zh, entity.name.en, *(entity.aliases or []))
                if name
            ):
                return key
        return None

    inspected = {}

    def inspect_points(points, section, entity_id=None):
        for point in points:
            problem = problem_for(point, entity_id, section)
            inspected[id(point), section, entity_id] = problem
            if problem and point.basis == "verified":
                rejected_text.update(
                    value for value in map(_normalized, _texts(point)) if len(value) >= 6
                )

    def keep(points, section, entity_id=None, candidate_index=None):
        kept = []
        for index, point in enumerate(points):
            problem = inspected[id(point), section, entity_id]
            text = " ".join(_texts(point))
            if not problem and (hit := excluded_name(text)):
                problem = "recommends-excluded:" + hit
            if not problem and point.basis == "model-knowledge" and repeats(text):
                problem = "repeats-rejected"
            if problem:
                pruned.append(
                    ModelLedPrunedItem(section=section, entity_id=entity_id, reason=problem)
                )
            else:
                kept.append(_line(point, language))
                if section == "first_steps":
                    for field in ("check", "if_fails"):
                        value = (getattr(point, field) or "").strip()
                        if not value:
                            continue
                        check = point.model_copy(
                            update={
                                "text_zh": value,
                                "text_en": value,
                                "basis": "model-knowledge",
                                "claim_ids": [],
                            }
                        )
                        issue = point_problem(check, {})
                        if len(value) > (160 if language == "zh" else 280):
                            issue = "overlong"
                        if issue:
                            pruned.append(
                                ModelLedPrunedItem(section=section, reason=field + ":" + issue)
                            )
                        else:
                            setattr(kept[-1], field, value)
            observe(
                "position",
                section,
                candidate_index,
                index,
                point,
                entity_id,
                problem,
                "pruned" if problem else "kept",
                None if problem else kept[-1],
            )
        return kept

    # Resolve hard exclusions before processing any narrative that could name them.
    violations = {}
    for key in shared.intersection(entities):
        if context is not None:
            failures = constraint_failures(entities[key], claims_by_entity.get(key, []), context)
            if violated := VIOLATIONS.intersection(failures):
                violations[key] = "hard-requirement:" + ",".join(sorted(violated))
    excluded.update(violations)

    # Check first, render second. A later rejected premise also invalidates an
    # earlier uncited repetition. Skip whole excluded/duplicate proposals.
    prepared = set()
    for proposal in payload.candidates:
        key = proposal.entity_id
        if key in entities and key not in prepared and key not in excluded:
            inspect_points(proposal.points, "candidates", key)
            prepared.add(key)
            if all(inspected[id(p), "candidates", key] for p in proposal.points):
                excluded.add(key)
    inspect_points([payload.summary], "summary")
    for section in ("tradeoffs", "gaps", "first_steps"):
        inspect_points(getattr(payload, section), section)

    candidates: list[DecisionModelLedCandidate] = []
    seen: set[str] = set()
    for candidate_index, proposal in enumerate(payload.candidates):
        entity = entities.get(proposal.entity_id)
        if entity is None or proposal.entity_id in seen:
            observe(
                "position",
                "candidates",
                candidate_index,
                None,
                None,
                proposal.entity_id,
                "unknown-entity",
                "skipped",
            )
            pruned.append(
                ModelLedPrunedItem(
                    section="candidates", entity_id=proposal.entity_id, reason="unknown-entity"
                )
            )
            continue
        seen.add(proposal.entity_id)
        if entity.id in violations:
            observe(
                "position",
                "candidates",
                candidate_index,
                None,
                None,
                entity.id,
                violations[entity.id],
                "skipped",
            )
            pruned.append(
                ModelLedPrunedItem(
                    section="candidates", entity_id=entity.id, reason=violations[entity.id]
                )
            )
            continue
        points = keep(proposal.points, "candidates", entity.id, candidate_index)
        if points:
            candidates.append(
                DecisionModelLedCandidate(entity_id=entity.id, role=proposal.role, points=points)
            )
        else:
            observe(
                "position", "candidates", candidate_index, None, None, entity.id, None, "removed"
            )
            excluded.add(entity.id)
            if proposal.role == "primary":
                lost_primary = True
    if candidates and not lost_primary and not any(item.role == "primary" for item in candidates):
        candidates[0].role = "primary"
    summary_problem = inspected[id(payload.summary), "summary", None]
    tradeoffs = keep(payload.tradeoffs, "tradeoffs")
    gaps = keep(payload.gaps, "gaps")
    first_steps = keep(payload.first_steps, "first_steps")
    headline_text = payload.headline_zh + " " + payload.headline_en
    all_values: set[str] = set()
    for item in citations:
        all_values |= _quoted_values(
            item.claim.text.zh, item.claim.text.en, item.claim.object_or_value or ""
        )
    headline_problem = (
        "evidence-volume-ranking"
        if _RANKING.search(headline_text)
        else "unverified-free"
        if _claims_free(headline_text)
        else "value-absent-from-claims"
        if _quoted_values(payload.headline_zh, payload.headline_en) - all_values
        else None
    )
    # A pruned candidate must not survive in free text that recommends it. The
    # offending headline or summary is replaced below, never shown as written.
    summary_text = " ".join(_texts(payload.summary)).casefold()
    if headline_problem is None and (hit := excluded_name(headline_text)):
        headline_problem = "recommends-excluded:" + hit
    if summary_problem is None and (hit := excluded_name(summary_text)):
        summary_problem = "recommends-excluded:" + hit
    if not headline_problem and repeats(headline_text):
        headline_problem = "repeats-rejected"
    if not headline_problem and any(
        unverified_condition(text, context, "headline")
        for text in (payload.headline_zh, payload.headline_en)
    ):
        headline_problem = "condition-unsupported"
    if not summary_problem and payload.summary.basis == "model-knowledge" and repeats(summary_text):
        summary_problem = "repeats-rejected"
    scope_failure = any(
        reason and reason.startswith(_SCOPE_FAILURES)
        for reason in (*inspected.values(), headline_problem)
    )
    supported = {
        item.entity_id for item in candidates if any(p.basis == "verified" for p in item.points)
    }

    def unsupported(*texts):
        return scope_failure and any((scope.subjects(text) or set()) - supported for text in texts)

    # Standalone pruning can return candidate-free steps for inspection.
    # Only the report path can promote an otherwise intact lead to advice.
    if (
        for_report
        or payload.candidates
        or summary_problem
        or not any(line.basis == "verified" for line in first_steps)
    ):
        if not headline_problem and unsupported(payload.headline_zh, payload.headline_en):
            headline_problem = "recommends-unsupported"
        if not summary_problem and unsupported(*_texts(payload.summary)):
            summary_problem = "recommends-unsupported"
    pick = (lambda zh, en: zh) if language == "zh" else (lambda zh, en: en)
    summary = _line(payload.summary, language)
    if summary_problem:
        # Replace one bad lead sentence with the first compliant line instead of
        # discarding the whole analysis.
        pruned.append(ModelLedPrunedItem(section="summary", reason=summary_problem))
        fallback = next(
            (
                line
                for line in (
                    *(point for item in candidates for point in item.points),
                    *tradeoffs,
                    *first_steps,
                )
                # The stand-in must not reintroduce an excluded product either.
                if not excluded_name(line.text)
                and not unsupported(line.text)
                and not repeats(line.text)
                and (
                    line.basis == "verified"
                    or not unverified_condition(line.text, context, "summary")
                )
                and (line.basis != "verified" or len(candidates) == 1 or scope.subjects(line.text))
            ),
            None,
        )
        if fallback is None:
            observe(
                "position", "summary", None, 0, payload.summary, None, summary_problem, "rejected"
            )
            raise ModelLedRejected("summary:" + summary_problem)
        summary = fallback
    observe(
        "position",
        "summary",
        None,
        0,
        payload.summary,
        None,
        summary_problem,
        "replaced" if summary_problem else "kept",
        summary,
    )
    headline = pick(payload.headline_zh, payload.headline_en)
    if headline_problem:
        pruned.append(ModelLedPrunedItem(section="headline", reason=headline_problem))
        primary = next((item for item in candidates if item.role == "primary"), None)
        if primary is None:
            observe("position", "headline", None, 0, None, None, headline_problem, "rejected")
            raise ModelLedRejected("headline:" + headline_problem)
        name = entities[primary.entity_id].name
        headline = pick(f"可以先从 {name.zh} 开始", f"Start with {name.en}")
    observe(
        "position",
        "headline",
        None,
        0,
        None,
        None,
        headline_problem,
        "replaced" if headline_problem else "kept",
    )
    return ModelLedAnalysis(
        understood_task=pick(payload.understood_task_zh, payload.understood_task_en),
        headline=headline,
        summary=summary,
        candidates=candidates,
        tradeoffs=tradeoffs,
        gaps=gaps,
        first_steps=first_steps,
        pruned=pruned,
    )


def saved_analysis_safe(analysis, citations, snapshot, context):
    """Read-only verification. Never compact saved arrays keyed by their positions."""
    entities = {e.id: e for e in snapshot.entities}
    scope = CitationScope(entities, citations, context, _name_matches)
    shared = {c.entity_id for c in analysis.candidates}
    # Only the host-generated question may name an unsupported input here.
    question = any(
        c.role == "primary"
        and c.unverified_conditions
        and c.entity_id in entities
        and analysis.readiness == "needs-verification"
        and analysis.headline
        == "先确认 "
        + entities[c.entity_id].name.zh
        + " 能否"
        + "、".join(CONDITIONS[k][0] for k in c.unverified_conditions)
        for c in analysis.candidates
    )
    if not question and unverified_condition(analysis.headline, context, "headline"):
        return False
    if len(shared) != len(analysis.candidates) or not shared <= entities.keys():
        return False
    for key in shared:
        claims = [item.claim for item in citations if item.claim.entity_id == key]
        if context and VIOLATIONS.intersection(constraint_failures(entities[key], claims, context)):
            return False

    def safe(line, section, owner=None):
        def check_values(text, ids):
            point = ModelLedPoint.model_construct(
                basis=line.basis, text_zh=text, text_en="", claim_ids=ids
            )
            return point_problem(point, scope.citations)

        return not (
            check_values(line.text, line.claim_ids)
            or scope.problem(line, (line.text,), owner, shared, check_values, section)
        )

    return (
        all(
            c.points and all(safe(p, "candidates", c.entity_id) for p in c.points)
            for c in analysis.candidates
        )
        and safe(analysis.summary, "summary")
        and all(
            safe(line, section)
            for section in ("tradeoffs", "gaps", "first_steps")
            for line in getattr(analysis, section)
        )
    )


def catalog_digest(snapshot, citations: list[ResearchCitation], limit: int = 40) -> list[dict]:
    """Entities the model may name: retrieved ones first, then other current products."""
    retrieved = []
    for item in citations:
        if item.claim.entity_id and item.claim.entity_id not in retrieved:
            retrieved.append(item.claim.entity_id)
    entities = {entity.id: entity for entity in snapshot.entities}
    # Only available versions may be proposed, retrieved or not; previews count.
    ordered = [
        entities[key]
        for key in retrieved
        if key in entities and is_available_version(entities[key])
    ] + [
        entity
        for entity in snapshot.entities
        if entity.id not in retrieved
        and is_available_version(entity)
        and entity.type not in {"company", "paper", "benchmark", "dataset"}
    ]
    return [
        {
            "entityId": entity.id,
            "type": entity.type,
            "name": entity.name.en,
            "vendor": entity.vendor,
            "tags": entity.tags[:6],
        }
        for entity in ordered[:limit]
    ]


class ModelLedOutcome:
    __slots__ = ("analysis", "attempts", "citations", "detail", "fallback_reason")

    def __init__(
        self,
        analysis: ModelLedAnalysis | None,
        fallback_reason: str | None,
        citations: list[ResearchCitation] | None = None,
        *,
        detail: str | None = None,
        attempts: int = 0,
    ):
        self.analysis = analysis
        self.fallback_reason = fallback_reason
        # Evidence supplied to the model; saved so every cited source resolves.
        self.citations = citations or []
        # Short rule/field code for the last failure; never task text or model output.
        self.detail = detail
        self.attempts = attempts


# Only output-shape problems are worth one corrective retry. Provider faults,
# budget refusals and real rule violations would fail the same way again.
_RETRYABLE = (
    "incomplete:",
    "output-not-json",
    "output-not-object",
    "schema:",
    # A truncated or overlong answer: retry once and ask for a shorter one.
    "transport:unfinished-response",
    "transport:response-too-long",
)


CONDITIONS = {
    "image": ("读取图片输入", "read image input"),
    "audio": ("读取音频输入", "read audio input"),
    "video": ("读取视频输入", "read video input"),
    "commercial-use": ("用于商业场景", "be used commercially"),
}


def require_actions(analysis, citations, snapshot, context, language):
    from .decision_citation_scope import _COMMERCIAL, _MODALITIES

    zh = language == "zh"
    missing = []
    if context:
        entities = {e.id: e for e in snapshot.entities}
        for candidate in analysis.candidates:
            entity = entities[candidate.entity_id]
            claims = [
                c.claim
                for c in citations
                if c.claim.entity_id == entity.id
                and c.evidence
                and c.claim.confidence == "verified"
            ]
            for key in dict.fromkeys(context.input_modalities):
                if key in CONDITIONS and "input-modality-unverified" in constraint_failures(
                    entity, claims, context.model_copy(update={"input_modalities": [key]})
                ):
                    candidate.unverified_conditions.append(key)
            if "commercial-use-unverified" in constraint_failures(entity, claims, context):
                candidate.unverified_conditions.append("commercial-use")
            if candidate.role != "primary" or not candidate.unverified_conditions:
                continue
            missing = candidate.unverified_conditions
            name = entity.name.zh if zh else entity.name.en
            label = ("、" if zh else " and ").join(CONDITIONS[k][0 if zh else 1] for k in missing)
            analysis.readiness = "needs-verification"
            analysis.headline = (
                f"先确认 {name} 能否{label}" if zh else f"Confirm whether {name} can {label}"
            )
            text = (
                f"已收录资料没有说明 {name} 支持{label}，需要先在实际使用的入口确认。"
                if zh
                else f"Check whether {name} can {label} on your actual channel. The catalog does not confirm it."
            )
            analysis.gaps = analysis.gaps[:3] + [
                DecisionModelLedLine(text=text, basis="model-knowledge")
            ]
            analysis.pruned.append(
                ModelLedPrunedItem(section="gaps", reason="added:missing-key-condition")
            )
    if not analysis.first_steps:
        raise ModelLedRejected("incomplete:no-first-step")
    if not any(s.check and s.if_fails for s in analysis.first_steps):
        raise ModelLedRejected("incomplete:no-follow-up")
    for key in missing:
        pattern = _COMMERCIAL.pattern if key == "commercial-use" else _MODALITIES[key]
        if not any(
            re.search(pattern, s.text + " " + (s.check or ""), re.IGNORECASE)
            for s in analysis.first_steps
        ):
            raise ModelLedRejected("incomplete:step-not-about-condition")


def run_model_led(
    generator, task, citations, snapshot, context, language, *, user_id=None
) -> ModelLedOutcome:
    """One budgeted call. Any failure returns a reason; the caller keeps the rule path."""
    if generator is None or not hasattr(generator, "analyze"):
        return ModelLedOutcome(None, "model-led-unavailable")
    allows_user = getattr(generator, "allows_user", None)
    if allows_user is not None and not allows_user(user_id):
        # Invite-only account scope, not a provider fault; no budget is reserved.
        return ModelLedOutcome(None, "generation-not-entitled")
    requirements = (
        context.model_dump(mode="json", by_alias=True, exclude={"notes", "parent_research_id"})
        if context is not None
        else None
    )
    citations, catalog = fit_request(task, citations, snapshot, requirements, language)
    previous_error = None
    attempts = 0
    for _ in range(2):
        attempts += 1
        observe("attempt", citations)
        try:
            raw = generator.analyze(
                task,
                citations,
                language,
                user_id=user_id,
                context=requirements,
                catalog=catalog,
                **({"previous_error": previous_error} if previous_error else {}),
            )
            payload, trims = parse_model_led(raw)
            observe("parsed", trims)
            analysis = validate_model_led(
                payload, citations, snapshot, context, language, for_report=True
            )
            observe("validated")
            primary = next((c for c in analysis.candidates if c.role == "primary"), None)
            if payload.candidates and primary is None:
                raise ModelLedRejected("no-safe-primary")
            if (
                primary
                and not any(p.basis == "verified" for p in primary.points)
                and any(
                    p.entity_id == primary.entity_id and p.reason.startswith(_SCOPE_FAILURES)
                    for p in analysis.pruned
                )
            ):
                raise ModelLedRejected("no-safe-primary")
            require_actions(analysis, citations, snapshot, context, language)
            analysis.pruned.extend(
                ModelLedPrunedItem(section="output", reason="trimmed:" + item) for item in trims
            )
            return ModelLedOutcome(analysis, None, citations, attempts=attempts)
        except ModelInputTooLarge:
            return ModelLedOutcome(None, "model-led-too-large", attempts=attempts)
        except ModelBudgetBusy:
            return ModelLedOutcome(None, "model-led-busy", attempts=attempts)
        except ModelBudgetUnavailable:
            return ModelLedOutcome(None, "model-led-unavailable", attempts=attempts)
        except ModelLedRejected as error:
            observe("result", error.reason)
            if attempts == 1 and error.reason.startswith(_RETRYABLE):
                previous_error = error.reason
                continue
            return ModelLedOutcome(
                None, "model-led-invalid", detail=error.reason, attempts=attempts
            )
        except (ValueError, TypeError) as error:
            # The generator's own transport validation; the code is in the message.
            reason = _short_reason(error)
            observe("result", reason)
            if attempts == 1 and reason.startswith(_RETRYABLE):
                previous_error = reason
                continue
            return ModelLedOutcome(None, "model-led-invalid", detail=reason, attempts=attempts)
        except Exception as error:  # noqa: BLE001 -- provider faults must not leak or break research
            return ModelLedOutcome(
                None,
                "model-led-provider-error",
                detail="provider:" + type(error).__name__,
                attempts=attempts,
            )
    return ModelLedOutcome(None, "model-led-invalid", detail=previous_error, attempts=attempts)


# Fixed transport messages mapped to stable codes. Nothing from the model or the
# user is copied into a stored reason.
_TRANSPORT_REASONS = {
    "did not finish normally": "transport:unfinished-response",
    "Unexpected response content blocks": "transport:content-blocks",
    "usage receipt": "transport:usage-receipt",
    "allocation is closed": "transport:allocation-closed",
    "exceeds its bound": "transport:response-too-long",
    "Invalid structured response": "transport:invalid-structure",
}


def _short_reason(error: Exception) -> str:
    reason = getattr(error, "reason", None)
    if isinstance(reason, str):
        return reason
    message = str(error)
    for fragment, code in _TRANSPORT_REASONS.items():
        if fragment in message:
            return code
    return "error:" + type(error).__name__


# Instruction text and request envelope, measured generously.
_INSTRUCTION_BYTES = 4000


def request_size(task, citations, catalog, requirements, language) -> int:
    """Same conservative bound as BudgetedAnswerGenerator.invoke uses."""
    import json

    schema = json.dumps(ModelLedPayload.model_json_schema(by_alias=True))
    body = json.dumps(
        {
            "task": task,
            "language": language,
            "requirements": requirements,
            "catalog": catalog,
            "evidence": [compact_evidence(item) for item in citations],
        },
        ensure_ascii=False,
    )
    return len(body.encode()) + 2 * len(schema.encode()) + _INSTRUCTION_BYTES + 4096


def fit_request(task, citations, snapshot, requirements, language):
    """Drop the lowest-ranked evidence, then catalog rows, until the request fits."""
    citations = list(citations)
    catalog = catalog_digest(snapshot, citations)
    original, original_catalog = citations.copy(), catalog
    while (
        size := request_size(task, citations, catalog, requirements, language)
    ) > ANALYSIS_INPUT_LIMIT:
        if len(citations) > 8:
            citations.pop()
            catalog = catalog_digest(snapshot, citations, limit=len(catalog))
        elif len(catalog) > 10:
            catalog = catalog[:-5]
        else:
            break
    observe("fitted", original, original_catalog, citations, catalog, size, ANALYSIS_INPUT_LIMIT)
    return citations, catalog
