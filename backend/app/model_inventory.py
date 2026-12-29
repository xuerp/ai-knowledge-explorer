import json
import re
from collections import Counter
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from .database import DocumentSnapshotRecord, EntryRequestRecord, InventoryRecord, SourceRecord
from .new_models import vendor_for_host
from .request_identity import in_flight, key, matches, normalized, stable_key

STEPS = {
    "证据不足": "核验来源",
    "身份待核实": "核实厂商、别名和版本",
    "确认缺条目": "人工确认后排队",
    "已有在途任务": "跟踪原任务",
    "已建缺资料": "定向补证",
    "已建不可见或错分": "目录纠错",
    "已覆盖": "保留",
    "有依据排除": "保留原判断",
}


def intake(text):
    section = re.split(r"^## D 档：非对话模型", text, flags=re.MULTILINE)[1].split("\n## ")[0]
    line = next(line for line in section.splitlines() if line.startswith("**在售，收录"))
    names = re.findall(r"`([^`]+)`", line)
    if len(names) != 43:
        raise ValueError("清单行数与 43 不符")
    return names


def report(rows):
    return {
        "rows": rows,
        "unique": len({r.get("entityId") or r["key"] for r in rows}),
        "groups": {
            field: dict(Counter(r.get(field) or "待核实" for r in rows))
            for field in ("vendor", "ability", "scope", "state")
        },
    }


def offline(names):
    return report(
        [
            {
                "name": n,
                "key": stable_key("", n),
                "scope": "历史清单",
                "state": "证据不足",
                "next": "核验来源",
                "issues": ["后台未核实，未比对最新批准快照"],
                "verified": False,
            }
            for n in names
        ]
    )


def misplaced(entity, visible, ability):
    if not entity or entity.type != "model":
        return True
    family = visible.get(entity.family_id)
    if not family or family.type != "model" or family.family_id or family.release:
        return True
    expected = {
        "视频": ("video",),
        "video": ("video",),
        "图像": ("image",),
        "image": ("image",),
        "音频": ("speech", "music"),
        "audio": ("speech", "music"),
        "3d": ("3d",),
        "向量": ("embedding",),
        "重排": ("embedding",),
        "embedding": ("embedding",),
        "rerank": ("embedding",),
    }.get(ability.casefold())
    return bool(expected and entity.model_kind not in expected)


