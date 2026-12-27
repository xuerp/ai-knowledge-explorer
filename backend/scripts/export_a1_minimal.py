"""Owner-operated read-only projection. No application startup or settings."""

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import unquote, urlsplit

from sqlalchemy import column, create_engine, event, func, inspect, select, table
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.database import Base, ResearchRecord
from app.engagement import EngagementService, date_value, revalidate_research
from app.rag import grounded_retrieval_citations
from app.repository import KnowledgeRepository
from scripts import audit_source_quality as a0
from scripts.source_quality_metrics import require, window

OPS = {
    "sources": "id publisher url fetch_url fallback_urls_json last_successful_fetch_url active fetch_enabled consecutive_failures failure_kind auto_paused_at last_probe_at last_probe_status last_probe_readable_characters",
    "ingestion_runs": "id source_id started_at finished_at status change_type snapshot_id",
    "document_snapshots": "id source_id content_hash content_text observed_at published_at previous_snapshot_id",
    "review_jobs": "id claim_json status created_at reviewed_at reason_category",
    "model_calls": "id purpose reserved_units charged_units state created_at",
    "automation_runs": "id trigger status started_at finished_at result_json",
}
EVENTS = {
    "ingestion_runs": "started_at",
    "document_snapshots": "observed_at",
    "review_jobs": "created_at",
    "model_calls": "created_at",
    "automation_runs": "started_at",
}
# complete_cycle persists nested sections. There are no top-level integer counters today.
INTEGER_KEYS = frozenset()
KINDS = ("operations", "owner-reports")
TRACE = "research_decision_traces"


class Parser(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError("invalid arguments")


def readonly_engine(raw):
    url = make_url(raw)
    if url.drivername in ("sqlite", "sqlite+pysqlite"):
        require(
            bool(url.database)
            and not url.host
            and not url.query
            and not url.database.startswith(("//", "\\\\", "file:")),
            "local-file",
        )
        uri = Path(url.database).resolve(strict=True).as_uri() + "?mode=ro"
        return create_engine("sqlite://", creator=lambda: sqlite3.connect(uri, uri=True))
    require(
        url.drivername in ("postgresql", "postgresql+psycopg", "postgresql+psycopg2")
        and "options" not in url.query,
        "unsupported",
    )
    if url.drivername == "postgresql":
        url = url.set(drivername="postgresql+psycopg")
    engine = create_engine(
        url, connect_args={"options": "-c default_transaction_read_only=on"}, hide_parameters=True
    )
    event.listen(engine, "begin", begin_readonly)
    return engine


def begin_readonly(conn):
    conn.exec_driver_sql("SET TRANSACTION READ ONLY")


def digest(data):
    return hashlib.sha256(data).hexdigest()


def script_hash():
    return digest(Path(__file__).read_bytes().replace(b"\r\n", b"\n"))


def encode(data):
    return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False, indent=2) + "\n"


def check_private(text):
    require(
        not any(x in text for x in a0.cases.MARKERS)
        and not re.search(
            r"@|(?:postgres(?:ql)?|sqlite)(?:\+\w+)?://|https?://[^\"\s]*\?|\bsk-[a-zA-Z0-9_-]{8,}",
            text,
            re.IGNORECASE,
        ),
        "unsafe-output",
    )


def address(value):
    try:
        u = urlsplit(value or "")
        if (
            u.scheme in ("https", "http")
            and u.hostname
            and not re.search(r"[@?#\\\s]", unquote(u.path))
        ):
            return f"{u.scheme}://{u.hostname}{u.path}"
    except ValueError:
        pass
    return None


def code(value):
    return (
        value if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_.:-]{1,256}", value) else None
    )


def ids(values):
    return [v for v in values if code(v)] if isinstance(values, list) else []


def decode(value, default, missing, field):
    try:
        obj = json.loads(value or "null")
        if isinstance(obj, type(default)):
            return obj
        if obj is None and value:
            return default
    except (ValueError, TypeError):
        pass
    missing.add(field)
    return default


def utc(t):
    return t.astimezone(UTC) if t.tzinfo else t.replace(tzinfo=UTC)


