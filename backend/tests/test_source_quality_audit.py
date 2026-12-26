"""A0 offline contract. Each test maps to a row of the execution SPEC."""

import json
import socket
from copy import deepcopy
from pathlib import Path

import httpx
import pytest
import sqlalchemy

from scripts import audit_source_quality as audit
from scripts import source_quality_cases as cases
from scripts import source_quality_metrics as metrics


@pytest.fixture(scope="module")
def inputs():
    return audit.read_inputs()


def test_t01_fixed_inputs_and_corruption(inputs):
    public, frozen, questions, info = inputs
    assert len(public.claims) and len(frozen.claims) and len(questions) == 100
    assert len(info["inputs"]) == 4
    bad = public.model_copy(update={"claims": [*public.claims, public.claims[0]]})
    with pytest.raises(ValueError):
        metrics.validate_snapshot(bad)
    manifest = json.loads(audit.PATHS["manifest"].read_bytes())
    for queries, changes in [
        (questions[:-1], {}),
        (questions, {"snapshotSha256": "invalid"}),
        (questions, {"version": "1"}),
        (questions, {"samples": 0}),
        ([questions[0], *questions[:-1]], {}),
    ]:
        with pytest.raises(ValueError):
            audit.check_frozen(frozen, queries, manifest | changes, info["inputs"])


def test_t02_evidence_links_and_fragments(inputs):
    source = inputs[0]
    ev = [
        source.evidence[0].model_copy(update={"id": str(i), "url": "https://host.test/" + url})
        for i, url in enumerate(["a?k=secret#1", "a?k=secret#2", "b", "a?k=other", "a"])
    ]
    claims = [
        source.claims[0].model_copy(update={"id": str(i), "source_ids": ids})
        for i, ids in enumerate([[], ["0", "0"], ["0", "? "], ["?"]])
    ]
    edge = source.graph.edges[0].model_copy(update={"source_ids": ["1"]})
    event = next(t for entries in source.timeline.values() for t in entries)
    timeline = event.model_copy(update={"source_ids": ["2"]})
    snap = source.model_copy(
        update={
            "claims": claims,
            "evidence": ev,
            "graph": source.graph.model_copy(update={"edges": [edge]}),
            "timeline": {"X": [timeline], "Y": [timeline]},
        }
    )
    result = metrics.sources(snap)
    assert result["counts"]["referenced"] == 3 and result["counts"]["other"] == 2
    assert result["states"]["claims"] == dict.fromkeys(("none", "all", "partial", "missing"), 1)
    assert result["counts"]["duplicates"] == 1
    assert result["counts"]["dangling"] == 2
    assert [r["evidenceIds"] for r in result["sameAddress"]] == [["0", "1"]]
    assert len(result["items"][2]["references"]) == 2
    assert "secret" not in json.dumps(result)


def test_t03_primary_and_http():
    runs = cases.source_cases()
    assert [x["primary"] for x in runs["items"]] == ["failure", "unchecked", "insufficient"]
    assert all(x["success"] for x in runs["items"])
    signals = {x["code"]: x["action"] for x in runs["signals"]}
    assert signals["content"] == "inspect-record" and signals["304"] == "use-cache"
    assert len({signals[k] for k in ("404", "403", "429", "503", "200")}) == 5
    assert signals["410"] == signals["404"]


def test_t04_classification_strict_and_possible(inputs):
    controls = cases.price_controls()
    assert [x["members"] for x in controls["confirmed"]] == controls["expectedGroups"]
    s = inputs[0]
    base = s.claims[0].model_copy(
        update={
            "entity_id": s.entities[0].id,
            "predicate": "api_input_price",
            "subject": "X",
            "object_or_value": "USD 5 per million tokens, standard",
            "valid_from": "2026-01-01",
            "valid_to": "2027-01-01",
            "confidence": "verified",
        }
    )
    variants = [
        {},
        {},
        {"predicate": "output-price"},
        {"object_or_value": "USD 5 per million tokens, pro"},
        {"object_or_value": "USD 5 per thousand tokens, standard"},
        {"valid_from": "2025-01-01"},
        {"predicate": None},
        {"entity_id": None},
        {"entity_id": "unknown"},
        {"valid_from": None},
        {"valid_from": None},
        {"predicate": "api_price"},
    ]
    claims = [base.model_copy(update={"id": str(i), **v}) for i, v in enumerate(variants)]
    snap = s.model_copy(update={"claims": claims})
    f = metrics.facts(snap, metrics.sources(snap))
    assert f["counts"]["strictTotal"] == len(claims) - 1
    assert f["confirmed"][0]["members"] == ["0", "1"] and f["possible"]
    assert (
        f["priceShare"]["numerator"] == len(claims) - 1 and f["priceBreakdown"]["output-price"] == 1
    )
    assert f["issues"]["unassigned"] == ["7"] and f["issues"]["unknownEntity"] == ["8"]
    assert f["issues"]["noPredicate"] == ["6"]
    assert sum(v["total"] for v in f["classes"].values()) == len(claims)


