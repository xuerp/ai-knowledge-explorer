"""Pure calculations for public snapshots and the closed A0 synthetic fixtures."""

import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from itertools import groupby
from urllib.parse import urlsplit

from app.claim_normalization import canonical_predicate, canonical_value

CUTOFF = datetime(2026, 12, 25, tzinfo=UTC)
CLASSES = {
    "price": "input-price output-price api-price pricing official-api-pricing pricing-changed-on",
    "feature": "capability capability-updated-on input-modality workflow-feature",
    "limit": "context context-window max-output-tokens context-output-limits input-output-limits",
    "access": "access deployment region licensed-under commercial-use product-entry workflow-qualification developer-api-availability",
    "lifecycle": "release released-on announced-on deprecated-on scheduled-for-retirement-on api-deprecation-announced api-shutdown-record named-snapshot-api-shutdown",
    "other": "",
}
LOOKUP = {p: category for category, keys in CLASSES.items() for p in keys.split()}


def require(ok, code):
    if not ok:
        raise ValueError(code)


def ratio(n, d):
    return {"numerator": n, "denominator": d, "value": round(n / d, 6) if d else None}


def dataset(kind, scope, counts, items, limitations, **rest):
    return dict(
        sourceKind=kind,
        scope=scope,
        status="complete",
        counts=counts,
        items=items,
        limitations=limitations,
        **rest,
    )


def unavailable(kind):
    keys = (
        ("reports", "tasks", "measurements")
        if kind == "owner-reports"
        else ("registered", "successRate", "paused", "attempts", "cost", "candidates", "pending")
    )
    return dataset(
        kind, kind, dict.fromkeys(keys), [], ["not-authorized"], reason="not-authorized"
    ) | {"status": "not-provided"}


def validate_snapshot(s):
    for seq in (
        s.claims,
        s.entities,
        s.evidence,
        s.graph.nodes,
        s.graph.edges,
        *s.timeline.values(),
    ):
        require(
            len({item.id for item in seq if item.id.strip()}) == len(seq), "duplicate-or-empty-id"
        )
    require(not (s.research_answers or s.review_candidates or s.sync_runs), "unexpected-records")


def sources(s):
    validate_snapshot(s)
    urls = defaultdict(list)
    evidence = {}
    for e in sorted(s.evidence, key=lambda e: e.id):
        url = e.url.partition("#")[0]
        host = urlsplit(url).hostname
        if host:
            urls[url].append(e.id)
        evidence[e.id] = {
            "id": e.id,
            "domain": host,
            "sourceType": e.type,
            "excerptKind": e.source_excerpt_kind,
            "references": [],
        }
    same = [
        {
            "group": sha256(key.encode()).hexdigest()[:20],
            "domain": urlsplit(key).hostname,
            "evidenceIds": ids,
        }
        for key, ids in sorted(urls.items())
        if len(ids) > 1
    ]
    consumers = []
    states = {}
    duplicates = dangling = 0
    for kind, rows in {
        "claims": [(c.entity_id, c) for c in s.claims],
        "edges": [(None, e) for e in s.graph.edges],
        "timeline": [(owner, t) for owner, items in sorted(s.timeline.items()) for t in items],
    }.items():
        counts = dict.fromkeys(("none", "all", "partial", "missing"), 0)
        for owner, row in rows:
            key = {"kind": kind, "id": row.id, "entityId": owner}
            ids = sorted(set(row.source_ids))
            missing = [i for i in ids if i not in evidence]
            repeated = len(row.source_ids) - len(ids)
            duplicates += repeated
            dangling += len(missing)
            state = (
                "none"
                if not ids
                else "all"
                if not missing
                else "missing"
                if len(missing) == len(ids)
                else "partial"
            )
            counts[state] += 1
            consumers.append(
                dict(**key, sourceIds=ids, missing=missing, duplicates=repeated, state=state)
            )
            for i in ids:
                if i in evidence:
                    evidence[i]["references"].append(key)
        require(sum(counts.values()) == len(rows), "consumer-balance")
        states[kind] = counts
    items = list(evidence.values())
    used = sum(bool(e["references"]) for e in items)
    other = sum(not e["references"] for e in items)
    require(used + other == len(s.evidence), "evidence-balance")
    return dataset(
        "catalog",
        "evidence",
        {
            "total": len(items),
            "referenced": used,
            "other": other,
            "duplicates": duplicates,
            "dangling": dangling,
            "sameAddress": len(same),
            "sourceTypes": Counter(x["sourceType"] for x in items),
            "excerptKinds": Counter(x["excerptKind"] for x in items),
        },
        items,
        ["claims-edges-timeline-only", "inspect-only", "no-fetch"],
        states=states,
        consumers=consumers,
        sameAddress=same,
    )


