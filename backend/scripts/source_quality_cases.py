"""Closed synthetic data and isolated adapters to existing production functions."""

import importlib.util
import json
import sys
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx

from app import decision_model_led as model
from app.database import DocumentSnapshotRecord, SourceRecord
from app.decision_constraints import is_available_version
from app.extraction import ExtractionUnavailableError, StructuredExtractionService
from app.schemas import Claim, Entity, Evidence, ModelLedPayload, ResearchCitation
from scripts.source_quality_metrics import CUTOFF, dataset, facts, ratio, requests, require

ROOT = Path(__file__).resolve().parents[2]


def _load_evaluator():
    spec = importlib.util.spec_from_file_location("a0_lexical", ROOT / "scripts/eval_retrieval.py")
    module = importlib.util.module_from_spec(spec)
    original = sys.path[:]
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path[:] = original
    return module


evaluator = _load_evaluator()
MARKERS = (
    "匿名哨兵甲九",
    "私人任务勿导出",
    "private-a0-demo.pdf",
    "canary@example.invalid",
    "https://sample.invalid/?private=red",
    "内部备注禁止输出",
    "sk-demo-secret-a0",
)


def source_cases():
    cases = [["primary-failed", "backup-ok"], ["backup-ok"], None]
    items = []
    for log in cases:
        status = (
            "insufficient" if log is None else "failure" if "primary-failed" in log else "unchecked"
        )
        items.append({"success": True, "attempts": log, "primary": status})
    signals = []
    for code, cache, body in [
        (404, False, False),
        (410, False, False),
        (403, False, False),
        (429, False, False),
        (503, False, False),
        (304, True, False),
        (200, False, False),
        ("content", False, None),
    ]:
        if code in (404, 410):
            action = "review-url"
        elif code == 403:
            action = "review-access"
        elif code == 429:
            action = "respect-retry-after"
        elif isinstance(code, int) and 500 <= code < 600:
            action = "retry-backoff"
        elif code == 304 and cache:
            action = "use-cache"
        elif code == 200 and not body:
            action = "review-body"
        else:
            action = "inspect-record"
        signals.append({"code": str(code), "cache": cache, "validBody": body, "action": action})
    return dataset(
        "synthetic",
        "entry",
        {"runs": len(items), "signals": len(signals)},
        items,
        ["no-retirement-inference"],
        signals=signals,
    )


def events():
    stamp = "2026-12-20"
    base = {
        "snapshot": "S",
        "time": stamp,
        "path": "automatic",
        "reserved": 1,
        "budget": 5,
        "originalChars": 1200,
        "deltaChars": 800,
        "sentChars": 700,
    }
    rows = [
        dict(base, id="A", kind="extraction.failed", stage="failed", requests=2, retries=1),
        dict(
            base,
            id="B",
            kind="extraction.run",
            stage="returned",
            requests=1,
            retries=0,
            actualCost=0,
            candidateIds=["C1", "C2"],
        ),
        {
            "id": "F",
            "kind": "feedback",
            "run": "B",
            "time": stamp,
            "total": 6,
            "created": 2,
            "merged": 1,
            "published": 1,
            "rejected": 1,
            "other": 1,
            "candidateIds": ["C1", "C2"],
        },
        {"id": "G", "kind": "feedback", "time": stamp, "truncated": True, "total": 8},
        {"id": "C1", "kind": "review", "time": stamp, "state": "pending"},
        {"id": "C2", "kind": "review", "time": stamp, "state": "approved"},
        {"id": "C0", "kind": "backlog", "time": "2026-11-02", "state": "pending"},
        {
            "id": "U",
            "kind": "intake",
            "time": stamp,
            "path": "relation",
            "stage": "unchanged",
            "originalChars": 100,
            "deltaChars": 0,
            "sentChars": 0,
        },
        {
            "id": "V",
            "kind": "intake",
            "time": stamp,
            "path": "manual",
            "stage": "filtered",
            "originalChars": 100,
            "deltaChars": 10,
            "sentChars": 0,
        },
        {
            "id": "W",
            "kind": "request-audit",
            "time": stamp,
            "path": "request",
            "stage": "no-candidates",
            "originalChars": 100,
            "deltaChars": 10,
            "sentChars": 10,
        },
        {"id": "Z", "kind": "unlinked", "time": None, "path": "unknown", "stage": "unknown"},
    ]
    return [*rows, rows[1]]


