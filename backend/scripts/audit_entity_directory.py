import argparse
import json
from copy import deepcopy
from pathlib import Path

from fastapi import HTTPException

from app.entity_directory import definition, validate_directory
from app.entity_taxonomy import category_ids, check_category, model_kind_ids, taxonomy
from app.schemas import Entity


def audit(snapshot):
    before = deepcopy(snapshot)
    items = {}
    duplicates = set()
    for item in snapshot["entities"]:
        if item["id"] in items:
            duplicates.add(item["id"])
        items[item["id"]] = item
    parsed = {}
    errors = {}
    for key, item in items.items():
        try:
            parsed[key] = Entity.model_validate(item)
        except ValueError:
            errors[key] = "旧记录字段异常"
    rows = []
    for key, item in sorted(items.items()):
        kind = item.get("type")
        category = item.get("category")
        row = {
            "id": key,
            "old": {
                k: item.get(k)
                for k in ("type", "category", "tags", "modelKind", "familyId", "slug", "directory")
            },
            "recommended": None,
            "rule": "待复核",
            "missing": [],
            "conflicts": [],
        }
        rows.append(row)
        if key in duplicates:
            row["conflicts"].append("重复 ID")
        if key in errors:
            row["conflicts"].append(errors[key])
            continue
        entry = parsed[key]
        if category and category not in category_ids():
            row["conflicts"].append("历史分类或未知分类")
        elif category:
            try:
                check_category(kind, category)
            except ValueError:
                row["conflicts"].append("分类不兼容")
        version = bool(entry.family_id or entry.release)
        if version:
            parent = parsed.get(entry.family_id)
            if not parent or parent.type != "model" or parent.family_id or parent.release:
                row["conflicts"].append("系列待核实")
            if entry.model_kind not in model_kind_ids():
                row["missing"].append("型号类别")
        try:
            if entry.directory:
                validate_directory(entry, entry.directory, list(parsed.values()))
                row.update(rule="人工确认", recommended=entry.directory.model_dump(by_alias=True))
            elif not row["conflicts"]:
                override = taxonomy()["directoryOverrides"].get(key)
                match = override or taxonomy()["directoryDefaults"].get(kind)
                if match:
                    subtype = match[1] if len(match) > 1 else None
                    if kind == "model":
                        subtype = "version" if version else "family"
                    definition(match[0], subtype, kind)
                    row.update(
                        rule="逐 ID 证据" if override else "唯一类型",
                        recommended={
                            "directoryId": match[0],
                            "subtypeId": subtype,
                            "useIds": taxonomy()["directoryUses"].get(key, []),
                            "evidenceRefs": match[2:],
                        },
                    )
        except (ValueError, HTTPException):
            row["conflicts"].append("目录或关系不兼容")
        if not row["recommended"]:
            row["missing"].append("分类依据")
        if not (row["recommended"] or {}).get("useIds"):
            row["missing"].append("用途依据")
    confirmed = {r["id"] for r in rows if r["recommended"] and not r["conflicts"]}
    pending = {r["id"] for r in rows if r["id"] not in confirmed}
    assert confirmed.isdisjoint(pending) and confirmed | pending == set(items)
    assert len(confirmed) + len(pending) == len(rows) == len(items)
    assert snapshot == before
    return {
        "scope": "历史演练",
        "unique": len(items),
        "confirmed": len(confirmed),
        "pending": len(pending),
        "unmapped": [r["id"] for r in rows if not r["recommended"]],
        "unchanged": ["ids", "slug", "claims", "evidence", "graph"],
        "rows": rows,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args()
    print(
        json.dumps(
            audit(json.loads(args.snapshot.read_text(encoding="utf-8"))),
            ensure_ascii=False,
            sort_keys=True,
        )
    )
