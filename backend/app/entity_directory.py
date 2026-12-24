import json
from datetime import date
from urllib.parse import urlsplit

from fastapi import HTTPException

from .entity_taxonomy import taxonomy
from .schemas import Entity, EntityDirectory


def definition(key, subtype=None, entity_type=None):
    group = next((g for g in taxonomy()["directories"] if g["id"] == key), None)
    option = next((s for s in group["subtypes"] if s["id"] == subtype), None) if group else None
    if not group or (subtype is not None and not option):
        raise ValueError("未知目录或子类型")
    if entity_type and entity_type not in (option or group)["types"]:
        raise ValueError("旧类型无法表示所选目录或子类型，请保留待分类请求")
    return option or group


def check_ref(value):
    url = urlsplit(value)
    if url.scheme != "https" or not url.hostname or url.username or url.password:
        raise ValueError("请引用公开 HTTPS 证据链接")


def check_fields(entry, directory):
    definition(directory.directory_id, directory.subtype_id, entry.type)
    if entry.type == "model":
        if directory.subtype_id == "family" and (entry.family_id or entry.release):
            raise ValueError("具体型号不能作为系列")
        if directory.subtype_id in ("version", "variant") and not entry.family_id:
            raise ValueError("型号缺少系列")
    uses = {item["id"] for group in taxonomy()["useGroups"] for item in group["items"]}
    if not set(directory.use_ids) <= uses or len(set(directory.use_ids)) != len(directory.use_ids):
        raise ValueError("未知或重复用途")
    for ref in directory.evidence_refs:
        check_ref(ref)


def read_entry(payload):
    data = json.loads(payload)
    directory = data.pop("directory", None)
    from .entity_taxonomy import check_category

    try:
        check_category(data["type"], data.get("category"))
    except ValueError:
        data.pop("category", None)
    data.setdefault("tags", [])
    entry = Entity.model_validate(data)
    if directory is not None:
        try:
            parsed = EntityDirectory.model_validate(directory)
            check_fields(entry, parsed)
            for link in parsed.relations:
                check_ref(link.evidence_ref)
        except ValueError:
            return entry
        entry.directory = parsed
    return entry


def edges(entry):
    for link in entry.directory.relations if entry.directory else ():
        if link.kind == "predecessor":
            yield "successor", link.target_id, entry.id
        else:
            yield link.kind, entry.id, link.target_id


def validate_directory(entry: Entity, directory: EntityDirectory, entities: list[Entity]):
    try:
        check_fields(entry, directory)
        others = {e.id: e for e in entities if e.id != entry.id}
        family = others.get(entry.family_id)
        if entry.family_id and (
            not family or family.type != "model" or family.family_id or family.release
        ):
            raise ValueError("系列待核实")
        known = {edge for other in others.values() for edge in edges(other)}
        kinds = {r["id"] for r in taxonomy()["directoryRelations"]}
        proposed = entry.model_copy(update={"directory": directory})
        for link, edge in zip(directory.relations, edges(proposed), strict=True):
            if link.kind not in kinds or link.target_id not in others or edge in known:
                raise ValueError("关系类型、目标或重复关系有误")
            check_ref(link.evidence_ref)
            start = date.fromisoformat(link.valid_from) if link.valid_from else date.min
            end = date.fromisoformat(link.valid_until) if link.valid_until else date.max
            if start > end:
                raise ValueError("关系有效期有误")
            kind, source, target = edge
            if kind in ("part", "successor", "product", "merged"):
                seen = set()
                todo = [target]
                while todo:
                    node = todo.pop()
                    if node == source:
                        raise ValueError("关系不能形成环")
                    if node not in seen:
                        seen.add(node)
                        todo.extend(b for k, a, b in known if k == kind and a == node)
            known.add(edge)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    return directory