def facts(s, source):
    entities = {e.id for e in s.entities}
    links = {r["id"]: r for r in source["consumers"] if r["kind"] == "claims"}
    items = []
    unmapped = Counter()
    prices = Counter(dict.fromkeys(CLASSES["price"].split(), 0))
    issues = {k: [] for k in ("unknownEntity", "unassigned", "noPredicate")}
    exact = defaultdict(list)
    possible = defaultdict(list)
    for c in sorted(s.claims, key=lambda c: c.id):
        p = canonical_predicate(c.predicate)
        category = LOOKUP.get(p, "other")
        owner = c.entity_id
        if not owner:
            issues["unassigned"].append(c.id)
        elif owner not in entities:
            issues["unknownEntity"].append(c.id)
        if not p:
            issues["noPredicate"].append(c.id)
        if category == "price":
            prices[p] += 1
        if category == "other":
            unmapped[p or "(missing)"] += 1
        link = links[c.id]
        dates = {
            field: bool(getattr(c, field))
            for field in ("valid_from", "valid_to", "observed_at", "updated_at")
        }
        items.append(
            {
                "id": c.id,
                "entityId": owner,
                "confidence": c.confidence,
                "predicate": c.predicate,
                "canonical": p,
                "category": category,
                "dates": dates,
                "sourceIds": link["sourceIds"],
                "state": link["state"],
            }
        )
        # Canonical amounts alone can lose units. Keep the full value, wording and time range.
        raw = (c.object_or_value or "").strip()
        if owner in entities and p and raw:
            key = (
                owner,
                p,
                canonical_value(p, raw),
                raw,
                c.valid_from,
                c.valid_to,
                c.subject,
                c.text.zh,
                c.text.en,
                c.confidence,
            )
            certain = (
                c.subject
                and c.valid_from
                and c.valid_to
                and c.valid_from <= c.valid_to
                and c.confidence == "verified"
                and link["state"] == "all"
                and (
                    category != "price"
                    or (
                        p in {"input-price", "output-price"}
                        and re.fullmatch(
                            r"USD \d+(?:\.\d+)? per (?:million|thousand) tokens, (?:standard|pro)",
                            raw,
                        )
                    )
                )
            )
            (exact if certain else possible)[key].append(c.id)
    confirmed = [
        {"members": ids, "reason": "same-explicit-scope"} for ids in exact.values() if len(ids) > 1
    ]
    uncertain = [
        {"members": ids, "reason": "scope-or-proof-incomplete"}
        for ids in possible.values()
        if len(ids) > 1
    ]
    excess = sum(len(g["members"]) - 1 for g in confirmed)
    classes = {}
    for name in CLASSES:
        ids = [x["entityId"] for x in items if x["category"] == name]
        classes[name] = {
            "total": len(ids),
            "entities": len(set(ids) & entities),
            "unassigned": sum(not i for i in ids),
            "unknownEntity": sum(bool(i) and i not in entities for i in ids),
        }
    issues["withoutDirectFacts"] = sorted(entities - {x["entityId"] for x in items})
    n = len(s.claims)
    require(
        sum(r["total"] for r in classes.values()) == n
        and sum(prices.values()) == classes["price"]["total"],
        "class-balance",
    )
    retained = {c.id for c in s.claims} - {i for g in confirmed for i in g["members"][1:]}
    require(len(retained) == n - excess, "duplicate-balance")
    return dataset(
        "catalog",
        "claims",
        {
            "total": n,
            "strictTotal": len(retained),
            "redundant": excess,
            "compositeSpecs": sum(
                unmapped[k]
                for k in (
                    "official-specs",
                    "official-api-specification",
                    "official-model-specification",
                )
            ),
            "catalogSummaries": unmapped["catalog-review"],
            "noPredicate": len(issues["noPredicate"]),
        },
        items,
        ["explicit-predicates-only", "references-not-semantic-proof"],
        classes=classes,
        priceShare=ratio(sum(prices.values()), n),
        priceBreakdown=prices,
        issues=issues,
        unmapped=unmapped,
        confirmed=confirmed,
        possible=uncertain,
    )


def window(when, cutoff=CUTOFF):
    if not when:
        return "unknown"
    instant = datetime.fromisoformat(when)
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=UTC)
    delta = cutoff - instant
    if timedelta(0) < delta <= timedelta(days=30):
        return "recent"
    if timedelta(days=30) < delta <= timedelta(days=60):
        return "previous"
    return "outside"


def requests(metadata):
    segments = metadata.get("segments")
    if not segments:
        return metadata.get("requestCount")
    calls = [(s.get("providerCall") or {}).get("requestCount") for s in segments]
    return sum(calls) if None not in calls else None


