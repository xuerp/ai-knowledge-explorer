import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.entity_directory import definition, read_entry, validate_directory
from app.entity_taxonomy import taxonomy
from app.main import create_app
from app.model_inventory import misplaced
from app.schemas import Entity, EntityDirectory
from scripts.audit_entity_directory import audit

from .test_entity_editor import edit, entity
from .test_entry_requests import HEADERS, payload, settings

REF = "https://example.org/docs"


def sample(key, kind="tool", **kwargs):
    label = {"zh": key, "en": key}
    return Entity(
        id=key,
        slug=key,
        type=kind,
        name=label,
        summary=label,
        status="active",
        tags=[],
        lastUpdatedAt="2026-01-01",
        **kwargs,
    )


def choice(**kwargs):
    return EntityDirectory.model_validate(
        {"directoryId": "apps", "subtypeId": "cli", "evidenceRefs": [REF], **kwargs}
    )


def test_seedance_preview_distinguishes_four_outcomes(tmp_path):
    from datetime import UTC, datetime
    from types import SimpleNamespace

    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from app.database import Base, DocumentSnapshotRecord, KnowledgeEntityRecord, SourceRecord
    from app.model_inventory import scan

    db = create_engine(f"sqlite:///{tmp_path / 'preview.db'}")
    Base.metadata.create_all(db)
    now = datetime.now(UTC)
    names = [
        "doubao-seedance-2-0",
        "doubao-seedance-2-0-fast",
        "doubao-seedance-2-5",
        "doubao-seedance-2-5-flash",
    ]
    items = [sample("doubao", "model")]
    with Session(db) as session:
        for index in (0, 1, 3):
            item = sample(
                names[index],
                "model",
                familyId="doubao",
                vendor="Example",
                modelKind="image" if index == 1 else "video",
            )
            items.append(item)
            session.add(
                KnowledgeEntityRecord(
                    id=item.id,
                    slug=item.slug,
                    entity_type="model",
                    payload_json=item.model_dump_json(),
                    updated_at=now,
                )
            )
        session.add(
            SourceRecord(
                id="models",
                url=REF,
                title="Example",
                publisher="Example",
                created_at=now,
                fetch_enabled=True,
            )
        )
        session.flush()
        session.add(
            DocumentSnapshotRecord(
                id="fixture",
                source_id="models",
                content_hash="1",
                observed_at=now,
                content_text="\n".join(f"Model ID: {n} video" for n in names),
            )
        )
        session.commit()
        snapshot = SimpleNamespace(
            entities=items,
            claims=[SimpleNamespace(entity_id=names[0])],
            evidence=[SimpleNamespace(url=REF, type="official", verified_at=now)],
        )
        services = SimpleNamespace(
            get_public_snapshot=lambda _: snapshot,
            fetcher=SimpleNamespace(allowed_hosts=("example.org",)),
        )
        rows = scan(session, services, names)
        assert [r["state"] for r in rows] == [
            "已覆盖",
            "已建不可见或错分",
            "确认缺条目",
            "已建缺资料",
        ]
        assert [r["name"] for r in rows] == names
        snapshot.evidence = []
        assert {r["state"] for r in scan(session, services, names)} == {"证据不足"}
    db.dispose()


def test_directory_audit_and_contract():
    groups = taxonomy()["directories"]
    assert len(groups) == 8 and len(taxonomy()["legacyViews"]) == 7
    assert len({u["id"] for g in taxonomy()["useGroups"] for u in g["items"]}) == 30
    for group in groups:
        for subtype in group["subtypes"]:
            for kind in subtype["types"]:
                assert definition(group["id"], subtype["id"], kind) == subtype
    kinds = {k for g in groups for k in g["types"]}
    assert len(kinds) == 10
    items = [sample(k, k) for k in sorted(kinds)]
    items.extend(
        [
            sample("old").model_copy(update={"category": "product"}),
            sample("other").model_copy(update={"category": "other"}),
            sample("lost", "model", familyId="missing"),
            sample("ok", directory=choice()),
            sample("bad", directory=choice(subtypeId="paper")),
        ]
    )
    data = {"entities": [e.model_dump(by_alias=True, exclude_none=True) for e in items]}
    assert read_entry(json.dumps(data["entities"][-5])).category is None
    before = json.dumps(data)
    result = audit(data)
    assert audit(data) == result and json.dumps(data) == before
    assert result["confirmed"] + result["pending"] == len(items)
    assert {"old", "other", "lost", "bad"} <= set(result["unmapped"])
    assert "ok" not in result["unmapped"]
    assert "directory" not in data["entities"][0]
    assert (
        read_entry(json.dumps({**data["entities"][0], "directory": {"bad": 1}})).directory is None
    )


def test_directory_relationships():
    a, b = sample("a"), sample("b")

    def edge(kind, target):
        return {"kind": kind, "targetId": target, "evidenceRef": REF}

    for kind in ("part", "successor", "merged", "product", "integration"):
        b.directory = choice(relations=[edge(kind, "a")])
        value = choice(relations=[edge(kind, "b")])
        if kind == "integration":
            assert validate_directory(a, value, [b]) == value
        else:
            with pytest.raises(HTTPException):
                validate_directory(a, value, [b])
    for bad in (
        choice(useIds=["fake"]),
        choice(subtypeId="dataset"),
        choice(evidenceRefs=["bad"]),
        choice(relations=[edge("part", "b")] * 2),
        choice(relations=[edge("part", "x")]),
        choice(relations=[edge("part", "a")]),
        choice(relations=[edge("fake", "b")]),
    ):
        with pytest.raises(HTTPException):
            validate_directory(a, bad, [b])