def segment_case(name, count, limit, mode):
    # Each 59k block starts after the overlap of the preceding segment.
    facts = []
    blocks = []
    for i in range(count):
        group = []
        for j in range(5):
            subject = f"ExampleModel{chr(65 + i)}{chr(65 + j)}"
            value = f"{128 + j}K"
            group.append(
                {
                    "subject": subject,
                    "predicate": "context-window",
                    "objectOrValue": value,
                    "textZh": f"{subject} 上下文为 {value}。",
                    "textEn": f"{subject} has a {value} context window.",
                    "validFrom": None,
                    "validTo": None,
                }
            )
        facts.append(group)
        blocks.append(
            (" " * 1500 + "\n" + "\n".join(f["textEn"] for f in group) + "\n").ljust(59000)
        )
    source = SourceRecord(
        id="demo",
        url="https://fixture.invalid/spec",
        title="Spec",
        publisher="Demo",
        active=True,
        fetch_enabled=False,
        fetch_interval_minutes=240,
        created_at=CUTOFF,
    )
    snapshot = DocumentSnapshotRecord(
        id="segment",
        source_id=source.id,
        content_hash="demo",
        content_text="".join(blocks),
        observed_at=CUTOFF,
    )
    budgets = []
    clock = 0.0

    def answer(request):
        nonlocal clock
        body = json.loads(request.content)
        prompt = body["messages"][1]["content"]
        budget = int(prompt.split("Maximum facts: ")[1].splitlines()[0])
        schema = body["response_format"]["json_schema"]["schema"]["properties"]["facts"]
        require(budget == schema["maxItems"], "schema-budget")
        i = len(budgets)
        budgets.append(budget)
        selected = [] if mode == "empty-first" and not i else facts[i][:budget]
        require(all(x["textEn"] in prompt for x in selected), "wrong-segment")
        if mode == "quality":
            absent = selected[1] | {
                "subject": "AbsentModel",
                "objectOrValue": "999K",
                "textZh": "AbsentModel 上下文为 999K。",
                "textEn": "AbsentModel has a 999K context window.",
            }
            selected = [selected[0], selected[0], absent]
        if mode == "timeout":
            clock += 1000
        return httpx.Response(
            200, json={"choices": [{"message": {"content": json.dumps({"facts": selected})}}]}
        )

    service = StructuredExtractionService(
        "https://fixture.invalid/v1",
        "demo",
        "demo",
        document_timeout_seconds=400,
        transport=httpx.MockTransport(answer),
    )
    result = error = None
    with patch("app.extraction.perf_counter", lambda: clock):
        try:
            result = service.extract(source, snapshot, limit)
        except ExtractionUnavailableError as exc:
            error = str(exc).partition(":")[0]
            if error not in ("document_too_large", "document_coverage_incomplete"):
                raise
    meta = service.call_metadata()
    parts = meta["segments"]
    require(
        [p["candidateBudget"] for p in parts] == budgets
        and (requests(meta) if parts else 0) == len(budgets),
        "segment-receipts",
    )
    require(result is None or meta["coverageStatus"] == "full", "partial-result")
    calls = [p["providerCall"] for p in parts]
    observed = {
        "planned": meta["plannedSegments"],
        "completed": meta["completedSegments"],
        "budgets": budgets,
        "mockCalls": len(budgets),
        "error": error,
        "coverage": meta["coverageStatus"],
        "limit": meta["candidateLimit"],
        "limitReached": meta["candidateLimitReached"],
        "selectionLimited": meta["candidateSelectionLimited"],
        "duplicates": meta["duplicatesRemoved"],
        "anchorsRejected": sum(x["rejectedEvidenceAnchors"] for x in calls),
        "rawFacts": [x["rawFacts"] for x in calls],
        "returned": len(result) if result is not None else None,
    }
    return {
        "id": name,
        "segments": count,
        "mode": mode,
        "observed": observed,
        "risk": (
            "deadline"
            if mode == "timeout"
            else "document-size"
            if error == "document_too_large"
            else "quota"
            if error
            else "selection"
            if observed["selectionLimited"]
            else "none"
        ),
        "requirement": "full-or-no-batch",
    }


