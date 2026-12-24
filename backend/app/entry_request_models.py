"""Create the model a release request names, from a pre-filled draft.

A release request stops when automation cannot place the model. Instead of
writing catalog JSON by hand, staff check a draft built from the request (name,
vendor family, official page) and create it in one step. The new entity starts
minimal: later reviewed facts from the official page fill in the rest.
"""

import json
from datetime import UTC, datetime
from urllib.parse import urlsplit

from fastapi import HTTPException
from pydantic import Field, HttpUrl, field_validator
from sqlalchemy.orm import Session

from .database import EntryRequestRecord, KnowledgeEntityRecord
from .entry_request_automation import request_kind
from .entry_requests import EntryRequestView, view
from .new_models import (
    NewModelPlacement,
    _slug,
    build_new_model,
    place_new_model,
    source_vendor,
)
from .request_audit import finish
from .request_identity import matches
from .schemas import CamelModel, Entity, EntityDirectory, EntityKnowledge, LocalizedText


class EntryModelDraft(CamelModel):
    name: str
    slug: str
    entity_id: str
    family_id: str | None
    family_name: str | None
    sibling_name: str | None
    vendor: str | None
    official_url: str
    families: list[dict[str, str]]
    exists: bool


class EntryModelCreate(CamelModel):
    directory: EntityDirectory | None = None
    version: int = Field(ge=1)
    name: str = Field(min_length=2, max_length=80)
    family_id: str = Field(min_length=2, max_length=128)
    official_url: HttpUrl = Field(max_length=2048)
    reviewer_note: str = Field(default="", max_length=2000)

    @field_validator("name", "reviewer_note", mode="before")
    @classmethod
    def trim(cls, value):
        return " ".join(value.split()) if isinstance(value, str) else value


def _open_model_request(session: Session, request_id: str) -> EntryRequestRecord:
    row = session.get(EntryRequestRecord, request_id, with_for_update=True, populate_existing=True)
    if not row:
        raise HTTPException(404, "收录请求不存在。")
    if row.status not in {"pending", "in-review"}:
        raise HTTPException(409, "该请求已结束处理。")
    if request_kind(row) in {"verification", "evidence"} or row.entity_type != "model":
        raise HTTPException(422, "只有模型类请求可以一键建条目。")
    return row


def _families(entities: list[Entity]) -> list[Entity]:
    return sorted(
        (e for e in entities if e.type == "model" and e.family_id is None),
        key=lambda e: e.name.en.casefold(),
    )


def model_draft(session: Session, request_id: str, entities: list[Entity]) -> EntryModelDraft:
    """What the new entity would be. The UI shows it for checking and editing."""
    row = _open_model_request(session, request_id)
    name = " ".join(row.name.split())[:80]
    vendor = source_vendor(urlsplit(row.source_url).hostname, row.source_url)
    placement = place_new_model(name, vendor, entities)
    slug = _slug(name)
    family = next((e for e in entities if placement and e.id == placement.family_id), None)
    sibling = next((e for e in entities if placement and e.id == placement.sibling_id), None)
    return EntryModelDraft(
        name=name,
        slug=slug,
        entity_id=f"e-{slug}",
        family_id=family.id if family else None,
        family_name=family.name.zh if family else None,
        sibling_name=sibling.name.en if sibling else None,
        vendor=family.vendor if family else vendor,
        official_url=row.source_url,
        families=[
            {"id": e.id, "name": e.name.zh, "vendor": e.vendor or ""} for e in _families(entities)
        ],
        exists=bool(matches(session, name, vendor))
        or any(e.slug == slug or _slug(e.name.en) == slug for e in entities),
    )


def create_requested_model(
    session: Session,
    repository,
    request_id: str,
    payload: EntryModelCreate,
    entities: list[Entity],
    actor: str,
) -> tuple[Entity, EntryRequestView]:
    """Create the entity and resolve the request in one transaction.

    The caller records the audit entries and commits.
    """
    row = _open_model_request(session, request_id)
    if row.version != payload.version:
        raise HTTPException(409, "请求已被其他审核人更新，请刷新后重试。")
    slug = _slug(payload.name)
    if not slug:
        raise HTTPException(422, "名称里需要有字母或数字。")
    if matches(session, payload.name) or any(
        e.slug == slug or _slug(e.name.en) == slug for e in entities
    ):
        raise HTTPException(409, "目录里已有同名条目，请在下方直接关联它。")
    family = next((e for e in _families(entities) if e.id == payload.family_id), None)
    if family is None:
        raise HTTPException(422, "请选择一个模型系列。")
    if session.get(KnowledgeEntityRecord, f"e-{slug}") is not None:
        raise HTTPException(409, "目录里已有这个条目编号，请在下方直接关联它。")
    placed = place_new_model(payload.name, family.vendor, entities)
    sibling_id = placed.sibling_id if placed and placed.family_id == family.id else None
    today = datetime.now(UTC).date().isoformat()
    entity = build_new_model(
        NewModelPlacement(
            entity_id=f"e-{slug}",
            slug=slug,
            name=payload.name,
            family_id=family.id,
            sibling_id=sibling_id,
        ),
        entities,
        released_at=None,
        summary=f"{family.vendor or family.name.zh} 官方页面列出的模型 {payload.name}。",
        model_id=None,
        official_url=str(payload.official_url),
        verified_on=today,
    )
    if payload.directory:
        from .entity_directory import validate_directory

        entity.directory = validate_directory(entity, payload.directory, entities)
    try:
        created = repository.upsert_entity(session, entity)
    except ValueError as error:
        raise HTTPException(422, f"无法建条目：{error}") from error

    row.context_json = json.dumps(
        {
            **json.loads(row.context_json or "{}"),
            "familyId": family.id,
            "officialUrl": str(payload.official_url),
        }
    )
    note = payload.reviewer_note or f"已按官方页面新建条目 {payload.name}。"
    row.name = payload.name
    row.entity_type = "model"
    row.source_url = str(payload.official_url)
    finish(session, row, "resolved", created.id, "已新建", note, actor, datetime.now(UTC))
    return created, view(row, session)


