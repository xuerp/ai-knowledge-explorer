"""Bind a statement to its own supplied evidence, never to an adjacent product."""

import re

from .decision_constraints import constraint_failures
from .decision_licenses import commercial_status

# Only split independent clauses. An introductory phrase belongs to the first one.
_BREAK = re.compile(
    r"[，；;。]|,(?!\d)|\.\s+|\b(?:and|but|while|whereas)\b|而|但|以及", re.IGNORECASE
)
_NUMBER = re.compile(r"\d+(?:,\d{3})*(?:\.\d+)?")
_NEGATIVE = re.compile(
    r"不支持|不允许|禁止|不能|不具备|\b(?:not|cannot|never|unsupported|prohibited)\b", re.IGNORECASE
)
_MODALITIES = {
    "audio": r"音频|语音|音訊|\baudio\b|\bspeech\b",
    "video": r"视频|\bvideo\b",
    "image": r"图像|图片|截图|\b(?:images?|screenshots?)\b",
    "text": r"文本|文字|\btext\b",
}
_COMMERCIAL = re.compile(r"商用|商业使用|\bcommercial", re.IGNORECASE)
_CAPABILITY = re.compile(
    r"支持|可用|输入|具备|接受|处理|\b(?:supports?|accepts?|input|process(?:es)?)\b", re.IGNORECASE
)
_VERIFY = re.compile(
    r"核对|待确认|验证|试用|实测|检查|是否|尚不确定|未核验|\b(?:check|test|verify|try|confirm|whether|unknown)\b",
    re.IGNORECASE,
)


_FOLLOW_UP = re.compile(
    r"尚未|未确认|未知|不确定|询问|咨询|核实|确认|\b(?:ask|contact|unclear|not yet)\b",
    re.IGNORECASE,
)


def unverified_condition(text, context, section, subjects=None):
    """An unverified assertion cannot stand in for a required structured field."""
    if not context or _VERIFY.search(text):
        return False
    if section in ("gaps", "first_steps") and (_FOLLOW_UP.search(text) or subjects(text) == set()):
        return False
    if context.commercial_use_required and _COMMERCIAL.search(text):
        return True
    return bool(
        (section in ("gaps", "first_steps") or _CAPABILITY.search(text))
        and any(
            re.search(pattern, text, re.IGNORECASE)
            for key, pattern in _MODALITIES.items()
            if key in context.input_modalities
        )
    )


def conflicting_ids(citations):
    seen = {}
    conflicts = set()
    for item in citations:
        claim = item.claim
        if seen.setdefault(claim.id, claim) != claim or not item.evidence:
            conflicts.add(claim.id)
    return conflicts


_FEATURES = (
    r"时间戳|\btimestamps?\b",
    r"工具调用|\btool calling\b",
    r"结构化输出|\bstructured output\b",
    *_MODALITIES.values(),
)
_TIERS = re.compile(r"\b(?:basic|free|plus|pro|enterprise|team)\b", re.IGNORECASE)
_CHAT = re.compile(r"聊天(?:入口|产品|界面|端)?|\bchat(?:bot)?\b", re.IGNORECASE)
_API = re.compile(r"API", re.IGNORECASE)


def explicit_mismatch(text, claims):
    """Reject explicit differences in the same clause, without inferring synonyms."""
    if not _CAPABILITY.search(text) and not _NEGATIVE.search(text):
        return False
    required = [pattern for pattern in _FEATURES if re.search(pattern, text, re.IGNORECASE)]
    tiers = set(_TIERS.findall(text.lower()))
    negative = bool(_NEGATIVE.search(text))
    for pattern in required or [None]:
        matches = []
        for claim in claims:
            evidence = " ".join((claim.text.en, claim.text.zh, claim.object_or_value or ""))
            if pattern and not re.search(pattern, evidence, re.IGNORECASE):
                continue
            if tiers and not tiers <= set(_TIERS.findall(evidence.lower())):
                continue
            if (_CHAT.search(text) and _API.search(evidence) and not _CHAT.search(evidence)) or (
                _API.search(text) and _CHAT.search(evidence) and not _API.search(evidence)
            ):
                continue
            matches.append(bool(_NEGATIVE.search(evidence)))
        if not matches or any(sign != negative for sign in matches):
            return True
    return False


