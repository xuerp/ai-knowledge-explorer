"""Keep a channel restriction with the capability it explicitly qualifies."""

import re
from collections import defaultdict

from .schemas import CandidateCreate

SUPPORT_PREDICATES = {
    "supports",
    "capability",
    "supported-feature",
    "supports-feature",
    "feature-support",
}
CAPABILITIES = SUPPORT_PREDICATES | {"input-modality"}
CHANNELS = {
    "channel",
    "access-channel",
    "availability",
    "available-in",
    "restriction",
    "limitation",
    "access",
    "access-mode",
    "requires",
    "interface",
    "plan",
    "region",
    "access-restriction",
}
_ONLY = re.compile(
    r"仅(?:限|能|可|支持)?(?:通过|在|使用)?\s*API(?:\s*入口)?|(?:via |through |using )?(?:the )?API[- ]only|only (?:via |through |using )?(?:the )?API",
    re.IGNORECASE,
)


def _predicate(claim):
    return (claim.predicate or "").lower().replace("_", "-")


def _bare_channel(claim):
    if _predicate(claim) not in CHANNELS or not re.fullmatch(
        r"(?:仅限?\s*)?API(?:[- ]only|入口)?", claim.object_or_value or "", re.IGNORECASE
    ):
        return False
    zh = claim.text.zh.removeprefix(claim.subject or "").strip(" 。.")
    en = claim.text.en.removeprefix(claim.subject or "").strip(" .")
    return bool(_ONLY.fullmatch(zh) and _ONLY.fullmatch(en))


def _explicit_api_clause(subject, value, excerpt):
    # Scope must be unambiguous even if a sentence also lists independent limits.
    owner = re.escape(subject)
    feature = re.escape(value)
    return re.fullmatch(
        rf"{owner}\s*(?:仅(?:在|通过|限)?\s*API\s*(?:入口)?\s*支持\s*{feature}|"
        rf"supports? {feature} (?:only (?:via|through) (?:the )?API|(?:via|through) (?:the )?API only))"
        r"(?:[,，]\s*(?:最高输出|上下文)?\s*\d+[kKmM]?\s*(?:tokens?|上下文|输出)?)*[。.]?",
        excerpt.strip(),
        re.IGNORECASE,
    )


def _repeated_condition(feature, fragment, quote):
    """A plan, region or access qualifier already included in both translations."""
    if _predicate(fragment) not in CHANNELS:
        return False
    value = fragment.object_or_value or ""
    if not value or value not in quote or not feature.object_or_value:
        return False
    zh = fragment.text.zh.removeprefix(fragment.subject).strip(" 。.，,：:")
    en = fragment.text.en.removeprefix(fragment.subject).strip(" .,:").casefold()
    if not zh.startswith(("仅限", "仅在", "仅通过")) or not re.match(
        r"only (on|in|via|for|through) ", en
    ):
        return False
    # Require the qualifier itself to be present in the source. Never absorb
    # a separately timed change, another feature, or an inferred restriction.
    return (
        (zh in quote or en in quote.casefold())
        and zh in feature.text.zh
        and en in feature.text.en.casefold()
        and feature.object_or_value in quote
        and (value in zh or value.casefold() in en)
    )


def complete_capabilities(candidates: list[CandidateCreate]) -> list[CandidateCreate]:
    groups = defaultdict(list)
    for item in candidates:
        c = item.claim
        quote = item.evidence[0].source_excerpt
        if quote and c.subject:
            groups[c.subject, c.valid_from, c.valid_to, quote].append(item)
    absorbed = set()
    for (subject, _, _, quote), items in groups.items():
        features = [i for i in items if _predicate(i.claim) in CAPABILITIES]
        if len(features) != 1:
            continue
        claim = features[0].claim
        absorbed.update(i.id for i in items if _repeated_condition(claim, i.claim, quote))
        value = claim.object_or_value
        if not value or not _explicit_api_clause(subject, value, quote):
            continue
        zh, en = claim.text.zh, claim.text.en
        if value not in zh and value.casefold() not in en.casefold():
            continue
        if re.search(
            r"不支持|不能|无法|未支持|不可|不允许|\b(?:not|never|unsupported|cannot|without)\b",
            zh + " " + en,
            re.IGNORECASE,
        ):
            continue
        # Repair only a plain positive statement. Preserve more complex wording for review.
        if not _ONLY.search(zh):
            match = re.fullmatch(rf"(?:{re.escape(subject)}\s*)?支持\s*([^，。；！？]+)[。.]?", zh)
            if not match or re.search(r"API|仅|通过|网页|客户端|套餐", match[1], re.IGNORECASE):
                continue
            zh = f"{subject} 仅在 API 入口支持{match[1]}。"
        if not _ONLY.search(en):
            match = re.fullmatch(
                rf"(?:{re.escape(subject)}\s+)?supports? ([^,.;!?]+)\.?", en, re.IGNORECASE
            )
            if not match or re.search(
                r"\b(?:api|only|via|through|chat|web|plan)\b", match[1], re.IGNORECASE
            ):
                continue
            en = f"{subject} supports {match[1]} only via API."
        if max(len(zh), len(en)) > 2000:
            continue
        claim.text = claim.text.model_copy(update={"zh": zh, "en": en})
        absorbed.update(i.id for i in items if _bare_channel(i.claim))
    return [item for item in candidates if item.id not in absorbed]