class EntryEntityCreate(CamelModel):
    """A non-model request: staff choose the category and check the name."""

    directory: EntityDirectory | None = None

    version: int = Field(ge=1)
    name: str = Field(min_length=2, max_length=80)
    category: str = Field(min_length=2, max_length=32)
    entity_type: str | None = Field(default=None, max_length=32)
    official_url: HttpUrl = Field(max_length=2048)
    reviewer_note: str = Field(default="", max_length=2000)

    @field_validator("name", "reviewer_note", mode="before")
    @classmethod
    def trim(cls, value):
        return " ".join(value.split()) if isinstance(value, str) else value


def request_category(entity_type: str) -> str | None:
    """The browse category a request kind points to; None when staff must choose."""
    from .entity_taxonomy import category_ids, taxonomy

    if entity_type in category_ids():
        return entity_type
    legacy = taxonomy()["legacyRequestKinds"].get(entity_type)
    return legacy["category"] if legacy else None


def create_requested_entity(
    session: Session,
    repository,
    request_id: str,
    payload: EntryEntityCreate,
    entities: list[Entity],
    actor: str,
) -> tuple[Entity, EntryRequestView]:
    """Create a minimal entry of any non-model category and resolve the request."""
    from .entity_editor import EntityCreate, EntityEditFields, new_entry

    row = session.get(EntryRequestRecord, request_id, with_for_update=True, populate_existing=True)
    if not row:
        raise HTTPException(404, "收录请求不存在。")
    if row.status not in {"pending", "in-review"}:
        raise HTTPException(409, "该请求已结束处理。")
    if row.version != payload.version:
        raise HTTPException(409, "请求已被其他审核人更新，请刷新后重试。")
    intent = json.loads(row.context_json or "{}").get("directoryIntent")
    if intent:
        from .entity_directory import definition

        if (
            intent.get("subtypeId")
            and not definition(intent["directoryId"], intent["subtypeId"])["types"]
        ):
            raise HTTPException(422, "缺少兼容实体类型，请保留待分类请求。")
        if not payload.directory:
            raise HTTPException(422, "请先确认目录及分类依据。")
    if payload.category == "model":
        raise HTTPException(422, "模型请用“新建模型条目”，需要选模型系列。")
    if request_kind(row) in {"verification", "evidence"}:
        raise HTTPException(422, "该业务不能新建条目。")
    if any(
        x["type"] == payload.entity_type
        or (x["type"] == "company") == (payload.category == "organizations")
        for x in matches(session, payload.name)
    ):
        raise HTTPException(409, "发现同名对象，请核对后关联。")
    fields = {"name_en": payload.name, "name_zh": payload.name, "category": payload.category}
    if payload.directory:
        fields["directory"] = payload.directory
    if payload.entity_type:
        fields["type"] = payload.entity_type
    entry = new_entry(
        entities,
        EntityCreate(fields=EntityEditFields(**fields)),
        datetime.now(UTC).date().isoformat(),
    )
    entry.summary = LocalizedText(
        zh=f"{payload.name}，收录自官方页面，资料待补充。",
        en=f"{payload.name}, added from its official page; details pending review.",
    )
    entry.knowledge = EntityKnowledge(
        introduction=[],
        significance=LocalizedText(zh="", en=""),
        key_points=[],
        use_cases=[],
        limitations=[],
        official_url=str(payload.official_url),
    )
    try:
        created = repository.upsert_entity(session, entry)
    except ValueError as error:
        raise HTTPException(422, f"无法建条目：{error}") from error
    row.name = payload.name
    row.entity_type = payload.category
    row.source_url = str(payload.official_url)
    finish(
        session,
        row,
        "resolved",
        created.id,
        "已新建",
        payload.reviewer_note or f"已按官方页面新建条目 {payload.name}。",
        actor,
        datetime.now(UTC),
    )
    return created, view(row, session)