def cutoff(day):
    return datetime.combine(date.fromisoformat(day), datetime.min.time(), UTC)


class Reader:
    def __init__(self, conn, t):
        self.conn = conn
        self.t = t
        self.inspector = inspect(conn)
        self.tables = set(self.inspector.get_table_names())
        self.missing = set()
        self.secret = secrets.token_bytes(32)

    def key(self, kind, value):
        if value is None:
            return None
        return hmac.digest(self.secret, f"{kind}:{value}".encode(), "sha256").hex()

    def fields(self, name, keys):
        if name not in self.tables:
            self.missing.add(name)
            return set()
        found = {c["name"] for c in self.inspector.get_columns(name)}
        self.missing.update(f"{name}.{k}" for k in set(keys) - found)
        return found

    def rows(self, name, keys, where=None, required=()):
        found = self.fields(name, keys)
        if not found or not set(required) <= found:
            return None
        cols = Base.metadata.tables[name].c
        projections = [
            func.length(cols[k]).label("content_length") if k == "content_text" else cols[k]
            for k in keys
            if k in found
        ]
        if not projections:
            return None
        stmt = select(*projections)
        clock = EVENTS.get(name)
        if clock and clock in found and name != "review_jobs":
            stmt = stmt.where(cols[clock] >= self.t - timedelta(days=60), cols[clock] < self.t)
        if where is not None:
            stmt = stmt.where(where)
        if "id" in found:
            stmt = stmt.order_by(cols.id)
        return [{**dict.fromkeys(keys), **row} for row in self.conn.execute(stmt).mappings()]

    def operations(self):
        data = {}
        self.missing.update(
            (
                "entryAttempts",
                "httpStatus",
                "redirectTarget",
                "effectiveBody",
                "extractionReceipts",
                "displayFilter",
                "reportLinks",
                "historicalBacklog",
                "pagePurpose",
            )
        )
        for name, spec in OPS.items():
            clock = EVENTS.get(name)
            rows = self.rows(name, spec.split())
            if rows is None or (
                clock and f"{name}.{clock}" in self.missing and name != "review_jobs"
            ):
                data[name] = None
                continue
            data[name] = []
            for row in rows:
                for k, v in row.items():
                    if isinstance(v, datetime):
                        row[k] = utc(v).isoformat()
                if clock:
                    # Review and creation are separate events. Keep the stock as a separate view.
                    row["window"] = window(row[clock], self.t)
                    if name == "review_jobs":
                        row["reviewWindow"] = window(row["reviewed_at"], self.t)
                        # Keep the current stock, without exporting out-of-window event detail.
                        if row["window"] == "outside":
                            row["created_at"] = None
                        if row["reviewWindow"] == "outside":
                            row["reviewed_at"] = row["reason_category"] = None
                    elif row["window"] not in ("recent", "previous"):
                        continue
                self.project_operation(name, row)
                data[name].append(row)
        return data

    def project_operation(self, name, row):
        for k in (
            "status",
            "state",
            "purpose",
            "trigger",
            "change_type",
            "reason_category",
            "failure_kind",
            "last_probe_status",
            "content_hash",
        ):
            if k in row:
                row[k] = code(row[k])
        if name == "sources":
            for k in ("url", "fetch_url", "last_successful_fetch_url"):
                row[k] = address(row[k])
            urls = row.pop("fallback_urls_json")
            row["fallbacks"] = (
                [
                    address(v)
                    for v in decode(urls, [], self.missing, "sources.fallback_urls_json")
                    if isinstance(v, str)
                ]
                if urls is not None
                else None
            )
            row["publisher"] = self.key("publisher", row["publisher"])
        if name == "review_jobs":
            claim = decode(row.pop("claim_json"), {}, self.missing, "review_jobs.claim_json")
            for k in ("id", "entityId", "predicate"):
                row["claimId" if k == "id" else k] = code(claim.get(k))
                if not code(claim.get(k)):
                    self.missing.add("review_jobs.claim_json." + k)
        if name == "automation_runs":
            raw = row.pop("result_json")
            result = decode(raw, {}, self.missing, "automation_runs.result_json")
            row["counters"] = (
                {k: v for k, v in result.items() if k in INTEGER_KEYS and type(v) is int}
                if raw
                else None
            )
        if name == "document_snapshots":
            row.pop("content_text")
            row.setdefault("content_length", None)
        for k, kind in (
            ("source_id", "sources"),
            ("snapshot_id", "document_snapshots"),
            ("previous_snapshot_id", "document_snapshots"),
            ("id", name),
        ):
            if k in row:
                row[k] = self.key(kind, row[k])

    def snapshot(self):
        repo = KnowledgeRepository(
            Path(__file__).resolve().parents[1] / "data/demo_snapshot.json", "live"
        )
        try:
            with Session(
                self.conn, autoflush=False, join_transaction_mode="rollback_only"
            ) as session:
                snapshot = repo.public_snapshot(session)
                claims = {c.id: c for c in snapshot.claims}
                claims.update({x.claim.id: x.claim for x in grounded_retrieval_citations(snapshot)})
                return snapshot, claims
        except Exception:  # noqa: BLE001 - repository or schema errors may contain private data
            self.missing.add("public_snapshot")
            return None, {}

    def reports(self, email):
        self.missing.update(
            ("verificationClicks", "retrievalRanks", "fitReceipts", "historicalSnapshot")
        )
        users = Base.metadata.tables["users"].c
        owners = (
            self.rows(
                "users", ["id"], func.lower(users.email) == email.strip().lower(), ("id", "email")
            )
            if "email" in self.fields("users", ["id", "email"])
            else None
        )
        if owners is None:
            return {"reports": None}
        require(len(owners) == 1, "owner-unavailable")
        owner = owners[0]["id"]
        cols = ResearchRecord.__table__.c
        keys = [
            "id",
            "question",
            "summary",
            "claim_ids_json",
            "citations_json",
            "steps_json",
            "retrieval_mode",
            "answer_mode",
            "retrieval_diagnostics_json",
            "decision_context_json",
            "decision_json",
            "status",
            "published_slug",
            "created_at",
            "published_at",
        ]
        rows = self.rows(
            "research_records", keys, cols.user_id == owner, ("id", "user_id", "created_at")
        )
        if rows is None:
            return {"reports": None}
        parents = {}
        selected = {}
        for row in rows:
            ctx = decode(
                row["decision_context_json"],
                {},
                self.missing,
                "research_records.decision_context_json",
            )
            parents[row["id"]] = code(ctx.get("parentResearchId"))
            if row["created_at"] and window(utc(row["created_at"]).isoformat(), self.t) in (
                "recent",
                "previous",
            ):
                selected[row["id"]] = row
        traces = None
        if "research_id" in self.fields(TRACE, ["research_id"]):
            trace = table(TRACE, column("research_id"))
            traces = set(
                self.conn.scalars(
                    select(trace.c.research_id).where(
                        trace.c.research_id.in_(select(cols.id).where(cols.user_id == owner))
                    )
                )
            )
        snap, claims = self.snapshot()
        reports = []
        for rid, row in selected.items():
            root = rid
            seen = set()
            while parents.get(root) and root not in seen:
                seen.add(root)
                root = parents[root]
            task = root if root not in seen and (seen or root in parents.values()) else None
            record = {
                "id": self.key("report", rid),
                "task": self.key("task", task),
                "owner": self.key("owner", owner),
                "parent": self.key("report", parents[rid]),
                "time": utc(row["created_at"]).isoformat(),
                "trace": "not-available" if traces is None else rid in traces,
                "clicked": None,
            }
            reports.append(record | self.views(row, snap, claims))
        return {"reports": reports}

    def views(self, row, snap, claims):
        def read(key, default):
            return decode(
                row[key + "_json"], default, self.missing, "research_records." + key + "_json"
            )

        d = read("decision", {})
        diag = read("retrieval_diagnostics", {})
        saved = ids(read("claim_ids", []))
        citations = read("citations", [])
        try:
            original = project(d, citations, diag)
        except (AttributeError, TypeError, KeyError):
            self.missing.add("research_records.original")
            original = project({}, [], diag)
        if original["catalogFingerprint"] is None:
            self.missing.add("research_records.catalogFingerprint")
        fallback = original.get("fallback")
        path = (
            "model-success"
            if original.get("model")
            else "model-fallback"
            if fallback
            else "rules"
            if d
            else "legacy"
        )
        reopened = current = {"status": "unavailable"}
        if snap is not None:
            referenced = set(saved + original.get("citationIds", []) + original["decisionClaimIds"])
            for candidate in original["candidates"]:
                referenced.update(candidate["claimIds"])
            for line in original.get("lines", []):
                referenced.update(line["claimIds"])
            current = {
                "status": "available",
                "claims": [validity(k, claims.get(k)) for k in sorted(referenced)],
            }
            try:
                view = EngagementService._research_view(SimpleNamespace(**row))
                new = revalidate_research(view, snap).model_dump(mode="json", by_alias=True)
                reopened = project(
                    new["decision"] or {}, new["citations"], new["retrievalDiagnostics"]
                )
                reopened["citationStates"] = {
                    k: v for k, v in new["citationStates"].items() if code(k)
                }
            except (ValueError, TypeError, AttributeError, KeyError, RuntimeError):
                self.missing.add("revalidate_research")
        return {
            "saved": saved,
            "original": original,
            "reopened": reopened,
            "current": current,
            "path": path,
        }


