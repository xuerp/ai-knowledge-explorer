from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from app.database import EntryRequestRecord

AUTOMATION_COLUMNS = {
    "auto_state",
    "auto_detail",
    "auto_attempts",
    "auto_attempted_at",
    "candidate_ids_json",
}
# Added later by 0036.
REQUEST_COLUMNS = {
    "kind",
    "origin",
    "original_json",
    "context_json",
    "target_id",
    "conclusion",
    "active_key",
}
LATER_COLUMNS = {"verification_parts_json"} | REQUEST_COLUMNS


def test_entry_request_migration_matches_orm_and_can_roll_back(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    database_url = f"sqlite:///{(tmp_path / 'migration.db').as_posix()}"
    monkeypatch.setenv("AI_RADAR_DATABASE_URL", database_url)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    command.upgrade(config, "20261002_0024")
    engine = create_engine(database_url)
    # 0034 later adds the automation columns; 0024 created everything else.
    assert {column["name"] for column in inspect(engine).get_columns("entry_requests")} == set(
        EntryRequestRecord.__table__.columns.keys()
    ) - AUTOMATION_COLUMNS - LATER_COLUMNS
    with engine.connect() as connection:
        assert connection.scalar(text("select version_num from alembic_version")) == "20261002_0024"
    engine.dispose()
    command.downgrade(config, "20260905_0023")
    engine = create_engine(database_url)
    assert "entry_requests" not in inspect(engine).get_table_names()
    engine.dispose()


def test_entry_request_automation_migration_matches_orm_and_rolls_back(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    database_url = f"sqlite:///{(tmp_path / 'automation.db').as_posix()}"
    monkeypatch.setenv("AI_RADAR_DATABASE_URL", database_url)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    command.upgrade(config, "20261127_0034")
    engine = create_engine(database_url)
    assert {column["name"] for column in inspect(engine).get_columns("entry_requests")} == set(
        EntryRequestRecord.__table__.columns.keys()
    ) - LATER_COLUMNS
    engine.dispose()
    command.downgrade(config, "20261126_0033")
    engine = create_engine(database_url)
    columns = {column["name"] for column in inspect(engine).get_columns("entry_requests")}
    assert not columns & AUTOMATION_COLUMNS
    engine.dispose()


def test_verification_parts_migration_matches_orm_and_rolls_back(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    database_url = f"sqlite:///{(tmp_path / 'parts.db').as_posix()}"
    monkeypatch.setenv("AI_RADAR_DATABASE_URL", database_url)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    command.upgrade(config, "20261205_0036")
    engine = create_engine(database_url)
    assert {column["name"] for column in inspect(engine).get_columns("entry_requests")} == set(
        EntryRequestRecord.__table__.columns.keys()
    ) - REQUEST_COLUMNS
    # Plain add_column keeps the catalog revision triggers from 0032.
    with engine.connect() as connection:
        triggers = connection.scalars(
            text("select name from sqlite_master where type = 'trigger'")
        ).all()
    assert any(name.startswith("catalog_revision_review_jobs") for name in triggers)
    engine.dispose()
    command.downgrade(config, "20261205_0035")
    engine = create_engine(database_url)
    columns = {column["name"] for column in inspect(engine).get_columns("entry_requests")}
    assert not columns & LATER_COLUMNS


def test_legacy_identity_preserves_association_without_confirming_it(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    url = f"sqlite:///{(tmp_path / 'legacy.db').as_posix()}"
    monkeypatch.setenv("AI_RADAR_DATABASE_URL", url)
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    command.upgrade(config, "20261205_0036")
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO entry_requests(id,name,entity_type,source_url,reason,status,created_at,entity_id,version,auto_attempts) VALUES ('old','Original','product','https://example.org','官方目录发现新模型：test','resolved',CURRENT_TIMESTAMP,'old-link',9,1)"
            )
        )
    command.upgrade(config, "head")
    command.upgrade(config, "head")
    with engine.connect() as conn:
        assert conn.execute(
            text("SELECT status,entity_id,target_id,kind,origin,version FROM entry_requests")
        ).one() == ("resolved", "old-link", None, "release", "unknown", 9)
        assert {c["name"] for c in inspect(conn).get_columns("entry_requests")} == set(
            EntryRequestRecord.__table__.columns.keys()
        )
    engine.dispose()
    engine.dispose()
