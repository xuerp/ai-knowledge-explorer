"""Knowledge categories, entity types and model stages, shared with the frontend.

`data/entity_taxonomy.v1.json` is the single list; `src/domain/taxonomy.ts`
reads the same file. Every entry belongs to exactly one category: the stored
`category` when staff set one, otherwise one derived from its type and tags.
"""

import json
import re
from functools import cache
from pathlib import Path

TAXONOMY_PATH = Path(__file__).resolve().parents[1] / "data/entity_taxonomy.v1.json"


@cache
def taxonomy() -> dict:
    return json.loads(TAXONOMY_PATH.read_text("utf-8"))


def category_ids() -> list[str]:
    return [item["id"] for item in taxonomy()["categories"]]


def category_types(category: str) -> list[str]:
    return next(item["types"] for item in taxonomy()["categories"] if item["id"] == category)


def stage_status(stage: str) -> str:
    return next(item["status"] for item in taxonomy()["stages"] if item["id"] == stage)


def derived_category(entity_type: str, tags: list[str], entity_id: str | None = None) -> str:
    """The category an entry falls into when no one has chosen one.

    Bundled catalog entries whose tags do not say it (Dify) are listed in
    `catalogCategories`; staff can still change any of them in the editor.
    """
    curated = taxonomy()["catalogCategories"].get(entity_id or "")
    if curated and entity_type in category_types(curated):
        return curated
    fixed = {"model": "model", "company": "organizations", "framework": "infrastructure"}
    if entity_type in fixed:
        return fixed[entity_type]
    if entity_type in {"benchmark", "paper", "dataset"}:
        return "research"
    for category, pattern in taxonomy()["tagRules"].items():
        if any(re.match(pattern, tag, re.IGNORECASE) for tag in tags):
            return category
    return "infrastructure" if entity_type == "api" else "work"


def model_kind_ids() -> list[str]:
    return [item["id"] for item in taxonomy()["modelKinds"]]


def model_kind(entity) -> str | None:
    """What a concrete model version makes; mirrors modelKind in src/domain/taxonomy.ts."""
    if entity.type != "model" or not entity.family_id:
        return None
    if entity.model_kind in model_kind_ids():
        return entity.model_kind
    line = entity.release.product_line.id if entity.release and entity.release.product_line else ""
    key = f"{entity.slug} {line}".casefold()
    for kind, pattern in taxonomy()["modelKindRules"]:
        if re.search(pattern, key, re.IGNORECASE):
            return kind
    return "chat"


def effective_category(entity) -> str:
    return entity.category or derived_category(entity.type, entity.tags, entity.id)


def check_category(entity_type: str, category: str | None) -> None:
    if category is None:
        return
    if category not in category_ids():
        raise ValueError(f"Unknown category: {category}")
    if entity_type not in category_types(category):
        raise ValueError(f"A {entity_type} entry cannot be in category {category}.")