def test_t05_windows_feedback_and_receipts():
    assert [
        metrics.window(d) for d in (None, "2026-10-25", "2026-10-26", "2026-11-25", "2026-12-25")
    ] == ["unknown", "outside", "previous", "recent", "outside"]
    data = cases.events()
    r = metrics.funnel(data + data)
    assert r["counts"]["matchedCandidates"] == 2
    assert tuple(r["counts"][k] for k in ("snapshots", "attempts", "failed", "created")) == (
        1,
        2,
        1,
        2,
    )
    assert r["counts"]["actualCost"] is None and r["counts"]["pending"] == 1
    assert r["counts"]["truncated"] == 1 and r["counts"]["openingBacklog"] == 1
    assert r["counts"]["requests"] == 3 and r["counts"]["retries"] == 1
    row = next(x for x in data if x["kind"] == "feedback" and not x.get("truncated"))
    row["total"] += 1
    with pytest.raises(ValueError):
        metrics.funnel(data)
    assert (
        metrics.requests({"requestCount": 2, "segments": [{"providerCall": {"requestCount": 2}}]})
        == 2
    )
    assert metrics.requests({"segments": [{}]}) is None


def test_t06_real_segment_matrix():
    results = cases.matrix()
    by_id = {r["id"]: r for r in results["items"]}
    for name, budgets in [("full2", [2, 3]), ("full3", [1, 2, 2]), ("full5", [1] * 5)]:
        r = by_id[name]["observed"]
        assert r["budgets"] == budgets and r["returned"] == 5 and r["completed"] == len(budgets)
        assert r["anchorsRejected"] == r["duplicates"] == 0 and r["mockCalls"] == len(budgets)
    for name in ["limit6", "limit2", "deadline"]:
        r = by_id[name]["observed"]
        if name != "deadline" and r["coverage"] == "full":
            assert r["completed"] == r["planned"] and r["returned"] <= r["limit"]
            continue
        assert r["error"] == "document_coverage_incomplete" and r["returned"] is None
        assert r["completed"] == 1 and r["coverage"] == "partial"
    if by_id["limit6"]["observed"]["coverage"] == "partial":
        assert by_id["limit6"]["observed"]["budgets"] == [5]
    probe = by_id["quality"]["observed"]
    assert (
        probe["mockCalls"]
        == probe["duplicates"]
        == probe["anchorsRejected"]
        == probe["returned"]
        == 1
    )
    assert by_id["empty6"]["observed"]["completed"] == 6
    assert by_id["deadline"]["observed"]["limitReached"] is False
    assert by_id["large"]["observed"]["mockCalls"] == 0
    assert by_id["large"]["observed"]["error"] == "document_too_large"


def main_gap(gaps, prop="timestamps"):
    return next(x for x in gaps["items"] if x["scope"] == cases.scope(prop))


