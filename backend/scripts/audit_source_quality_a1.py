"""Analyze only local A1 exports. No database or application settings."""

import json
import sys
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

from scripts import audit_source_quality as a0
from scripts import export_a1_minimal as ex
from scripts import source_quality_metrics as m

STAGES = ("入口故障", "原文已有但未抽取", "已有事实但未检索或被裁剪", "不可判定")
OPS, OWNER = ex.KINDS
PERIODS = ("previous", "recent")


def read_batch(raw, kind):
    m.require(not raw.startswith(("//", "\\\\")) and "://" not in raw, "local")
    root = Path(raw).absolute()
    for path in (root, *root.parents, root / "manifest.json", root / "export.json"):
        m.require(not path.is_symlink() and not path.is_junction(), "local")
    meta = json.loads((root / "manifest.json").read_bytes())
    payload = (root / "export.json").read_bytes()
    m.require(
        meta["kind"] == kind
        and meta["scriptHash"] == ex.script_hash()
        and meta["exportSha256"] == ex.digest(payload),
        "batch",
    )
    data = json.loads(payload)
    m.require(set(data) == (set(ex.OPS) if kind == OPS else {"reports"}), "kind")
    m.require(
        meta["counts"] == {k: len(v) if v is not None else None for k, v in data.items()}, "balance"
    )
    ex.check_private(ex.encode(data))
    return data, {
        k: meta[k]
        for k in (
            "kind",
            "start",
            "cutoff",
            "exportedAt",
            "coverage",
            "missing",
            "counts",
            "scriptHash",
            "exportSha256",
            "limitations",
        )
    }


def count(rows, key, value):
    if rows is None or any(x[key] is None for x in rows):
        return None
    return sum(x[key] == value for x in rows)


def share(rows, key, value):
    n = count(rows, key, value)
    return m.ratio(n, len(rows)) if n is not None else None


def select_window(rows, period, key="window"):
    if rows is None or any(r[key] == "unknown" for r in rows):
        return None
    return [r for r in rows if r[key] == period]


def distribution(rows):
    if rows is None:
        return None
    prices = [
        r
        for r in rows
        if r["predicate"] and m.canonical_predicate(r["predicate"]) in m.CLASSES["price"].split()
    ]
    return {
        "total": len(rows),
        "uniqueClaims": len({r["claimId"] for r in rows})
        if all(r["claimId"] for r in rows)
        else None,
        "price": len(prices) if all(r["predicate"] for r in rows) else None,
        "knownPriceClaims": len({r["claimId"] for r in prices if r["claimId"]}),
        "knownPriceEntities": len({r["entityId"] for r in prices if r["entityId"]}),
        "unknownPredicate": sum(not r["predicate"] for r in rows),
    }


def source_sheet(data):
    sources = data["sources"]
    runs = data["ingestion_runs"]
    by_id = defaultdict(list)
    for run in runs or []:
        if run["source_id"]:
            by_id[run["source_id"]].append(run)
    items = []
    source_ids = {s["id"] for s in sources or [] if s["id"]}
    for source in sources or []:
        linked = (
            by_id[source["id"]]
            if runs is not None and source["id"] and all(r["source_id"] for r in runs)
            else None
        )
        last = max(
            (
                r["finished_at"]
                for r in linked or []
                if r["status"] == "succeeded" and r["finished_at"]
            ),
            default=None,
        )
        if (
            source["auto_paused_at"]
            or source["active"] is False
            or source["fetch_enabled"] is False
        ):
            action = "人工维护"
        elif source["consecutive_failures"]:
            action = "重试"
        elif last:
            action = "保留"
        else:
            action = "不可判定"
        items.append(
            dict(
                **source,
                lastWindowSuccess=last,
                action=action,
                pagePurpose=None,
                attempts={
                    p: share(select_window(linked, p), "status", "succeeded") for p in PERIODS
                },
            )
        )
    return m.dataset(
        OPS,
        "entry",
        {
            "registered": len(items) if sources is not None else None,
            "publishers": len({r["publisher"] for r in items})
            if sources is not None and all(r["publisher"] for r in items)
            else None,
            "attempts": len(runs) if runs is not None else None,
            "successRate": share(runs, "status", "succeeded"),
            "orphanRuns": sum(r["source_id"] not in source_ids for r in runs)
            if sources is not None and runs is not None
            else None,
        },
        items,
        ["仅按登记键连接，无法分配到主备尝试。最近成功仅限窗口内，正文长度不能证明有效。"],
    )


