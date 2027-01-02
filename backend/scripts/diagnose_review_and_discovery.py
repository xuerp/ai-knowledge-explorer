"""Offline, owner-run review diagnostics. Run from backend with -m scripts.diagnose_review_and_discovery."""

import argparse
import json
import os
import re
import sqlite3
import sys
from collections import Counter, defaultdict, deque
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, event, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from app import database as db
from app import extraction_filter as feedback
from app.application_rules import RELATION_CLAIM_PREDICATES
from app.quality import claim_semantic_fingerprint
from app.release_discovery import DISCOVERY_ROOTS
from app.schemas import Claim, ClaimText, Evidence

WINDOW = timedelta(days=30)
STALE = timedelta(hours=24)


def readonly_engine():
    url = make_url(os.environ["DIAG_DATABASE_URL"])
    if url.drivername in {"sqlite", "sqlite+pysqlite"}:
        if (
            not url.database
            or url.host
            or url.query
            or url.database.startswith(("//", "\\\\", "file:"))
        ):
            raise ValueError
        path = Path(url.database).resolve(strict=True)
        if not path.is_file():
            raise ValueError
        uri = path.as_uri() + "?mode=ro"
        return create_engine(
            "sqlite://", creator=lambda: sqlite3.connect(uri, uri=True), hide_parameters=True
        )
    if (
        url.drivername not in {"postgresql", "postgresql+psycopg", "postgresql+psycopg2"}
        or "options" in url.query
    ):
        raise ValueError
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg")
    engine = create_engine(
        url, connect_args={"options": "-c default_transaction_read_only=on"}, hide_parameters=True
    )

    @event.listens_for(engine, "begin")
    def begin_readonly(connection):
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")

    return engine


def utc(t):
    return t.astimezone(UTC) if t.tzinfo else t.replace(tzinfo=UTC)


def stamp(t):
    return utc(t).isoformat() if t else None


def decode(raw, kind):
    try:
        obj = json.loads(raw or "null")
    except (ValueError, TypeError):
        return kind()
    return obj if isinstance(obj, kind) else kind()


