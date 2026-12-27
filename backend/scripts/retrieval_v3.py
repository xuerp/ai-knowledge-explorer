"""Local lexical evaluation for reviewed v3 rows. Drafts contribute only a count."""

import argparse
import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

from app.rag import grounded_retrieval_citations
from scripts import audit_source_quality as a0
from scripts import source_quality_cases as cases
from scripts.source_quality_metrics import ratio, require

ROOT = a0.ROOT / "docs/eval/v3"
K = 8
GAIN = {"core": 2, "auxiliary": 1, "irrelevant": 0, "wrong-match": 0}
STAGES = ("top8", "merged40", "fitted")
UNSUPPORTED = ("no-evidence", "needs-test", "needs-input", "conflicting")


def lexical(snapshot, questions, limit, *, broad=False):
    """Use only v2's returned IDs. Its internal, nonempty scoring denominators are discarded."""
    if not questions:
        return {}
    anchors = {c.entity_id: c.id for c in snapshot.claims}
    samples = []
    for q in questions:
        targets = q["targets"]
        anchor = next((anchors[k] for k in targets if k in anchors), snapshot.claims[0].id)
        samples.append(
            {
                "id": q["id"],
                "category": q["layer"],
                "query": q.get("broadQuery", q["query"]) if broad else q["query"],
                "expected_entity_ids": targets,
                "expected_claim_ids": [anchor],
            }
        )
    _, rows, dialect = cases.evaluator.evaluate(
        snapshot, samples, top_k=limit, database_url="sqlite://"
    )
    require(dialect == "sqlite" and len(rows) == len(questions), "lexical")
    return {r["id"]: r["retrievedClaimIds"] for r in rows}


def replay(snapshot, questions):
    initial = lexical(snapshot, questions, K)
    broad = lexical(snapshot, questions, 24, broad=True)
    usable = {e.id for e in snapshot.entities if cases.is_available_version(e)}
    pool = {x.claim.id: x for x in grounded_retrieval_citations(snapshot)}
    results = {}
    for q in questions:
        key = q["id"]
        merged = [
            pool[k]
            for k in dict.fromkeys(broad[key] + initial[key])
            if not pool[k].claim.entity_id or pool[k].claim.entity_id in usable
        ][:40]
        task = q.get("broadQuery", q["query"])
        fitted, _ = cases.model.fit_request(task, merged, snapshot, None, "zh")
        results[key] = {
            "top8": initial[key],
            "merged40": [x.claim.id for x in merged],
            "fitted": [x.claim.id for x in fitted],
        }
    return results


def check_groups(questions):
    groups = {}
    targets = {}
    seen = set()
    for q in questions:
        key = q["id"]
        require(key not in seen and q["reviewStatus"] in ("reviewed", "unreviewed"), "identity")
        seen.add(key)
        split = q["split"]
        require(split in ("tuning", "holdout") and q["group"] and q["targets"], "partition")
        require(groups.setdefault(q["group"], split) == split, "group-leak")
        for entity in q["targets"]:
            require(targets.setdefault(entity, split) == split, "target-leak")


def dcg(gains):
    return sum(g / math.log2(i + 2) for i, g in enumerate(gains[:K]))


def ranking(q, hits):
    labels = {x["id"]: x.get("label") for x in q["pool"]}
    require(
        len(labels) == len(q["pool"])
        and all(v in (*GAIN, None, "unjudged") for v in labels.values()),
        "labels",
    )
    returned = hits[:K]
    require(len(set(returned)) == len(returned), "duplicate-rank")
    order = [labels.get(k) for k in returned]
    unknown = [k for k in returned if labels.get(k) not in GAIN]
    row = {
        "id": q["id"],
        "returned": len(returned),
        "empty": K - len(returned),
        "wrongMatches": [k for k in returned if labels.get(k) == "wrong-match"],
        "unjudged": unknown,
        "unjudgedPool": sum(v not in GAIN for v in labels.values()),
    }
    ideal = dcg(sorted([GAIN[v] for v in labels.values() if v in GAIN], reverse=True))
    if q["layer"] == "no-evidence":
        require("core" not in labels.values(), "unexpected-core")
        return row | {"excluded": "no-evidence"}
    if unknown or row["unjudgedPool"]:
        return row | {"excluded": "incomplete"}
    if not ideal or "core" not in labels.values():
        return row | {"excluded": "no-core"}
    first = order.index("core") + 1 if "core" in order else None
    return row | {
        "hit1": int(first == 1),
        "mrr8": 1 / first if first else 0,
        "ndcg8": dcg([GAIN[v] for v in order]) / ideal,
    }


