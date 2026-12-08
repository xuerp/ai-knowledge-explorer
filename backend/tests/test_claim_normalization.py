import pytest

from app.claim_normalization import (
    canonical_predicate,
    canonical_value,
    is_other_model_spec,
    page_owner_entity_id,
)
from app.schemas import Entity


@pytest.mark.parametrize(
    ("predicate", "value", "expected"),
    [
        ("base-output-price", "$25 per million tokens", "usd 25"),
        ("output_price", "US$25", "usd 25"),
        ("output-price", "25 USD / MTok", "usd 25"),
        ("Output Price", "$25.00", "usd 25"),
        ("input-price", "每百万词元 5 美元", "usd 5"),
        ("context-window", "1M token context window", "1000000 tokens"),
        ("context_length", "1,000,000 tokens", "1000000 tokens"),
        ("max-output-tokens", "64K", "64000 tokens"),
    ],
)
def test_same_spec_written_differently_has_one_form(predicate, value, expected):
    assert canonical_value(predicate, value) == expected


@pytest.mark.parametrize(
    ("predicate", "value"),
    [
        # Tiers, other units and channels are real differences; keep them as written.
        ("input-price", "$2 / $4 above 200K"),
        ("input-price", "$1.25 per 1K tokens"),
        ("context-window", "1M tokens on Tencent Cloud TokenHub"),
        ("released-on", "2026-01-01"),
    ],
)
def test_qualified_values_are_not_merged(predicate, value):
    assert canonical_value(predicate, value) == " ".join(value.casefold().split())


def test_predicate_spellings_share_a_name():
    assert canonical_predicate("base_output_price") == "output-price"
    assert canonical_predicate("context-length") == "context-window"
    assert canonical_predicate("workflow-feature") == "workflow-feature"


def _model(entity_id: str, url: str | None = None) -> Entity:
    release = {
        "generation": "Claude",
        "variant": entity_id,
        "releaseId": entity_id,
        "stage": "stable",
        "lastVerifiedAt": "2026-12-07",
        "accessChannels": [{"type": "official-api", "provider": "Anthropic", "url": url}]
        if url
        else [],
    }
    return Entity.model_validate(
        {
            "id": entity_id,
            "type": "model",
            "slug": entity_id,
            "name": {"zh": entity_id, "en": entity_id},
            "summary": {"zh": "", "en": ""},
            "status": "active",
            "tags": [],
            "lastUpdatedAt": "2026-12-07",
            "release": release,
        }
    )


def test_a_model_page_owns_its_prices_but_not_its_neighbours():
    entities = [
        _model("e-claude-opus-45"),
        _model(
            "e-claude-fable-5-1", "https://platform.claude.com/docs/en/models/fable-5-1/overview"
        ),
    ]
    assert page_owner_entity_id("s-specs-e-claude-opus-45", "https://x", entities) == (
        "e-claude-opus-45"
    )
    owner = page_owner_entity_id(
        "s-anthropic-fable-5-1",
        "https://platform.claude.com/docs/en/models/fable-5-1/overview.md",
        entities,
    )
    assert owner == "e-claude-fable-5-1"
    assert is_other_model_spec("output-price", "e-claude-opus-45", owner)
    assert not is_other_model_spec("output-price", "e-claude-fable-5-1", owner)
    # Release news or capabilities about a neighbour are still collected.
    assert not is_other_model_spec("released-on", "e-claude-opus-45", owner)
    # A shared pricing page has no single owner, so nothing is skipped.
    assert (
        page_owner_entity_id("s-specs-gemini-pricing", "https://ai.google.dev/pricing", entities)
        is None
    )
