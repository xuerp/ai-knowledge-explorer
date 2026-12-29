from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from app.database import EntryRequestRecord

from . import test_entry_requests

client = test_entry_requests.client


def test_gaps_private(client):
    path = "/api/v2/admin/knowledge-gaps"
    assert client.get(path).status_code == 401
    with client.app.state.database.session() as session:
        for key in ("a", "b"):
            session.add(
                EntryRequestRecord(
                    id=key,
                    name="核验：SECRET",
                    reason="SECRET",
                    reviewer_note="SECRET",
                    source_url="https://example.invalid",
                    entity_type="other",
                    created_at=datetime.now(UTC),
                    kind="verification",
                )
            )
        session.commit()

    def fetch(_):
        response = client.get(path, headers=test_entry_requests.HEADERS)
        assert response.status_code == 200 and "SECRET" not in response.text
        return response.json()

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(fetch, range(2))
    assert first == second
    assert len({tuple(g["key"]) for g in first if g["requests"][0] in ("a", "b")}) == 2


def test_unlinked_submission_shows_requested_name_not_private_verification(client):
    with client.app.state.database.session() as session:
        for kind, name in [
            ("visitor", "千帆"),
            ("release", "Fixture-2"),
            ("verification", "核验：SECRET"),
            (None, "核验：SECRET"),
        ]:
            session.add(
                EntryRequestRecord(
                    id=str(kind),
                    name=name,
                    reason="SECRET",
                    entity_type="model",
                    source_url="https://example.invalid",
                    created_at=datetime.now(UTC),
                    kind=kind,
                )
            )
        session.commit()
    response = client.get("/api/v2/admin/knowledge-gaps", headers=test_entry_requests.HEADERS)
    assert response.status_code == 200 and "SECRET" not in response.text
    labels = {g["requests"][0]: g["object"] for g in response.json()}
    assert labels["visitor"] == "千帆" and labels["release"] == "Fixture-2"
    assert labels["verification"] == labels["None"] == "未关联对象"
