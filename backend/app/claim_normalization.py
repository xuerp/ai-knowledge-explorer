"""Canonical spellings for single-valued spec facts, so repeats are recognised.

Extraction names the same fact in several ways (``output-price``,
``base-output-price``) and writes the same amount differently (``$25``,
``US$25 per million tokens``). Deduplication and conflict checks compare these
canonical forms. Anything not recognised is returned unchanged.
"""

from __future__ import annotations

import re

from .schemas import Entity

_PREDICATE_ALIASES = {
    "integrates-with": (
        "integrates-with",
        "supports-automatic-connection-to",
        "supports-automatic-integration-with",
    ),
    "input-price": (
        "input-price",
        "base-input-price",
        "base-input-price-per-million-tokens",
        "standard-input-price",
        "input-token-price",
        "input-price-per-million-tokens",
        "api-input-price",
    ),
    "output-price": (
        "output-price",
        "base-output-price",
        "base-output-price-per-million-tokens",
        "standard-output-price",
        "output-token-price",
        "output-price-per-million-tokens",
        "api-output-price",
    ),
    "context-window": (
        "context-window",
        "has-context-window",
        "maximum-context-window",
        "supports-context-window",
        "context-length",
        "context-tokens",
    ),
    "max-output-tokens": (
        "max-output-tokens",
        "maximum-output-tokens",
        "output-token-limit",
        "output-limit",
    ),
}
_CANONICAL_PREDICATE = {
    alias: canonical for canonical, aliases in _PREDICATE_ALIASES.items() for alias in aliases
}
SPEC_PREDICATES = frozenset(_PREDICATE_ALIASES) - {"integrates-with"}
_PRICE_PREDICATES = frozenset({"input-price", "output-price"})
_MONEY = re.compile(r"(?:us\$|\$|usd\s*)\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(?:usd|美元)")
_TOKENS = re.compile(r"(\d+(?:[.,]\d+)*)\s*(k|m|千|万|百万)?(?![a-z])")
_TOKEN_SCALE = {"k": 1_000, "千": 1_000, "万": 10_000, "m": 1_000_000, "百万": 1_000_000}
# Words that carry no meaning beyond the number. A value with any other word
# (a channel, a tier, a condition) stays as written so it is never merged away.
_FILLER = re.compile(
    r"\b(?:us|usd|dollars?|per|a|an|the|of|for|1m|one|million|mtok|tokens?|input|output|"
    r"base|standard|price|context|window|maximum|max|limit)\b|每百万|百万|词元|美元|输入|输出|"
    r"上下文|窗口|个|每|[$/,.:;()\s-]"
)


def canonical_predicate(predicate: str | None) -> str:
    key = re.sub(r"[\s_]+", "-", (predicate or "").casefold().strip())
    return _CANONICAL_PREDICATE.get(key, key)


# A fact that records a dated event (release, deprecation, a change); without its own
# date it cannot be placed in time. Mirrored in src/domain/claim-normalization.ts.
_DATED_EVENT_PREDICATE = re.compile(
    r"^(release|released|launched|announced|introduced)|-(on|at)$|-date$"
    r"|deprecat|retire|shutdown|changed"
)
# Matched by the pattern above but describing a standing property, not an event.
_STANDING_LOOKALIKE_PREDICATE = re.compile(
    r"^(based|trained|focuses|collaborates|benchmarked)-on$|^(signup|accessed)-at$"
    r"|^release-(stage|status|type|model)$|-status-code$"
)


def is_dated_event_predicate(predicate: str | None) -> bool:
    key = canonical_predicate(predicate)
    return bool(_DATED_EVENT_PREDICATE.search(key)) and not (
        _STANDING_LOOKALIKE_PREDICATE.search(key)
    )


def _plain_number(raw: str) -> str:
    value = float(raw.replace(",", ""))
    return f"{value:.10g}"


def canonical_value(predicate: str | None, value: str | None) -> str:
    """The comparable form of a spec value, or the casefolded text when unsure."""
    text = " ".join((value or "").casefold().split())
    canonical = canonical_predicate(predicate)
    if canonical not in SPEC_PREDICATES or not text:
        return text
    if canonical in _PRICE_PREDICATES:
        amounts = _MONEY.findall(text)
        if len(amounts) != 1 or re.search(r"\b1k\b|thousand|千", text):
            return text
        residue = _FILLER.sub("", _MONEY.sub("", text))
        if residue:
            return text
        return f"usd {_plain_number(amounts[0][0] or amounts[0][1])}"
    counts = _TOKENS.findall(text)
    if len(counts) != 1:
        return text
    if _FILLER.sub("", _TOKENS.sub("", text)):
        return text
    number, unit = counts[0]
    tokens = float(number.replace(",", "")) * _TOKEN_SCALE.get(unit, 1)
    return f"{tokens:.10g} tokens"


def _page_key(url: str | None) -> str:
    key = (url or "").strip().casefold().rstrip("/")
    return key.removesuffix(".md").rstrip("/")


def page_owner_entity_id(source_id: str, source_url: str, entities: list[Entity]) -> str | None:
    """The model a single-model spec page belongs to, or None for shared pages.

    Per-model pages (``s-specs-e-<entity>`` or a model's own access-channel URL)
    end with a comparison table that repeats sibling models' prices.
    """
    ids = {entity.id for entity in entities}
    if source_id.startswith("s-specs-e-") and source_id[len("s-specs-") :] in ids:
        return source_id[len("s-specs-") :]
    page = _page_key(source_url)
    owners = {
        entity.id
        for entity in entities
        if entity.release
        for channel in entity.release.access_channels
        if channel.url and _page_key(channel.url) == page
    }
    return owners.pop() if len(owners) == 1 else None


def is_other_model_spec(predicate: str | None, entity_id: str | None, owner_id: str | None) -> bool:
    """A price or limit for another model, copied from this page's comparison table."""
    return bool(
        owner_id
        and entity_id
        and entity_id != owner_id
        and canonical_predicate(predicate) in SPEC_PREDICATES
    )
