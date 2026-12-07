"""Which catalog facts are still worth collecting for a model at the end of its life.

A retired model can no longer be called, so its prices and specifications only
add stale work to the review queue. Its lifecycle record stays useful: when it
was deprecated, when it shut down and what replaced it. Deprecated models are
still callable and keep every fact.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from .schemas import Entity

RETIRED_MODEL_REASON = "模型已退役：只收录弃用日期、下线日期和替代型号。"
RETIRED_MODEL_REJECTION_CATEGORY = "retired_model"

_LIFECYCLE_PREDICATE = re.compile(
    r"deprecat|retire|shutdown|shut-down|sunset|end-of-life|discontinu"
    r"|successor|replaced|replacement|routes-to|routed-to|migrat"
)


def is_lifecycle_predicate(predicate: str | None) -> bool:
    return bool(_LIFECYCLE_PREDICATE.search((predicate or "").casefold()))


def retired_entity_ids(entities: Iterable[Entity]) -> set[str]:
    return {
        entity.id for entity in entities if entity.release and entity.release.stage == "retired"
    }


def is_retired_model_outdated_fact(
    entity_id: str | None, predicate: str | None, retired_ids: set[str]
) -> bool:
    return bool(entity_id) and entity_id in retired_ids and not is_lifecycle_predicate(predicate)