def matrix():
    setups = [(f"full{n}", n, 5, "fill") for n in (2, 3, 5)] + [
        ("limit6", 6, 5, "fill"),
        ("empty6", 6, 5, "empty-first"),
        ("limit2", 2, 1, "capacity"),
        ("deadline", 2, 5, "timeout"),
        ("large", 9, 5, "fill"),
        ("quality", 1, 4, "quality"),
    ]
    items = [segment_case(*args) for args in setups]
    # Prior observations are independent of the values measured above.
    baseline = {
        "full2": [2, 3],
        "full3": [1, 2, 2],
        "full5": [1] * 5,
        "limit6": [5],
        "empty6": [5, 1, 1, 1, 1, 1],
        "limit2": [1],
        "deadline": [2],
        "large": [],
        "quality": [4],
    }
    for item in items:
        item["priorBudgets"] = baseline[item["id"]]
        item["budgetChanged"] = item["priorBudgets"] != item["observed"]["budgets"]
    return dataset(
        "synthetic",
        "segments",
        {
            "scenarios": len(items),
            "externalCalls": 0,
            "mockCalls": sum(x["observed"]["mockCalls"] for x in items),
        },
        items,
        ["mock-transport", "effective-capacity-only", "no-scheduler"],
    )


def price_controls():
    claims = []
    variants = [
        ("standard", "million"),
        ("pro", "million"),
        ("standard", "thousand"),
        ("standard", "million"),
    ]
    for i, (plan, unit) in enumerate(variants):
        value = f"USD 5 per {unit} tokens, {plan}"
        claims.append(
            Claim(
                id=f"P{i}",
                entity_id="X",
                subject="X",
                predicate="input-price",
                text=localized(value),
                object_or_value=value,
                valid_from="2026-01-01",
                valid_to="2026-12-31",
                updated_at="2026-12-01",
                confidence="verified",
                source_ids=["fixture"],
            )
        )
    fixture = snapshot()
    fixture.claims = claims
    report = facts(
        fixture,
        {
            "consumers": [
                {"kind": "claims", "id": c.id, "state": "all", "sourceIds": c.source_ids}
                for c in claims
            ]
        },
    )
    rows = [
        {
            "id": c.id,
            "plan": plan,
            "unit": unit,
            "currency": "USD",
            "amount": 5,
            "direction": "input",
        }
        for c, (plan, unit) in zip(claims, variants, strict=True)
    ]
    return dataset(
        "synthetic",
        "price-controls",
        report["counts"],
        rows,
        ["equal-amount-only"],
        expectedGroups=[["P0", "P3"]],
        confirmed=report["confirmed"],
    )


def scope(attribute, **changes):
    return {
        "entity": "X-v1",
        "dimension": "capability",
        "attribute": attribute,
        "channel": "api",
        "plan": "basic",
        "region": "not-applicable",
        "unit": "not-applicable",
        "effective": "period-A",
    } | changes