def unique(records):
    index = {}
    for x in records:
        require(index.setdefault(x["id"], x) == x, "conflicting-id")
    return list(index.values())


def known_sum(rows, key):
    values = [x.get(key) for x in rows]
    return sum(values) if values and None not in values else None


def funnel(events, cutoff=CUTOFF):
    items = [x | {"window": window(x.get("time"), cutoff)} for x in unique(events)]
    selected = [x for x in items if x["window"] == "recent"]
    runs = [x for x in selected if x["kind"] in ("extraction.run", "extraction.failed")]
    feedback = [x for x in selected if x["kind"] == "feedback"]
    whole = [x for x in feedback if not x.get("truncated")]
    fields = ("created", "merged", "published", "rejected", "other")
    by_run = {r["id"]: r for r in runs}
    matched = set()
    for x in whole:
        require(x["total"] == sum(x[k] for k in fields), "feedback-balance")
        run = by_run.get(x.get("run"))
        if run and "candidateIds" in run and "candidateIds" in x:
            require(
                set(x["candidateIds"]) == set(run["candidateIds"])
                and x["created"] == len(set(x["candidateIds"])),
                "candidate-link",
            )
            matched.update(x["candidateIds"])
    reviews = [x for x in selected if x["kind"] == "review"]
    counts = dict(
        snapshots=len({r["snapshot"] for r in runs}),
        attempts=len(runs),
        failed=sum(x["kind"] == "extraction.failed" for x in runs),
        truncated=len(feedback) - len(whole),
        feedbackTotals={k: known_sum(whole, k) for k in fields},
        created=known_sum(whole, "created"),
        matchedCandidates=len(matched),
        pending=sum(x["state"] == "pending" for x in reviews),
        reviewStates=Counter(x["state"] for x in reviews),
        openingBacklog=sum(x["kind"] == "backlog" and x["window"] == "previous" for x in items),
        windows=Counter(x["window"] for x in items),
        paths=Counter(x["path"] for x in items if "path" in x),
        stages=Counter(x["stage"] for x in selected if "stage" in x),
        **{
            key: known_sum(runs, key)
            for key in ("requests", "reserved", "retries", "budget", "actualCost")
        },
    )
    return dataset(
        "synthetic",
        "funnel",
        counts,
        items,
        [
            "recent-runs-only",
            "feedback-not-added-to-runs",
            "incomplete-detail-excluded",
            "published-and-rejected-are-historical",
        ],
        expected={"snapshots": 1, "attempts": 2, "failed": 1, "created": 2},
    )


def report_lines(report):
    decision = report.get("decision", {})
    model = decision.get("modelLed") or {}
    for section in ("summary", "candidates", "tradeoffs", "gaps", "firstSteps"):
        lines = model.get(section, [])
        if section == "candidates":
            for candidate in lines:
                for point in candidate["points"]:
                    yield point, candidate["role"]
        else:
            for line in [lines] if isinstance(lines, dict) else lines:
                yield line, None
    for candidate in decision.get("candidates", []):
        for gap in candidate["gaps"]:
            yield gap, None
    for unknown in decision.get("guidance", {}).get("unknowns", []):
        yield unknown, None


