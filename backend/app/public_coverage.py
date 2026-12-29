"""Aggregate public evidence and review counts without loading research records."""

from collections import defaultdict
from datetime import UTC, datetime

from sqlalchemy import func, select

from .database import ReviewJobRecord
from .decision_comparison import fields_for_claim
from .decision_constraints import current_claims
from .entity_taxonomy import model_kind

TEMPLATES = {
    "通用模型": "reasoning:推理 coding:编程 input-modalities:输入 output-modalities:输出 tools:工具调用 context:上下文 structured-output:结构化输出",
    "图像与视频生成": "resolution:分辨率 editing:编辑 reference-image:参考图 duration:时长 keyframes:首尾帧 audio:音频",
    "语音与音频": "recognition:识别 synthesis:合成 languages:语言 voices:音色 real-time:实时性 cloning:克隆限制",
    "向量与重排": "context:输入长度 dimensions:维度 languages:语种 document-count:文档数 retrieval:检索或排序评测",
    "应用与智能体": "tasks:可完成任务 files:文件 integrations:集成 permissions:执行权限 platform:平台 plan:套餐",
    "平台、框架与组件": "deployment:部署 compatibility:兼容接口 dependencies:依赖 license:授权 data-handling:数据处理边界",
}
COMMON = " limits:限制 api-price:价格 product-entry:接入 lifecycle:生命周期"


def category(e):
    if e.type in ("application", "agent"):
        return "应用与智能体"
    if e.type in ("framework", "api", "tool"):
        return "平台、框架与组件"
    if e.type != "model":
        return None
    kind = e.model_kind or model_kind(e)
    if kind in {"image", "video"}:
        return "图像与视频生成"
    if kind in {"speech", "music"}:
        return "语音与音频"
    if kind == "embedding":
        return "向量与重排"
    directory = e.directory
    tags = (
        " ".join([directory.directory_id, directory.subtype_id or "", *directory.use_ids]).lower()
        if directory
        else ""
    )
    for words, label in [
        (("embedding", "rerank", "vector"), "向量与重排"),
        (("speech", "audio", "voice", "tts", "asr"), "语音与音频"),
        (
            ("image-generation", "video-generation", "text-to-image", "text-to-video"),
            "图像与视频生成",
        ),
    ]:
        if any(w in tags for w in words):
            return label
    return "通用模型"


def coverage(session, snapshot):
    groups = defaultdict(set)
    for e in snapshot.entities:
        groups[category(e)].add(e.id)
    values = defaultdict(set)
    valid = current_claims(snapshot.claims, snapshot)
    for claim in [*valid, *(c for c in snapshot.claims if c.confidence == "conflict")]:
        dims = {d for d, _ in fields_for_claim(claim, official_specs=True)}
        predicate = (claim.predicate or "").replace("_", "-").lower()
        dims.add(
            {
                "tool-calling": "tools",
                "function-calling": "tools",
                "input-modality": "input-modalities",
                "context-window": "context",
                "output-modality": "output-modalities",
            }.get(predicate, predicate)
        )
        value = (claim.object_or_value or "").strip().lower()
        for d in dims:
            if claim.confidence == "conflict" or value in {"unknown", "unverified", "未知"}:
                state = "unknown"
            elif value in {"false", "no", "unsupported", "not supported", "不支持"}:
                state = "negative"
            elif value or d != predicate:
                state = "known"
            else:
                state = "unknown"
            values[claim.entity_id, d].add(state)
    rows = []
    for group, template in TEMPLATES.items():
        ids = groups[group]
        for part in (template + COMMON).split():
            d, label = part.split(":")
            states = [values.get((i, d)) for i in ids]
            known = states.count({"known"})
            negative = states.count({"negative"})
            rows.append(
                {
                    "group": group,
                    "label": label,
                    "known": known,
                    "negative": negative,
                    "unknown": len(ids) - known - negative,
                }
            )
    counts = dict(
        session.execute(
            select(ReviewJobRecord.status, func.count()).group_by(ReviewJobRecord.status)
        ).all()
    )
    return {
        "rows": rows,
        "at": datetime.now(UTC),
        "facts": len({c.id for c in valid}),
        "reviews": sum(counts.values()),
        "rejected": counts.get("rejected", 0),
    }
