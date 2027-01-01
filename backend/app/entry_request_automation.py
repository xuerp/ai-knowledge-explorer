"""Handle entry requests automatically so staff only review the resulting facts.

Every request kind (release discovery, verification, decision evidence, visitor
suggestion) carries an official HTTPS page. The automation fetches that page
through the allow-listed fetcher, extracts facts with the same budgeted model
and quality gate as scheduled extraction, and records what happened. Facts
enter the ordinary review queue; nothing is published by this step itself.
"""

import hashlib
import json
from datetime import datetime, timedelta
from typing import Literal
from urllib.parse import urlsplit

from sqlalchemy import case, or_, select
from sqlalchemy.orm import Session

from .database import EntryRequestRecord, SourceRecord
from .extraction import REQUEST_SOURCE_PREFIX
from .ingestion import normalize_source_url
from .new_models import vendor_for_host

EntryRequestKind = Literal["release", "verification", "evidence", "visitor"]
AutoState = Literal["candidates", "no-evidence", "failed", "skipped"]

RELEASE_PREFIXES = ("官方目录发现新模型：", "Official release discovery:")
VERIFY_PREFIX = "用户请求核验"
EVIDENCE_PREFIX = "决策资料补充请求"
# A failed request is retried at most this many times, a day apart.
MAX_AUTO_ATTEMPTS = 3
RETRY_AFTER = timedelta(hours=24)
# The placeholder used when a verification request had no official page.
PLACEHOLDER_HOSTS = {"airadar.rainza.cn"}


def request_kind(row: EntryRequestRecord) -> EntryRequestKind:
    if row.kind:
        return row.kind
    reason = row.reason or ""
    if reason.startswith(RELEASE_PREFIXES):
        return "release"
    if reason.startswith(VERIFY_PREFIX) or (row.name or "").startswith("核验："):
        return "verification"
    if reason.startswith(EVIDENCE_PREFIX):
        return "evidence"
    return "visitor"


# Shown on waiting requests while the model budget refuses calls. Kept short: the
# operations panel says which setting to change.
BUDGET_WAIT_DETAILS = {
    "budget-month-expired": "抽取预算的月份已过期",
    "budget-calls-exhausted": "抽取预算的调用次数已用完",
    "budget-amount-exhausted": "抽取预算的金额已用完",
    "budget-daily-exhausted": "抽取预算今天的次数已用完",
    "budget-changed": "抽取预算的配置改过，需要换一个预算 ID",
    "budget-locked": "抽取预算因用量对不上账已锁定",
}
BUDGET_WAIT_PREFIX = "因模型预算暂停而等待："


def mark_budget_wait(session: Session, reason: str | None) -> int:
    """Say on every untried open request that it waits for the budget, not a person.

    The state stays untried, so the next cycle with a usable budget picks it up.
    """
    detail = BUDGET_WAIT_PREFIX + BUDGET_WAIT_DETAILS.get(reason or "", "抽取预算暂时不可用") + "。"
    rows = session.scalars(
        select(EntryRequestRecord).where(
            EntryRequestRecord.status.in_(("pending", "in-review")),
            EntryRequestRecord.auto_state.is_(None),
        )
    ).all()
    changed = 0
    for row in rows:
        if row.auto_detail != detail:
            row.auto_detail = detail
            row.version += 1
            changed += 1
    return changed


def clear_budget_wait(session: Session) -> None:
    """Drop the budget note once a cycle reaches requests again; a refusal re-marks it."""
    for row in session.scalars(
        select(EntryRequestRecord).where(
            EntryRequestRecord.auto_state.is_(None),
            EntryRequestRecord.auto_detail.startswith(BUDGET_WAIT_PREFIX),
        )
    ):
        row.auto_detail = None
        row.version += 1


def request_source_id(row: EntryRequestRecord) -> str:
    digest = hashlib.sha256(normalize_source_url(row.source_url).encode()).hexdigest()[:16]
    return f"{REQUEST_SOURCE_PREFIX}{digest}"


