"""A1 contract tests. The only database is created under this test's tmp_path."""

import json
import socket
from datetime import timedelta
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, exc

from app.database import Base
from scripts import audit_source_quality_a1 as audit
from scripts import export_a1_minimal as ex

T = ex.cutoff("2026-12-26")
DAY = T.date().isoformat()
MARKERS = ex.a0.cases.MARKERS
EMAIL = MARKERS[3]
OWNER = "raw-owner-not-allowed"
SECRET = b"X" * 32


def sample(conn):
    def insert(name, **fields):
        conn.execute(Base.metadata.tables[name].insert().values(**fields))

    insert(
        "sources",
        id="s",
        created_at=T,
        title=MARKERS[1],
        url=MARKERS[4],
        publisher="vendor",
        fallback_urls_json=json.dumps(
            ["https://name:password@host.invalid/help?token=hidden#private"]
        ),
        failure_kind="http",
        last_fetch_error=MARKERS[6],
    )
    insert(
        "document_snapshots",
        id="doc",
        source_id="s",
        content_text=MARKERS[2],
        content_hash="a" * 64,
        observed_at=T - timedelta(days=1),
    )
    for days in (0, 1, 30, 31, 60, 61):
        at = T - timedelta(days=days)
        insert(
            "ingestion_runs",
            id=str(days),
            source_id="s",
            started_at=at,
            finished_at=at,
            status="succeeded",
            change_type="new",
            snapshot_id="doc",
            error=MARKERS[6],
        )
    insert(
        "review_jobs",
        id="r",
        claim_id="c",
        claim_json=json.dumps(
            {
                "id": "c",
                "predicate": "input-price",
                "entityId": "e",
                "text": {"zh": MARKERS[0], "en": "example"},
                "confidence": "verified",
                "sourceIds": [],
                "updatedAt": DAY,
                "subject": "e",
            }
        ),
        evidence_ids_json="[]",
        status="approved",
        created_at=T - timedelta(days=62),
        reviewed_at=T - timedelta(days=1),
        review_reason=MARKERS[5],
    )
    insert(
        "model_calls",
        id="call",
        purpose="research",
        budget_id="b",
        user_id=OWNER,
        reserved_units=3,
        charged_units=2,
        state="ok",
        receipt_json=MARKERS[6],
        created_at=T - timedelta(days=30),
    )
    insert(
        "automation_runs",
        id="cycle",
        worker_id="a",
        trigger="scheduled",
        status="ok",
        started_at=T - timedelta(days=1),
        result_json=json.dumps(
            {MARKERS[6]: 42, "ingestion": {"succeeded": 3}, "errors": [MARKERS[0]]}
        ),
    )
    insert("users", id=OWNER, email=EMAIL, password_hash=MARKERS[6], created_at=T)
    decision = {
        "status": "ready",
        "asOf": T.isoformat(),
        "recommendation": {"summary": MARKERS[0], "primaryEntityId": "e"},
        "candidates": [
            {
                "entityId": "e",
                "eligibility": "unknown",
                "requiredDimensions": ["price"],
                "gaps": [{"reason": "not-recorded", "dimension": "price", "detail": MARKERS[1]}],
            }
        ],
        "modelLed": {
            "understoodTask": MARKERS[1],
            "headline": MARKERS[0],
            "summary": {"text": MARKERS[0], "basis": "verified", "claimIds": ["expired"]},
        },
    }
    for i in range(3):
        ctx = {
            "task": MARKERS[1],
            "priority": "cost",
            "deployment": "cloud-api",
            "parentResearchId": "report-0" if i else None,
        }
        insert(
            "research_records",
            id=f"report-{i}",
            user_id=OWNER if i < 2 else "excluded",
            question=MARKERS[1],
            summary=MARKERS[0],
            claim_ids_json='["expired","unused"]',
            decision_context_json=json.dumps(ctx),
            decision_json=json.dumps(decision),
            status="ready",
            created_at=T - timedelta(days=1),
        )


@pytest.fixture
def db(tmp_path, monkeypatch):
    def deny(*args, **kwargs):
        pytest.fail("network")

    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setattr(socket.socket, "connect", deny)
    path = tmp_path / "fixture.db"
    url = "sqlite:///" + path.as_posix()
    monkeypatch.setenv("A1_EXPORT_DATABASE_URL", url)
    monkeypatch.setattr(ex.a0, "OUTPUT_ROOT", tmp_path)
    engine = create_engine(url)
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        sample(conn)
    engine.dispose()
    return path, url


def batch(root, kind, name=None):
    folder = root / (name or kind)
    args = ["--kind", kind, "--cutoff", DAY, "--output-dir", str(folder)]
    if kind == audit.OWNER:
        args += ["--owner-email", EMAIL]
    assert ex.main(args) == 0
    return audit.read_batch(str(folder), kind)