def reports():
    # Text and labels stay separate. The same passage has two independent public premises.
    def line(pos, ids=()):
        return {"position": pos, "claimIds": list(ids), "text": MARKERS[1]}

    def record(rid, task, path, clicked, role=None, **overrides):
        decision = {}
        if role:
            decision["modelLed"] = {
                "summary": line("summary"),
                "candidates": [
                    {"entityId": "X-v1", "role": role, "points": [line("point", ["C"])]}
                ],
                "tradeoffs": [],
                "gaps": [],
                "firstSteps": [line("step")],
            }
        return {
            "id": rid,
            "task": task,
            "time": "2026-12-21",
            "path": path,
            "clicked": clicked,
            "decision": decision,
            "saved": ["C", "D"],
            "original": "visible",
            "reopened": "visible",
            "current": "unknown",
            "private": MARKERS,
        } | overrides

    a = record("R1", "T1", "model", True, "primary")
    b = record("R2", "T1", "model", False, "primary")
    c = record("R3", "T2", "model", False, "alternative")
    a["decision"]["modelLed"]["tradeoffs"] = [line("trade")]
    a["decision"]["modelLed"]["gaps"] = [line("limit")]
    a["decision"]["candidates"] = [
        {
            "entityId": "X-v1",
            "gaps": [
                {
                    "id": "rule",
                    "position": "rule",
                    "dimension": "capability",
                    "reason": "not-recorded",
                }
            ],
        }
    ]
    b["decision"]["modelLed"]["gaps"] = [line("mixed-unlabelled")]
    extra = record("R4", None, "rules", None)
    extra["decision"]["candidates"] = [
        {
            "entityId": "X-v1",
            "gaps": [
                {
                    "position": dim,
                    "dimension": dim,
                    "reason": "not-recorded",
                    "scope": scope(attr, dimension=dim),
                }
                for dim, attr in [("input-modalities", "video"), ("context", "limit")]
            ],
        }
    ]
    extra["decision"]["guidance"] = {"unknowns": [line("needs-input"), line("measurement")]}
    alt = record("R5", "T3", "fallback", None)
    variations = [
        {"channel": "web"},
        {"plan": "pro"},
        {"entity": "X-v2"},
        {"plan": "unknown"},
        {"plan": "unknown"},
    ]
    alt["decision"]["guidance"] = {
        "unknowns": [line(f"variant{i}") for i in range(len(variations))]
    }
    legacy = record(
        "R6", "T4", "legacy", None, original="invalid", reopened="hidden", current="supported"
    )
    legacy["decision"]["guidance"] = {"unknowns": [line("obsolete", ["C"])]}
    hidden = record("R7", None, "legacy", None, reopened="hidden", current="unknown")
    del hidden["original"], hidden["saved"]
    stamp = scope("timestamps")
    duration = scope("duration")
    context = scope("limit", dimension="context")
    video = scope("video", dimension="input-modalities")

    def premise(s, **fields):
        return dict(scope=s, kind="public", **fields)

    labels = {
        ("R1", "summary"): [premise(stamp)],
        ("R1", "point"): [
            premise(stamp),
            premise(video),
            {"kind": "advice"},
            {"kind": "inference"},
        ],
        ("R1", "limit"): [premise(duration, hard=True)],
        ("R1", "trade"): [{"kind": "inference"}],
        ("R2", "point"): [premise(stamp)],
        ("R3", "point"): [premise(stamp)],
        ("R4", "needs-input"): [{"kind": "userConditions"}],
        ("R4", "measurement"): [{"kind": "measurements"}],
        ("R6", "obsolete"): [{"kind": "citation", "scope": scope("archive"), "critical": True}],
    }
    for r in (a, b, c):
        labels[r["id"], "step"] = [{"kind": "advice"}]
    for i, v in enumerate(variations):
        labels["R5", f"variant{i}"] = [premise(scope("timestamps", **v))]
    alt["decision"]["guidance"]["unknowns"] += [line("yes"), line("no")]
    for value in ("yes", "no"):
        labels["R5", value] = [premise(context, polarity=value)]
    first = tuple(sorted(stamp.items()))
    return {
        "reports": [a, b, c, extra, alt, legacy, hidden],
        "annotations": labels,
        "mappings": {
            "rule": [first],
            "Q1": [first],
            "Q2": [first, tuple(sorted(duration.items()))],
        },
        "requests": [
            {"id": "Q1", "kind": "sentence", "report": "R1", "state": "closed"},
            {"id": "Q2", "kind": "supplement", "report": "R2", "state": "open"},
        ],
        "updates": [
            {"scope": stamp, "result": "yes"},
            {"scope": duration, "result": "pending"},
            {"scope": video, "result": "no"},
        ],
    }


def project(row):
    data = {
        k: row[k]
        for k in (
            "id",
            "category",
            "expectedClaimIds",
            "retrievedClaimIds",
            "claimRecallAtK",
            "precisionAtK",
            "entityRecallAtK",
            "passed",
        )
    }
    missing = [x for x in data["expectedClaimIds"] if x not in data["retrievedClaimIds"]]
    reason = row["diagnostics"].get("fallbackReason")
    allowed = {
        "entity-scope-incomplete",
        "candidate-scope-empty",
        "query-has-no-indexable-terms",
        "full-text-no-match",
        "no-lexical-evidence",
        None,
    }
    return data | {
        "missingClaimIds": missing,
        "diagnostics": {"fallbackReason": reason if reason in allowed else "other"},
    }


