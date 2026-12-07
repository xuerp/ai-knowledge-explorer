"""Staff split a verification request into parts and judge each part on its own.

A user asks to verify one sentence, but a sentence often bundles several claims,
some right and some not. Splitting is manual (no model call). Each part records
whether the source states it, supports it only by inference, contradicts it, or
no source was found. Nothing is published here; facts still go through review.
"""

import json
from datetime import UTC, datetime
from typing import Literal

from fastapi import HTTPException
from pydantic import Field, HttpUrl, field_validator, model_validator
from sqlalchemy.orm import Session

from .database import EntryRequestRecord
from .schemas import CamelModel

Verdict = Literal["pending", "stated", "inferred", "contradicted", "unfound"]
MAX_PARTS = 8
# Matches the inferred-approval rule in review: say how the conclusion follows.
MIN_INFERENCE_NOTE = 10


class VerificationPart(CamelModel):
    text: str = Field(min_length=2, max_length=300)
    verdict: Verdict = "pending"
    source_url: HttpUrl | None = Field(default=None, max_length=2048)
    quote: str = Field(default="", max_length=1000)
    note: str = Field(default="", max_length=1000)

    @field_validator("text", "quote", "note", mode="before")
    @classmethod
    def trim(cls, value):
        return value.strip() if isinstance(value, str) else value

    @field_validator("source_url")
    @classmethod
    def require_https(cls, value):
        if value is not None and (value.scheme != "https" or value.username or value.password):
            raise ValueError("请填写不含登录凭据的 HTTPS 来源。")
        return value

    @model_validator(mode="after")
    def require_grounds(self):
        # The quote is optional: the source address is what lets a reader check it.
        if self.verdict in {"stated", "inferred", "contradicted"} and self.source_url is None:
            raise ValueError("判断为有出处时，要填来源地址。")
        if self.verdict == "inferred" and len(self.note) < MIN_INFERENCE_NOTE:
            raise ValueError(
                f"根据原文推断时，请用至少 {MIN_INFERENCE_NOTE} 个字说明怎么推出来的。"
            )
        if self.verdict == "unfound" and len(self.note) < 2:
            raise ValueError("找不到来源时，请写明查过哪些地方。")
        return self


class VerificationPartsUpdate(CamelModel):
    version: int = Field(ge=1)
    parts: list[VerificationPart] = Field(max_length=MAX_PARTS)


VERDICT_LABELS = {
    "stated": "原文支持",
    "inferred": "根据原文推断",
    "contradicted": "与来源不符",
    "unfound": "找不到来源",
}


def stored_parts(row: EntryRequestRecord) -> list[VerificationPart]:
    return [
        VerificationPart.model_validate(item)
        for item in json.loads(row.verification_parts_json or "[]")
    ]


def open_parts(row: EntryRequestRecord) -> int:
    return sum(part.verdict == "pending" for part in stored_parts(row))


def outcome(parts: list[VerificationPart]) -> str | None:
    """One line for the owner, e.g. "2 项原文支持，1 项与来源不符"."""
    judged = [part for part in parts if part.verdict != "pending"]
    if not judged:
        return None
    counts = {key: sum(p.verdict == key for p in judged) for key in VERDICT_LABELS}
    return "，".join(f"{n} 项{VERDICT_LABELS[key]}" for key, n in counts.items() if n)


def suggested_note(parts: list[VerificationPart]) -> str:
    """A reviewer note listing each part and its verdict, to close the request with."""
    lines = []
    for index, part in enumerate(parts, start=1):
        label = VERDICT_LABELS.get(part.verdict, "未判断")
        detail = f"（{part.note}）" if part.note else ""
        lines.append(f"{index}. {part.text}：{label}{detail}")
    return "逐项核验：\n" + "\n".join(lines)


def save_parts(
    session: Session, request_id: str, payload: VerificationPartsUpdate, actor: str
) -> EntryRequestRecord:
    from .entry_request_automation import request_kind

    row = session.get(EntryRequestRecord, request_id)
    if not row:
        raise HTTPException(404, "收录请求不存在。")
    if request_kind(row) != "verification":
        raise HTTPException(422, "只有核验请求可以拆成单项判断。")
    if row.status not in {"pending", "in-review"}:
        raise HTTPException(409, "该请求已结束处理。")
    if row.version != payload.version:
        raise HTTPException(409, "请求已被其他审核人更新，请刷新后重试。")
    row.verification_parts_json = json.dumps(
        [part.model_dump(mode="json") for part in payload.parts], ensure_ascii=False
    )
    if row.status == "pending" and payload.parts:
        row.status = "in-review"
    row.reviewed_by = actor
    row.reviewed_at = datetime.now(UTC)
    row.version += 1
    session.commit()
    session.refresh(row)
    return row


def require_parts_judged(row: EntryRequestRecord) -> None:
    """A split request is closed only after every part has a verdict."""
    remaining = open_parts(row)
    if remaining:
        raise HTTPException(422, f"还有 {remaining} 项没有判断，判断完再结束这条请求。")