def fact_sheet(data, cutoff):
    jobs = data["review_jobs"]
    events = [
        {"kind": "review", "id": r["id"], "time": r["created_at"], "state": r["status"]}
        for r in jobs or []
        if r["id"] and r["status"]
    ]
    reviews = m.funnel(events, cutoff)["counts"]
    windows = {}
    for period in PERIODS:
        runs, snaps, created, calls, cycles = (
            select_window(data[k], period)
            for k in (
                "ingestion_runs",
                "document_snapshots",
                "review_jobs",
                "model_calls",
                "automation_runs",
            )
        )
        decisions = (
            [r for r in jobs if r["reviewWindow"] == period]
            if jobs is not None
            and all(r["reviewWindow"] != "unknown" or r["status"] == "pending" for r in jobs)
            else None
        )
        known_ids = {s["id"] for s in snaps or [] if s["id"]}
        windows[period] = {
            "attempts": len(runs) if runs is not None else None,
            "successRate": share(runs, "status", "succeeded"),
            "snapshots": len(snaps) if snaps is not None else None,
            "runsWithLinkedSnapshot": sum(r["snapshot_id"] in known_ids for r in runs)
            if runs is not None and snaps is not None
            else None,
            "effectiveBody": None,
            "extractions": None,
            "candidates": distribution(created),
            "approved": count(decisions, "status", "approved"),
            "reviewed": len(decisions) if decisions is not None else None,
            "candidateStockStates": (
                reviews["reviewStates"]
                if period == "recent"
                else Counter(r["status"] for r in created)
            )
            if created is not None and all(r["id"] and r["status"] for r in created)
            else None,
            "approvedJobs": distribution([r for r in decisions if r["status"] == "approved"])
            if decisions is not None and all(r["status"] for r in decisions)
            else None,
            "reviewStates": Counter(r["status"] for r in decisions)
            if decisions is not None and all(r["status"] for r in decisions)
            else None,
            "callPurposes": Counter(r["purpose"] for r in calls)
            if calls is not None and all(r["purpose"] for r in calls)
            else None,
            "reserved": m.known_sum(calls or [], "reserved_units"),
            "charged": m.known_sum(calls or [], "charged_units"),
            "calls": len(calls) if calls is not None else None,
            "cycles": len(cycles) if cycles is not None else None,
        }
    stock = (
        [r for r in jobs if r["status"] == "approved"]
        if jobs is not None and all(r["status"] for r in jobs)
        else None
    )
    counts = {
        "windows": windows,
        "atExport": {
            "approvedJobs": distribution(stock),
            "pending": count(jobs, "status", "pending"),
            "publishedClaims": None,
            "visible": None,
            "priceOnlyPages": None,
            "mixedPages": None,
            "reportCitations": None,
        },
        "openingBacklog": None,
    }
    items = [dict(table=k, **r) for k in ex.EVENTS for r in data[k] or []]
    return m.dataset(
        OPS,
        "funnel",
        counts,
        items,
        [
            "创建和审核分别入窗。批准记录不保证仍发布。无法定位的阶段及金额未知，调用单位不折算为金额。"
        ],
    )


def attribution(conditions):
    """Only explicit historical proof may move a condition out of unknown."""
    groups = defaultdict(list)
    for c in conditions:
        groups[c["key"]].append(c)
    rows = {s: [] for s in STAGES}
    for members in groups.values():
        first = next(
            (s for s in STAGES if any(s in x.get("confirmed", ()) for x in members)), STAGES[-1]
        )
        rows[first].append(
            {
                "task": members[0]["task"],
                "hard": any(c["hard"] for c in members),
                "primary": any(c["primary"] for c in members),
            }
        )

    def tasks(items):
        keys = {r["task"] for r in items}
        return len(keys) if None not in keys else None

    return [
        dict(
            stage=s,
            conditions=len(items),
            tasks=tasks(items),
            **{
                k: {
                    "conditions": sum(r[k] for r in items),
                    "tasks": tasks([r for r in items if r[k]]),
                }
                for k in ("hard", "primary")
            },
        )
        for s, items in rows.items()
    ]