def automation_candidates(session: Session, now: datetime, limit: int) -> list[EntryRequestRecord]:
    """Open requests not yet tried, or failed ones due for a retry, oldest first."""
    if limit <= 0:
        return []
    retry_before = now - RETRY_AFTER
    return list(
        session.scalars(
            select(EntryRequestRecord)
            .where(
                EntryRequestRecord.status.in_(("pending", "in-review")),
                or_(
                    EntryRequestRecord.auto_state.is_(None),
                    (EntryRequestRecord.auto_state == "failed")
                    & (EntryRequestRecord.auto_attempts < MAX_AUTO_ATTEMPTS)
                    & (EntryRequestRecord.auto_attempted_at <= retry_before),
                    # Skips cost no slot; recheck daily so a newly allowed host is picked up.
                    (EntryRequestRecord.auto_state == "skipped")
                    & (EntryRequestRecord.auto_attempted_at <= retry_before),
                ),
            )
            .order_by(
                case((EntryRequestRecord.auto_state.is_(None), 0), else_=1),
                EntryRequestRecord.created_at.asc(),
                EntryRequestRecord.id,
            )
            .limit(limit)
        )
    )


def collection_url(url: str) -> str:
    """The page automation reads for a request URL.

    A GitHub repository home page is mostly navigation and github.com is not on
    the collection allow-list; its README is the same official text, served by
    raw.githubusercontent.com from the default branch (HEAD).
    """
    parsed = urlsplit(url or "")
    parts = [part for part in parsed.path.split("/") if part]
    if (
        parsed.scheme == "https"
        and (parsed.hostname or "").casefold() in {"github.com", "www.github.com"}
        and len(parts) == 2
        and not parsed.query
    ):
        owner, repo = parts[0], parts[1].removesuffix(".git")
        return f"https://raw.githubusercontent.com/{owner}/{repo}/HEAD/README.md"
    return url


def skip_reason(row: EntryRequestRecord, allowed: tuple[str, ...]) -> str | None:
    """Why a request cannot be handled automatically, in Chinese, or None."""
    parsed = urlsplit(collection_url(row.source_url or ""))
    host = (parsed.hostname or "").casefold()
    if parsed.scheme != "https" or not host or host in PLACEHOLDER_HOSTS:
        return "没有可访问的官方页面，需要人工找到来源后处理。"
    if not any(host == item or host.endswith(f".{item}") for item in allowed):
        if host == "deepseek-harness.github.io":
            return "已核实待放行：官方仓库 https://github.com/deepseek-ai/deepseek-harness 指向该文档，请核对采集允许名单配置。"
        return f"来源待核实：域名 {host} 不在采集允许名单里，请先核实归属。"
    return None


def reopen_allowed_skips(session: Session, allowed: tuple[str, ...]) -> list[EntryRequestRecord]:
    """Open requests skipped only because their host was not allowed, and now is."""
    rows = session.scalars(
        select(EntryRequestRecord).where(
            EntryRequestRecord.status.in_(("pending", "in-review")),
            EntryRequestRecord.auto_state == "skipped",
        )
    ).all()
    return [row for row in rows if skip_reason(row, allowed) is None]


def request_source(session: Session, row: EntryRequestRecord, now: datetime) -> SourceRecord:
    """Reuse the registered source for this page, or register a request-owned one.

    A request-owned source is active for extraction scope only: it is never put on
    the collection schedule, so it does not add recurring fetches.
    """
    url = collection_url(row.source_url)
    target = normalize_source_url(url)
    for existing in session.scalars(select(SourceRecord)):
        if normalize_source_url(existing.url) == target:
            return existing
    source = SourceRecord(
        id=request_source_id(row),
        url=url.rstrip("/"),
        title=f"收录请求：{row.name}"[:500],
        publisher=vendor_for_host(urlsplit(row.source_url).hostname)
        or urlsplit(row.source_url).hostname
        or "official",
        active=True,
        fetch_enabled=False,
        fetch_interval_minutes=1440,
        next_fetch_at=None,
        created_at=now,
    )
    session.add(source)
    session.flush()
    return source


