"""Owner-only comparison. Local cost ledger, never writes production records."""

import argparse
import json
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import database as db
from app.extraction import StructuredExtractionService
from app.extraction_filter import same_fact
from app.generation_runtime import BudgetedAnswerGenerator, GenerationConfig
from app.model_budget import ModelBudget, budget_refusal_reason
from app.quality import claim_semantic_fingerprint
from app.schemas import Claim, Entity, Evidence
from scripts.diagnose_review_and_discovery import readonly_engine

# Exact three changed prompt fragments, cf9e1da -> 77e2262, without executing historical code.
REPLACEMENTS = [
    (
        "Remaining slots may be used for independent facts such as dated releases, measured ",
        "When the source supports fewer priority relations than requested, use every remaining slot for distinct atomic facts such as dated releases, measured ",
    ),
    (
        "- Then, only where additional independent facts exist, fill the remaining available fact slots with distinct, directly supported atomic claims. Maximum facts is a ceiling, not a quota. Return fewer facts rather than splitting a single capability from its conditions.\n",
        "- Then, fill the remaining available fact slots with distinct, directly supported atomic claims.\n- If no listed priority entity appears in this document, use all slots for distinct atomic claims instead.\n",
    ),
    (
        "Write complete standalone sentences in both textZh and textEn. Keep the subject, action, supported inputs, purpose and all applicable restrictions together. An atomic claim is one independently verifiable meaning, not one phrase. Never split an action from its API, plan, region, exception or limitation. Preserve negation. For example, 'X accepts screenshots for layout review only via API' yields ONE capability: 'X 仅支持通过 API 上传截图进行布局检查。' Never emit separate facts for upload, review and API. Do not invent reasons, examples, unsupported channels or limits to make a claim longer. Keep independent context and maximum output limits separate with their units. Effective dates must be complete ",
        "Return bilingual concise claim text. Effective dates must be complete ",
    ),
]
# Diagnosis A split samples and B published/pending example sources.
SOURCE_IDS = (
    "source-critical-ddc2ad5233ddc684adce",
    "s-specs-e-claude-opus-47",
    "s-google-gemini-3-5-flash-model",
    "s-claude-lifecycle-20261001",
    "s-history-gpt-5-mini",
    "s-anthropic-api-release-notes",
    "s-claude-changelog-20261001",
    "s-history-ernie-40-turbo",
)


class CompareGenerator(BudgetedAnswerGenerator):
    old = False

    def invoke(self, request, *args, **kwargs):
        if self.old:
            for index, (new, old) in enumerate(REPLACEMENTS):
                key = "source" if index == 1 else "instruction"
                if new not in request[key]:
                    raise ValueError("Prompt drift")
                request[key] = request[key].replace(new, old, 1)
        return super().invoke(request, *args, **kwargs)


class LocalBound(ModelBudget):
    """Reserve worst case before each outbound attempt, including failed calls."""

    calls = 0
    spent = 0
    stopped = False

    def reserve(self, user_id, purpose, input_bound, output_bound):
        cost = self.cost(input_bound, output_bound)
        if self.stopped or self.calls >= 40 or self.spent + cost > self.cap:
            self.stopped = True
            raise ValueError("limit")
        self.calls += 1
        self.spent += cost
        return self.calls

    def finish(self, attempt, receipt, *, validated, input_bound, output_bound):
        if (receipt.get("promptTokens") or 0) > input_bound or (
            receipt.get("completionTokens") or 0
        ) > output_bound:
            self.stopped = True
            raise ValueError("usage")