def reports_sheet(data, t):
    rows = data["reports"]
    if rows is None:
        return (
            m.dataset(OWNER, "saved-results", {"reports": None}, [], ["缺报告表或必要字段"]),
            m.dataset(OWNER, "historical", {"reports": None}, [], ["无可读记录"]),
            None,
        )
    records = []
    conditions = []
    cited = []
    unmapped = 0
    for r in m.unique(rows):
        original = r["original"]
        lines = original["lines"]
        facts = {c["claimId"]: c for c in original["citationFacts"]}
        for line in lines:
            for k in set(line["claimIds"]):
                cited.append(facts.get(k, {"claimId": k, "entityId": None, "predicate": None}))
        # A0 uses position and claimIds for actual citations, separately from the saved set.
        points = [{"position": x["position"], "claimIds": x["claimIds"]} for x in lines]
        decision = (
            {"modelLed": {"tradeoffs": points}}
            if original["model"]
            else {"guidance": {"unknowns": points}}
        )
        records.append(
            dict(r, window=m.window(r["time"], t), decision=decision, original=original["status"])
        )
        for line in lines:
            if "reason" not in line and "kind" not in line:
                continue
            entity = line["entityId"]
            dimension = line.get("dimension")
            # Guidance text has no stable condition code and can repeat a candidate gap.
            if not (entity and dimension):
                unmapped += 1
                continue
            key = (r["task"] or r["id"], entity, dimension)
            conditions.append(
                {
                    "key": key,
                    "task": r["task"],
                    "hard": line.get("required", False),
                    "primary": entity in (original["primary"], original["guidancePrimary"])
                    or any(
                        c["entityId"] == entity and c["role"] == "primary"
                        for c in original["modelRoles"]
                    ),
                }
            )
    base = m.gaps(records, {}, {}, [], [])
    raw = {r["id"]: r for r in rows}
    views = [v | {k: raw[v["id"]][k] for k in ("original", "trace", "time")} for v in base["views"]]
    for v in views:
        v["modelHidden"] = (
            v["original"]["model"]
            and v["reopened"]["status"] != "unavailable"
            and not v["reopened"]["model"]
        )
    counts = {k: base["counts"][k] for k in ("reports", "tasks", "evaluable", "unknownClicks")}
    counts.update(
        readable=sum(v["original"]["status"] == "available" for v in views),
        paths=base["paths"],
        windows=Counter(r["window"] for r in records),
        modelHidden=sum(v["modelHidden"] for v in views),
        reopenedUnevaluable=sum(
            v["reopened"]["status"] == "unavailable"
            or v["modelHidden"]
            or not v["reopened"]["lines"]
            for v in views
        ),
        originalUnevaluable=len(views) - counts["evaluable"],
        savedOnly=sum(len(v["savedOnly"]) for v in views),
        citedClaims=len({k for v in views for k in v["claimIds"]}),
        sentenceCitations=distribution(cited),
        unlinkedConditions=unmapped,
        reasons=Counter(
            line["reason"] for v in views for line in v["original"]["lines"] if line.get("reason")
        ),
        unknownKinds=Counter(
            line["kind"] for v in views for line in v["original"]["lines"] if line.get("kind")
        ),
        roles=Counter(c["role"] for v in views for c in v["original"]["modelRoles"] if c["role"]),
        byBasis=Counter(
            line["basis"] for v in views for line in v["original"]["lines"] if line["basis"]
        ),
    )
    losses = attribution(conditions)
    gaps = m.dataset(
        OWNER,
        "saved-results",
        counts,
        views,
        ["可评估指可定位逐句记录，不能据此确认语义。缺少任务关联时独立任务数未知。"],
        losses=losses,
    )
    retrieval = m.dataset(
        OWNER,
        "historical",
        {
            "reports": len(views),
            "top8": None,
            "merged40": None,
            "fitted": None,
            "traces": Counter(str(v["trace"]) for v in views),
        },
        [
            {
                "id": v["id"],
                "fingerprint": v["original"]["catalogFingerprint"],
                "citations": v["citationsByPosition"],
                "savedOnly": v["savedOnly"],
                "current": v["current"],
                "states": v["reopened"].get("citationStates"),
            }
            for v in views
        ],
        ["现行引用与当时排名分列。指纹、当前事实和 trace 存在性均不能复原检索或裁剪。"],
    )
    return gaps, retrieval, losses