def record_outcome(
    row: EntryRequestRecord,
    state: AutoState,
    detail: str,
    now: datetime,
    candidate_ids: list[str] | None = None,
) -> None:
    if state == "failed" and row.auto_detail != detail:
        row.auto_attempts = 0
    row.auto_state = state
    row.auto_detail = detail[:2000]
    row.auto_attempted_at = now
    if state != "skipped":
        row.auto_attempts = (row.auto_attempts or 0) + 1
    if state == "failed" and row.auto_attempts >= MAX_AUTO_ATTEMPTS:
        row.auto_detail = "同一原因连续失败三次，已转人工处理。" + detail
    if candidate_ids is not None:
        row.candidate_ids_json = json.dumps(candidate_ids)
    if state == "candidates" and row.status == "pending":
        # Candidates exist; the request now waits on their review.
        row.status = "in-review"
    row.version += 1


def rewrite_legacy_release_reasons(session: Session) -> int:
    """Give release requests queued with the English wording the Chinese one."""
    legacy = RELEASE_PREFIXES[1]
    rows = session.scalars(
        select(EntryRequestRecord).where(
            EntryRequestRecord.kind.is_(None), EntryRequestRecord.reason.startswith(legacy)
        )
    ).all()
    for row in rows:
        publisher = row.reason.removeprefix(legacy).split(".", 1)[0].strip() or "官方"
        row.reason = (
            f"{RELEASE_PREFIXES[0]}{publisher} 官方模型目录出现新型号，请核对型号和发布范围。"
        )
    if rows:
        session.commit()
    return len(rows)


def close_reviewed_requests(session: Session, now: datetime, visible=None) -> int:
    from .database import DecisionEvidenceRequestRecord, ReviewJobRecord
    from .request_audit import finish
    from .request_identity import matches

    closed = 0
    for row in session.scalars(
        select(EntryRequestRecord)
        .where(
            EntryRequestRecord.status.in_(("pending", "in-review")),
            EntryRequestRecord.auto_state.in_(("candidates", "no-evidence")),
        )
        .with_for_update()
    ):
        if (
            json.loads(row.context_json or "{}").get("manualReview")
            or json.loads(row.context_json or "{}").get("inventory")
            or row.origin in (None, "unknown")
            or request_kind(row) not in ("visitor", "release")
            or session.get(DecisionEvidenceRequestRecord, row.id)
        ):
            continue
        ids = set(json.loads(row.candidate_ids_json or "[]"))
        jobs = list(session.scalars(select(ReviewJobRecord).where(ReviewJobRecord.id.in_(ids))))
        if len(jobs) != len(ids) or any(j.status not in ("approved", "rejected") for j in jobs):
            continue
        options = matches(session, row.name, json.loads(row.context_json or "{}").get("vendor"))
        if len(options) != 1 or not options[0]["reliable"]:
            continue
        target = options[0]["id"]
        if visible is not None and target not in visible:
            continue
        if request_kind(row) == "release" and row.entity_type == "model":
            from .database import KnowledgeEntityRecord

            model = session.get(KnowledgeEntityRecord, target)
            if not model or not model.family_id or visible is None:
                continue
        if row.target_id and row.target_id != target:
            continue
        if jobs and not any(j.entity_id == target and j.status == "approved" for j in jobs):
            continue
        from .entry_request_models import request_category

        if (row.entity_type == "organizations") != (options[0]["type"] == "company"):
            continue
        if not request_category(row.entity_type) or (row.entity_type == "model") != (
            options[0]["type"] == "model"
        ):
            continue
        finish(
            session,
            row,
            "resolved",
            target,
            "已新建" if row.target_id else "已关联",
            "官方页面与目录对象唯一匹配",
            "automation@ai-radar.local",
            now,
        )
        closed += 1
    if closed:
        session.commit()
    return closed
