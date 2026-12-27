"""Build the six deterministic, local-only A0 artifacts."""

import hashlib
import json
import os
import sys
from collections import Counter
from pathlib import Path

from httpx import HTTPError
from sqlalchemy.exc import SQLAlchemyError

from app.schemas import KnowledgeSnapshot
from scripts import source_quality_cases as cases
from scripts import source_quality_metrics as metrics
from scripts.source_quality_metrics import require

ROOT = cases.ROOT
OUTPUT_ROOT = ROOT / "artifacts"
PATHS = {
    "catalog": ROOT / "src/data/generated/snapshot.json",
    "snapshot": ROOT / "docs/eval/snapshots/public_snapshot_2026-11-07.json",
    "questions": ROOT / "docs/eval/retrieval_golden_set.v2.jsonl",
    "manifest": ROOT / "docs/eval/golden-v2-manifest.json",
}
# Review the public input before changing these trust anchors on a new baseline.
REVIEWED = {
    "catalog": "9fdd06e47202e4cf89a8e24f14ce66f65f5b1811934d15f85b57595cb377a083",
    "manifest": "61c5b4eba5ca2f12d05909c5fda25f85a611ff87b5dd65885585938a0e6f78b4",
}
GROUPS = {"entity": 30, "relation": 20, "timeline": 20, "comparison": 10, "holdout": 20}
OUTPUTS = (
    "summary.md",
    "sources.json",
    "facts.json",
    "gaps.json",
    "retrieval.json",
    "manifest.json",
)


def hashes():
    result = {}
    for key, path in PATHS.items():
        require(path.resolve() == path and path.is_file(), "input-location")
        data = path.read_bytes()
        if key in ("catalog", "manifest"):
            data = data.replace(b"\r\n", b"\n")
        result[key] = {
            "path": path.relative_to(ROOT).as_posix(),
            "sha256": hashlib.sha256(data).hexdigest(),
        }
    return result


def counts(s):
    return {field: len(getattr(s, field)) for field in ("entities", "claims", "evidence")}


def check_frozen(snapshot, questions, manifest, inputs):
    require(
        manifest["version"] == "2.0.0"
        and manifest["frozenBeforeRetrieval"] is True
        and manifest["samples"] == len(questions) == sum(GROUPS.values())
        and Counter(x["category"] for x in questions) == manifest["categories"] == GROUPS
        and len({q["id"] for q in questions if q["id"]}) == len(questions)
        and all(q["version"] == manifest["version"] for q in questions),
        "v2-categories",
    )
    require(
        manifest["snapshotCounts"] == counts(snapshot)
        and inputs["questions"]["sha256"] == manifest["goldenSetSha256"]
        and inputs["snapshot"]["sha256"] == manifest["snapshotSha256"],
        "frozen-input",
    )
    claims = {c.id: c for c in snapshot.claims}
    evidence = {x.id for x in snapshot.evidence}
    for sample in questions:
        for key in sample["expected_claim_ids"]:
            c = claims[key]
            require(
                c.confidence == "verified" and c.source_ids and set(c.source_ids) <= evidence,
                "unresolved-ground-truth",
            )


def read_inputs():
    inputs = hashes()
    for key, digest in REVIEWED.items():
        require(inputs[key]["sha256"] == digest, "unreviewed-input")
    manifest = json.loads(PATHS["manifest"].read_bytes())
    require(
        inputs["questions"]["sha256"] == manifest["goldenSetSha256"]
        and inputs["snapshot"]["sha256"] == manifest["snapshotSha256"],
        "hash",
    )
    public = KnowledgeSnapshot.model_validate_json(PATHS["catalog"].read_bytes())
    frozen, digest = cases.evaluator.load_snapshot(PATHS["snapshot"])
    version, questions = cases.evaluator.load_golden_set(PATHS["questions"])
    require(digest == manifest["snapshotSha256"] and version == manifest["version"], "version")
    for s in (public, frozen):
        metrics.validate_snapshot(s)
    check_frozen(frozen, questions, manifest, inputs)
    return (
        public,
        frozen,
        questions,
        {
            "inputs": inputs,
            "catalog": counts(public),
            "frozen": counts(frozen),
            "protocol": version,
            "samples": len(questions),
            "categories": GROUPS,
        },
    )


