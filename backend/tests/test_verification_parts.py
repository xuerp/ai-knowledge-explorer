from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.database import AuditLogRecord, EntryRequestRecord
from app.knowledge_checks import VERIFY_REASON_PREFIX
from app.main import create_app

from .test_entry_requests import HEADERS, settings

URL = "https://docs.example.com/glm"


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        with client.app.state.database.session() as session:
            for request_id, reason in (("v1", VERIFY_REASON_PREFIX), ("r1", "收录这个新模型：")):
                session.add(
                    EntryRequestRecord(
                        id=request_id,
                        name=("核验：GLM" if request_id == "v1" else "GLM-4.6"),
                        entity_type="model",
                        source_url=URL,
                        reason=reason + "GLM-4.6 支持 200K 上下文并开源。",
                        status="pending",
                        created_at=datetime.now(UTC),
                        version=1,
                    )
                )
            session.commit()
        yield client


def save(client, parts, version=1, request_id="v1"):
    return client.put(
        f"/api/v2/admin/entry-requests/{request_id}/verification-parts",
        headers=HEADERS,
        json={"version": version, "parts": parts},
    )


def decide(client, version, status="resolved"):
    body = {"status": status, "version": version, "reviewerNote": "逐项核对完毕。"}
    return client.patch("/api/v2/admin/entry-requests/v1", headers=HEADERS, json=body)


def test_parts_are_saved_and_shown_with_the_request(client):
    response = save(client, [{"text": "支持 200K 上下文"}, {"text": "权重开源"}])
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "in-review" and body["version"] == 2
    assert [part["verdict"] for part in body["verificationParts"]] == ["pending", "pending"]
    with client.app.state.database.session() as session:
        actions = set(session.scalars(select(AuditLogRecord.action)))
        assert "entry-request.verification-parts" in actions


def test_a_sourced_verdict_needs_only_the_address(client):
    no_source = [{"text": "支持 200K 上下文", "verdict": "stated", "quote": "200K context"}]
    assert save(client, no_source).status_code == 422
    # Quote and notes are optional on every verdict.
    parts = [
        {"text": "支持 200K 上下文", "verdict": "stated", "sourceUrl": URL},
        {"text": "权重开源", "verdict": "inferred", "sourceUrl": URL},
        {"text": "适合行业黑话", "verdict": "unfound"},
    ]
    assert save(client, parts).status_code == 200


def test_the_request_closes_only_after_every_part_is_judged(client):
    parts = [
        {
            "text": "支持 200K 上下文",
            "verdict": "stated",
            "sourceUrl": URL,
            "quote": "200K context",
        },
        {"text": "权重开源"},
    ]
    assert save(client, parts).status_code == 200
    blocked = decide(client, 2, "rejected")
    assert blocked.status_code == 422 and "1 项" in blocked.json()["detail"]
    parts[1] = {
        "text": "权重开源",
        "verdict": "inferred",
        "sourceUrl": URL,
        "quote": "Released under the MIT license on Hugging Face.",
        "note": "MIT 许可并在 Hugging Face 发布，可推出权重开源。",
    }
    assert save(client, parts, version=2).status_code == 200
    assert decide(client, 3, "rejected").status_code == 422
    assert decide(client, 3).json()["conclusion"] == "成立"


def test_only_verification_requests_can_be_split_and_versions_are_checked(client):
    assert save(client, [{"text": "拆分"}], request_id="r1").status_code == 422
    assert save(client, [{"text": "拆分"}], version=5).status_code == 409
    assert save(client, [{"text": "x"}]).status_code == 422


def test_the_owner_sees_one_line_per_verdict():
    from app.verification_parts import VerificationPart, outcome

    parts = [
        VerificationPart(text="上下文", verdict="stated", source_url=URL, quote="200K context"),
        VerificationPart(text="开源", verdict="contradicted", source_url=URL, quote="closed"),
        VerificationPart(text="价格", verdict="stated", source_url=URL, quote="$1"),
    ]
    assert outcome(parts) == "2 项原文支持，1 项与来源不符"
    assert outcome([VerificationPart(text="价格")]) is None


def decide_without_note(client, status):
    body = {"status": status, "version": 1}
    return client.patch("/api/v2/admin/entry-requests/v1", headers=HEADERS, json=body)


def test_a_verification_request_closes_with_verification_wording(client):
    response = decide_without_note(client, "rejected")
    assert response.status_code == 422
    result = decide(client, 1, "rejected").json()
    assert result["conclusion"] == "证据不足"
    assert result["reviewerNote"] == "逐项核对完毕。"
