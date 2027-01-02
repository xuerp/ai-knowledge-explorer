"""Extract review leads from explicitly scoped official indexes."""

import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit, urlunsplit
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import func, or_, select

from .database import EntryRequestRecord, KnowledgeEntityRecord, SourceRecord
from .request_identity import classify, in_flight, matches, stable_key

OPENAI_RELEASE_ROOTS = ("s-openai-api-changelog", "s-openai-models")
OPENAI_RELEASE_SLUG = r"gpt-\d+(?:\.\d+)?-(?:astra|sol|terra|luna|pro)\Z"
MARKDOWN_LINK = re.compile(r"\[([^\]\r\n]{1,120})\]\(([^)\s]{1,512})\)")
RELEASE_REASON_PREFIX = "官方目录发现新模型："
# Requests queued before the Chinese wording; still counted and classified.
LEGACY_RELEASE_REASON_PREFIX = "Official release discovery:"
DISCOVERY_ROOTS = {
    "s-moonshot-research-index": ("www.kimi.ai", "/blog/", r"kimi-k"),
    **{
        source_id: ("developers.openai.com", "/api/docs/models/", OPENAI_RELEASE_SLUG)
        for source_id in OPENAI_RELEASE_ROOTS
    },
}


@dataclass(frozen=True)
class ReleaseDiscoveryResult:
    queued: int = 0
    deferred: bool = False


def discover_release_leads(session, source, document, current):
    policy = DISCOVERY_ROOTS.get(source.id)
    if policy is None or document.not_modified:
        return ReleaseDiscoveryResult()
    candidates, _ = directory_candidates(source, document, policy)
    if not candidates:
        return ReleaseDiscoveryResult()
    pending = session.scalar(
        select(func.count())
        .select_from(EntryRequestRecord)
        .where(
            EntryRequestRecord.status.in_(("pending", "in-review")),
            or_(
                EntryRequestRecord.kind == "release",
                EntryRequestRecord.kind.is_(None)
                & EntryRequestRecord.reason.startswith(RELEASE_REASON_PREFIX),
                EntryRequestRecord.kind.is_(None)
                & EntryRequestRecord.reason.startswith(LEGACY_RELEASE_REASON_PREFIX),
            ),
        )
    )
    limit = min(4, max(0, 50 - pending))
    count = 0
    for url, (label, slug) in candidates.items():
        key = str(uuid5(NAMESPACE_URL, url.rstrip("/")))
        if session.scalar(
            select(KnowledgeEntityRecord.id).where(KnowledgeEntityRecord.slug == slug).limit(1)
        ):
            continue
        if session.get(EntryRequestRecord, key) or session.scalar(
            select(SourceRecord.id).where(SourceRecord.url.in_([url, url.rstrip("/")])).limit(1)
        ):
            continue
        if matches(session, label, source.publisher) or in_flight(session, label, source.publisher):
            continue
        if count >= limit:
            return ReleaseDiscoveryResult(queued=count, deferred=True)
        session.add(
            EntryRequestRecord(
                id=key,
                name=label,
                active_key=stable_key(source.publisher, label),
                entity_type="model",
                source_url=url,
                version=1,
                status="pending",
                created_at=current,
                reason=f"{RELEASE_REASON_PREFIX}{source.publisher} 官方模型目录出现新型号，请核对型号和发布范围。",
            ).remember(
                "release",
                "directory",
                discoveredAt=source.url,
                objectType="目录线索",
                excerpt=label if label in document.content else None,
                vendor=source.publisher,
            )
        )
        count += 1
    return ReleaseDiscoveryResult(queued=count)


# Per extraction run: an unusual page must not flood the request list.
MAX_UNPLACED_RELEASE_LEADS = 4


def queue_unplaced_release(
    session, name: str, source, current, excerpt=None, published=None
) -> bool:
    """Record an announced model that extraction could not place in any family.

    The fact itself cannot be published without an entity, so instead of dropping
    it a release request is queued for a person. It is marked as needing a person
    up front: automation would only re-extract the same page with the same result.
    """
    name = " ".join((name or "").split())[:120]
    if len(name) < 2 or not source.url.startswith("https://"):
        return False
    key = str(uuid5(NAMESPACE_URL, f"{source.url.rstrip('/')}#{name.casefold()}"))
    if (
        session.get(EntryRequestRecord, key)
        or matches(session, name, source.publisher)
        or in_flight(session, name, source.publisher)
    ):
        return False
    slug = re.sub(r"[^a-z0-9]+", "-", name.casefold()).strip("-")
    if slug and session.scalar(
        select(KnowledgeEntityRecord.id).where(KnowledgeEntityRecord.slug == slug).limit(1)
    ):
        return False
    session.add(
        EntryRequestRecord(
            id=key,
            name=name,
            active_key=stable_key(source.publisher, name),
            entity_type="model" if classify(name, excerpt) == "独立型号" else "other",
            source_url=source.url,
            version=1,
            status="pending",
            created_at=current,
            reason=(f"{source.publisher} 页面中的候选 {name}，请核对对象及发布依据。"),
            auto_state="no-evidence",
            auto_detail="抽取未能确定对象归属，请核对来源和分类。",
            auto_attempted_at=current,
            auto_attempts=0,
        ).remember(
            "release",
            "extraction",
            discoveredAt=source.url,
            excerpt=excerpt,
            documentDate=str(published) if published else None,
            objectType=classify(name, excerpt),
            vendor=source.publisher,
        )
    )
    return True


def directory_candidates(source, document, policy):
    host, prefix, accepted_slug = policy
    openai_index = source.id in OPENAI_RELEASE_ROOTS
    rejected = set()
    links = document.links
    if openai_index and document.content_type == "text/markdown":
        links = tuple((url, label) for label, url in MARKDOWN_LINK.findall(document.content))
    candidates = {}
    for href, label in links:
        try:
            parsed = urlsplit(urljoin(document.final_url or source.url, href))
            slug = parsed.path.removeprefix(prefix).rstrip("/")
            if openai_index:
                slug = slug.removesuffix(".md")
            allowed_slug = (
                r"[a-z0-9]+(?:[.-][a-z0-9]+)*" if openai_index else r"[a-z0-9]+(?:-[a-z0-9]+)*"
            )
            if (
                parsed.scheme != "https"
                or parsed.hostname != host
                or parsed.username
                or parsed.password
                or parsed.port not in {443, None}
                or parsed.query
                or not parsed.path.startswith(prefix)
            ):
                continue
            if not re.fullmatch(allowed_slug, slug) or not re.match(accepted_slug, slug):
                rejected.add(slug)
                continue
        except ValueError:
            continue
        url = urlunsplit(("https", host, prefix + slug + "/", "", ""))
        if openai_index or host == "www.kimi.ai":
            url = url.rstrip("/")
        display_name = label if label.lower() != "view model card" else slug.replace("-", " ")
        candidates[url] = (display_name[:120], slug)
    return candidates, rejected