def test_a1_t01_engine_guards(db, tmp_path, monkeypatch):
    path, url = db
    before = ex.digest(path.read_bytes())
    engine = ex.readonly_engine(url)
    with engine.connect() as conn, pytest.raises(exc.OperationalError, match="readonly"):
        conn.exec_driver_sql("UPDATE sources SET active=0")
    engine.dispose()
    for kind in ex.KINDS:
        batch(tmp_path, kind)
    assert ex.digest(path.read_bytes()) == before
    factory = Mock()
    listen = Mock()
    monkeypatch.setattr(ex, "create_engine", factory)
    monkeypatch.setattr(ex.event, "listen", listen)
    pg = ex.readonly_engine("postgresql://example.invalid/db")
    assert factory.call_args.kwargs["connect_args"] == {
        "options": "-c default_transaction_read_only=on"
    }
    listen.assert_called_once_with(pg, "begin", ex.begin_readonly)
    for _ in range(2):
        transaction = Mock()
        listen.call_args.args[2](transaction)
        transaction.exec_driver_sql.assert_called_once_with("SET TRANSACTION READ ONLY")


def test_a1_t02_projection_and_scan(db, tmp_path, monkeypatch, capsys):
    data, _ = batch(tmp_path, audit.OPS)
    assert data["sources"][0]["url"] == "https://sample.invalid/"
    assert data["sources"][0]["fallbacks"] == ["https://host.invalid/help"]
    assert data["automation_runs"][0]["counters"] == {}
    assert data["document_snapshots"][0]["content_length"] == len(MARKERS[2])
    batch(tmp_path, audit.OWNER)
    assert (
        audit.main(
            [
                "--operations",
                str(tmp_path / audit.OPS),
                "--owner-reports",
                str(tmp_path / audit.OWNER),
                "--output-dir",
                str(tmp_path / "output"),
            ]
        )
        == 0
    )
    for file in tmp_path.glob("*/*"):
        text = file.read_text(encoding="utf8")
        assert all(
            k not in text for k in (*MARKERS, OWNER, "report-0", "token=hidden", "password@", db[1])
        )
    monkeypatch.setattr(ex.Reader, "operations", lambda self: {"unsafe": [MARKERS[1]]})
    with pytest.raises(ValueError):
        ex.export(audit.OPS, DAY, tmp_path / "blocked")
    assert not (tmp_path / "blocked").exists()
    monkeypatch.setenv("A1_EXPORT_DATABASE_URL", MARKERS[6])
    assert (
        ex.main(["--kind", audit.OPS, "--cutoff", DAY, "--output-dir", str(tmp_path / "bad")]) == 1
    )
    assert MARKERS[6] not in capsys.readouterr().err


def test_a1_t03_batch_keys(db, tmp_path, monkeypatch):
    keys = iter([SECRET, b"Y" * 32])
    monkeypatch.setattr(ex.secrets, "token_bytes", lambda n: next(keys))
    first, second = [batch(tmp_path, audit.OWNER, name)[0]["reports"] for name in ("a", "b")]
    assert len(first) == 2 and first[0]["id"] == first[1]["parent"]
    for key in ("task", "owner"):
        assert first[0][key] and first[0][key] == first[1][key]
    for key in ("id", "task", "owner"):
        assert first[0][key] != second[0][key]
    for file in tmp_path.glob("*/*.json"):
        assert SECRET not in file.read_bytes() and SECRET.hex() not in file.read_text(
            encoding="utf8"
        )


def test_a1_t04_reopen_keeps_hidden(db, tmp_path):
    data, header = batch(tmp_path, audit.OWNER)
    assert "public_snapshot" not in header["missing"]
    gaps, retrieval, _ = audit.reports_sheet(data, T)
    assert (
        gaps["counts"]["reports"]
        == gaps["counts"]["modelHidden"]
        == gaps["counts"]["reopenedUnevaluable"]
        == 2
    )
    assert gaps["counts"]["tasks"] == 1
    v = gaps["items"][0]
    assert v["original"]["model"] and not v["reopened"]["model"]
    assert v["savedOnly"] == ["unused"] and v["citationsByPosition"] == {
        "model.summary": ["expired"]
    }
    assert v["current"]["claims"][0]["exists"] is False
    assert retrieval["counts"]["fitted"] is None


