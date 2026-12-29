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