def display(share):
    if share["denominator"] == 0:
        return "暂无样本"
    return f"{share['numerator']}/{share['denominator']}（{share['value']:.2%}）"


def summary(sources, facts, segments, gaps, lexical, validator):
    s = sources["counts"]
    f = facts["counts"]
    scores = lexical["metrics"]["overall"]
    risks = [r["id"] for r in validator["items"] if r["difference"]]
    budget = [x for x in segments["items"] if x["risk"] == "quota"]
    stamp = next(x for x in gaps["items"] if x["scope"] == cases.scope("timestamps"))
    duration = next(x for x in gaps["items"] if x["scope"] == cases.scope("duration"))
    labels = {
        "correct": "正确引用",
        "cross": "跨实体",
        "feature": "同对象错功能",
        "plan": "套餐不符",
        "opposite": "肯否相反",
        "comparison": "双对象比较",
    }
    actions = "、".join(labels[key] for key in risks) if risks else "无"
    status = {"open": "仍待补证", "resolved": "已解决", "conflict": "存在冲突"}[duration["state"]]
    return f"""# A0 离线审计摘要

## 优先核查

合成引用校验共 {len(validator["items"])} 例，当前校验与预标关系有 {len(risks)} 处差异（{actions}）。
{"建议先在 E0 或 E2 复核候选与所引事实的对象、属性、套餐和肯否关系。" if risks else "本组合成样本未发现差异。"}合成校验无法推算线上误判率，也无法证明某项硬条件已被放行。

## 公开快照

- [证据与引用](sources.json) 共 {s["total"]} 条证据，直接事实、图谱关系或时间线共引用 {s["referenced"]} 条，其余 {s["other"]} 条。无法解析的关联 {s["dangling"]} 条。同址多证据 {s["sameAddress"]} 组，建议核对各自支持的事实。未检查其他引用，不据此删除记录。
- [直接事实](facts.json) 共 {f["total"]} 条，按显式谓词识别的价格占 {display(facts["priceShare"])}，含价格变动事件 {facts["priceBreakdown"]["pricing-changed-on"]} 条。严格去重后 {f["strictTotal"]} 条。该比例只描述已发布存量，不能确定价格占用多少抽取名额。

## 冻结题集的独立回放

[SQLite 词法检索](retrieval.json) 回放 {scores["samples"]} 题，全部命中 {display(scores["fullHitShare"])}，未全命中 {len(lexical["failed"])} 题。
逐题平均 Recall@8 为 {scores["recallAtK"]:.4f}，Precision@8 为 {scores["precisionAtK"]:.4f}，家族扩展后的 Entity Recall@8 为 {scores["entityRecallAtK"]:.4f}。
实际返回顺序与缺失 ID 见逐题清单。仅衡量冻结标注检索，不推断历史漏检或回答质量。

## 合成场景

- [分段及候选](facts.json) 中，{len(budget)} 个样本在全文完成前用尽名额。逐段预算、时限和是否返回整批请对照 segments 组。模拟请求 {segments["counts"]["mockCalls"]} 次，外部调用 {segments["counts"]["externalCalls"]} 次。
- [已保存结果与缺口](gaps.json) 中，时间戳问题涉及 {stamp["reports"]} 份报告、{stamp["tasks"]} 个任务，其中 {stamp["unchecked"]} 份未点击核验。补齐时间戳后，时长上限{status}。未标注片段 {gaps["counts"]["unclassified"]} 条，仅计数。
- [输入与校验](retrieval.json) 单列可构造的裁剪路径和逐句对照。没有真实发送，也没有更改请求或审核记录。

## 仍需 A1

真实报告和运行数据暂无授权样本。需另行授权后核对主备入口尝试、运行与候选关联、实际费用和审核去向，以及脱敏的报告位置、任务关联、分阶段事实 ID 和逐句处理原因。详见[输入、校验与限制](manifest.json)。
"""


