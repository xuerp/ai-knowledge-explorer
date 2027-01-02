import hashlib
import json
import re
import unicodedata
from datetime import UTC, date, timedelta, timezone
from decimal import Decimal

from sqlalchemy import select, text, update

from .claim_normalization import canonical_predicate, canonical_value, is_dated_event_predicate
from .database import ReviewJobRecord
from .extraction_meaning import SUPPORT_PREDICATES
from .model_lifecycle import is_lifecycle_predicate
from .quality import claim_semantic_fingerprint
from .review_feedback import policy, revised_sources
from .schemas import Claim, Evidence

DATE = re.compile(r"(?<!\d)(\d{4})[-年/.](\d{1,2})[-月/.](\d{1,2})日?(?!\d)")
OFFER = re.compile(
    r"赠送|新客|新用户|领取|优惠码|抽奖|拉新|促销|活动|giveaway|promo|campaign|new customers|bonus|coupon",
    re.IGNORECASE,
)
HISTORY = re.compile(
    r"曾经?|当时|此前|首次|发布|下线|退役|已于|previously|formerly|could claim|launched|released|first became",
    re.IGNORECASE,
)
MIXED = re.compile(
    r"支持|常规|长期|免费层|试用|上下文|价格|每月|每百万|有效至|权益|兑换|延期|延长|另有|同时|但是|此外|限制|配额|可用性|另可|\.\s+[A-Z]|[；;。!！?？]\s*\S|supports?|trial|free tier|context|price|monthly|per million|redeem|valid until|extended",
    re.IGNORECASE,
)
CAMPAIGN = re.compile(
    r"(?:活动(?:编号|代码|ID)?|campaign(?: id)?)\s*[:#：-]?\s*([a-z0-9_-]*\d[a-z0-9_-]*)",
    re.IGNORECASE,
)


def dates(value):
    try:
        return [date(*map(int, parts)) for parts in DATE.findall(value)]
    except ValueError:
        return []


def normalized(value):
    value = unicodedata.normalize("NFKC", value or "").casefold()

    def quantity(match):
        number, scale = match.groups()
        factor = {"万": 10000, "百万": 1000000, "million": 1000000, None: 1}[scale]
        return format((Decimal(number.replace(",", "")) * factor).normalize(), "f") + "token"

    value = re.sub(
        r"(\d+(?:,\d{3})*(?:\.\d+)?)\s*(百万|万|million)?\s*(?:tokens?|词元)", quantity, value
    )
    return re.sub(r"[\s，,。!！:：;；]+", "", value).strip(".")


def protected(claim):
    return (
        is_lifecycle_predicate(claim.predicate)
        or is_dated_event_predicate(claim.predicate)
        or bool(HISTORY.search(claim.text.zh + " " + claim.text.en))
    )


def exclusion(line, now):
    line = re.sub(
        r"[。.!！]\s+((?:UTC|GMT)[+-]\d{1,2}(?::?\d{2})?)$", r" \1", line, flags=re.IGNORECASE
    )
    if (
        HISTORY.search(line)
        or MIXED.search(line)
        or "\n" in line.strip()
        or re.search(
            r"\b(?:also|however|but|and)\b|[。！？；;].+|[|].*[|].*[|].*[|]",
            line.strip(),
            re.IGNORECASE,
        )
    ):
        return None
    if re.fullmatch(
        r"[\s*#-]*(?:立即注册[，, ]*参与抽奖|扫码参与抽奖|enter (?:the |our )?giveaway now)[!！。.\s]*",
        line,
        re.IGNORECASE,
    ):
        return "low_value"
    if not OFFER.search(line) or not re.search(
        r"领取|申领|报名|claim\b|apply\b|sign up", line, re.IGNORECASE
    ):
        return None
    window = dates(line)
    if len(window) not in (1, 2) or window != sorted(window):
        return None
    last = list(DATE.finditer(line))[-1]
    before, after = line[: last.start()], line[last.end() :]
    if not (
        re.search(
            r"(?:截止(?:到|日期)?|截至|最晚于|until|by|through|deadline)\s*[:：]?\s*$",
            before,
            re.IGNORECASE,
        )
        or re.match(r"\s*(?:前(?:可|请|领取|申领|报名)|截止)", after)
        or (
            len(window) == 2
            and re.fullmatch(
                r"\s*(?:至|到|—|~|–|through|to)\s*", DATE.split(before)[-1], re.IGNORECASE
            )
            and re.search(r"领取期|申请期|报名期|claim period|apply from", line, re.IGNORECASE)
        )
    ):
        return None
    if re.search(
        r"资格|成为|注册期间|更新|发布于|eligible|eligibility|published|updated|[0-9]:[0-9]|[0-9]时|\b(?:PST|PDT|EST|CST|ET|PT)\b",
        re.sub(r"(?:UTC|GMT)[+-]\d{1,2}:\d{2}", "", line, flags=re.IGNORECASE),
        re.IGNORECASE,
    ):
        return None
    zone = re.search(r"(?:UTC|GMT)([+-])(\d{1,2})(?::?(\d{2}))?", line, re.IGNORECASE)
    if zone:
        offset = (int(zone[2]) * 60 + int(zone[3] or 0)) * (1 if zone[1] == "+" else -1)
        if abs(offset) > 840:
            return None
    elif "北京时间" in line:
        offset = 480
    else:
        offset = 0
    if now.astimezone(timezone(timedelta(minutes=offset))).date() > window[-1]:
        return "outdated"
    return None