def validity(key, claim):
    today = datetime.now(UTC).date()

    def valid(bound, lower):
        d = date_value(bound) if bound else None
        return not bound or (d is not None and (d <= today if lower else today < d))

    return {
        "id": key,
        "exists": claim is not None,
        "inDate": valid(claim.valid_from, True) and valid(claim.valid_to, False) if claim else None,
    }


def project(d, citations, diag):
    """Construct fresh records from allowlisted codes. Never serialize a view."""
    lines = []
    candidates = []

    def line(pos, item, entity=None, role=None, **extra):
        lines.append(
            dict(
                position=pos,
                claimIds=ids(item.get("claimIds")),
                entityId=code(entity),
                role=code(role),
                basis=code(item.get("basis")),
                **extra,
            )
        )

    rec = d.get("recommendation") or {}
    guidance = d.get("guidance") or {}
    advice = guidance.get("recommendation") or {}
    primary = code(rec.get("primaryEntityId"))
    if advice:
        line(
            "guidance.summary",
            {"claimIds": advice.get("summaryClaimIds")},
            advice.get("primaryEntityId"),
        )
        for i, item in enumerate(advice.get("reasons", [])):
            line(f"guidance.reason.{i}", item, dimension=code(item.get("dimension")))
    for i, comparison in enumerate(d.get("comparisons", [])):
        for j, cell in enumerate(comparison.get("cells", [])):
            for k, fact in enumerate(cell.get("facts", [])):
                line(
                    f"comparison.{i}.{j}.{k}",
                    fact,
                    cell.get("entityId"),
                    dimension=code(fact.get("dimension")),
                )
    if rec:
        line(
            "recommendation",
            {"claimIds": rec.get("summaryClaimIds")},
            primary,
            "primary" if primary else None,
        )
    for group, items in (
        ("reason", rec.get("reasons", [])),
        ("tradeoff", d.get("tradeoffs", [])),
        ("risk", d.get("risks", [])),
    ):
        for i, item in enumerate(items):
            line(f"{group}.{i}", item, dimension=code(item.get("dimension")))
    for i, candidate in enumerate(d.get("candidates", [])):
        entity = code(candidate.get("entityId"))
        role = (
            "primary"
            if entity and entity == primary
            else "alternative"
            if entity in rec.get("alternativeEntityIds", [])
            else None
        )
        required = ids(candidate.get("requiredDimensions"))
        candidates.append(
            {
                "entityId": entity,
                "role": role,
                "required": required,
                "claimIds": ids(candidate.get("claimIds")),
            }
        )
        for j, gap in enumerate(candidate.get("gaps", [])):
            dim = code(gap.get("dimension"))
            line(
                f"gap.{i}.{j}",
                gap,
                entity,
                role,
                dimension=dim,
                reason=code(gap.get("reason")),
                required=dim in required,
            )
        for j, fact in enumerate(candidate.get("strengths", [])):
            line(f"strength.{i}.{j}", fact, entity, role, dimension=code(fact.get("dimension")))
    for i, unknown in enumerate((d.get("guidance") or {}).get("unknowns", [])):
        line(
            f"unknown.{i}",
            unknown,
            unknown.get("candidateId"),
            kind=code(unknown.get("kind")),
            decisive=unknown.get("decisive") is True,
        )
    model = d.get("modelLed") or {}
    if model:
        line("model.summary", model["summary"])
        for group in ("tradeoffs", "gaps", "firstSteps"):
            for i, item in enumerate(model.get(group, [])):
                line(f"model.{group}.{i}", item)
        for i, c in enumerate(model.get("candidates", [])):
            for j, item in enumerate(c.get("points", [])):
                line(f"model.candidate.{i}.{j}", item, c.get("entityId"), c.get("role"))
    saved_claims = [x.get("claim") or {} for x in citations]
    return {
        "status": "available" if d or citations else "unknown",
        "decisionClaimIds": ids(d.get("claimIds")),
        "guidancePrimary": code(advice.get("primaryEntityId")),
        "modelRoles": [
            {"entityId": code(c.get("entityId")), "role": code(c.get("role"))}
            for c in model.get("candidates", [])
        ],
        "citationFacts": [
            {
                "claimId": code(c.get("id")),
                "entityId": code(c.get("entityId")),
                "predicate": code(c.get("predicate")),
            }
            for c in saved_claims
            if code(c.get("id"))
        ],
        "model": bool(model),
        "primary": primary,
        "fallback": code(diag.get("generationFallbackReason")),
        "catalogFingerprint": code(diag.get("catalogFingerprint")),
        "candidates": candidates,
        "lines": lines,
        "citationIds": ids([x.get("id") for x in saved_claims]),
    }


