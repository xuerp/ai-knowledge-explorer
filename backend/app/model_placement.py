"""Move a concrete model to another family or product line.

Placement is guessed from the name when a model is added, so it can be wrong
for new and old entries alike. This edits only those two fields of an existing
entry; everything else, and every published fact, stays as it is.
"""

from fastapi import HTTPException
from pydantic import Field, field_validator
from sqlalchemy.orm import Session

from .database import KnowledgeEntityRecord
from .schemas import CamelModel, Entity, LocalizedText, ModelProductLine


class ModelPlacementOptions(CamelModel):
    entity_id: str
    name: str
    family_id: str
    product_line_id: str | None
    families: list[dict[str, str]]
    product_lines: dict[str, list[dict[str, str]]]


class ModelPlacementChange(CamelModel):
    family_id: str = Field(min_length=2, max_length=128)
    # An id from the family's existing lines, or None to leave it without a line.
    product_line_id: str | None = Field(default=None, max_length=128)
    new_product_line_name: str | None = Field(default=None, min_length=2, max_length=60)
    # Optional: the audit log records who changed what either way.
    reason: str = Field(default="", max_length=500)

    @field_validator("reason", mode="before")
    @classmethod
    def trim_reason(cls, value):
        return value.strip() if isinstance(value, str) else value


def _lines(entities: list[Entity]) -> dict[str, dict[str, ModelProductLine]]:
    lines: dict[str, dict[str, ModelProductLine]] = {}
    for entity in entities:
        line = entity.release.product_line if entity.release else None
        if entity.family_id and line:
            lines.setdefault(entity.family_id, {}).setdefault(line.id, line)
    return lines


def _concrete(entities: list[Entity], entity_id: str) -> Entity:
    entity = next((e for e in entities if e.id == entity_id), None)
    if entity is None:
        raise HTTPException(404, "条目不存在。")
    if entity.type != "model" or not entity.family_id or not entity.release:
        raise HTTPException(422, "只有具体模型版本有系列和产品线。")
    return entity


def placement_options(entities: list[Entity], entity_id: str) -> ModelPlacementOptions:
    entity = _concrete(entities, entity_id)
    families = sorted(
        (e for e in entities if e.type == "model" and e.family_id is None),
        key=lambda e: e.name.en.casefold(),
    )
    return ModelPlacementOptions(
        entity_id=entity.id,
        name=entity.name.en,
        family_id=entity.family_id,
        product_line_id=entity.release.product_line.id if entity.release.product_line else None,
        families=[{"id": e.id, "name": e.name.zh, "vendor": e.vendor or ""} for e in families],
        product_lines={
            family_id: [{"id": line.id, "name": line.name.zh} for line in lines.values()]
            for family_id, lines in _lines(entities).items()
        },
    )


def resolve_line(
    entities: list[Entity],
    family_id: str,
    product_line_id: str | None,
    new_name: str | None,
) -> ModelProductLine | None:
    """An existing line of the family, a new one from a typed name, or None."""
    known = _lines(entities).get(family_id, {})
    if new_name:
        name = " ".join(new_name.split())
        line_id = "-".join("".join(c if c.isalnum() else " " for c in name.casefold()).split())
        if not line_id:
            raise HTTPException(422, "产品线名称里需要有字母或数字。")
        # Catalog line ids are the slug of the name ("claude-opus"). A typed name
        # that matches an existing line reuses it instead of making a duplicate.
        same_name = next(
            (
                item
                for item in known.values()
                if item.name.zh.casefold() == name.casefold()
                or item.name.en.casefold() == name.casefold()
            ),
            None,
        )
        return (
            known.get(line_id)
            or same_name
            or ModelProductLine(
                id=line_id,
                name=LocalizedText(zh=name, en=name),
                positioning=LocalizedText(zh="", en=""),
            )
        )
    if not product_line_id:
        return None
    line = known.get(product_line_id)
    if line is None:
        raise HTTPException(422, "这个系列下没有该产品线。")
    return line


def change_placement(
    session: Session,
    repository,
    entities: list[Entity],
    entity_id: str,
    change: ModelPlacementChange,
) -> tuple[Entity, dict[str, str | None]]:
    """Return the saved entity and the before/after values for the audit log."""
    entity = _concrete(entities, entity_id)
    family = next(
        (e for e in entities if e.id == change.family_id and e.type == "model" and not e.family_id),
        None,
    )
    if family is None:
        raise HTTPException(422, "请选择一个模型系列。")
    line = resolve_line(entities, family.id, change.product_line_id, change.new_product_line_name)
    before = {
        "familyId": entity.family_id,
        "productLineId": entity.release.product_line.id if entity.release.product_line else None,
    }
    updated = entity.model_copy(
        update={
            "family_id": family.id,
            "vendor": family.vendor or entity.vendor,
            "release": entity.release.model_copy(update={"product_line": line}),
        }
    )
    if session.get(KnowledgeEntityRecord, entity.id) is None:
        raise HTTPException(404, "条目不存在。")
    try:
        saved = repository.upsert_entity(session, updated)
    except ValueError as error:
        raise HTTPException(422, f"无法保存：{error}") from error
    after = {"familyId": family.id, "productLineId": line.id if line else None}
    return saved, {**{f"before.{k}": v for k, v in before.items()}, **after}