def display(n):
    return "未知" if n is None else str(n)


def build(inputs):
    m.require(bool(inputs), "input")
    public, _, _, info = a0.read_inputs()
    catalog = m.sources(public)
    groups = {
        "sources.json": [catalog],
        "facts.json": [m.facts(public, catalog)],
        "gaps.json": [],
        "retrieval.json": [],
    }
    summary = ["# A1 授权范围审计", "", "仓库示例单列。两批匿名键互不关联，空缺不作零处理。", ""]
    meta = {}
    losses = None
    for kind, pair in (
        (OPS, ("sources.json", "facts.json")),
        (OWNER, ("gaps.json", "retrieval.json")),
    ):
        if kind not in inputs:
            a = b = m.unavailable(kind)
            summary.append(f"- {kind} 未提供")
        else:
            data, header = read_batch(str(inputs[kind]), kind)
            meta[kind] = header
            t = datetime.fromisoformat(header["cutoff"])
            summary.append(
                f"- {kind}  [{header['start']}, {header['cutoff']})，导出于 {header['exportedAt']}，缺项 {len(header['missing'])} 类"
            )
            if kind == OPS:
                a, b = source_sheet(data), fact_sheet(data, t)
                rate = a["counts"]["successRate"]
                summary.append(
                    f"- 登记 {display(a['counts']['registered'])}，抓取成功 {a0.display(rate) if rate else '未知'}"
                )
            else:
                a, b, losses = reports_sheet(data, t)
                c = a["counts"]
                summary.append(
                    f"- 报告 {display(c['reports'])}，独立任务 {display(c.get('tasks'))}，原始逐句可评估 {display(c.get('evaluable'))}，重开不可评估 {display(c.get('reopenedUnevaluable'))}"
                )
        groups[pair[0]].append(a)
        groups[pair[1]].append(b)
    summary.extend(
        [
            "",
            "## 损失归因",
            "",
            "|首次失效阶段|条件|独立任务|硬条件|硬条件任务|涉及首选|首选任务|",
            "|---|---:|---:|---:|---:|---:|---:|",
        ]
    )
    if losses is None:
        summary.append("|不可判定|暂无样本|—|—|—|—|—|")
    else:
        for r in losses:
            summary.append(
                "|"
                + "|".join(
                    map(
                        display,
                        (
                            r["stage"],
                            r["conditions"],
                            r["tasks"],
                            r["hard"]["conditions"],
                            r["hard"]["tasks"],
                            r["primary"]["conditions"],
                            r["primary"]["tasks"],
                        ),
                    )
                )
                + "|"
            )
    summary.extend(
        [
            "",
            "仅计有候选和维度码的缺口，无法关联的条件在 gaps.json 单列。涉及首选仅指首选候选存在该缺口。未保留历史阶段证据时主因不可判定，不作排序。",
            "",
        ]
    )
    files = {
        name: ex.encode({"schemaVersion": 1, "datasets": values}) for name, values in groups.items()
    }
    files["summary.md"] = "\n".join(summary)
    files["manifest.json"] = ex.encode(
        {
            "schemaVersion": 1,
            "inputs": meta,
            "catalog": info["inputs"]["catalog"],
            "itemCounts": {
                name: {g["scope"]: len(g["items"]) for g in values}
                for name, values in groups.items()
            },
            "outputs": a0.OUTPUTS,
            "complete": True,
        }
    )
    for text in files.values():
        ex.check_private(text)
    return files


def main(argv=None):
    try:
        parser = ex.Parser(allow_abbrev=False)
        parser.add_argument("--operations")
        parser.add_argument("--owner-reports")
        parser.add_argument("--output-dir", required=True)
        args = parser.parse_args(argv)
        out = a0.destination(args.output_dir)
        files = build({k: v for k, v in ((OPS, args.operations), (OWNER, args.owner_reports)) if v})
        a0.publish(out, files)
    except (ValueError, OSError, KeyError, TypeError, AttributeError, RuntimeError):
        print("A1 analysis unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