def scan(session, services, names=()):
    snapshot = services.get_public_snapshot(session)
    visible = {e.id: e for e in snapshot.entities}
    official = {
        str(e.url).rstrip("/") for e in snapshot.evidence if e.type == "official" and e.verified_at
    }
    from .database import AuditLogRecord, IngestionRunRecord
    from .release_discovery import DISCOVERY_ROOTS

    deferred = set(
        session.scalars(
            select(AuditLogRecord.target_id).where(AuditLogRecord.action == "discovery.deferred")
        )
    )
    latest = {}
    for run in session.scalars(
        select(IngestionRunRecord)
        .order_by(IngestionRunRecord.started_at.desc(), IngestionRunRecord.id.desc())
        .execution_options(yield_per=250)
    ):
        latest.setdefault(run.source_id, (run.status, run.change_type))
    leads = []
    for source in session.scalars(
        select(SourceRecord).where(
            SourceRecord.active.is_(True), SourceRecord.fetch_enabled.is_(True)
        )
    ):
        doc = session.scalar(
            select(DocumentSnapshotRecord)
            .where(DocumentSnapshotRecord.source_id == source.id)
            .order_by(DocumentSnapshotRecord.observed_at.desc())
            .limit(1)
        )
        if not doc:
            continue
        host = urlsplit(source.url).hostname
        vendor = vendor_for_host(host) or source.publisher
        issues = []
        if not host or not any(
            host == h or host.endswith("." + h) for h in services.fetcher.allowed_hosts
        ):
            issues.append("来源未授权")
        if source.url.rstrip("/") not in official:
            issues.append("缺少已核实的一手目录依据")
        if source.last_fetch_error or not doc.content_text.strip():
            issues.append("正文不可用或抓取不完整")
        for pos, line in enumerate(doc.content_text.splitlines(), 1):
            found = re.match(
                r"^\s*(?:[-*#|]+\s*)?(?:model(?: id| card)?|模型(?: ID|型号)?|型号|introducing|发布|推出)\s*[:：| ]\s*`?([\w]+(?:[.\-][\w]+)+)(?=`|\s|\||$)",
                line,
                re.IGNORECASE,
            )
            if not found or re.search(
                r"比较|对比|转售|平台|功能|versus|compared|reseller|replaces", line, re.IGNORECASE
            ):
                continue
            name = found[1]
            ability = next(
                (
                    term
                    for term in (
                        "视频",
                        "图像",
                        "音频",
                        "3D",
                        "向量",
                        "重排",
                        "video",
                        "image",
                        "audio",
                        "embedding",
                        "rerank",
                    )
                    if term.casefold() in line.casefold()
                ),
                "待核实",
            )
            leads.append(
                {
                    "name": name,
                    "officialId": name
                    if re.search("model id|模型 ID", line, re.IGNORECASE)
                    else None,
                    "key": stable_key(vendor, name),
                    "vendor": vendor,
                    "sourceUrl": source.url,
                    "observedAt": doc.observed_at.isoformat(),
                    "position": pos,
                    "excerpt": line[:600],
                    "snapshotId": doc.id,
                    "sourceId": source.id,
                    "ability": ability,
                    "issues": issues.copy(),
                    "family": None,
                    "lifecycle": "待核实",
                    "aliases": [],
                }
            )
    leads.sort(key=lambda item: (not item["issues"], item["observedAt"]))
    selected = []
    for n in names:
        hits = [x for x in leads if key(x["name"]) == key(n)]
        if not hits:
            selected.append(offline([n])["rows"][0])
        else:
            selected.append(dict(hits[-1], scope="历史清单", original=n))
    selected.extend(
        dict(v, scope="清单外")
        for v in {
            x["key"]: x for x in leads if not any(key(x["name"]) == key(n) for n in names)
        }.values()
    )
    for item in selected:
        if not item.get("sourceUrl"):
            item["reason"] = "条目未识别"
            continue
        name = item["name"]
        found = matches(session, name, item["vendor"])
        task = in_flight(session, name, item["vendor"])
        previous = session.scalar(
            select(EntryRequestRecord)
            .where(
                EntryRequestRecord.kind == "release",
                EntryRequestRecord.status == "rejected",
                EntryRequestRecord.name == name,
            )
            .order_by(EntryRequestRecord.reviewed_at.desc())
        )
        record = session.get(InventoryRecord, item["key"])
        item.update(confirmed=bool(record and record.confirmed), verified=not item["issues"])
        if item.get("original") and normalized(item["original"]) != normalized(name):
            item["issues"].append("历史名称仅标点近似")
        if task or previous:
            row = task or previous
            item.update(
                requestId=row.id, lastHandled=(row.reviewed_at or row.created_at).isoformat()
            )
        if task or any(m["pending"] for m in found):
            state = "已有在途任务"
        elif (
            previous and json.loads(previous.context_json or "{}").get("excerpt") == item["excerpt"]
        ):
            state = "有依据排除"
        elif "历史名称仅标点近似" in item["issues"]:
            state = "身份待核实"
        elif item["issues"]:
            state = "证据不足"
        elif (
            len({l["vendor"] for l in leads if key(l["name"]) == key(name)}) > 1
            or len(found) > 1
            or (found and not found[0]["reliable"])
        ):
            state = "身份待核实"
        elif found:
            eid = found[0]["id"]
            item["entityId"] = eid
            entity = visible.get(eid)
            if entity:
                item.update(
                    family=entity.family_id, lifecycle=entity.status, aliases=entity.aliases or []
                )
            if misplaced(entity, visible, item["ability"]):
                state = "已建不可见或错分"
            elif not any(c.entity_id == eid for c in snapshot.claims):
                state = "已建缺资料"
            else:
                state = "已覆盖"
        else:
            state = "确认缺条目"
        sid = item["sourceId"]
        result, change = latest.get(sid, (None, None))
        reason = {
            "已建不可见或错分": "已建但错分",
            "已有在途任务": "已在途",
            "已覆盖": "已覆盖",
            "有依据排除": "有依据排除",
        }.get(state)
        if not reason:
            if result == "failed":
                reason = "抓取失败"
            elif item["snapshotId"] in deferred or (
                record and "本轮限额，等待续办" in json.loads(record.details).get("issues", [])
            ):
                reason = "超限等待"
            elif state == "确认缺条目":
                reason = "待确认"
            elif sid not in DISCOVERY_ROOTS:
                reason = "未覆盖厂商"
            elif change == "unchanged":
                reason = "没有更新"
            else:
                reason = "条目未识别"
        item.update(state=state, next=STEPS[state], reason=reason)
    return selected