def build():
    public, frozen, questions, info = read_inputs()
    sources = metrics.sources(public)
    facts = metrics.facts(public, sources)
    funnel = metrics.funnel(cases.events())
    segments = cases.matrix()
    gaps = metrics.gaps(**cases.reports())
    lexical = cases.replay(frozen, questions)
    validator = cases.retrieval_cases()
    sheets = {
        "sources.json": [sources, cases.source_cases()],
        "facts.json": [facts, funnel, segments, cases.price_controls()],
        "gaps.json": [gaps],
        "retrieval.json": [lexical, validator],
    }
    size = {}
    for name, groups in sheets.items():
        size[name] = {g["scope"]: len(g["items"]) for g in groups}
        for g in groups:
            require(g["status"] == "complete" and g["limitations"], "group")
        groups.append(
            metrics.unavailable(
                "operations" if name in ("sources.json", "facts.json") else "owner-reports"
            )
        )
    require(hashes() == info["inputs"], "changed-input")
    manifest = info | {
        "schemaVersion": 1,
        "ruleVersion": 1,
        "syntheticVersion": 1,
        "algorithm": "lexical",
        "dialect": "sqlite",
        "topK": 8,
        "cutoff": metrics.CUTOFF.isoformat(),
        "itemCounts": size,
        "outputs": OUTPUTS,
        "checks": {
            "inputs": True,
            "references": True,
            "classes": True,
            "strictDuplicates": True,
            "feedback": True,
            "segmentReceipts": True,
            "gapMentions": True,
            "lexicalRows": True,
            "unchanged": True,
        },
        "unavailable": {"operations": "not-authorized", "owner-reports": "not-authorized"},
        "complete": True,
    }
    documents = {k: {"schemaVersion": 1, "datasets": v} for k, v in sheets.items()}
    documents["manifest.json"] = manifest
    result = {
        k: json.dumps(v, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
        for k, v in documents.items()
    }
    result["summary.md"] = summary(sources, facts, segments, gaps, lexical, validator)
    for text in result.values():
        require(
            not any(marker in text for marker in cases.MARKERS) and "\r" not in text,
            "unsafe-output",
        )
    return result


def destination(raw):
    require(not any(marker in raw for marker in cases.MARKERS), "private-output-path")
    # Reject non-local or unrelated locations before touching the filesystem.
    require(not raw.startswith(("//", "\\\\")) and "://" not in raw, "local-only")
    out = Path(os.path.abspath(raw))
    require(out.is_relative_to(OUTPUT_ROOT) and out != OUTPUT_ROOT, "outside-artifacts")
    parent = OUTPUT_ROOT
    for part in (".", *out.parent.relative_to(OUTPUT_ROOT).parts):
        parent = parent / part
        require(
            not parent.is_symlink() and not parent.is_junction() and parent.is_dir(),
            "unsafe-parent",
        )
    require(not out.is_symlink() and not out.is_junction() and not out.exists(), "new-directory")
    return out


def publish(out, contents):
    # Claim the new directory exclusively. Publish the completion marker only after closing it.
    out.mkdir()
    for name in OUTPUTS:
        pending = out / (name + ".part")
        with pending.open("xb") as handle:
            handle.write(contents[name].encode("utf8"))
        pending.rename(out / name)


def main(argv=None):
    args = sys.argv[1:] if argv is None else argv
    if args in (["--help"], ["-h"]):
        print("python -B -m scripts.audit_source_quality --output-dir NEW_DIRECTORY")
        return 0
    stage = "output-dir"
    try:
        require(len(args) == 2 and args[0] == "--output-dir" and args[1].strip(), "arguments")
        out = destination(args[1])
        stage = "catalog/lexical-v2/synthetic"
        contents = build()
        stage = "publication"
        publish(out, contents)
    except (
        OSError,
        ValueError,
        LookupError,
        TypeError,
        RuntimeError,
        ArithmeticError,
        SQLAlchemyError,
        HTTPError,
        AssertionError,
    ) as exc:
        print(f"A0 {stage} {type(exc).__name__}，检查或发布未完成。", file=sys.stderr)
        return 1
    print(out / "summary.md")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