def test_directory_edit_read_rename_and_clear(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        key = "e-cursor"
        before = entity(client, key)
        url = "/api/v2/admin/entities/" + key
        directory = choice(subtypeId="ide", useIds=["review", "debugging"]).model_dump(
            by_alias=True
        )
        body = {
            "fields": {"directory": directory, "nameEn": "Test Editor Directory"},
            "reason": "private review",
            "expectedUpdatedAt": before["lastUpdatedAt"],
        }
        response = client.patch(url, headers=HEADERS, json=body)
        assert response.status_code == 200, response.text
        assert "private review" not in response.text
        after = entity(client, key)
        assert after["directory"] == directory and after["slug"] == before["slug"]
        assert (
            before["name"]["en"] in after["aliases"] or before["name"]["en"] == after["name"]["zh"]
        )
        assert client.patch(url, headers=HEADERS, json=body).status_code == 409
        assert edit(client, key, summaryEn="Updated").status_code == 200
        assert entity(client, key)["directory"] == directory
        assert edit(client, key, directory=None).status_code == 422
        body.update(
            fields={"directory": None}, expectedUpdatedAt=entity(client, key)["lastUpdatedAt"]
        )
        assert client.patch(url, headers=HEADERS, json=body).status_code == 200
        assert "directory" not in entity(client, key)


def test_legacy_post_preserves_reviewed_directory(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        url = "/api/v2/admin/entities"
        key = "e-legacy-directory"
        body = sample(key).model_dump(by_alias=True)
        assert "directory" not in body
        assert client.post(url, headers=HEADERS, json=body).status_code == 201
        created = entity(client, key)
        assert "directory" not in created
        directory = choice(useIds=["review"]).model_dump(by_alias=True)
        review = {
            "fields": {"directory": directory},
            "expectedUpdatedAt": created["lastUpdatedAt"],
            "reason": "核实用途",
        }
        assert client.patch(f"{url}/{key}", headers=HEADERS, json=review).status_code == 200
        body["summary"]["zh"] = "旧客户端更新"
        response = client.post(url, headers=HEADERS, json=body)
        assert response.status_code == 201, response.text
        assert response.json()["directory"] == directory
        saved = entity(client, key)
        assert saved["directory"] == directory and saved["summary"] == body["summary"]
        for value in (None, choice().model_dump(by_alias=True)):
            attempt = {**body, "directory": value, "tags": ["blocked"]}
            assert client.post(url, headers=HEADERS, json=attempt).status_code == 422
            assert entity(client, key) == saved


@pytest.mark.parametrize("refs", [[REF], [], ["", "  "], None])
def test_request_saves_confirmed_directory(tmp_path, refs):
    with TestClient(create_app(settings(tmp_path))) as client:
        body = {
            **payload(),
            "name": "Test Directory Tool",
            "entityType": "other",
            "directoryIntent": {"directoryId": "apps", "subtypeId": "cli"},
        }
        assert client.post("/api/v2/entry-requests", json=body).status_code == 201
        url = "/api/v2/admin/entry-requests/" + body["requestId"] + "/create-entity"
        request = {
            "version": 1,
            "category": "coding",
            "entityType": "tool",
            "name": body["name"],
            "officialUrl": body["sourceUrl"],
        }
        assert client.post(url, json=request, headers=HEADERS).status_code == 422
        request["directory"] = choice(useIds=["review"]).model_dump(by_alias=True)
        if refs is None:
            request["directory"].pop("evidenceRefs")
        else:
            request["directory"]["evidenceRefs"] = refs
        response = client.post(url, json=request, headers=HEADERS)
        assert response.status_code == 200, response.text
        assert response.json()["original"]["entityType"] == "other"
        assert entity(client, response.json()["entityId"])["directory"] == {
            **request["directory"],
            "evidenceRefs": [REF] if refs == [REF] else [],
        }


def test_intent_waits_for_review(tmp_path):
    with TestClient(create_app(settings(tmp_path))) as client:
        path = "/api/v2/entry-requests"
        intent = {"directoryId": "research", "subtypeId": "method"}
        body = {**payload(), "entityType": "other", "directoryIntent": intent}
        assert client.post(path, json=body).status_code == 201
        assert client.post(path, json={**body, "directoryIntent": {}}).status_code == 409
        assert client.post(path, json={**body, "entityType": "models"}).status_code == 422
        row = client.get(
            "/api/v2/admin/entry-requests", headers=HEADERS, params={"q": body["requestId"]}
        ).json()[0]
        assert row["context"]["directoryIntent"] == intent and row["autoState"] == "no-evidence"
        assert row["original"]["entityType"] == "other"
        with pytest.raises(ValueError):
            definition("research", "method", "paper")


@pytest.mark.parametrize(
    ("kind", "ability"),
    [
        ("video", "视频"),
        ("image", "image"),
        ("speech", "audio"),
        ("embedding", "向量"),
        ("embedding", "rerank"),
    ],
)
def test_inventory_checks_kind_and_family(kind, ability):
    item = sample("version", "model", familyId="family", modelKind=kind)
    catalog = {"family": sample("family", "model")}
    assert not misplaced(item, catalog, ability)
    assert misplaced(item, {}, ability)
    item.model_kind = "chat"
    assert misplaced(item, catalog, ability)