def bounds(rows, key):
    times = [r[key] for r in rows or [] if r[key]]
    return {
        "first": min(times, default=None),
        "last": max(times, default=None),
        "events": len(times) if rows is not None else None,
    }


def export(kind, day, target, email=None):
    require(kind in KINDS and bool(email) == (kind == "owner-reports"), "scope")
    out = a0.destination(str(target))
    t = cutoff(day)
    now = datetime.now(UTC)
    engine = readonly_engine(os.environ["A1_EXPORT_DATABASE_URL"])
    try:
        with engine.connect() as conn:
            reader = Reader(conn, t)
            data = reader.operations() if kind == "operations" else reader.reports(email)
    finally:
        engine.dispose()
    payload = encode(data)
    check_private(payload)
    manifest = {
        "kind": kind,
        "cutoff": t.isoformat(),
        "start": (t - timedelta(days=60)).isoformat(),
        "exportedAt": now.isoformat(),
        "missing": sorted(reader.missing),
        "scriptHash": script_hash(),
        "counts": {k: len(v) if v is not None else None for k, v in data.items()},
        "coverage": {
            k: bounds(rows, EVENTS.get(k, "time")) for k, rows in data.items() if k != "sources"
        }
        | ({"reviews": bounds(data["review_jobs"], "reviewed_at")} if kind == "operations" else {}),
        "exportSha256": digest(payload.encode()),
        "limitations": [
            "批内随机 HMAC，匿名键不能跨批次关联。",
            "UTC 左闭右开。登记、审核存量和当前重验按导出时点，历史缺失不回填。",
            "仅保留明确的父子任务关联，未关联报告的独立任务数未知。",
        ],
    }
    files = {"export.json": payload, "manifest.json": encode(manifest)}
    check_private(files["manifest.json"])
    out.mkdir()
    for name, text in files.items():
        with (out / name).open("xb") as stream:
            stream.write(text.encode())


def main(argv=None):
    try:
        parser = Parser(allow_abbrev=False)
        parser.add_argument("--kind", choices=KINDS, required=True)
        parser.add_argument("--cutoff", required=True)
        parser.add_argument("--output-dir", required=True)
        parser.add_argument("--owner-email")
        args = parser.parse_args(argv)
        export(args.kind, args.cutoff, args.output_dir, args.owner_email)
    except Exception:  # noqa: BLE001 - never echo driver errors, parameters or credentials
        print("A1 export unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