def test_t07_independent_reports_scope_and_requests():
    data = cases.reports()
    before = deepcopy(data)
    g = metrics.gaps(**data)
    stamp = main_gap(g)
    assert (stamp["reports"], stamp["tasks"], stamp["primary"], stamp["alternative"]) == (
        3,
        2,
        2,
        1,
    )
    assert stamp["unchecked"] == 2 and len(stamp["requests"]) == 2 and stamp["state"] == "resolved"
    assert all(x["basis"] == "manual" for x in stamp["mentions"])
    assert any(x["position"] == "rule" for x in stamp["mentions"])
    duration = main_gap(g, "duration")
    assert duration["state"] == "open" and set(duration["requests"]) < set(stamp["requests"])
    assert len([x for x in g["items"] if x["scope"]["attribute"] == "timestamps"]) == 4
    assert len(g["unresolved"]) == 2 and data == before
    assert metrics.gaps(**(data | {"reports": data["reports"] * 2})) == g
    reduced = metrics.gaps(
        **(
            data
            | {"mappings": {}, "updates": [{"scope": cases.scope("input-price"), "result": "yes"}]}
        )
    )
    assert not main_gap(reduced)["requests"] and main_gap(reduced)["state"] == "open"
    assert reduced["counts"]["possibleLinks"] > 0


def test_t08_views_conflict_and_privacy():
    g = metrics.gaps(**cases.reports())
    assert (
        g["counts"]["unclassified"]
        and g["counts"]["measurements"]
        and g["counts"]["userConditions"]
    )
    assert {"rules", "model", "fallback", "legacy"} <= set(g["paths"])
    assert any(
        r["original"] == "invalid" and r["reopened"] == "hidden" and r["current"] == "supported"
        for r in g["views"]
    )
    assert any(r["original"] == "unknown" for r in g["views"])
    assert any(x["state"] == "conflict" and x["tasks"] is None for x in g["items"])
    assert any(x["state"] == "resolved" and x["eligible"] is False for x in g["items"])
    assert g["items"][0]["priority"] == 1 and any(
        x["scope"]["dimension"] == "context" for x in g["items"]
    )
    assert any(x["savedOnly"] for x in g["views"])
    assert any(x["hasModel"] and not x["clicked"] and x["citationsByPosition"] for x in g["views"])
    assert any(x["basis"] == "structured" for gap in g["items"] for x in gap["mentions"])
    assert {x["rankBy"] for x in g["items"] if x["priority"] == 2} == {"reports"}
    assert metrics.unavailable("owner-reports")["counts"]["reports"] is None
    assert metrics.ratio(0, 0)["value"] is None


def test_t09_replay_projection(inputs):
    _, frozen, questions, _ = inputs
    group = cases.replay(frozen, questions)
    assert len(group["items"]) == 100 and group["counts"]["samples"] == 100
    assert set(group["failed"]) == {x["id"] for x in group["items"] if x["missingClaimIds"]}
    assert sum(x["samples"] for x in group["metrics"]["categories"].values()) == 100
    row = group["items"][0] | {"diagnostics": {"elapsedMs": 1, "private": "secret"}}
    row["retrievedClaimIds"] = ["z", "a"]
    first = cases.project(row)
    row["diagnostics"]["elapsedMs"] = 1000
    assert first == cases.project(row) and first["retrievedClaimIds"] == ["z", "a"]
    assert "secret" not in json.dumps(first) and "elapsedMs" not in json.dumps(group)


def test_t10_stage_boundaries():
    rows = {r["observed"]: r for r in cases.stages()}
    assert {
        "missing",
        "missed",
        "outside-40",
        "clipped",
        "input-unknown",
        "pruning-unknown",
        "oversize",
    } <= rows.keys()
    for r in rows.values():
        assert len(r["merged"]) == len(set(r["merged"])) and len(r["expanded"]) <= 24
        assert not r["sent"] and r["expected"] == r["observed"]
    cut = rows["clipped"]
    assert cut["target"] in cut["merged"][:40] and cut["target"] not in cut["fitted"]
    assert len(set(cut["expanded"]) & set(cut["initial"])) > 0
    assert not rows["oversize"]["fits"] and rows["input-unknown"]["actualInput"] is None


def test_t11_real_validation(monkeypatch):
    from app import decision_model_led as model

    original = model.point_problem
    checked = []

    def track(point, citations):
        if point.basis == "verified":
            assert point.claim_ids and all(citations[c].evidence for c in point.claim_ids)
            checked.append((point.text_en, point.claim_ids))
        return original(point, citations)

    monkeypatch.setattr(model, "point_problem", track)
    rows = {r["id"]: r for r in cases.validation()}
    assert set(rows) == {"correct", "cross", "feature", "plan", "opposite", "comparison"}
    assert any(t == u and a != b for t, a in checked for u, b in checked)
    for key, r in rows.items():
        assert r["expected"] == (key in ("correct", "comparison"))
        assert r["difference"] == (r["expected"] != r["kept"])
        assert not set(r["reasons"]) & {
            "unknown-entity",
            "unknown-claim",
            "value-absent-from-claims",
            "claim-without-evidence",
            "verified-without-citation",
        }
        if r["expected"]:
            assert r["kept"]
        else:
            assert r["kept"] or r["reasons"]


