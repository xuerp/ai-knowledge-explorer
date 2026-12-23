import hashlib
import re
import unicodedata

from sqlalchemy import select

from .database import EntryRequestRecord, KnowledgeEntityRecord, ReviewJobRecord
from .schemas import Entity


def normalized(value):
    value = unicodedata.normalize("NFKC", value or "").casefold()
    return " ".join(
        "".join("-" if unicodedata.category(ch) == "Pd" else ch for ch in value).split()
    )


def key(value):
    return re.sub(r"[-\s]+", "", normalized(value))


def stable_key(vendor, name):
    return hashlib.sha256(f"{key(vendor)}:{key(name)}".encode()).hexdigest()


def matches(session, name, vendor=None, *, include_pending=True, entities=None):
    if not key(name):
        return []
    if entities is None:
        entities = [
            Entity.model_validate_json(raw)
            for raw in session.scalars(select(KnowledgeEntityRecord.payload_json))
        ]
    pool = [(item, False) for item in entities]
    if include_pending:
        pool.extend(
            (Entity.model_validate_json(raw), True)
            for raw in session.scalars(
                select(ReviewJobRecord.proposed_entity_json).where(
                    ReviewJobRecord.proposed_entity_json.is_not(None),
                    ReviewJobRecord.status.not_in(("approved", "rejected")),
                )
            )
        )
    result = {}
    for entity, pending in pool:
        names = [entity.name.en, entity.name.zh, *(entity.aliases or [])]
        ids = entity.release.api_model_ids if entity.release else []
        same_vendor = bool(vendor and key(entity.vendor) == key(vendor))
        official = same_vendor and normalized(name) in {normalized(x) for x in ids}
        exact = normalized(name) in {normalized(x) for x in names}
        if not official and not any(key(name) == key(x) for x in [*names, *ids, entity.slug] if x):
            continue
        conflict = bool(vendor and entity.vendor and not same_vendor)
        basis = (
            "厂商不同"
            if conflict
            else "官方 ID"
            if official
            else "名称或别名"
            if exact
            else "标识相似，待核对"
        )
        result.setdefault(
            entity.id,
            {
                "id": entity.id,
                "name": entity.name.zh,
                "english": entity.name.en,
                "vendor": entity.vendor,
                "type": entity.type,
                "familyId": entity.family_id,
                "status": entity.status,
                "pending": pending,
                "basis": basis,
                "reliable": not pending and not conflict and (official or exact),
            },
        )
    return sorted(result.values(), key=lambda x: x["basis"] != "官方 ID")


def in_flight(session, name, vendor, exclude=None):
    return next(
        (
            row
            for row in session.scalars(
                select(EntryRequestRecord).where(
                    EntryRequestRecord.status.in_(("pending", "in-review")),
                    EntryRequestRecord.kind.in_(("visitor", "release")),
                )
            )
            if row.id != exclude
            and (row.active_key == stable_key(vendor, name) or key(row.name) == key(name))
        ),
        None,
    )


def classify(name, excerpt):
    text = normalized(excerpt).replace("**", "").replace("`", "")
    if not normalized(name) or normalized(name) not in text:
        return "未知"
    subject = re.escape(normalized(name))
    if re.search(
        r"(?:replaces?|replacing|versus|vs\.?|compared (?:with|to)|替代|相比|对比)\s*" + subject,
        text,
    ):
        return "比较或被替代对象"
    if re.search(r"renamed|更名|改名", text):
        return "改名"
    if re.search(subject + r"\s*(?:platform|平台|应用|插件|开发工具)", text):
        return "非模型产品"
    if re.search(subject + r"\s*(?:now supports|新增|支持)", text):
        return "功能更新"
    if re.search(
        r"(?:introducing|announc(?:e|ed|ing)|release[ds]?|launch(?:ed|ing)?|发布|推出)[:：\s]*(?:the |了)?"
        + subject
        + r"(?![\w.-]\d|[\w-])|"
        + subject
        + r"\s+(?:is (?:now )?(?:available|released)|launches|launched|released)|"
        + subject
        + r"\s*(?:正式发布|上线)",
        text,
    ):
        return "独立型号"
    return "未知"