def clean(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def window(col, now):
    return col.between(now - WINDOW, now)


def extraction_audits(conn, now):
    sources = defaultdict(set)
    snapshots = {}
    last_created = None
    created = 0
    query = (
        select(
            db.AuditLogRecord.target_id, db.AuditLogRecord.created_at, db.AuditLogRecord.detail_json
        )
        .where(
            db.AuditLogRecord.action == "extraction.run",
            db.AuditLogRecord.target_type == "document_snapshot",
            db.AuditLogRecord.created_at <= now,
        )
        .order_by(db.AuditLogRecord.created_at.desc())
    )
    for snapshot, at, raw in conn.execute(query):
        data = decode(raw, dict)
        n = data.get("newModelsAutoCreated")
        if isinstance(n, int) and n > 0:
            last_created = last_created or stamp(at)
            if utc(at) >= now - WINDOW:
                created += n
        sid = clean(data.get("sourceId"))
        ids = data.get("candidateIds")
        if sid and isinstance(ids, list):
            for key in ids:
                if isinstance(key, str):
                    sources[key].add(sid)
                    snapshots.setdefault(key, snapshot)
    return sources, snapshots, created, last_created


def candidate(row, urls, audited):
    c = decode(row.claim_json, dict)
    text = c.get("text")
    if isinstance(text, dict):
        text = clean(text.get("zh")) or clean(text.get("en"))
    text = clean(text)
    entity = (
        row.entity_id or clean(c.get("entityId") or c.get("entity_id")) or clean(c.get("subject"))
    )
    predicate = clean(c.get("predicate"))
    value = clean(c.get("objectOrValue") or c.get("object_or_value"))
    key = None
    if entity and predicate and (value or text):
        claim = Claim.model_construct(
            entity_id=entity,
            predicate=predicate,
            object_or_value=value,
            valid_from=clean(c.get("validFrom") or c.get("valid_from")),
            valid_to=clean(c.get("validTo") or c.get("valid_to")),
        )
        key = claim_semantic_fingerprint(claim)
        if not key[2]:
            key = (*key[:2], text.casefold(), *key[3:]) if text else None
    ids = set(audited.get(row.id, ()))
    quote = ""
    quote_id = None
    for item in decode(row.evidence_json, list):
        if not isinstance(item, dict):
            continue
        sid = urls.get(clean(item.get("url")))
        if sid:
            ids.add(sid)
        if (
            not quote
            and (item.get("sourceExcerptKind") or item.get("source_excerpt_kind")) != "summary"
        ):
            quote = clean(item.get("sourceExcerpt") or item.get("source_excerpt"))
            quote_id = sid
    if not ids:
        raw_ids = c.get("sourceIds") or c.get("source_ids")
        if isinstance(raw_ids, list):
            ids.update(x for x in raw_ids if isinstance(x, str) and x in urls.values())
    if not quote_id and len(ids) == 1:
        quote_id = next(iter(ids))
    info = {
        "entity": entity,
        "predicate": predicate,
        "text": text,
        "source_ids": sorted(ids),
        "created_at": stamp(row.created_at),
    }
    return key, info, quote_id, quote


def group_stats(items, snapshots):
    groups = defaultdict(list)
    samples = []
    for index, (row, info, sid, quote) in enumerate(items, 1):
        sample = {"index": index, "chars": len(info["text"]), "same_excerpt_count": None}
        samples.append(sample)
        if quote and sid:
            groups[sid, snapshots.get(row.id), quote].append((sample, info))
    splits = []
    for (sid, _, quote), group in groups.items():
        for sample, _ in group:
            sample["same_excerpt_count"] = len(group)
        if len(group) > 1:
            splits.append(
                {
                    "source_id": sid,
                    "excerpt": quote[:300],
                    "count": len(group),
                    "candidates": [
                        {"index": s["index"], "chars": s["chars"], "text": i["text"]}
                        for s, i in group
                    ],
                }
            )
    splits.sort(key=lambda x: (-x["count"], sum(i["chars"] for i in x["candidates"])))
    return {
        "samples": samples,
        "ungrouped": sum(s["same_excerpt_count"] is None for s in samples),
        "groups_by_size": dict(Counter(str(len(g)) for g in groups.values())),
        "suspected_splits": splits[:5],
    }


FOCUS = (("e-anthropic", "legal-structure"), ("e-glm-5-3-flash", "attention-architecture"))


def trigrams(text):
    return {text[i : i + 3] for i in range(len(text) - 2)}


def mask_name(item, names):
    options = names.get(item["entity"], set()) | {item["subject"]}
    options = sorted(filter(None, options), key=lambda s: (-len(s), s))
    if not options:
        return None
    pattern = r"(?<![a-zA-Z0-9])(?:" + "|".join(map(re.escape, options)) + r")(?![a-zA-Z0-9])"
    masked, n = re.subn(pattern, "〈型号〉", item["text"], flags=re.IGNORECASE)
    return masked if n else None


def detail(row, info):
    raw = decode(row.claim_json, dict)
    return {
        **info,
        "subject": clean(raw.get("subject")),
        "value": clean(raw.get("objectOrValue") or raw.get("object_or_value")),
        "valid_from": clean(raw.get("validFrom") or raw.get("valid_from")) or None,
        "valid_to": clean(raw.get("validTo") or raw.get("valid_to")) or None,
        "status": row.status,
        "reviewed_at": stamp(row.reviewed_at),
        "lifecycle": row.lifecycle_status,
        "publication_action": row.publication_action,
    }


def rule_inputs(item, row):
    text = decode(row.claim_json, dict).get("text")
    claim = Claim.model_construct(
        entity_id=item["entity"],
        predicate=item["predicate"],
        object_or_value=item["value"],
        valid_from=item["valid_from"],
        valid_to=item["valid_to"],
        text=ClaimText.model_construct(
            zh=item["text"], en=clean(text.get("en")) if isinstance(text, dict) else ""
        ),
    )
    evidence = [
        Evidence.model_construct(
            url=clean(e.get("url")),
            source_excerpt=clean(e.get("sourceExcerpt") or e.get("source_excerpt")),
        )
        for e in decode(row.evidence_json, list)
        if isinstance(e, dict)
    ]
    return claim, evidence


def compare_focus(new, old):
    a, ra = new
    b, rb = old
    c, left = rule_inputs(a, ra)
    prior, right = rule_inputs(b, rb)
    exact = claim_semantic_fingerprint(c) == claim_semantic_fingerprint(prior)
    same = feedback.same_fact(c, left, prior, right, exact)
    urls = {e.url for e in right if e.url}
    new_url = bool(urls and any(e.url and e.url not in urls for e in left))
    promotion = bool(feedback.OFFER.search(" ".join([c.predicate, *feedback.excerpt(left)])))
    changes = {
        k: (
            "无法比较"
            if k == "source_ids" and (not a[k] or not b[k])
            else "相同"
            if a[k] == b[k]
            else "不同"
        )
        for k in ("predicate", "value", "valid_from", "valid_to", "source_ids")
    }
    if not rb.reviewed_at:
        reason = "缺批准时间，无法确认先后"
    elif utc(rb.reviewed_at) >= utc(ra.created_at):
        reason = "候选创建时尚未更早批准这条事实"
    elif b["lifecycle"] != "current" or b["publication_action"] == "merged-evidence":
        reason = "批准项当前不是独立在用事实，无法还原当时可见性"
    elif not same:
        if feedback.scope_conflicts(c, prior):
            reason = "适用范围冲突，当前规则不合并"
        elif not exact and feedback.normalized(c.object_or_value) != feedback.normalized(
            prior.object_or_value
        ):
            reason = "值不一致，当前规则不合并"
        else:
            reason = "日期、字段或证据条件未满足当前合并规则"
    elif new_url and not promotion and c.predicate not in RELATION_CLAIM_PREDICATES:
        reason = "同一事实但有新增来源网址，当前规则会自动追加证据"
    else:
        reason = "按当前规则应去重，无法仅凭现存记录确定当时遗漏原因"
    return {
        "pending": a,
        "approved": b,
        "comparison": changes,
        "same_fact": same,
        "new_url": new_url,
        "assessment": reason,
    }


def near_duplicates(conn, pending, approved, focus):
    names = defaultdict(set)
    for eid, raw in conn.execute(
        select(db.KnowledgeEntityRecord.id, db.KnowledgeEntityRecord.payload_json)
    ):
        entry = decode(raw, dict)
        name = entry.get("name")
        labels = list(name.values()) if isinstance(name, dict) else [name]
        if isinstance(entry.get("aliases"), list):
            labels.extend(entry["aliases"])
        names[eid].update(clean(n) for n in labels if clean(n))
    templates = defaultdict(list)
    values = defaultdict(list)
    pairs = {"count": 0, "examples": []}
    similar = {"count": 0, "examples": [], "high_same_value": 0, "manual": []}
    for item in pending:
        eid, field = item["entity"], item["predicate"]
        if not eid or not field:
            continue
        masked = mask_name(item, names)
        if masked:
            for sid in item["source_ids"]:
                templates[sid, field, masked].append(item)
        if item["value"]:
            for old in values[eid, field]:
                if old["value"] != item["value"]:
                    pairs["count"] += 1
                    pairs["examples"].insert(0, {"old": old, "new": item})
                    del pairs["examples"][5:]
            values[eid, field].append(item)
        grams = trigrams(item["text"])
        if not grams:
            continue
        for old in approved.get(eid, ()):
            if field == old["predicate"] or not old["predicate"]:
                continue
            other = trigrams(old["text"])
            score = len(grams & other) / len(grams | other)
            if score >= 0.6:
                from app.claim_normalization import canonical_value

                if score < 0.85:
                    similar["manual"].append({"pending": item, "approved": old, "jaccard": score})
                elif item["value"] and canonical_value(field, item["value"]) == canonical_value(
                    old["predicate"], old["value"]
                ):
                    similar["high_same_value"] += 1
                similar["count"] += 1
                similar["examples"].append({"pending": item, "approved": old, "jaccard": score})
                similar["examples"].sort(key=lambda x: -x["jaccard"])
                del similar["examples"][5:]
    groups = []
    for (sid, field, body), items in templates.items():
        distinct = {}
        for item in items:
            distinct[item["entity"]] = item
        if len(distinct) > 1 and len({i["text"] for i in items}) > 1:
            groups.append(
                {
                    "source_id": sid,
                    "predicate": field,
                    "template": body,
                    "size": len(items),
                    "members": list(distinct.values())[:5],
                }
            )
    groups.sort(key=lambda g: -g["size"])
    targets = []
    for eid, field in FOCUS:
        matches = focus[eid, field]
        targets.append(
            {
                "entity": eid,
                "predicate": field,
                "pending": [i for i, _ in matches["pending"]],
                "approved": [i for i, _ in matches["approved"]],
                "comparisons": [
                    compare_focus(a, b) for a in matches["pending"] for b in matches["approved"]
                ],
            }
        )
    return {
        "same_template": {"count": len(groups), "examples": groups[:5]},
        "different_values": pairs,
        "similar_text": similar,
        "focus": targets,
    }


def near_markdown(result):
    def show(item):
        return (
            f"- {item['status']} · {cell(item['entity'])} · {cell(item['predicate'])} · 值 {cell(item['value'] or None)} · "
            f"valid_from {cell(item['valid_from'])} · valid_to {cell(item['valid_to'])} · 信源 {cell(', '.join(item['source_ids']) or None)} · "
            f"创建 {item['created_at']} · 审核 {cell(item['reviewed_at'])} · {cell(item['text'])}"
        )

    a, b, c = (result[k] for k in ("same_template", "different_values", "similar_text"))
    lines = [
        "## 近似重复（全部 pending，三类可重叠）",
        f"### 同源同字段，仅型号名不同（{a['count']} 组）",
        "按信源、字段及替换实体名称后的正文分组。至少两个不同实体，每组最多列出五个实体。",
    ]
    for group in a["examples"]:
        lines.append(f"#### 共 {group['size']} 条 · {cell(group['template'])}")
        lines.extend(map(show, group["members"]))
    lines.extend(
        [
            f"### 同实体同字段不同值（{b['count']} 对）",
            "待审间按创建时间从旧到新比较原始值。新旧不代表生效顺序。",
        ]
    )
    for pair in b["examples"]:
        lines.extend(["#### 旧候选 → 新候选", show(pair["old"]), show(pair["new"])])
    lines.append(
        f"### 同实体不同字段，待审与已批准正文字符 3-gram Jaccard ≥ 0.6（{c['count']} 对）"
    )
    lines.append(
        f"相似度至少 0.85 且值相同 {c['high_same_value']} 对。下列包括全部 0.6 至不足 0.85 的待人工判断配对。"
    )
    for pair in [*c["manual"], *(p for p in c["examples"] if p["jaccard"] >= 0.85)]:
        lines.extend(
            [f"#### Jaccard {pair['jaccard']:.4f}", show(pair["approved"]), show(pair["pending"])]
        )
    lines.extend(
        [
            "## 指定事实去重核对",
            "按现存证据与当前规则复核，无法还原抽取当时的公开快照、代码版本或全部处理路径。信源编号与网址分别比较。",
        ]
    )
    for target in result["focus"]:
        lines.append(f"### {target['entity']} · {target['predicate']}")
        if not target["comparisons"]:
            lines.append("缺少可配对的待审项或批准项。")
            lines.extend(map(show, target["approved"] + target["pending"]))
        for pair in target["comparisons"]:
            lines.extend(
                [
                    show(pair["approved"]),
                    show(pair["pending"]),
                    "，".join(f"{k} {v}" for k, v in pair["comparison"].items()),
                    f"当前同事实判定 {pair['same_fact']} · 检出新增网址 {pair['new_url']} · {pair['assessment']}",
                ]
            )
    return lines


def review(conn, now, audited, snapshots):
    batch = conn.scalar(
        select(func.max(db.AutomationRunRecord.started_at)).where(
            db.AutomationRunRecord.started_at <= now,
            db.AutomationRunRecord.result_json.like('%"extraction"%'),
        )
    )
    urls = {url: sid for url, sid in conn.execute(select(db.SourceRecord.url, db.SourceRecord.id))}
    categories = {
        name: {"count": 0, "examples": []}
        for name in (
            "已批准后又被抽出",
            "与另一个待审项重复",
            "不同信源的转述",
            "本批之前就积压的",
            "曾驳回后再出现",
        )
    }
    if not batch:
        categories["本批之前就积压的"]["count"] = None
    query = select(
        db.ReviewJobRecord.id,
        db.ReviewJobRecord.entity_id,
        db.ReviewJobRecord.status,
        db.ReviewJobRecord.created_at,
        db.ReviewJobRecord.reviewed_at,
        db.ReviewJobRecord.claim_json,
        db.ReviewJobRecord.evidence_json,
        db.ReviewJobRecord.lifecycle_status,
        db.ReviewJobRecord.publication_action,
    ).where(db.ReviewJobRecord.created_at <= now)
    history = defaultdict(list)
    focus = {k: {"approved": [], "pending": []} for k in FOCUS}
    approved = defaultdict(list)
    candidates = []
    ordered = query.where(db.ReviewJobRecord.status == "pending").order_by(
        db.ReviewJobRecord.created_at, db.ReviewJobRecord.id
    )
    queue_rows = [(row, candidate(row, urls, audited)) for row in conn.execute(ordered)]
    entities = {info["entity"] for _, (_, info, _, _) in queue_rows}
    for row in conn.execute(
        query.where(
            db.ReviewJobRecord.status.in_(("approved", "rejected")),
        ).order_by(db.ReviewJobRecord.id)
    ):
        key, info, _, _ = candidate(row, urls, audited)
        target = (info["entity"], info["predicate"])
        if row.status == "approved" and (target in focus or info["entity"] in entities):
            item = detail(row, info)
            approved[item["entity"]].append(item)
            if target in focus:
                focus[target]["approved"].append((item, row))
        if key and row.reviewed_at:
            history[key].append((utc(row.reviewed_at), row.status, set(info["source_ids"])))
    pending = defaultdict(list)
    sample = deque(maxlen=50)
    total = missing = unknown_sources = 0
    for row, (key, info, sid, quote) in queue_rows:
        total += 1
        item = detail(row, info)
        candidates.append(item)
        target = (info["entity"], info["predicate"])
        if target in focus:
            focus[target]["pending"].append((item, row))
        sample.append((row, info, sid, quote))
        missing += key is None
        own = set(info["source_ids"])
        unknown_sources += not own
        when = utc(row.created_at)
        previous = [(s, ids) for t, s, ids in history.get(key, ()) if t < when]
        peers = pending.get(key, [])
        flags = {
            "已批准后又被抽出": any(s == "approved" for s, _ in previous),
            "曾驳回后再出现": any(s == "rejected" for s, _ in previous),
            "与另一个待审项重复": bool(peers),
            "不同信源的转述": bool(own)
            and any(
                ids and own.isdisjoint(ids)
                for ids in [*peers, *(ids for s, ids in previous if s == "approved")]
            ),
            "本批之前就积压的": batch and when < utc(batch),
        }
        for name, match in flags.items():
            if match:
                bucket = categories[name]
                bucket["count"] += 1
                bucket["examples"].insert(0, info)
                del bucket["examples"][3:]
        if key:
            pending[key].append(own)
    return {
        "pending": total,
        "batch_start": stamp(batch),
        "missing_key": missing,
        "unknown_source": unknown_sources,
        "categories": categories,
        "near_duplicates": near_duplicates(conn, candidates, approved, focus),
    }, group_stats(reversed(sample), snapshots)


def discovery(conn, now, created, last_created):
    fetches = Counter({"入口失败": 0, "没有更新": 0, "入口有变化": 0})
    for status, change, n in conn.execute(
        select(db.IngestionRunRecord.status, db.IngestionRunRecord.change_type, func.count())
        .where(
            db.IngestionRunRecord.source_id.in_(tuple(DISCOVERY_ROOTS)),
            window(db.IngestionRunRecord.started_at, now),
        )
        .group_by(db.IngestionRunRecord.status, db.IngestionRunRecord.change_type)
    ):
        if status == "failed":
            reason = "入口失败"
        elif status != "succeeded":
            reason = "其他状态"
        else:
            reason = "没有更新" if change == "unchanged" else "入口有变化"
        fetches[reason] += n
    deferred = conn.scalar(
        select(func.count())
        .select_from(db.AuditLogRecord)
        .where(
            db.AuditLogRecord.action == "discovery.deferred",
            window(db.AuditLogRecord.created_at, now),
        )
    )
    reasons = Counter({"入口失败": 0, "超限等待": 0, "未识别": 0, "已覆盖": 0})
    for raw in conn.scalars(
        select(db.InventoryRecord.details).where(window(db.InventoryRecord.updated_at, now))
    ):
        item = decode(raw, dict)
        reason = clean(item.get("reason")) or clean(item.get("state"))
        if "本轮限额，等待续办" in (item.get("issues") or []):
            reason = "超限等待"
        reason = {"抓取失败": "入口失败", "条目未识别": "未识别"}.get(reason, reason)
        if reason not in {
            "入口失败",
            "超限等待",
            "未识别",
            "已覆盖",
            "已建但错分",
            "已在途",
            "有依据排除",
            "待确认",
            "未覆盖厂商",
            "没有更新",
            "身份待核实",
            "证据不足",
            "已建缺资料",
            "确认缺条目",
            "已有在途任务",
            "已建不可见或错分",
        }:
            reason = "其他或未记录"
        reasons[reason] += 1
    leads = Counter({"目录或对账": 0, "抽取": 0})
    for origin, n in conn.execute(
        select(db.EntryRequestRecord.origin, func.count())
        .where(
            db.EntryRequestRecord.kind == "release", window(db.EntryRequestRecord.created_at, now)
        )
        .group_by(db.EntryRequestRecord.origin)
    ):
        leads[{"directory": "目录或对账", "extraction": "抽取"}.get(origin, "其他或未记录")] += n

    def latest(*conditions):
        return stamp(
            conn.scalar(
                select(func.max(db.EntryRequestRecord.created_at)).where(
                    db.EntryRequestRecord.kind == "release",
                    db.EntryRequestRecord.created_at <= now,
                    *conditions,
                )
            )
        )

    return {
        "directory_runs": dict(fetches),
        "deferred_events": deferred,
        "inventory_reasons": dict(reasons),
        "release_leads": dict(leads),
        "latest_discovery": latest(),
        "latest_directory": latest(db.EntryRequestRecord.origin == "directory"),
        "auto_created": created,
        "latest_auto_creation": last_created,
    }


def requests(conn, now):
    rows = []
    alerts = []
    query = (
        select(
            db.EntryRequestRecord.kind,
            db.EntryRequestRecord.status,
            db.EntryRequestRecord.auto_state,
            db.EntryRequestRecord.target_id,
            db.EntryRequestRecord.created_at,
            db.EntryRequestRecord.auto_attempted_at,
            db.EntryRequestRecord.reviewed_at,
        )
        .where(window(db.EntryRequestRecord.created_at, now))
        .order_by(db.EntryRequestRecord.created_at.desc(), db.EntryRequestRecord.id)
    )
    for r in conn.execute(query):
        rows.append(
            {
                "kind": r.kind,
                "status": r.status,
                "auto_state": r.auto_state,
                "target_id": r.target_id,
                "created_at": stamp(r.created_at),
                "auto_attempted_at": stamp(r.auto_attempted_at),
                "reviewed_at": stamp(r.reviewed_at),
            }
        )
        if r.status not in ("pending", "in-review"):
            continue
        last = max(utc(t) for t in (r.created_at, r.reviewed_at, r.auto_attempted_at) if t)
        if now - last < STALE:
            continue
        step = {
            "candidates": "候选审核或结单",
            "failed": "自动处理失败，等待重试或人工处理",
            "skipped": "自动处理跳过，等待续办",
            "no-evidence": "待补证或人工核对",
        }.get(r.auto_state)
        if not step:
            step = (
                "等待人工核验"
                if r.status == "in-review" or r.kind == "verification"
                else "等待首次处理"
            )
        alerts.append({"row": len(rows), "step": step})
    return {"rows": rows, "suspected_stalls": alerts}


def entity_keys(conn):
    from app.request_identity import key

    entity = db.KnowledgeEntityRecord
    keys = {key(alias) for alias in conn.scalars(select(db.EntityAliasRecord.alias))}
    for eid, slug, raw in conn.execute(select(entity.id, entity.slug, entity.payload_json)):
        payload = decode(raw, dict)
        name = payload.get("name") or {}
        names = name.values() if isinstance(name, dict) else [name]
        keys.update(
            key(clean(value))
            for value in (
                eid,
                eid.removeprefix("e-"),
                slug,
                *names,
                *(payload.get("aliases") or []),
            )
        )
    keys.discard("")
    return keys


def rejected_groups(conn, policy, slugs, entities, open_keys, publisher):
    from uuid import NAMESPACE_URL, uuid5

    from app.request_identity import key, stable_key

    host, prefix, _ = policy
    groups = {"已有实体": [], "已有请求或信源": [], "库里没有": []}
    req, source = db.EntryRequestRecord, db.SourceRecord
    for slug in sorted(slugs):
        url = f"https://{host}{prefix}{slug}".rstrip("/")
        urls = (url, url + "/", url + ".md")
        if key(slug) in entities:
            label = "已有实体"
        elif (
            stable_key(publisher, slug) in open_keys
            or conn.scalar(
                select(req.id)
                .where((req.id == str(uuid5(NAMESPACE_URL, url))) | req.source_url.in_(urls))
                .limit(1)
            )
            or conn.scalar(select(source.id).where(source.url.in_(urls)).limit(1))
        ):
            label = "已有请求或信源"
        else:
            label = "库里没有"
        groups[label].append(slug)
    return groups


def missing_snapshot(conn, sid):
    from app.fetching import classify_fetch_failure_message

    source, run = db.SourceRecord, db.IngestionRunRecord
    state = conn.execute(
        select(
            source.active, source.fetch_enabled, source.failure_kind, source.last_fetch_error
        ).where(source.id == sid)
    ).first()
    latest = conn.scalar(select(func.max(run.started_at)).where(run.source_id == sid))
    kind = state.failure_kind if state else None
    if not kind:
        error = conn.scalar(
            select(run.error)
            .where(run.source_id == sid, run.status == "failed")
            .order_by(run.started_at.desc(), run.id)
            .limit(1)
        ) or (state.last_fetch_error if state else None)
        if error:
            kind = classify_fetch_failure_message(error)
    return {
        "信源存在": state is not None,
        "启用": state.active and state.fetch_enabled if state else None,
        "最近抓取时间": stamp(latest),
        "最近错误分类": kind,
    }


def directory_funnel(conn, now):
    from types import SimpleNamespace
    from urllib.parse import urlsplit
    from uuid import NAMESPACE_URL, uuid5

    from sqlalchemy.orm import Session

    from app.new_models import vendor_for_host
    from app.release_discovery import MARKDOWN_LINK, directory_candidates
    from app.request_identity import matches, stable_key

    source, snap, req = db.SourceRecord, db.DocumentSnapshotRecord, db.EntryRequestRecord
    active = req.status.in_(("pending", "in-review"))
    open_keys = set(
        conn.scalars(select(req.active_key).where(active, req.kind.in_(("visitor", "release"))))
    )
    limit = min(
        4,
        max(
            0,
            50
            - conn.scalar(
                select(func.count()).select_from(req).where(active, req.kind == "release")
            ),
        ),
    )
    entities = entity_keys(conn)
    roots = {}
    with Session(bind=conn, autoflush=False) as session:
        for sid, policy in DISCOVERY_ROOTS.items():
            counts = dict.fromkeys(
                [
                    "候选链接",
                    "slug 不符",
                    "已有实体",
                    "已有请求或信源",
                    "名称已匹配或已在途",
                    "超过排队上限",
                    "可以新建线索",
                ],
                0,
            )
            roots[sid] = counts
            row = conn.execute(
                select(source.id, source.url, source.publisher, snap.content_text, snap.observed_at)
                .join(snap, snap.source_id == source.id)
                .where(source.id == sid)
                .order_by(snap.observed_at.desc(), snap.id)
                .limit(1)
            ).first()
            if not row:
                counts["说明"] = "没有快照"
                counts.update(missing_snapshot(conn, sid))
                continue
            links = [(url, label) for label, url in MARKDOWN_LINK.findall(row.content_text)]
            counts["说明"] = (
                "按快照保留的链接重放" if links else "快照未保留可解析链接，无法判断原页面"
            )
            counts["快照时间"] = stamp(row.observed_at)
            document = SimpleNamespace(
                links=links, content=row.content_text, content_type="text/plain", final_url=None
            )
            candidates, bad = directory_candidates(row, document, policy)
            counts["候选链接"] = len(candidates) + len(bad)
            counts["slug 不符"] = len(bad)
            counts["被筛掉的 slug"] = rejected_groups(
                conn, policy, bad, entities, open_keys, row.publisher
            )
            seen = set()
            for url, (name, slug) in candidates.items():
                key = stable_key(row.publisher, name)
                if conn.scalar(
                    select(db.KnowledgeEntityRecord.id)
                    .where(db.KnowledgeEntityRecord.slug == slug)
                    .limit(1)
                ):
                    reason = "已有实体"
                elif conn.scalar(
                    select(req.id).where(req.id == str(uuid5(NAMESPACE_URL, url.rstrip("/"))))
                ) or conn.scalar(
                    select(source.id).where(source.url.in_([url, url.rstrip("/")])).limit(1)
                ):
                    reason = "已有请求或信源"
                elif key in seen or key in open_keys or matches(session, name, row.publisher):
                    reason = "名称已匹配或已在途"
                elif counts["可以新建线索"] >= limit:
                    reason = "超过排队上限"
                else:
                    reason = "可以新建线索"
                    seen.add(key)
                counts[reason] += 1
    from app.repository import MACHINE_SOURCE_CATALOG

    vendors = defaultdict(set)
    # Use only catalogued addresses. No outbound requests or inferred URL paths.
    directories = defaultdict(set)
    for entry in MACHINE_SOURCE_CATALOG:
        address = entry["url"]
        maker = vendor_for_host(urlsplit(address).hostname) or entry["publisher"]
        if "目录" in entry["title"] or "模型" in entry["title"] or entry["id"] in DISCOVERY_ROOTS:
            directories[maker].add(address)
            directories[entry["publisher"]].add(address)
    for raw in conn.scalars(
        select(db.InventoryRecord.details).where(window(db.InventoryRecord.updated_at, now))
    ):
        item = decode(raw, dict)
        if item.get("reason") != "未覆盖厂商":
            continue
        url = clean(item.get("sourceUrl"))
        parts = urlsplit(url)
        vendor = clean(item.get("vendor")) or "待核实"
        vendors[vendor].update(directories[vendor])
        if (
            parts.scheme == "https"
            and not parts.username
            and vendor_for_host(parts.hostname) == vendor
        ):
            vendors[vendor].add(parts._replace(query="", fragment="").geturl())
    return {"roots": roots, "vendor_candidates": {k: sorted(v) for k, v in vendors.items()}}


def visitors(conn, now):
    req, log = db.EntryRequestRecord, db.AuditLogRecord
    first = dict(
        conn.execute(
            select(log.target_id, func.min(log.created_at))
            .where(
                log.action.in_(
                    (
                        "entry-request.auto-failed",
                        "entry-request.auto-handled",
                        "entry-request.filtered",
                    )
                ),
                log.target_type == "entry_request",
            )
            .group_by(log.target_id)
        ).all()
    )
    results = []
    for r in conn.execute(
        select(
            req.id,
            req.created_at,
            req.auto_attempted_at,
            req.auto_attempts,
            req.auto_state,
            req.auto_detail,
        )
        .where(req.kind == "visitor")
        .order_by(req.created_at.desc())
    ):
        at = first.get(r.id)
        if r.auto_attempted_at and r.auto_attempts == 1:
            at = min(at, r.auto_attempted_at) if at else r.auto_attempted_at
        delta = (utc(at) - utc(r.created_at)).total_seconds() / 3600 if at else None
        detail = clean(r.auto_detail)
        delay = "没有足够历史记录" if not at else "未见超过 24 小时的延迟"
        if detail.startswith("因模型预算暂停"):
            delay = "预算暂停"
        elif (utc(at) if at else now) - utc(r.created_at) > timedelta(days=1):
            runs = Counter()
            run = db.AutomationRunRecord
            for raw in conn.scalars(
                select(run.result_json).where(
                    run.started_at >= r.created_at, run.started_at < (at or now)
                )
            ):
                extraction = decode(raw, dict).get("extraction")
                if not isinstance(extraction, dict):
                    runs["无抽取记录"] += 1
                    continue
                reason = extraction.get("pausedReason")
                label = {
                    "daily-limit": "每日上限",
                    "review-backlog": "审核积压",
                    "monetary-budget-unavailable": "预算不可用",
                    "monetary-budget-not-configured": "预算未配置",
                }.get(reason)
                if not label:
                    label = "处理过请求" if extraction.get("entryRequests") else "无请求处理记录"
                runs[label] += 1
            delay = (
                "期间没有调度记录"
                if not runs
                else "期间调度："
                + "、".join(f"{k} {v} 次" for k, v in runs.items())
                + "。缺少逐项排队历史，不能确定单条请求的延迟原因"
            )
        failure = None
        if r.auto_state == "failed":
            failure = re.sub(
                r"(?i)https?://\S+|\S+@\S+|(?:bearer|api[_-]?key|token|password)[:=\s]+\S+|sk-\S+",
                "[已隐藏]",
                detail,
            )[:200]
        results.append(
            {
                "created_at": stamp(r.created_at),
                "first_observed": stamp(at),
                "hours": round(delta, 2) if at else None,
                "delay": delay,
                "auto_detail": failure,
            }
        )
    return results


def diagnose(conn, now):
    audited, snapshots, created, last_created = extraction_audits(conn, now)
    queue, short = review(conn, now, audited, snapshots)
    return {
        "as_of": stamp(now),
        "window_start": stamp(now - WINDOW),
        "review": queue,
        "extraction": short,
        "discovery": discovery(conn, now, created, last_created),
        "entry_requests": requests(conn, now),
        "funnel": directory_funnel(conn, now),
        "visitors": visitors(conn, now),
    }


def cell(v):
    if v is None:
        return "未记录"
    return (
        str(v)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace("|", "&#124;")
        .replace("\n", " ")
        .replace("\r", " ")
    )


def markdown(data):
    q = data["review"]
    x = data["extraction"]
    d = data["discovery"]
    r = data["entry_requests"]
    lines = [
        "# 审核与型号发现诊断",
        f"统计时间为 {data['as_of']}，近 30 天从 {data['window_start']} 开始，均为 UTC。",
        "## 审核队列",
        f"当前 pending 共 {q['pending']} 条，其中无法匹配事实的有 {q['missing_key']} 条，未能确认信源的有 {q['unknown_source']} 条。",
        f"本批按最近一次结果包含抽取的自动化运行开始时间划分（{cell(q['batch_start'])}）。没有该时间时不推算积压。",
        "按实体、规范化谓词、值和有效期匹配，缺值时比较正文。历史批准和驳回必须早于候选创建。待审组保留最早一条，其余记重复。跨源指与此前批准或待审的同一事实信源不重叠，仅为疑似转述。各类可重叠，驳回另列。",
    ]
    for name, b in q["categories"].items():
        lines.append(f"### {name}（{cell(b['count'])}）")
        for e in b["examples"]:
            lines.append(
                f"- {cell(e['entity'])} · {cell(e['predicate'])} · 信源 {cell(', '.join(e['source_ids']) or None)} · {e['created_at']} · {cell(e['text'])}"
            )
    lines.extend(near_markdown(q["near_duplicates"]))
    lines.extend(
        [
            "## 抽取长度",
            f"最近 {len(x['samples'])} 条待审中，{x['ungrouped']} 条缺少可归组的信源或片段。按信源、可用的快照编号和首个非摘要证据片段归组。仅在样本内统计，字符数包含标点。多条共用一段仅提示复核。",
            "每段条数与段数 "
            + "，".join(f"{k} 条 × {n} 段" for k, n in x["groups_by_size"].items()),
            "|序号|候选字数|同段条数|",
            "|---|---|---|",
        ]
    )
    for s in x["samples"]:
        lines.append(f"|{s['index']}|{s['chars']}|{cell(s['same_excerpt_count'])}|")
    lines.append(f"### 疑似过度拆分（展示 {len(x['suspected_splits'])} 组）")
    for g in x["suspected_splits"]:
        lines.extend(
            [f"#### 信源 {cell(g['source_id'])} · {g['count']} 条", f"> {cell(g['excerpt'])}"]
        )
        for i in g["candidates"]:
            lines.append(f"- 第 {i['index']} 条（{i['chars']} 字） {cell(i['text'])}")
    lines.extend(
        [
            "## 最近 30 天的型号发现",
            "抓取按当前配置的目录入口运行次数统计。超限事件按快照延后记录统计。型号对账仅保留期内更新过的每项最新原因，不能还原逐轮扫描历史。",
            "新型号发现以 release 请求创建为线索，可能包含尚未核实的型号。最近时间查全部历史，目录与对账同属 directory，无法直接区分。自动建模另按抽取审计统计，缺记录不能推断没有新模型。",
            f"- 最近发现线索 {cell(d['latest_discovery'])}",
            f"- 最近目录或对账线索 {cell(d['latest_directory'])}",
            f"- 最近自动新建型号 {cell(d['latest_auto_creation'])}，期内自动新建 {d['auto_created']} 个",
            f"- 目录超限等待事件 {d['deferred_events']} 次",
        ]
    )
    for key, name in [
        ("directory_runs", "目录入口运行"),
        ("inventory_reasons", "型号对账原因"),
        ("release_leads", "新型号线索来源"),
    ]:
        lines.append(f"### {name}")
        lines.extend(f"- {k} {v}" for k, v in d[key].items())
    alerts = {a["row"]: a["step"] for a in r["suspected_stalls"]}
    lines.extend(
        [
            "## 最近 30 天创建的请求",
            f"共 {len(r['rows'])} 条。未结单且最近可见时间距今至少 24 小时的有 {len(alerts)} 条，标注推测的等待步骤。未读取处理说明，不能据此判定故障。",
            "|序号|kind|status|auto_state|target_id|创建|自动尝试|审核|疑似卡点|",
            "|---|---|---|---|---|---|---|---|---|",
        ]
    )
    for i, row in enumerate(r["rows"], 1):
        lines.append(f"|{i}|" + "|".join(cell(v) for v in row.values()) + f"|{alerts.get(i, '')}|")
    lines.extend(
        [
            "## 目录线索漏斗",
            "仅重放快照中保留的链接。按当前在途键和今日库状态估算每个入口，未读取访客原文，无法还原历史队列。",
        ]
    )
    for sid, counts in data["funnel"]["roots"].items():
        lines.append(
            f"- {sid} · "
            + " · ".join(f"{k} {cell(v)}" for k, v in counts.items() if k != "被筛掉的 slug")
        )
        for label, slugs in counts.get("被筛掉的 slug", {}).items():
            values = "、".join(cell(slug or "（空）") for slug in slugs) or "无"
            lines.append(f"  - 被筛掉的 slug · {label}（{len(slugs)}）：{values}")
    lines.append("### 未覆盖厂商（去重，地址来自厂商域名白名单内的现有来源，目录用途待核实）")
    for vendor, urls in data["funnel"]["vendor_candidates"].items():
        lines.append(f"- {cell(vendor)} · {cell('、'.join(urls) or '无已核实地址')}")
    lines.extend(
        [
            "## 访客请求处理",
            "按最早可见自动处理审计或单次尝试估算。旧记录缺失、跳过或重开时可能不等于真正首次处理。",
        ]
    )
    for r in data["visitors"]:
        lines.append(
            f"- 创建 {r['created_at']} · 首次可见处理 {cell(r['first_observed'])} · 间隔 {cell(r['hours'])} 小时 · {r['delay']} · {cell(r['auto_detail'])}"
        )
    return "\n\n".join(lines).replace("|\n\n|", "|\n|") + "\n"


def main():
    parser = argparse.ArgumentParser(description="只读审核和型号发现诊断")
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--cleanup-preview", action="store_true")
    args = parser.parse_args()
    target = args.output_dir
    if target.exists() or target.is_symlink():
        print("输出目录已存在，请指定新目录。", file=sys.stderr)
        return 1
    try:
        engine = readonly_engine()
        try:
            with engine.connect() as conn, conn.begin():
                if conn.dialect.name == "sqlite":
                    conn.exec_driver_sql("BEGIN")
                data = diagnose(conn, datetime.now(UTC))
                if args.cleanup_preview:
                    from sqlalchemy.orm import Session

                    from app.review_duplicates import cleanup

                    with Session(bind=conn, autoflush=False) as session:
                        preview = cleanup(session)
        finally:
            engine.dispose()
        payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
        report = markdown(data)
        target.mkdir(mode=0o700, parents=True, exist_ok=False)
        outputs = [("diagnosis.json", payload), ("diagnosis.md", report)]
        if args.cleanup_preview:
            outputs.append(
                ("cleanup-preview.json", json.dumps(preview, ensure_ascii=False, indent=2))
            )
        for name, content in outputs:
            with (target / name).open("x", encoding="utf-8") as out:
                out.write(content)
    except (
        SQLAlchemyError,
        OSError,
        ValueError,
        TypeError,
        LookupError,
        ImportError,
        RuntimeError,
    ) as error:
        print(
            f"诊断未完成（{type(error).__name__}），请核对地址、只读权限、表结构及新目录。",
            file=sys.stderr,
        )
        return 1
    print("已生成 diagnosis.json 和 diagnosis.md，请仅在本地查看。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