def excerpt(items):
    return [
        item.source_excerpt.strip()
        for item in items
        if item.source_excerpt and item.source_excerpt.strip()
    ]


def comparison_key(fp):
    # Broaden lookup only. A shared bucket is not sufficient to merge claims.
    return fp[0]


OPPOSITES = {
    frozenset(pair)
    for pair in (
        ("capability-added", "capability-removed"),
        ("supports", "does-not-support"),
        ("enabled", "disabled"),
        ("input-price", "output-price"),
        ("deprecated-on", "retired-on"),
    )
}


def similarity(a, b):
    def grams(text):
        text = normalized(text)
        return {text[i : i + 3] for i in range(len(text) - 2)}

    def score(x, y):
        left, right = grams(x), grams(y)
        return len(left & right) / max(1, len(left | right))

    return max(score(a.text.zh, b.text.zh), score(a.text.en, b.text.en))


def date_conflict(a, b):
    return any(
        x and y and x != y for x, y in ((a.valid_from, b.valid_from), (a.valid_to, b.valid_to))
    )


def scope_conflicts(a, b):
    if canonical_predicate(a.predicate) in SUPPORT_PREDICATES:
        for pattern in (
            r"不支持|不能|不允许|无法|禁止|尚未|不提供|\b(?:not|without|unsupported|cannot|never)\b",
            r"仅|只限|只可|\bonly\b",
            r"API|聊天|网页|控制台|客户端|移动端|\b(?:chat|web|console)\b",
            r"免费版|专业版|企业版|个人版|\b(?:pro|plus|enterprise|free|basic|team)\b",
        ):

            def qualifiers(claim, pattern=pattern):
                return {
                    m.casefold()
                    for m in re.findall(pattern, claim.text.zh + " " + claim.text.en, re.IGNORECASE)
                }

            if qualifiers(a) != qualifiers(b):
                return True

    for pattern in (
        r"新客|新用户|老客|老用户|现有用户",
        r"企业|个人|教育|学生|团队",
        r"中国大陆|欧洲|美国|日本|全球|海外|亚太|北美|中国区",
        r"网页端|移动端|客户端|API|控制台",
        r"\b(?:plus|pro|enterprise|team|free|business)\b",
        r"输入|输出",
        r"美元|人民币|欧元|日元",
    ):
        left = set(re.findall(pattern, a.text.zh.casefold(), re.IGNORECASE))
        right = set(re.findall(pattern, b.text.zh.casefold(), re.IGNORECASE))
        if left and right and left != right:
            return True
    return False


def same_event(a, b, left, right):
    if any(x and y and x != y for x, y in ((a.valid_from, b.valid_from), (a.valid_to, b.valid_to))):
        return False
    for x in left:
        for y in right:
            if any(
                d and ds and d not in {v.isoformat() for v in ds}
                for d, ds in (
                    (a.valid_from, dates(y)),
                    (a.valid_to, dates(y)),
                    (b.valid_from, dates(x)),
                    (b.valid_to, dates(x)),
                )
            ):
                continue
            if dates(x) and dates(y) and dates(x) != dates(y):
                continue
            if normalized(x) == normalized(y) and (dates(x) or CAMPAIGN.search(x)):
                return True
            code = CAMPAIGN.search(x)
            if (
                code
                and CAMPAIGN.search(y)
                and code[1].lower() == CAMPAIGN.search(y)[1].lower()
                and normalized(DATE.sub("", x)) == normalized(DATE.sub("", y))
            ):
                return True
    return False


