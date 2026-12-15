"""One-click approval only publishes facts a literal source match fully supports."""

from datetime import UTC, datetime

from app.application_rules import review_item_batch_blockers
from app.schemas import ReviewQueueItem

ADVISOR = (
    "* Code written for Claude Sonnet 5 can break on Claude Sonnet 5.5 in five ways. "
    "The advisor tool rejects Claude Opus 4.8, Claude Opus 4.7, and Claude Sonnet 5 as advisors."
)


def _item(subject, predicate, value, text, excerpt, *, valid_from=None, published_at=""):
    return ReviewQueueItem.model_validate(
        {
            "id": "review-x",
            "entityId": "e-claude-opus-48",
            "status": "pending",
            "version": 1,
            "createdAt": datetime(2026, 12, 10, tzinfo=UTC).isoformat(),
            "claim": {
                "id": "claim-x",
                "text": {"zh": text, "en": text},
                "confidence": "unverified",
                "sourceIds": ["evidence-x"],
                "updatedAt": "2026-12-10",
                "subject": subject,
                "predicate": predicate,
                "objectOrValue": value,
                "validFrom": valid_from,
            },
            "evidenceIds": ["evidence-x"],
            "evidenceItems": [
                {
                    "id": "evidence-x",
                    "title": {"zh": "更新日志", "en": "Release notes"},
                    "url": "https://platform.claude.com/docs/en/release-notes/overview.md",
                    "publisher": "Anthropic",
                    "publishedAt": published_at,
                    "collectedAt": "2026-12-10",
                    "sourceExcerpt": excerpt,
                    "type": "official",
                }
            ],
            "conflictClaimIds": [],
        }
    )


def test_a_dropped_condition_is_not_one_click_approved():
    # Live 2026-12-10: shown as 可直接批准, though it held only on Claude Sonnet 5.5.
    item = _item(
        "Claude Opus 4.8",
        "advisor-tool-support",
        "rejected",
        "The advisor tool rejects Claude Opus 4.8 as an advisor.",
        ADVISOR,
    )
    assert "restricting-words" in review_item_batch_blockers(item)
    # A standing property needs no date of its own.
    assert "undated" not in review_item_batch_blockers(item)


def test_a_date_the_source_does_not_state_is_not_one_click_approved():
    item = _item(
        "Claude Sonnet 5.5",
        "released-on",
        "claude-sonnet-5-5",
        "Anthropic released Claude Sonnet 5.5 (claude-sonnet-5-5) on 2026-12-04.",
        "### September 28, 2026\n* We've launched **Claude Sonnet 5.5** (`claude-sonnet-5-5`).",
        valid_from="2026-12-04",
    )
    blockers = review_item_batch_blockers(item)
    assert "date-not-in-source" in blockers
    assert "sensitive-predicate" in blockers


def test_a_plain_standing_property_is_still_one_click_approved():
    item = _item(
        "Claude Opus 4.8",
        "supports-input",
        "image input",
        "Claude Opus 4.8 supports image input.",
        "Claude Opus 4.8 supports image input and text output.",
        published_at="2026-11-20",
    )
    assert review_item_batch_blockers(item) == []


def test_trained_on_and_release_stage_are_standing_properties():
    """Live 2026-12-15: 13 of 32 'undated events' on staging were standing properties."""
    from app.claim_normalization import is_dated_event_predicate

    for predicate in ("released-on", "deprecated-on", "capability-updated-on", "available-on"):
        assert is_dated_event_predicate(predicate), predicate
    for predicate in (
        "trained-on",
        "based-on",
        "benchmarked-on",
        "signup-at",
        "release-stage",
        "release-model",
        "retired-endpoint-status-code",
        "output-price",
    ):
        assert not is_dated_event_predicate(predicate), predicate