def test_t12_safe_failures(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(audit, "OUTPUT_ROOT", tmp_path)
    assert audit.main(["--output-dir", str(tmp_path.parent / "invalid")]) != 0
    assert audit.main(["--output-dir", "//demo.invalid/shared"]) != 0
    for mark in cases.MARKERS:
        assert audit.main(["--url", mark]) != 0
        assert audit.main(["--output-dir", str(tmp_path / mark)]) != 0

    def fail():
        raise ValueError(" ".join(cases.MARKERS))

    monkeypatch.setattr(audit, "read_inputs", fail)
    target = tmp_path / "failed"
    assert audit.main(["--output-dir", str(target)]) != 0
    captured = capsys.readouterr()
    assert not (target / "manifest.json").exists() and captured.err
    assert all(mark not in captured.out + captured.err for mark in cases.MARKERS)


def test_t13_no_external_access(tmp_path, monkeypatch, capsys):
    from fastapi import FastAPI
    from sqlalchemy.engine import make_url

    from app import generation_runtime, rag

    monkeypatch.setattr(audit, "OUTPUT_ROOT", tmp_path)
    attempts = []
    db = []

    def refuse(*a, **kw):
        attempts.append(True)
        raise AssertionError("forbidden operation")

    for obj, name in [
        (socket, "getaddrinfo"),
        (socket, "create_connection"),
        (socket.socket, "connect"),
        (socket.socket, "connect_ex"),
        (httpx.HTTPTransport, "handle_request"),
        (FastAPI, "__init__"),
        (generation_runtime.BudgetedAnswerGenerator, "invoke"),
        (rag.HybridRagRetriever, "search"),
        (rag.SqlAlchemyVectorClaimIndex, "__init__"),
    ]:
        monkeypatch.setattr(obj, name, refuse)
    create = sqlalchemy.create_engine

    def engine(url, *args, **kwargs):
        db.append(str(url))
        if make_url(url) != make_url("sqlite://") or args or kwargs:
            refuse()
        return create(url)

    monkeypatch.setattr(sqlalchemy, "create_engine", engine)
    monkeypatch.setattr(cases.evaluator, "create_engine", engine)
    before = audit.hashes()
    target = tmp_path / "audit"
    assert audit.main(["--output-dir", str(target)]) == 0
    assert db == ["sqlite://"] and not attempts and before == audit.hashes()
    captured = capsys.readouterr()
    text = (
        captured.out
        + captured.err
        + "".join(p.read_text(encoding="utf8") for p in target.iterdir())
    )
    assert all(mark not in text for mark in cases.MARKERS)
    assert "elapsedMs" not in text and "https://" not in text
    assert str(Path.cwd()) not in text.replace(captured.out, "")


def test_t14_publication(tmp_path, monkeypatch):
    monkeypatch.setattr(audit, "OUTPUT_ROOT", tmp_path)
    one, two, bad = (tmp_path / name for name in ("one", "two", "bad"))
    for out in (one, two):
        assert audit.main(["--output-dir", str(out)]) == 0

    def files(folder):
        return {p.name: p.read_bytes() for p in folder.iterdir()}

    original = files(one)
    assert original == files(two) and len(original) == 6
    assert all(b"\r" not in value for value in original.values())
    assert audit.main(["--output-dir", str(one)]) != 0 and files(one) == original
    assert "暂无样本" in audit.display(metrics.ratio(0, 0))
    assert json.loads(original["manifest.json"])["complete"]
    rename = Path.rename

    def broken(self, target):
        if self.name == "manifest.json.part":
            raise OSError
        return rename(self, target)

    monkeypatch.setattr(Path, "rename", broken)
    assert audit.main(["--output-dir", str(bad)]) != 0 and not (bad / "manifest.json").exists()
    assert (bad / "facts.json").is_file()