def prepare(session, cfg):
    from app.database import DocumentSnapshotRecord as Snap
    from app.database import SourceRecord as Source

    budget = LocalBound(None, cfg)
    if not cfg.billable_input_tokens:
        raise ValueError("missing bounds")
    unit = budget.cost(
        cfg.billable_input_tokens, cfg.billable_output_tokens or cfg.max_output_tokens
    )
    budget.cap = 40 * unit
    ledger = session.get(db.ModelBudgetRecord, cfg.budget_id)
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    daily = session.scalar(
        select(func.count())
        .select_from(db.ModelCallRecord)
        .where(
            db.ModelCallRecord.budget_id == cfg.budget_id,
            db.ModelCallRecord.user_id == "automation",
            db.ModelCallRecord.created_at >= today,
        )
    )
    if (
        budget_refusal_reason(cfg, ledger, budget.profile, budget.cap)
        or budget.cap > cfg.effective_limit_units
        or (ledger.used_calls if ledger else 0) + 40 > cfg.max_calls
        or daily + 40 > cfg.user_daily_calls
    ):
        raise ValueError("budget")
    entities = [
        Entity.model_validate_json(x)
        for x in session.scalars(select(db.KnowledgeEntityRecord.payload_json))
    ]
    pool = []
    for sid in SOURCE_IDS:
        source = session.get(Source, sid)
        if not source:
            continue
        for rank, snapshot in enumerate(
            session.scalars(
                select(Snap)
                .where(Snap.source_id == sid)
                .order_by(Snap.observed_at.desc(), Snap.id)
                .limit(2)
            )
        ):
            if snapshot.content_text.strip():
                pool.append((rank, source, snapshot))
    jobs = []
    for _, source, snapshot in sorted(pool, key=lambda x: x[0]):
        body = snapshot.content_text.casefold()
        catalog = [
            e
            for e in entities
            if any(n and n.casefold() in body for n in [e.name.zh, e.name.en, *(e.aliases or [])])
        ][:60]
        jobs.append((source, snapshot, catalog))
    if len(jobs) < 10:
        raise ValueError("insufficient samples")
    approved = defaultdict(list)
    for eid, raw, ev in session.execute(
        select(
            db.ReviewJobRecord.entity_id,
            db.ReviewJobRecord.claim_json,
            db.ReviewJobRecord.evidence_json,
        ).where(
            db.ReviewJobRecord.status == "approved",
            db.ReviewJobRecord.lifecycle_status == "current",
            db.ReviewJobRecord.publication_action != "merged-evidence",
        )
    ):
        approved[eid].append(
            (
                Claim.model_validate_json(raw),
                [Evidence.model_validate(e) for e in json.loads(ev or "[]")],
            )
        )
    return jobs, approved, budget


def summarize(items, catalog, approved):
    excerpts = Counter(e.source_excerpt for i in items for e in i.evidence[:1] if e.source_excerpt)
    rows = []
    for item in items:
        c = item.claim
        ids = {
            e.id
            for e in catalog
            if (c.subject or "").casefold()
            in {s.casefold() for s in [e.name.zh, e.name.en, e.id, *(e.aliases or [])]}
        }
        eid = next(iter(ids)) if len(ids) == 1 else None
        duplicate = (
            any(
                same_fact(
                    c,
                    item.evidence,
                    old,
                    ev,
                    claim_semantic_fingerprint(c, eid) == claim_semantic_fingerprint(old, eid),
                    entity=eid,
                    previous_entity=eid,
                )
                for old, ev in approved.get(eid, ())
            )
            if eid
            else None
        )
        quote = item.evidence[0].source_excerpt if item.evidence else None
        rows.append(
            {
                "text": c.text.zh,
                "chars": len(c.text.zh),
                "same_excerpt": excerpts[quote] if quote else None,
                "duplicate": duplicate,
            }
        )
    return {
        "count": len(items),
        "duplicates": sum(r["duplicate"] is True for r in rows),
        "unresolved": sum(r["duplicate"] is None for r in rows),
        "rows": rows,
    }