def critical(pairs):
    # A repeated condition must be satisfied on each paraphrase, never by pooling hits.
    checks = defaultdict(list)
    status = {}
    for q, stages in pairs:
        labels = {x["id"]: x.get("label") for x in q["pool"]}
        for c in q["conditions"]:
            key = (q["group"], c["target"], c["condition"])
            state = c["state"]
            require(
                state in ("supported", *UNSUPPORTED) and status.setdefault(key, state) == state,
                "condition-state",
            )
            if state != "supported":
                continue
            bundles = c["alternatives"]
            require(
                bundles and all(b and all(labels.get(k) == "core" for k in b) for b in bundles),
                "unverified-bundle",
            )
            checks[key].append(
                {stage: any(set(b) <= set(stages[stage]) for b in bundles) for stage in STAGES}
            )
    result = {"states": Counter(status.values())}
    for stage in STAGES:
        tasks = defaultdict(list)
        for key, rows in checks.items():
            tasks[key[0]].append(all(r[stage] for r in rows))
        result[stage] = {
            "conditions": ratio(sum(sum(v) for v in tasks.values()), len(checks)),
            "completeTasks": ratio(sum(all(v) for v in tasks.values()), len(tasks)),
        }
    return result


def score(questions, results):
    check_groups(questions)
    reviewed = [q for q in questions if q["reviewStatus"] == "reviewed"]
    summary = {"drafts": len(questions) - len(reviewed), "reviewed": len(reviewed)}
    if not reviewed:
        return summary
    rows = []
    separate = []
    pairs = []
    for q in reviewed:
        stages = results[q["id"]]
        row = ranking(q, stages["top8"])
        if row.get("excluded") == "no-evidence":
            separate.append(row)
        else:
            rows.append(row)
        if row.get("excluded") not in ("incomplete", "no-core"):
            pairs.append((q, stages))
    scored = [r for r in rows if "excluded" not in r]
    return summary | {
        "scored": len(scored),
        "excluded": Counter(r["excluded"] for r in rows if "excluded" in r),
        "ranking": {
            metric: sum(r[metric] for r in scored) / len(scored) if scored else None
            for metric in ("hit1", "mrr8", "ndcg8")
        },
        "critical": critical(pairs),
        "items": rows,
        "noEvidence": separate,
    }


def run(path):
    questions = [json.loads(line) for line in path.read_bytes().splitlines() if line.strip()]
    check_groups(questions)
    require(all(q["snapshotSha256"] == a0.REVIEWED["catalog"] for q in questions), "catalog")
    snapshot = a0.read_inputs()[0]
    reviewed = [q for q in questions if q["reviewStatus"] == "reviewed"]
    results = replay(snapshot, reviewed) if reviewed else {}
    return (
        json.dumps(score(questions, results), ensure_ascii=False, sort_keys=True, allow_nan=False)
        + "\n"
    ).encode()


def main():
    parser = argparse.ArgumentParser(allow_abbrev=False)
    parser.add_argument("--questions", default="pilot.draft.jsonl")
    args = parser.parse_args()
    if Path(args.questions).name != args.questions or not args.questions.endswith(".jsonl"):
        return 1
    path = ROOT / args.questions
    if path.is_symlink() or not path.is_file():
        return 1
    sys.stdout.buffer.write(run(path))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