def same_fact(claim, evidence, old, prior, exact, *, entity=None, previous_entity=None):
    left, right = excerpt(evidence), excerpt(prior)
    predicate = canonical_predicate(claim.predicate)
    previous = canonical_predicate(old.predicate)
    a, b = entity or claim.entity_id, previous_entity or old.entity_id
    if a and b and a != b:
        return False
    if date_conflict(claim, old) or frozenset((predicate, previous)) in OPPOSITES:
        return False
    if scope_conflicts(claim, old):
        return False
    if a and a == b and claim.predicate and old.predicate and claim.predicate != old.predicate:
        value = canonical_value(predicate, claim.object_or_value)
        if (
            value
            and value == canonical_value(previous, old.object_or_value)
            and similarity(claim, old) >= 0.85
        ):
            return True
    if predicate != previous and not (
        predicate in SUPPORT_PREDICATES and previous in SUPPORT_PREDICATES
    ):
        return False
    if not exact and (
        not claim.object_or_value
        or not old.object_or_value
        or normalized(claim.object_or_value) != normalized(old.object_or_value)
    ):
        return False
    if OFFER.search(" ".join([claim.predicate or "", old.predicate or "", *left, *right])):
        return bool(claim.object_or_value and old.object_or_value) and same_event(
            claim, old, left, right
        )
    shared = bool(set(map(normalized, left)).intersection(map(normalized, right)))
    if predicate != previous and not shared:
        return False
    if shared and all(
        not new or new == previous
        for new, previous in ((claim.valid_from, old.valid_from), (claim.valid_to, old.valid_to))
    ):
        return True
    if not exact:
        return False
    # A bare undated value in a different passage does not identify a price period.
    return not (
        not shared
        and not claim.valid_from
        and left
        and right
        and "price" in (claim.predicate or "").lower()
    )


def load_history(session, ids, lock=False, url=None):
    query = select(ReviewJobRecord).where(
        ReviewJobRecord.status == "rejected",
        ReviewJobRecord.entity_id.in_(ids) | ReviewJobRecord.entity_id.is_(None),
    )
    if url:
        query = select(ReviewJobRecord).where(
            ReviewJobRecord.status == "rejected",
            ReviewJobRecord.evidence_json.contains(url, autoescape=True),
        )
    if lock:
        query = query.order_by(ReviewJobRecord.id).with_for_update()
    inactive = revised_sources(session)
    history = {}
    for row in session.scalars(query.execution_options(populate_existing=True)):
        if row.id in inactive:
            continue
        claim = Claim.model_validate_json(row.claim_json)
        key = claim_semantic_fingerprint(claim, row.entity_id)[:2]
        history.setdefault(key, []).append(
            (
                row,
                claim,
                [Evidence.model_validate(i) for i in json.loads(row.evidence_json or "[]")],
            )
        )
    return history


def decision(history, entity_id, claim, evidence, retired_ids=frozenset()):
    fp = claim_semantic_fingerprint(claim, entity_id)
    hits = []
    conflict = None
    for row, old, prior in history.get(fp[:2], []):
        exact = fp == claim_semantic_fingerprint(old, row.entity_id)
        reason = policy(row.reason_category)
        if not reason and exact:
            hits.append(row)
            continue
        if row.reason_category == "retired_model" and (
            entity_id not in retired_ids or protected(claim)
        ):
            continue
        if not reason or not same_fact(claim, evidence, old, prior, exact):
            continue
        anchors = {normalized(x) for x in excerpt(prior)}
        if not anchors or not excerpt(evidence):
            continue
        new = any(
            i.type == "official"
            and i.source_excerpt
            and normalized(i.source_excerpt) not in anchors
            for i in evidence
        )
        if new and reason == "conflict":
            conflict = row
        if new and reason in {"unsupported_evidence", "fact_error", "entity_issue", "conflict"}:
            continue
        if reason == "fact_error" and (
            normalized(old.text.zh) != normalized(claim.text.zh)
            or old.valid_from != claim.valid_from
            or old.valid_to != claim.valid_to
        ):
            continue
        if reason == "entity_issue" and (
            row.entity_id != entity_id or normalized(old.subject) != normalized(claim.subject)
        ):
            continue
        if not OFFER.search(" ".join(excerpt(evidence))) and not anchors.intersection(
            normalized(x) for x in excerpt(evidence)
        ):
            continue
        hits.append(row)
    if conflict or len({policy(row.reason_category) for row in hits}) > 1:
        return "dispute", conflict or hits[0]
    return (
        ("rejected", max(hits, key=lambda r: (r.reviewed_at or r.created_at, r.id)))
        if hits
        else (None, None)
    )


