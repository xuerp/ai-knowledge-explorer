import re

from .claim_normalization import canonical_predicate
from .schemas import (
    RELATION_KINDS,
    ReviewBatchDecision,
    ReviewDecision,
    ReviewQueueItem,
)

DATABASE_SCHEMA_REVISION = "20261205_0036"
SERVICE_RELEASE = "2026.09.01-review-observability-v68"

RELATION_CLAIM_PREDICATES = set(RELATION_KINDS)

RELATION_PREDICATE_ANCHORS = {
    "developed-by": ("developed-by", "developed by", "开发"),
    "based-on": ("based-on", "based on", "基于"),
    "competes-with": ("competes-with", "competes with", "竞争", "竞品"),
    "benchmarked-on": (
        "benchmarked-on",
        "benchmarked on",
        "evaluated on",
        "评测",
        "基准测试",
    ),
    "uses": ("uses", "using", "使用", "采用"),
    "cited-by": ("cited-by", "cited by", "被引用"),
    "part-of": ("part-of", "part of", "属于", "隶属于"),
    "successor-of": ("successor-of", "successor of", "继任", "后继"),
    "integrates-with": ("integrates-with", "integrates with", "集成", "兼容"),
}


def review_item_has_anchored_excerpt(item: ReviewQueueItem) -> bool:
    subject = " ".join((item.claim.subject or "").casefold().split())
    object_or_value = " ".join((item.claim.object_or_value or "").casefold().split())
    if not subject or not object_or_value:
        return False
    return any(
        subject in " ".join((evidence.source_excerpt or "").casefold().split())
        and object_or_value in " ".join((evidence.source_excerpt or "").casefold().split())
        for evidence in item.evidence_items
    )


# Mirrored in src/domain/review-priority.ts. A fact that dates an event (release,
# deprecation, price change) or sets a price or limit needs a person even when its
# words appear in the source: the date or the condition can still be wrong.
_HIGH_RISK_PREDICATE = re.compile(
    r"^(release|released|launch|announced|introduced|available)|-(on|at|date)$"
    r"|deprecat|retire|shutdown|sunset|price|pricing|cost|benchmark|context|token"
    r"|limit|status|availab|reject|unsupported|not-supported"
)
# Mirrors isDatedEventPredicate in src/domain/claim-normalization.ts.
_DATED_EVENT_PREDICATE = re.compile(
    r"^(release|released|launched|announced|introduced)|-(on|at)$|-date$"
    r"|deprecat|retire|shutdown|changed"
)
# Words that restrict who, when or how a fact holds. "The advisor tool rejects
# Claude Opus 4.8" held only on Claude Sonnet 5.5, a condition the claim dropped.
_RESTRICTING_WORDS = re.compile(
    r"\b(reject|rejects|rejected|no longer|not|only|except|unless|instead|cannot|can't)\b"
    r"|拒绝|不再|不能|不支持|仅|只有|除了|除非|而非",
    re.IGNORECASE,
)
_ISO_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_MONTHS = (
    "january",
    "february",
    "march",
    "april",
    "may",
    "june",
    "july",
    "august",
    "september",
    "october",
    "november",
    "december",
)
_LONG_DATE = re.compile(r"\b([a-z]{3,9})\.?\s+(\d{1,2}),?\s+(\d{4})\b", re.IGNORECASE)
_ZH_DATE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")


def _dates_in(text: str) -> set[str]:
    found = {"-".join(match.groups()) for match in _ISO_DATE.finditer(text)}
    for month, day, year in _LONG_DATE.findall(text):
        prefix = month.casefold()[:3]
        index = next((i for i, name in enumerate(_MONTHS) if name.startswith(prefix)), None)
        if index is not None:
            found.add(f"{year}-{index + 1:02d}-{int(day):02d}")
    for year, month, day in _ZH_DATE.findall(text):
        found.add(f"{year}-{int(month):02d}-{int(day):02d}")
    return found


def review_item_batch_blockers(item: ReviewQueueItem) -> list[str]:
    """Why one-click approval must not publish this candidate; empty when it may.

    Literal anchoring only shows the words are in the source. It cannot show a
    date belongs to this entry or that a condition was kept, so those go to a person.
    """
    claim = item.claim
    reasons: list[str] = []
    if item.status != "pending" or item.conflict_claim_ids:
        reasons.append("conflict")
    if not review_item_has_anchored_excerpt(item):
        reasons.append("not-anchored")
    if not item.evidence_items or any(e.type == "community" for e in item.evidence_items):
        reasons.append("weak-source")
    if _HIGH_RISK_PREDICATE.search(canonical_predicate(claim.predicate)):
        reasons.append("sensitive-predicate")
    if (
        _DATED_EVENT_PREDICATE.search(canonical_predicate(claim.predicate))
        and not claim.valid_from
        and not any(e.published_at for e in item.evidence_items)
    ):
        # Matches the queue's "缺日期" tag: an event whose fact and source are both undated.
        # A standing property (price, limit) holds as of the page and needs no date.
        reasons.append("undated")
    if claim.valid_from:
        excerpts = " ".join(e.source_excerpt or "" for e in item.evidence_items)
        stated = _dates_in(" ".join(filter(None, (claim.text.en, claim.text.zh))))
        # The claim names a date the quoted source never states (12-04 vs 09-28).
        if (stated | {claim.valid_from}) - _dates_in(excerpts) and _dates_in(excerpts):
            reasons.append("date-not-in-source")
    if any(
        _RESTRICTING_WORDS.search(text or "")
        for text in (claim.text.en, claim.text.zh, claim.object_or_value)
    ):
        reasons.append("restricting-words")
    return reasons


def review_item_is_deterministically_invalid(item: ReviewQueueItem) -> bool:
    """Only items that cannot be published at all.

    A present official excerpt that does not literally contain both the subject
    and the value is not garbage. Those stay for a person to read.
    """
    return not item.entity_id or not item.evidence_items


def review_decision_note(decision: ReviewDecision | ReviewBatchDecision) -> str | None:
    """Prefer the Epic 4 field while accepting the pre-Epic 4 request contract."""
    return decision.reason_note or decision.reason
