"""Frozen-file integrity, hand-worked scoring and isolated lexical replay."""

import hashlib
import json
import math
import socket
from collections import Counter

import httpx
import pytest
import sqlalchemy

from app import generation_runtime, rag
from scripts import retrieval_v3 as v


def pilot():
    return [json.loads(x) for x in (v.ROOT / "pilot.draft.jsonl").read_bytes().splitlines()]


def test_v3_t01_drift_and_candidate_pool():
    catalog, frozen, questions, info = v.a0.read_inputs()
    assert (
        info["inputs"]["questions"]["sha256"]
        == "fe2ac8b8acaa3c51ab8b68af5e969d03047d19d649536a35be3860b56c302ff0"
    )
    old = {x.id: x.text for x in frozen.claims}
    current = {x.id: x.text for x in catalog.claims}
    expected = {k for q in questions for k in q["expected_claim_ids"]}
    missing = expected - current.keys()
    changed = {k for k in expected & current.keys() if old[k] != current[k]}
    assert (len(expected), len(missing), len(changed)) == (77, 13, 1)
    affected = {q["id"] for q in questions if set(q["expected_claim_ids"]) & (changed | missing)}
    drift = json.loads((v.ROOT / "drift_v2.json").read_bytes())
    assert (
        drift["inputs"] == info["inputs"]
        and set(drift["missing"]) == missing
        and set(drift["changed"]) == changed
    )
    failed = set(v.cases.replay(frozen, questions)["failed"])
    assert len(affected) == 14 and len(failed) == 2 and set(drift["failed"]) == failed
    assert {r["id"] for r in drift["rows"] if r["basis"]} == affected | failed
    rows = pilot()
    assert Counter(q["layer"] for q in rows) == {
        "entity": 7,
        "relation": 6,
        "timeline": 7,
        "comparison": 7,
        "decision": 7,
        "no-evidence": 6,
    }
    lexical = v.lexical(catalog, rows, 20)
    facts = [c.claim for c in rag.grounded_retrieval_citations(catalog)]
    for q in rows:
        assert (
            q["reviewStatus"] == "unreviewed"
            and q["snapshotSha256"] == info["inputs"]["catalog"]["sha256"]
        )
        pool = {x["id"]: x["draftLabel"] for x in q["pool"] if "label" not in x}
        assert len(pool) == len(q["pool"]) and set(pool.values()) <= v.GAIN.keys()
        active = {
            c.id
            for c in facts
            if c.entity_id in q["targets"]
            and (not c.valid_from or c.valid_from <= q["asOf"])
            and (not c.valid_to or c.valid_to > q["asOf"])
        }
        assert set(pool) == active | set(lexical[q["id"]])
        for cond in q["conditions"]:
            assert all(pool[k] == "core" for bundle in cond["alternatives"] for k in bundle)
    assert v.a0.hashes() == info["inputs"]


def example(key, labels=("auxiliary", "core", "wrong-match", "core")):
    return {
        "id": key,
        "group": key,
        "targets": ["target"],
        "layer": "decision",
        "conditions": [],
        "reviewStatus": "reviewed",
        "split": "tuning",
        "pool": [{"id": str(i), "label": label} for i, label in enumerate(labels)],
    }


def stages(*hits):
    return {stage: list(hits) for stage in v.STAGES}