@pytest.mark.parametrize("schema", ["absent", "empty", "populated"])
def test_a1_trace_availability_and_privacy(db, tmp_path, schema):
    # The fixture database is private to this case. Exercise both sides of migration 0038.
    engine = create_engine(db[1])
    private = "trace-private-payload-canary"
    try:
        with engine.begin() as conn:
            if schema == "absent":
                conn.exec_driver_sql("DROP TABLE IF EXISTS research_decision_traces")
            else:
                conn.exec_driver_sql(
                    "CREATE TABLE IF NOT EXISTS research_decision_traces ("
                    "research_id TEXT PRIMARY KEY REFERENCES research_records(id) ON DELETE CASCADE, "
                    "payload_json TEXT NOT NULL)"
                )
                if schema == "populated":
                    conn.exec_driver_sql(
                        "INSERT INTO research_decision_traces (research_id, payload_json) VALUES (?, ?)",
                        ("report-0", json.dumps({"detail": private})),
                    )
    finally:
        engine.dispose()

    data, header = batch(tmp_path, audit.OWNER)
    reports = data["reports"]
    assert len(reports) == 2
    assert ("research_decision_traces" in header["missing"]) == (schema == "absent")
    if schema == "absent":
        assert all(r["trace"] == "not-available" for r in reports)
    else:
        parent = next(r for r in reports if r["parent"] is None)
        child = next(r for r in reports if r["parent"] == parent["id"])
        assert parent["trace"] is (schema == "populated")
        assert child["trace"] is False

    output = audit.build({audit.OWNER: tmp_path / audit.OWNER})
    for file in (tmp_path / audit.OWNER).glob("*.json"):
        assert private not in file.read_text(encoding="utf8")
    assert all(private not in text for text in output.values())


def test_a1_t05_event_windows(db, tmp_path):
    data, _ = batch(tmp_path, audit.OPS)
    rows = data["ingestion_runs"]
    assert {r["started_at"]: r["window"] for r in rows} == {
        (T - timedelta(days=d)).isoformat(): "recent" if d <= 30 else "previous"
        for d in (1, 30, 31, 60)
    }
    facts = audit.fact_sheet(data, T)["counts"]
    assert facts["windows"]["recent"]["approved"] == 1
    assert facts["windows"]["recent"]["candidates"]["total"] == 0
    assert (
        facts["windows"]["recent"]["charged"] == 2
        and facts["atExport"]["approvedJobs"]["price"] == 1
    )


def test_a1_t06_scopes_and_integrity(db, tmp_path):
    for kind in ex.KINDS:
        batch(tmp_path, kind)
    for kinds in ((audit.OPS,), (audit.OWNER,), ex.KINDS):
        files = audit.build({k: tmp_path / k for k in kinds})
        for name, k in zip(
            ex.a0.OUTPUTS[1:5], (audit.OPS, audit.OPS, audit.OWNER, audit.OWNER), strict=True
        ):
            g = json.loads(files[name])["datasets"][-1]
            assert g["sourceKind"] == k and g["status"] == (
                "complete" if k in kinds else "not-provided"
            )
            if k == audit.OWNER and k in kinds:
                assert g["counts"]["reports"] == 2
    (tmp_path / audit.OPS / "export.json").write_bytes(b"{}")
    with pytest.raises(ValueError, match="batch"):
        audit.read_batch(str(tmp_path / audit.OPS), audit.OPS)


def test_a1_t07_first_proven_loss(db, tmp_path):
    s = audit.STAGES
    c = {"key": "a", "task": "task", "hard": True, "primary": False}
    losses = audit.attribution(
        [dict(c, confirmed=[s[2], s[1]]), dict(c, confirmed=[s[0]]), dict(c, key="b")]
    )
    assert [r["conditions"] for r in losses] == [1, 0, 0, 1]
    data, _ = batch(tmp_path, audit.OWNER)
    losses = audit.reports_sheet(data, T)[2]
    assert losses[-1]["hard"]["tasks"] == losses[-1]["primary"]["conditions"] == 1
    summary = audit.build({audit.OWNER: tmp_path / audit.OWNER})["summary.md"]
    assert "不可判定" in summary and "不作排序" in summary


def test_a1_t08_missing_schema_and_snapshot(db, tmp_path, monkeypatch):
    url = "sqlite:///" + (tmp_path / "partial.db").as_posix()
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.exec_driver_sql("CREATE TABLE sources (id TEXT)")
        conn.exec_driver_sql("INSERT INTO sources VALUES ('s')")
    engine.dispose()
    monkeypatch.setenv("A1_EXPORT_DATABASE_URL", url)
    data, meta = batch(tmp_path, audit.OPS)
    assert {"sources.active", "ingestion_runs"} <= set(meta["missing"])
    assert audit.source_sheet(data)["counts"]["successRate"] is None
    monkeypatch.setenv("A1_EXPORT_DATABASE_URL", db[1])
    monkeypatch.setattr(
        ex.KnowledgeRepository, "public_snapshot", Mock(side_effect=RuntimeError(MARKERS[1]))
    )
    data, meta = batch(tmp_path, audit.OWNER)
    assert (
        "public_snapshot" in meta["missing"]
        and data["reports"][0]["reopened"]["status"] == "unavailable"
    )
    assert data["reports"][0]["original"]["model"]
