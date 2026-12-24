"""Edit one catalog entry through form fields instead of raw JSON.

The form sends only the fields a person changes; everything else in the stored
record (knowledge, metrics, sources) stays. One function validates the whole
change, writes it and returns the before/after values for the audit log.

A manual stage choice wins over automatic lifecycle updates: the lifecycle
note is cleared and every lifecycle fact applied so far is recorded as
reverted, so startup backfill does not write it back.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime

from fastapi import HTTPException
from pydantic import Field, field_validator
from sqlalchemy.orm import Session

from .database import KnowledgeEntityRecord
from .entity_directory import validate_directory
from .entity_taxonomy import (
    category_ids,
    check_category,
    derived_category,
    model_kind,
    model_kind_ids,
    stage_status,
)
from .lifecycle_sync import applied_claim_ids
from .model_placement import resolve_line
from .new_models import _slug
from .schemas import (
    CamelModel,
    Entity,
    EntityDirectory,
    EntitySpecs,
    LocalizedText,
    ModelReleaseMetadata,
)

_ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class EntityEditFields(CamelModel):
    """Every field is optional on update. A create needs name, type and category."""

    directory: EntityDirectory | None = None
    type: str | None = None
    name_zh: str | None = Field(default=None, min_length=1, max_length=120)
    name_en: str | None = Field(default=None, min_length=1, max_length=120)
    summary_zh: str | None = Field(default=None, max_length=600)
    summary_en: str | None = Field(default=None, max_length=600)
    vendor: str | None = Field(default=None, max_length=120)
    # Entries without release metadata; a model version takes its status from the stage.
    status: str | None = None
    # "" clears the stored category so it is derived from type and tags again.
    category: str | None = None
    # Model versions only. "" clears the stored kind so it is derived again.
    model_kind: str | None = None
    tags: list[str] | None = Field(default=None, max_length=12)
    aliases: list[str] | None = Field(default=None, max_length=40)
    official_url: str | None = Field(default=None, max_length=2048)
    specs: EntitySpecs | None = None
    # Concrete model versions only.
    family_id: str | None = Field(default=None, max_length=128)
    product_line_id: str | None = Field(default=None, max_length=128)
    new_product_line_name: str | None = Field(default=None, min_length=2, max_length=60)
    stage: str | None = None
    released_at: str | None = None
    retirement_not_before: str | None = None
    replacement_id: str | None = Field(default=None, max_length=128)


class EntityEdit(CamelModel):
    fields: EntityEditFields
    # The entry's lastUpdatedAt when the form was opened; a mismatch means someone else saved.
    expected_updated_at: str | None = Field(default=None, max_length=64)
    reason: str = Field(default="", max_length=500)

    @field_validator("reason", mode="before")
    @classmethod
    def trim(cls, value):
        return value.strip() if isinstance(value, str) else value


class EntityCreate(EntityEdit):
    slug: str | None = Field(default=None, max_length=80)


def _fail(message: str) -> HTTPException:
    return HTTPException(422, message)


def _clean_list(values: list[str] | None) -> list[str] | None:
    if values is None:
        return None
    seen: dict[str, str] = {}
    for value in values:
        text = " ".join(value.split())[:80]
        if text:
            seen.setdefault(text.casefold(), text)
    return list(seen.values())


def _day(value: str | None, label: str) -> str | None:
    if value is None or value == "":
        return None
    try:
        date.fromisoformat(value)
    except ValueError:
        raise _fail(f"{label}要写成 YYYY-MM-DD。") from None
    if not _ISO_DAY.match(value):
        raise _fail(f"{label}要写成 YYYY-MM-DD。")
    return value


def _check_url(value: str | None) -> str | None:
    if not value:
        return None
    if not value.startswith("https://") or "@" in value.split("/")[2]:
        raise _fail("官方页面必须是不含登录信息的 https:// 地址。")
    return value


def _known(items: list[dict], value: str, label: str) -> str:
    if value not in {item["id"] for item in items}:
        raise _fail(f"未知的{label}：{value}")
    return value


def apply_fields(entity: Entity, fields: EntityEditFields, entities: list[Entity]) -> Entity:
    """The entry with the sent fields applied and checked. Unsent fields keep their value."""
    from .entity_taxonomy import taxonomy

    sent = fields.model_fields_set
    names = taxonomy()
    data = entity.model_copy(deep=True)
    if "type" in sent and fields.type and fields.type != data.type:
        _known(names["entityTypes"], fields.type, "实体类型")
        if "model" in {fields.type, data.type}:
            raise _fail("模型和其他类型之间不能互改，请新建条目。")
        data.type = fields.type
    if "name_zh" in sent or "name_en" in sent:
        zh = " ".join((fields.name_zh or data.name.zh).split())
        en = " ".join((fields.name_en or data.name.en).split())
        data.name = LocalizedText(zh=zh, en=en)
    if "summary_zh" in sent or "summary_en" in sent:
        data.summary = LocalizedText(
            zh=(fields.summary_zh if "summary_zh" in sent else data.summary.zh) or "",
            en=(fields.summary_en if "summary_en" in sent else data.summary.en) or "",
        )
    if "vendor" in sent:
        data.vendor = (fields.vendor or "").strip() or None
    if "tags" in sent:
        data.tags = _clean_list(fields.tags) or []
    if "aliases" in sent:
        data.aliases = _clean_list(fields.aliases) or None
    if "category" in sent:
        data.category = fields.category or None
    if data.category is not None and data.category not in category_ids():
        raise _fail(f"未知的分类：{data.category}")
    try:
        check_category(data.type, data.category)
    except ValueError:
        raise _fail("这个类型不能放进所选分类，请换一个分类或类型。") from None
    if data.category == derived_category(data.type, data.tags, data.id):
        # Same as the automatic choice: keep it derived so tag edits still move it.
        data.category = None
    if "specs" in sent:
        specs = fields.specs.model_dump() if fields.specs else {}
        cleaned = {key: (value or "").strip() or None for key, value in specs.items()}
        data.specs = EntitySpecs(**cleaned) if any(cleaned.values()) else None
    if "official_url" in sent:
        url = _check_url(fields.official_url)
        if data.knowledge is not None:
            data.knowledge.official_url = url
        elif url:
            raise _fail("这个条目还没有资料正文，官方页面请写在收录请求或来源里。")
    if "model_kind" in sent:
        if data.type != "model" or not data.family_id:
            raise _fail("只有具体模型版本有模型类别。")
        kind = fields.model_kind or None
        if kind is not None and kind not in model_kind_ids():
            raise _fail(f"未知的模型类别：{kind}")
        data.model_kind = None
        data.model_kind = None if kind == "chat" and kind == model_kind(data) else kind
    if "status" in sent and fields.status:
        if data.release is not None:
            raise _fail("模型版本的状态由“发布阶段”决定。")
        _known(names["statuses"], fields.status, "状态")
        data.status = fields.status
    if data.release is not None:
        data = _apply_release(data, fields, sent, entities)
    elif sent & {"family_id", "stage", "released_at", "retirement_not_before", "replacement_id"}:
        raise _fail("只有具体模型版本有系列、阶段、下线日期和替代型号。")
    if data.name != entity.name:
        data.aliases = _clean_list(
            [
                *(data.aliases or []),
                *(
                    name
                    for name in (entity.name.zh, entity.name.en)
                    if name not in (data.name.zh, data.name.en)
                ),
            ]
        )
    if data.aliases != entity.aliases or data.name != entity.name:
        from .entity_aliases import normalize_entity_alias

        added = {normalize_entity_alias(a) for a in data.aliases or []} - {
            normalize_entity_alias(a) for a in entity.aliases or []
        }
        for other in entities:
            if other.id == entity.id:
                continue
            owners = {
                normalize_entity_alias(a)
                for a in (other.name.zh, other.name.en, other.slug, *(other.aliases or []))
            }
            if added & owners or (
                data.name != entity.name
                and other.type == data.type
                and {normalize_entity_alias(data.name.zh), normalize_entity_alias(data.name.en)}
                & owners
            ):
                raise _fail("名称或别名已有归属，请人工审核。")
    if "directory" in sent:
        data.directory = fields.directory
    if data.directory and sent & {"directory", "type", "family_id"}:
        validate_directory(data, data.directory, entities)
    return data


def _apply_release(data: Entity, fields: EntityEditFields, sent: set[str], entities) -> Entity:
    from .entity_taxonomy import taxonomy

    release: ModelReleaseMetadata = data.release
    if "family_id" in sent or "product_line_id" in sent or "new_product_line_name" in sent:
        family_id = fields.family_id or data.family_id
        family = next(
            (e for e in entities if e.id == family_id and e.type == "model" and not e.family_id),
            None,
        )
        if family is None:
            raise _fail("请选择一个模型系列。")
        keep_line = (
            release.product_line.id
            if release.product_line
            and family_id == data.family_id
            and "product_line_id" not in sent
            else None
        )
        release.product_line = resolve_line(
            entities,
            family.id,
            fields.product_line_id if "product_line_id" in sent else keep_line,
            fields.new_product_line_name,
        )
        data.family_id = family.id
        data.vendor = family.vendor or data.vendor
    if "stage" in sent and fields.stage:
        _known(taxonomy()["stages"], fields.stage, "发布阶段")
        release.stage = fields.stage
        data.status = stage_status(fields.stage)
    if "released_at" in sent:
        release.released_at = _day(fields.released_at, "发布日期")
        data.first_released_at = release.released_at or data.first_released_at
    if "retirement_not_before" in sent:
        release.retirement_not_before = _day(fields.retirement_not_before, "下线日期")
    if "replacement_id" in sent:
        replacement = fields.replacement_id or None
        if replacement is not None:
            target = next((e for e in entities if e.id == replacement), None)
            if target is None or target.type != "model" or not target.family_id:
                raise _fail("替代型号要选目录里已有的具体模型版本。")
            if target.id == data.id:
                raise _fail("替代型号不能是它自己。")
        release.replacement_id = replacement
    if release.retirement_not_before and release.stage in {"stable", "preview", "pending"}:
        raise _fail("填了下线日期的型号，发布阶段应为“已弃用”或“已退役”。")
    if release.replacement_id and release.stage not in {"deprecated", "retired"}:
        raise _fail("只有已弃用或已退役的型号才填替代型号。")
    data.release = release
    return data


def _diff(before: Entity, after: Entity) -> dict[str, dict[str, object]]:
    old = before.model_dump(mode="json", by_alias=True, exclude={"knowledge"})
    new = after.model_dump(mode="json", by_alias=True, exclude={"knowledge"})
    old_url = before.knowledge.official_url if before.knowledge else None
    new_url = after.knowledge.official_url if after.knowledge else None
    if old_url != new_url:
        old["officialUrl"], new["officialUrl"] = old_url, new_url
    changes: dict[str, dict[str, object]] = {}
    for key in sorted(set(old) | set(new)):
        if key in {"release", "specs"}:
            for sub in sorted(set(old.get(key) or {}) | set(new.get(key) or {})):
                a = (old.get(key) or {}).get(sub)
                b = (new.get(key) or {}).get(sub)
                if a != b:
                    changes[f"{key}.{sub}"] = {"before": a, "after": b}
        elif old.get(key) != new.get(key):
            changes[key] = {"before": old.get(key), "after": new.get(key)}
    return changes


def save_edit(
    session: Session,
    repository,
    entities: list[Entity],
    entity_id: str,
    edit: EntityEdit,
) -> tuple[Entity, dict[str, dict[str, object]], list[str]]:
    """Return the saved entry, the changed fields and the lifecycle facts it overrode."""
    record = session.get(
        KnowledgeEntityRecord, entity_id, with_for_update=True, populate_existing=True
    )
    if record is None:
        raise HTTPException(404, "条目不存在。")
    before = Entity.model_validate_json(record.payload_json)
    if edit.expected_updated_at and edit.expected_updated_at != before.last_updated_at:
        raise HTTPException(409, "这个条目已被其他人修改，请刷新后再改。")
    if "directory" in edit.fields.model_fields_set and (
        not edit.expected_updated_at or not edit.reason
    ):
        raise _fail("请核对版本并填写目录变更理由。")
    after = apply_fields(before, edit.fields, entities)
    overridden: list[str] = []
    if (
        after.release
        and before.release
        and (
            after.release.stage != before.release.stage
            or after.release.retirement_not_before != before.release.retirement_not_before
        )
    ):
        # A person decided the stage; the automatic note no longer describes it,
        # and startup backfill must not write the earlier facts back.
        if before.release.lifecycle_update and not after.release.replacement_id:
            # Keep a successor the automatic update found, as a manual field now.
            after.release.replacement_id = before.release.lifecycle_update.replacement_id
        after.release.lifecycle_update = None
        overridden = applied_claim_ids(session, entity_id)
    changes = _diff(before, after)
    if not changes:
        raise HTTPException(422, "没有改动。")
    after.last_updated_at = datetime.now(UTC).isoformat()
    try:
        saved = repository.upsert_entity(session, after)
    except ValueError as error:
        raise _fail(f"无法保存：{error}") from error
    session.refresh(record)
    saved = Entity.model_validate_json(record.payload_json)
    if saved.directory != after.directory:
        raise _fail("目录保存核对失败。")
    return saved, changes, overridden


def new_entry(entities: list[Entity], create: EntityCreate, today: str) -> Entity:
    """A minimal entry of any type; reviewed facts from its sources fill in the rest."""
    from .entity_taxonomy import category_types, taxonomy

    fields = create.fields
    name = " ".join((fields.name_en or fields.name_zh or "").split())
    if len(name) < 2:
        raise _fail("请填写名称。")
    category = fields.category or ""
    if category not in category_ids():
        raise _fail("请选择分类。")
    default_type = next(
        item["defaultType"] for item in taxonomy()["categories"] if item["id"] == category
    )
    entity_type = fields.type or default_type
    if entity_type not in category_types(category):
        raise _fail("这个类型不能放进所选分类，请换一个分类或类型。")
    slug = _slug(create.slug or name)
    if not slug:
        raise _fail("名称里需要有字母或数字，用来生成链接。")
    if any(e.slug == slug or e.id == f"e-{slug}" for e in entities):
        raise HTTPException(409, "目录里已有同名条目，请直接编辑它。")
    url = _check_url(fields.official_url)
    if entity_type == "model":
        from .new_models import NewModelPlacement, build_new_model

        family = next(
            (e for e in entities if e.id == fields.family_id and e.type == "model"),
            None,
        )
        if family is None or family.family_id:
            raise _fail("新建模型版本要选一个模型系列。")
        base = build_new_model(
            NewModelPlacement(
                entity_id=f"e-{slug}", slug=slug, name=name, family_id=family.id, sibling_id=None
            ),
            entities,
            released_at=None,
            summary=fields.summary_zh or f"{family.vendor or family.name.zh} 的模型 {name}。",
            model_id=None,
            official_url=url or "",
            verified_on=today,
        )
        base.tags = [tag for tag in base.tags if tag != "新发布"]
    else:
        base = Entity(
            id=f"e-{slug}",
            type=entity_type,
            slug=slug,
            name=LocalizedText(zh=fields.name_zh or name, en=fields.name_en or name),
            summary=LocalizedText(zh=fields.summary_zh or "", en=fields.summary_en or ""),
            status="active",
            tags=[],
            last_updated_at=today,
        )
    edited = fields.model_copy(update={"official_url": None, "type": None, "family_id": None})
    edited.model_fields_set.difference_update({"official_url", "type", "family_id"})
    if base.release is None:
        edited.model_fields_set.difference_update({"stage", "released_at"})
    entry = apply_fields(base, edited, entities)
    entry.category = (
        None if category == derived_category(entry.type, entry.tags, entry.id) else category
    )
    return entry