def test_v3_t02_hand_calculation_and_condition_sets():
    a, b, c, d, e, f = [example(k) for k in "abcdef"]
    a["conditions"] = [
        {
            "target": "target",
            "condition": "price",
            "state": "supported",
            "alternatives": [["1", "3"], ["3"]],
        },
        {
            "target": "target",
            "condition": "scope",
            "state": "supported",
            "alternatives": [["1", "3"]],
        },
    ]
    c = example("c", ["wrong-match", "irrelevant"])
    c["layer"] = "no-evidence"
    c["conditions"] = [{"target": "target", "condition": "x", "state": "no-evidence"}]
    f = example("f", ["irrelevant"])
    replay = {
        "a": {"top8": ["0", "1", "2"], "merged40": ["1", "3"], "fitted": ["3"]},
        "b": stages("1"),
        "c": stages("0"),
        "d": stages("9"),
        "e": stages(),
        "f": stages("0"),
    }
    out = v.score([a, b, c, d, e, f], replay)
    assert out["scored"] == 3 and out["excluded"] == {"incomplete": 1, "no-core": 1}
    assert out["ranking"]["hit1"] == pytest.approx(1 / 3)
    assert out["ranking"]["mrr8"] == pytest.approx((0.5 + 1 + 0) / 3)
    assert out["ranking"]["ndcg8"] == pytest.approx(
        (1 + 2 / math.log2(3) + 2) / (2 + 2 / math.log2(3) + 0.5) / 3
    )
    assert out["items"][0]["wrongMatches"] == ["2"] and out["items"][0]["empty"] == 5
    assert out["items"][2]["unjudged"] == ["9"] and "ndcg8" not in out["items"][-1]
    assert len(out["noEvidence"]) == 1 and "ndcg8" not in out["noEvidence"][0]
    assert [out["critical"][s]["conditions"]["numerator"] for s in v.STAGES] == [0, 2, 1]
    assert out["critical"]["merged40"]["completeTasks"]["value"] == 1
    assert out["critical"]["states"] == {"supported": 2, "no-evidence": 1}
    assert v.ranking(example("u", ["core", "unjudged"]), ["0"])["excluded"] == "incomplete"


def test_v3_t03_drafts_never_scored():
    draft = dict(example("draft"), reviewStatus="unreviewed")
    assert v.score([draft], {}) == {"drafts": 1, "reviewed": 0}
    out = v.score([draft, example("human")], {"human": stages("1")})
    assert out["reviewed"] == out["drafts"] == out["scored"] == 1
    assert out["items"][0]["id"] == "human"


def test_v3_t04_group_and_version_split():
    rows = pilot()
    v.check_groups(rows)
    assert rows[0]["group"] == rows[1]["group"]
    with pytest.raises(ValueError, match="group-leak"):
        v.check_groups([rows[0], dict(rows[1], split="holdout")])
    with pytest.raises(ValueError, match="target-leak"):
        v.check_groups([rows[0], dict(rows[1], split="holdout", group="other")])


def test_v3_t05_offline_and_deterministic(monkeypatch, tmp_path):
    def deny(*args, **kwargs):
        pytest.fail("external call")

    for obj, name in [
        (socket, "getaddrinfo"),
        (socket, "create_connection"),
        (socket.socket, "connect"),
        (socket.socket, "connect_ex"),
        (httpx.HTTPTransport, "handle_request"),
        (rag.HybridRagRetriever, "search"),
        (rag.SqlAlchemyVectorClaimIndex, "__init__"),
        (generation_runtime.BudgetedAnswerGenerator, "invoke"),
    ]:
        monkeypatch.setattr(obj, name, deny)
    create = sqlalchemy.create_engine
    urls = []

    def engine(url, *args, **kwargs):
        assert url == "sqlite://" and not args and not kwargs
        urls.append(url)
        return create(url)

    monkeypatch.setattr(sqlalchemy, "create_engine", engine)
    monkeypatch.setattr(v.cases.evaluator, "create_engine", engine)
    draft = v.ROOT / "pilot.draft.jsonl"
    assert v.run(draft) == v.run(draft) == b'{"drafts": 40, "reviewed": 0}\n'
    assert not urls
    # An independent artificial judgment exercises actual retrieval, without promoting a draft.
    q = example("synthetic")
    q.update(
        query="MCP",
        layer="no-evidence",
        targets=["e-mcp"],
        pool=[],
        snapshotSha256=v.a0.REVIEWED["catalog"],
    )
    path = tmp_path / "fixture.jsonl"
    path.write_text(json.dumps(q), encoding="utf8")
    one, two = v.run(path), v.run(path)
    assert len(urls) == 4 and hashlib.sha256(one).digest() == hashlib.sha256(two).digest()
    assert json.loads(one)["noEvidence"][0]["returned"] > 0