def compare(jobs, approved, budget, target, *, transport=None):
    cfg = budget.config
    gen = CompareGenerator(None, cfg, transport=transport)
    gen.budget = budget
    service = StructuredExtractionService(
        cfg.endpoint,
        cfg.api_key,
        cfg.model,
        budgeted_generator=gen,
        reasoning_effort=cfg.reasoning_effort,
        max_completion_tokens=cfg.max_output_tokens,
    )
    # Run the real serialization and schema checks without allowing the adapter to send.
    estimates = []

    def estimate(user_id, purpose, input_bound, output_bound):
        estimates.append(budget.cost(input_bound, output_bound))
        raise ValueError("preview only")

    budget.reserve = estimate

    def extract(job):
        source, snapshot, catalog = job
        return service._extract_segment(
            source, snapshot, 10, catalog_entities=catalog, timeout_seconds=90
        )

    selected = []
    try:
        for job in jobs:
            before = len(estimates)
            for gen.old in (True, False):
                count = len(estimates)
                try:
                    extract(job)
                except Exception:  # noqa: BLE001
                    if len(estimates) == count:
                        break
            if len(estimates) == before + 2:
                selected.append(job)
            else:
                del estimates[before:]
            if len(selected) == 10:
                break
    finally:
        del budget.reserve
    if len(selected) != 10:
        raise ValueError("insufficient eligible snapshots")
    budget.cap = 2 * sum(estimates)
    info = {
        "model": cfg.model,
        "currency": cfg.currency,
        "max_units": budget.cap,
        "planned_calls": 20,
        "max_calls": 40,
        "snapshots": [
            {
                "id": j[1].id,
                "bytes": len(j[1].content_text.encode()),
                "max_units": 2 * sum(estimates[i * 2 : i * 2 + 2]),
            }
            for i, j in enumerate(selected)
        ],
    }
    target.mkdir(parents=True, exist_ok=False)
    (target / "estimate.json").write_text(
        json.dumps(info, ensure_ascii=False, indent=2), encoding="utf8"
    )
    print(
        f"模型 {cfg.model}，10 份快照，预计 20 次，最多 40 次。费用上界 {budget.cap / 1e6:.6f} {cfg.currency}。本地计费记录不写回生产预算。"
    )
    if input("输入 yes 确认调用：").strip() != "yes":
        return
    results = []
    lines = ["# 抽取提示词对照", "旧版 77e2262 与新版 cf9e1da。未解析实体不计为重复。"]
    for job in selected:
        for gen.old in (True, False):
            if budget.stopped or budget.spent >= budget.cap:
                return
            row = {
                "snapshot": job[1].id,
                "prompt": "77e2262" if gen.old else "cf9e1da",
                "source": job[0].id,
            }
            for _ in range(2):
                try:
                    row.update(summarize(extract(job), job[2], approved))
                    break
                except Exception as exc:  # noqa: BLE001
                    row["last_error"] = type(exc).__name__
                    if budget.stopped or budget.spent >= budget.cap:
                        break
            results.append(row)
            lines.append(f"## {row['source']} · {row['snapshot']} · {row['prompt']}")
            if "count" in row:
                lines.append(
                    f"候选 {row['count']} 条，重复 {row['duplicates']} 条，未解析 {row['unresolved']} 条"
                )
                for r in row["rows"]:
                    lines.append(
                        f"- {r['chars']} 字 · 同段 {r['same_excerpt'] or '未知'} 条 · {r['text']}"
                    )
            else:
                lines.append("调用未完成")
            (target / "comparison.json").write_text(
                json.dumps(
                    {"reserved_units": budget.spent, "calls": budget.calls, "results": results},
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf8",
            )
            (target / "comparison.md").write_text("\n\n".join(lines), encoding="utf8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output-dir", type=Path, required=True)
    target = parser.parse_args().output_dir
    if target.exists():
        raise FileExistsError
    cfg = GenerationConfig.from_env("AI_RADAR_EXTRACTION_BUDGET_", service_subject="automation")
    engine = readonly_engine()
    try:
        with Session(engine, autoflush=False, expire_on_commit=False) as session:
            inputs = prepare(session, cfg)
            session.expunge_all()
    finally:
        engine.dispose()
    compare(*inputs, target)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001
        print(
            f"对照未完成（{type(exc).__name__}），请检查新目录、生产预算配置、可用额度和符合长度限制的快照。",
            file=sys.stderr,
        )
        sys.exit(1)