class ObservedLexicalRetriever(evaluator.LexicalRagRetriever):
    """Observe the returned owners, including derived graph and timeline citations."""

    def __init__(self):
        super().__init__()
        self.returned = []

    def search(self, *args, **kwargs):
        result = super().search(*args, **kwargs)
        self.returned.append([(x.claim.id, x.claim.entity_id) for x in result.citations])
        return result


def replay(snapshot, questions):
    retriever = ObservedLexicalRetriever()
    scores, results, dialect = evaluator.evaluate(
        snapshot, questions, top_k=8, database_url="sqlite://", retriever=retriever
    )
    items = [project(row) for row in results]
    require(
        dialect == "sqlite"
        and len(items) == len(questions)
        and Counter(r["id"] for r in items) == Counter(q["id"] for q in questions),
        "result-ids",
    )
    answers = {q["id"]: q for q in questions}
    for r, returned in zip(items, retriever.returned, strict=True):
        q = answers[r["id"]]
        n = len(r["expectedClaimIds"])
        hits = n - len(r["missingClaimIds"])
        require([k for k, _ in returned] == r["retrievedClaimIds"], "retrieval-order")
        retrieved = {owner for _, owner in returned if owner is not None}
        expanded = evaluator.LexicalRagRetriever.expand_entity_scope(snapshot.entities, retrieved)
        expected = set(q["expected_entity_ids"])
        entity_hits = len(expected & expanded)
        r["fractions"] = {
            "claimRecallAtK": ratio(hits, n),
            "precisionAtK": ratio(hits, 8),
            "entityRecallAtK": ratio(entity_hits, len(expected)),
        }
        require(
            r["expectedClaimIds"] == sorted(set(q["expected_claim_ids"]))
            and r["passed"] == (hits == n)
            and r["category"] == q["category"]
            and r["entityRecallAtK"] == round(entity_hits / len(expected), 4)
            and r["precisionAtK"] == round(hits / 8, 4)
            and r["claimRecallAtK"] == round(hits / n, 4),
            "row",
        )
    for category, summary in [("overall", scores["overall"]), *scores["categories"].items()]:
        rows = [r for r in items if category == "overall" or r["category"] == category]
        require(len(rows) == summary["samples"] and rows, "category-size")
        summary["meanInputs"] = {}
        for field, key in [
            ("recallAtK", "claimRecallAtK"),
            ("precisionAtK", "precisionAtK"),
            ("entityRecallAtK", "entityRecallAtK"),
            ("passRatio", "passed"),
        ]:
            require(summary[field] == round(sum(r[key] for r in rows) / len(rows), 4), "score")
            summary["meanInputs"][field] = {
                "numerator": round(sum(r[key] for r in rows), 4),
                "denominator": len(rows),
            }
        summary["failed"] = [r["id"] for r in rows if not r["passed"]]
        summary["fullHitShare"] = ratio(len(rows) - len(summary["failed"]), len(rows))
    failed = scores["overall"]["failed"]
    return dataset(
        "lexical-v2",
        "sqlite-top8",
        {"samples": len(items), "failed": len(failed)},
        items,
        ["entity-family-expanded", "not-historical", "no-generation"],
        failed=failed,
        metrics=scores,
    )


def localized(text):
    return {"zh": text, "en": text}


def snapshot():
    return SimpleNamespace(
        entities=[
            Entity(
                id=name,
                type="model",
                slug=name,
                name=localized(name),
                summary=localized("demo"),
                status="deprecated" if name == "old" else "active",
                tags=[],
                last_updated_at="2026-12-01",
            )
            for name in ("X", "Y", "old")
        ]
    )


def citation(key, entity, text):
    evidence = Evidence(
        id="E" + key,
        title=localized("Example"),
        url="https://demo.invalid",
        publisher="Demo",
        published_at="2026-12-01",
        collected_at="2026-12-01",
        type="official",
        source_excerpt=text,
        source_excerpt_kind="quote",
    )
    claim = Claim(
        id=key,
        entity_id=entity,
        text=localized(text),
        confidence="verified",
        source_ids=[evidence.id],
        updated_at="2026-12-01",
        subject=entity,
        predicate="capability",
    )
    return ResearchCitation(claim=claim, evidence=[evidence])