def gaps(reports, annotations, mappings, requests, updates):
    """Only structured case codes are projected. Free text is never a grouping key."""
    reports = unique(reports)
    by_scope = defaultdict(list)
    unknown = []
    views = []
    buckets = Counter()
    linked = defaultdict(dict)
    for request in unique(requests):
        mapped = mappings.get(request["id"])
        if not mapped:
            buckets["possibleLinks"] += 1
            continue
        for key in mapped:
            linked[key][request["id"]] = request["state"]
    for report in reports:
        rid = report["id"]
        cited = set()
        by_position = {}
        positions = []
        for line, role in report_lines(report):
            position = line["position"]
            positions.append(position)
            cited.update(line.get("claimIds", []))
            if line.get("claimIds"):
                by_position[position] = sorted(set(line["claimIds"]))
            labels = annotations.get((rid, position), [])
            if "dimension" in line:
                if "scope" in line:
                    labels = [{"kind": "public", "scope": line["scope"], "hard": True}]
                elif line["id"] in mappings:
                    labels = [{"kind": "public", "scope": dict(k)} for k in mappings[line["id"]]]
                else:
                    buckets["possibleLinks"] += 1
                    continue
            if not labels:
                buckets["unclassified"] += 1
                continue
            for index, label in enumerate(labels):
                kind = label["kind"]
                buckets[kind] += 1
                if kind not in ("public", "citation"):
                    continue
                scope = label["scope"]
                if not all(
                    scope.get(k) not in (None, "", "unknown")
                    for k in (
                        "entity",
                        "attribute",
                        "dimension",
                        "channel",
                        "plan",
                        "region",
                        "unit",
                        "effective",
                    )
                ):
                    unknown.append(
                        {
                            "report": rid,
                            "position": position,
                            "premise": index,
                            "reason": "unknown-scope",
                        }
                    )
                    continue
                by_scope[tuple(sorted(scope.items()))].append(
                    {
                        "report": rid,
                        "position": position,
                        "premise": index,
                        "role": role,
                        "task": report["task"],
                        "when": report["time"],
                        "clicked": report["clicked"],
                        "polarity": label.get("polarity"),
                        "kind": kind,
                        "basis": "structured" if "scope" in line else "manual",
                        "critical": label.get("critical", False),
                        "hard": label.get("hard", False),
                    }
                )
        views.append(
            {
                "id": rid,
                "path": report["path"],
                "hasModel": bool(report.get("decision", {}).get("modelLed")),
                "task": report["task"],
                "clicked": report["clicked"],
                "original": report.get("original", "unknown"),
                "reopened": report["reopened"],
                "current": report["current"],
                "positions": positions,
                "claimIds": sorted(cited),
                "citationsByPosition": by_position,
                "savedOnly": sorted(set(report.get("saved", [])) - cited)
                if "saved" in report
                else None,
            }
        )
    items = []
    for key, mentions in by_scope.items():
        roles = defaultdict(set)
        for m in mentions:
            roles[m["role"]].add(m["report"])
        ids = {m["report"] for m in mentions}
        tasks = {m["task"] for m in mentions}
        request_states = linked[key]
        scope = dict(key)
        evidence = [u["result"] for u in updates if u["scope"] == scope]
        resolved = set(evidence) & {"yes", "no"}
        polarities = {m["polarity"] for m in mentions if m["polarity"]}
        conflict = len(resolved) > 1 or (not resolved and len(polarities) > 1)
        state = "conflict" if conflict else "resolved" if resolved else "open"
        priority = (
            1
            if any(m["critical"] for m in mentions)
            else 2
            if any(m["hard"] for m in mentions) and state != "resolved"
            else 3
            if roles["primary"] or request_states
            else 4
        )
        action = (
            "review-citation"
            if priority == 1
            else "compare-sources"
            if conflict
            else "recheck"
            if resolved
            else "follow-request"
            if request_states
            else "review-pending"
            if "pending" in evidence
            else "inspect-evidence"
        )
        items.append(
            {
                "scope": scope,
                "reports": len(ids),
                "tasks": None if None in tasks else len(tasks),
                "primary": len(roles["primary"]),
                "alternative": len(roles["alternative"]),
                "unchecked": len({m["report"] for m in mentions if m["clicked"] is False}),
                "requests": sorted(request_states),
                "requestStates": request_states,
                "mentions": mentions,
                "state": state,
                "polarityConflict": len(polarities) > 1,
                "evidence": evidence,
                "pending": "pending" in evidence,
                "inFlight": "open" in request_states.values(),
                "eligible": False if resolved == {"no"} else None,
                "recheck": "needed" if resolved else "waiting",
                "priority": priority,
                "latest": max(m["when"] for m in mentions),
                "action": action,
            }
        )
    ordered = []
    for _, group in groupby(
        sorted(items, key=lambda x: x["priority"]), key=lambda x: x["priority"]
    ):
        peers = list(group)
        metric = "tasks" if all(x["tasks"] is not None for x in peers) else "reports"
        for x in peers:
            x["rankBy"] = metric
        ordered.extend(
            sorted(
                peers,
                key=lambda x: (
                    -x[metric],
                    -int(x["latest"].replace("-", "")),
                    sorted(x["scope"].items()),
                ),
            )
        )
    task_ids = {x["task"] for x in reports}
    require(
        sum(len(x["mentions"]) for x in items) + len(unknown)
        == buckets["public"] + buckets["citation"],
        "premise-balance",
    )
    require(
        all(x["reports"] <= len(reports) and x["unchecked"] <= x["reports"] for x in items),
        "report-balance",
    )
    counts = dict(
        buckets,
        reports=len(reports),
        tasks=None if None in task_ids else len(task_ids),
        evaluable=sum(x["original"] != "unknown" and bool(x["positions"]) for x in views),
        problems=len(items),
        unknownScope=len(unknown),
        clicked=sum(r["clicked"] is True for r in reports),
        unknownClicks=sum(r["clicked"] is None for r in reports),
    )
    return dataset(
        "synthetic",
        "saved-results",
        counts,
        ordered,
        ["manual-labels", "no-private-input", "no-writeback", "not-production-impact"],
        unresolved=unknown,
        requestLinks=[
            {k: q[k] for k in ("id", "kind", "report", "state")} for q in unique(requests)
        ],
        views=views,
        paths=Counter(r["path"] for r in reports),
    )