def resume(session, services, limit):
    now = datetime.now(UTC)
    if not session.scalar(select(DocumentSnapshotRecord.id).limit(1)):
        return 0
    rows = scan(session, services)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    reserved = sum(
        1
        for content in session.scalars(
            select(EntryRequestRecord.context_json).where(
                EntryRequestRecord.created_at >= today, EntryRequestRecord.kind == "release"
            )
        )
        if json.loads(content or "{}").get("inventory")
    )
    if hasattr(services, "app_settings"):
        limit = max(
            0, min(limit, services.app_settings.auto_extraction_max_snapshots_per_day - reserved)
        )
    created = 0
    for pos, item in enumerate(rows):
        record = session.get(InventoryRecord, item["key"], with_for_update=True)
        if not record:
            try:
                with session.begin_nested():
                    session.add(
                        InventoryRecord(
                            key=item["key"],
                            details=json.dumps(dict(item, cursor=pos)),
                            confirmed=False,
                            updated_at=now,
                        )
                    )
                    session.flush()
            except IntegrityError:
                if not session.get(InventoryRecord, item["key"]):
                    raise
            continue
        original = json.loads(record.details)
        if original["excerpt"] != item["excerpt"] or original["sourceUrl"] != item["sourceUrl"]:
            record.confirmed = False
            item["issues"].append("依据变化，需重新确认")
        if item["state"] in {
            "已有在途任务",
            "已覆盖",
            "已建缺资料",
            "已建不可见或错分",
            "有依据排除",
        }:
            record.confirmed = False
        if record.confirmed and item["state"] == "确认缺条目":
            if created >= limit:
                item["issues"].append("本轮限额，等待续办")
            else:
                try:
                    with session.begin_nested():
                        row = EntryRequestRecord(
                            id=str(uuid4()),
                            name=item["name"],
                            entity_type="model",
                            source_url=item["sourceUrl"],
                            reason="已确认目录行，待人工核对收录",
                            active_key=item["key"],
                            created_at=now,
                            status="pending",
                            auto_state="no-evidence",
                            auto_detail="等待审核，不自动抽取",
                        ).remember(
                            "release",
                            "directory",
                            inventory=True,
                            discoveredAt=item["sourceUrl"],
                            excerpt=item["excerpt"],
                            vendor=item["vendor"],
                            position=item["position"],
                        )
                        session.add(row)
                        session.flush()
                    item["requestId"] = row.id
                    created += 1
                    record.confirmed = False
                except IntegrityError:
                    if not in_flight(session, item["name"], item["vendor"]):
                        raise
                    item["issues"].append("已有并发任务")
        record.updated_at = now
        record.details = json.dumps(dict(item, cursor=pos))
    session.commit()
    return created