def replacement(claim, entity_id, snapshot, now):
    kind = canonical_predicate(claim.predicate)
    if (
        kind not in {"default-model", "input-price", "output-price"}
        or protected(claim)
        or not entity_id
        or not claim.object_or_value
    ):
        return None
    official = {
        e.id: e.source_excerpt
        for e in snapshot.evidence
        if e.type == "official" and e.source_excerpt
    }
    current = []
    for other in snapshot.claims:
        if (
            other.entity_id != entity_id
            or canonical_predicate(other.predicate) != kind
            or not other.valid_from
            or not other.object_or_value
        ):
            continue
        today = now.astimezone(UTC).date().isoformat()
        if (
            not dates(other.valid_from)
            or other.valid_from > today
            or (other.valid_to and other.valid_to < today)
            or (claim.valid_from and other.valid_from <= claim.valid_from)
        ):
            continue
        if normalized(claim.subject) != normalized(other.subject):
            continue
        if not any(i in official for i in other.source_ids):
            continue
        current.append(other)
    if len({c.object_or_value for c in current}) != 1:
        return None
    for other in current:
        old, new = claim.object_or_value, other.object_or_value
        if old == new or old not in claim.text.zh:
            continue
        scope = normalized(claim.text.zh.replace(old, ""))
        if not scope or scope != normalized(other.text.zh.replace(new, "")):
            continue
        for key in other.source_ids:
            anchor = official.get(key, "")
            if (
                other.valid_from in anchor
                and not re.search(
                    r"拟|计划|争议|尚未|proposed|may replace|pending", anchor, re.IGNORECASE
                )
                and re.search(
                    re.escape(new)
                    + r"\s*(?:取代|替代|replaces)\s*"
                    + re.escape(old)
                    + r"(?![\w.-])",
                    anchor,
                    re.IGNORECASE,
                )
            ):
                return other.id
    return None


def serialize_writes(session):
    if session.get_bind().dialect.name == "postgresql":
        session.execute(text("SELECT pg_advisory_xact_lock(hashtext('review.extraction'))"))
    else:
        session.execute(
            update(ReviewJobRecord).where(False).values(version=ReviewJobRecord.version)
        )


def location(document, anchor):
    start = document.find(anchor) if anchor else -1
    return {
        "offset": start,
        "length": len(anchor),
        "dates": [d.isoformat() for d in dates(anchor)[:4]],
    }


def filter_text(content, document, now, stats, history):
    kept = []
    anchors = {}
    for rows in history.values():
        for row, claim, evidence in rows:
            if row.reason_category in {
                "outdated",
                "duplicate",
                "low_value",
            } and not protected(claim):
                for anchor in excerpt(evidence):
                    if (
                        normalized(anchor) in {normalized(claim.text.zh), normalized(claim.text.en)}
                        and (not OFFER.search(anchor) or CAMPAIGN.search(anchor) or dates(anchor))
                        and not MIXED.search(anchor)
                        and not re.search(r"[，,;|、]|\band\b|以及", anchor)
                    ):
                        anchors[anchor] = row.id
    seen = {}
    for rows in history.values():
        for row, _, evidence in rows:
            for anchor in excerpt(evidence):
                seen.setdefault(anchor, set()).add(policy(row.reason_category))
    for line in content.splitlines(keepends=True):
        part = line.strip()
        if not part:
            kept.append(line)
            continue
        stats["checked"] += 1
        match = (
            anchors.get(part)
            if len(seen.get(part, ())) == 1
            and ("\n" not in document.strip() or dates(part) or CAMPAIGN.search(part))
            else None
        )
        reason = exclusion(part, now) or ("rejected" if match else None)
        if not reason:
            kept.append(line)
            continue
        stats["removed"] += 1
        stats["characters"] += len(part)
        if len(stats["details"]) < 30:
            stats["details"].append({"reason": reason, "match": match, **location(document, part)})
        kept.append(line.replace(part, "", 1))
    return "".join(kept) if stats["removed"] else content


def revision(candidate, key):
    digest = hashlib.sha256(key.encode()).hexdigest()
    copy = candidate.model_copy(deep=True)
    copy.id = "revision-" + digest
    copy.claim.id = "revision-claim-" + digest
    for n, item in enumerate(copy.evidence):
        item.id = f"revision-evidence-{digest}-{n}"
        item.supports_claim_ids = [copy.claim.id]
    copy.claim.source_ids = [item.id for item in copy.evidence]
    return copy