def _condition_problem(text, entity, claims, context):
    """Only a matching reviewed field can establish a requested capability."""
    if explicit_mismatch(text, claims):
        return True
    negative = bool(_NEGATIVE.search(text))
    if _COMMERCIAL.search(text):
        permissions = (
            {commercial_status(claim, context) for claim in claims}
            if context
            else {c.object_or_value for c in claims if c.predicate == "commercial_use"}
        )
        required = "prohibited" if negative else "allowed"
        if (
            context and context.commercial_use_required or permissions & {"allowed", "prohibited"}
        ) and (required not in permissions or {"allowed", "prohibited"} <= permissions):
            return True
    if context and context.input_modalities or _CAPABILITY.search(text):
        for modality, pattern in _MODALITIES.items():
            if not re.search(pattern, text, re.IGNORECASE):
                continue
            if context and modality in context.input_modalities:
                focused = context.model_copy(update={"input_modalities": [modality]})
                if negative or "input-modality-unverified" in constraint_failures(
                    entity, claims, focused
                ):
                    return True
            elif negative and any(
                c.predicate == "input_modality" and c.object_or_value == modality for c in claims
            ):
                return True
    return False


class CitationScope:
    def __init__(self, entities, citations, context, mentions):
        self.entities = entities
        self.context = context
        self.mentions = mentions
        self.citations = {item.claim.id: item for item in citations}
        self.conflicts = conflicting_ids(citations)
        names = {}
        for entity in entities.values():
            for name in (entity.name.zh, entity.name.en, *(entity.aliases or [])):
                if name and name.strip():
                    names.setdefault(name.strip().casefold(), set()).add(entity.id)
        self.names = sorted(names.items(), key=lambda item: -len(item[0]))

    def _resolve(self, text):
        # Mask only whole matches. One known version must not mask another
        # occurrence of the same prefix inside an unknown version.
        remaining = re.sub(r"\.(?=\s|$)", " ", text.casefold())
        found = set()
        for name, ids in self.names:
            if name not in remaining:
                continue
            for start, end, extended in self.mentions(remaining, name):
                if extended or len(ids) != 1:
                    return None, remaining
                found.update(ids)
                remaining = remaining[:start] + " " * (end - start) + remaining[end:]
        return found, remaining

    def subjects(self, text):
        return self._resolve(text)[0]

    def clauses(self, text):
        parts = []
        prefix = ""
        for part in _BREAK.split(text):
            if not part.strip():
                continue
            owners = self.subjects(part)
            if owners is None or len(owners) > 1:
                return []
            if not owners:
                if parts:
                    parts[-1][1] += " " + part
                else:
                    prefix += part + " "
                continue
            owner = next(iter(owners))
            # A name alone is not a proposition.
            if any(part.strip().casefold() == name for name, ids in self.names if owner in ids):
                return []
            parts.append([owner, prefix + part])
            prefix = ""
        return parts

    def problem(self, line, texts, candidate, shared, check_values, section):
        if line.basis != "verified":
            if any(
                unverified_condition(text, self.context, section, self.subjects) for text in texts
            ):
                return "condition-unsupported"
            return None
        owners = {}
        for key in line.claim_ids:
            item = self.citations.get(key)
            if key in self.conflicts or not item or item.claim.entity_id not in self.entities:
                return "citation-owner-unknown"
            owners.setdefault(item.claim.entity_id, []).append(key)
        if not owners:
            return "citation-owner-unknown"
        if candidate and candidate not in owners:
            return "citation-owner-mismatch"
        polarities = []
        for text in texts:
            explicit = self.subjects(text)
            if explicit is None:
                return "citation-owner-unknown"
            if len(owners) == 1:
                default = {candidate} if candidate else shared
                if (explicit or default) != owners.keys():
                    return "citation-owner-mismatch" if explicit else "citation-owner-unknown"
                parts = [(next(iter(owners)), text)]
            else:
                parts = self.clauses(text)
                if {p[0] for p in parts} != owners.keys():
                    return "comparison-unresolved"
            signs = {}
            for owner, clause in parts:
                ids = owners[owner]
                claims = [self.citations[key].claim for key in ids]
                if len(owners) > 1:
                    evidence = " ".join(
                        value
                        for c in claims
                        for value in (
                            c.text.zh,
                            c.text.en,
                            c.object_or_value,
                            c.valid_from,
                            c.valid_to,
                        )
                        if value
                    )
                    _, business_text = self._resolve(clause)
                    if check_values(clause, ids) or set(_NUMBER.findall(business_text)) - set(
                        _NUMBER.findall(evidence)
                    ):
                        return "comparison-unresolved"
                    signs.setdefault(owner, set()).add(bool(_NEGATIVE.search(clause)))
                if _condition_problem(clause, self.entities[owner], claims, self.context):
                    return "condition-unsupported"
            polarities.append(signs)
        if any(sign != polarities[0] for sign in polarities):
            return "comparison-unresolved"
        return None