def stages():
    snap = snapshot()
    usable = {e.id for e in snap.entities if is_available_version(e)}
    out = []
    for expected, target, repeat, task_size, saved, actual in [
        ("missing", "absent", 1, 1, [], None),
        ("missed", "K48", 1, 1, [], None),
        ("outside-40", "K44", 1, 1, [], None),
        ("clipped", "K39", 400, 1, [], None),
        ("input-unknown", "K1", 1, 1, ["K1"], None),
        ("pruning-unknown", "K1", 1, 1, ["K1"], ["K1"]),
        ("oversize", "K1", 1, 70000, [], None),
    ]:
        pool = {f"K{i}": citation(f"K{i}", "X", "demo " * repeat) for i in range(50)}
        pool["retired"] = citation("retired", "old", "retired")
        initial = [f"K{i}" for i in range(20, 47)]
        expanded = ["retired", *[f"K{i}" for i in range(23)]]
        merged = list(
            dict.fromkeys(k for k in expanded[:24] + initial if pool[k].claim.entity_id in usable)
        )
        task = "x" * task_size
        final, catalog = model.fit_request(task, [pool[k] for k in merged[:40]], snap, {}, "en")
        size = model.request_size(task, final, catalog, {}, "en")
        fits = size <= model.ANALYSIS_INPUT_LIMIT
        fitted = [c.claim.id for c in final]
        applicable = [key for key in pool if key == target]
        if not applicable:
            reason = "missing"
        elif target not in merged:
            reason = "missed"
        elif target not in merged[:40]:
            reason = "outside-40"
        elif not fits:
            reason = "oversize"
        elif target not in fitted:
            reason = "clipped"
        elif actual is None:
            reason = "input-unknown"
        else:
            reason = "pruning-unknown"
        out.append(
            {
                "expected": expected,
                "observed": reason,
                "target": target,
                "applicable": applicable,
                "initial": initial,
                "expanded": expanded,
                "merged": merged,
                "fitted": fitted,
                "size": size,
                "fits": fits,
                "saved": saved,
                "actualInput": actual,
                "pruned": None,
                "sent": False,
            }
        )
    return out


def validation():
    snap = snapshot()
    point = "X supports timestamps on Basic."
    citations = [
        citation("ok", "X", point),
        citation("release", "Y", "Y launched."),
        citation("different", "X", "X supports audio on Basic."),
        citation("tier", "X", "X supports timestamps on Pro only."),
        citation("no", "X", "X does not support timestamps on Basic."),
        citation("other", "Y", "Y supports audio on Basic."),
    ]
    labels = [
        ("correct", True, ["ok"]),
        ("cross", False, ["release"]),
        ("feature", False, ["different"]),
        ("plan", False, ["tier"]),
        ("opposite", False, ["no"]),
        ("comparison", True, ["ok", "other"]),
    ]
    results = []
    for name, expected, ids in labels:
        statement = (
            point if len(ids) == 1 else "On Basic, X supports timestamps and Y supports audio."
        )
        line = {"textZh": statement, "textEn": statement, "basis": "verified", "claimIds": ids}
        payload = ModelLedPayload(
            understoodTaskZh="比较",
            understoodTaskEn="Compare",
            headlineZh="比较",
            headlineEn="Compare",
            summary={"textZh": "试用", "textEn": "Try", "basis": "model-knowledge"},
            candidates=[{"entityId": "X", "role": "primary", "points": [line]}],
        )
        analysis = model.validate_model_led(payload, citations, snap, None, "en")
        kept = any(
            p.basis == "verified" and p.claim_ids == ids
            for c in analysis.candidates
            if c.entity_id == "X"
            for p in c.points
        )
        reasons = [p.reason for p in analysis.pruned if p.section == "candidates"]
        results.append(
            {
                "id": name,
                "expected": expected,
                "claimIds": ids,
                "citedEntities": [c.claim.entity_id for c in citations if c.claim.id in ids],
                "candidate": "X",
                "kept": kept,
                "reasons": reasons,
                "difference": kept != expected,
                "action": "review-E0-E2" if kept != expected else "none",
            }
        )
    return results


def retrieval_cases():
    checks = validation()
    trace = stages()
    return dataset(
        "synthetic",
        "validator",
        {
            "mismatches": sum(r["difference"] for r in checks),
            "statements": len(checks),
            "stages": len(trace),
            "sent": 0,
        },
        checks,
        ["constructed-input", "no-model", "no-eligibility-inference"],
        stages=trace,
    )
