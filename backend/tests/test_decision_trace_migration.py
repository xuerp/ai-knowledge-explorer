"""T16. Alembic receives a fresh SQLite URL even when the host has configuration."""

from datetime import UTC, datetime
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import Session

from app.application_rules import DATABASE_SCHEMA_REVISION
from app.config import Settings
from app.database import Base, ResearchRecord, UserRecord

TABLE = "research_decision_traces"
OLD = "20261223_0037"


def isolated(tmp_path, monkeypatch):
    url = "sqlite:///" + (tmp_path / "migration.db").as_posix()
    monkeypatch.setenv("AI_RADAR_DATABASE_URL", url)
    assert Settings.from_env().database_url == url
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "migrations"))
    assert ScriptDirectory.from_config(config).get_heads() == [DATABASE_SCHEMA_REVISION]
    return config, create_engine(url)


def structure(engine):
    inspector = inspect(engine)
    columns = inspector.get_columns(TABLE)
    assert [(c["name"], str(c["type"]), c["nullable"]) for c in columns] == [
        ("research_id", "VARCHAR(36)", False),
        ("payload_json", "TEXT", False),
    ]
    assert inspector.get_pk_constraint(TABLE)["constrained_columns"] == ["research_id"]
    (fk,) = inspector.get_foreign_keys(TABLE)
    assert fk["referred_table"] == "research_records" and fk["referred_columns"] == ["id"]
    assert fk["constrained_columns"] == ["research_id"] and fk["options"]["ondelete"] == "CASCADE"


def test_t16_upgrade_no_backfill_downgrade_and_cascade(tmp_path, monkeypatch):
    config, engine = isolated(tmp_path, monkeypatch)
    command.upgrade(config, OLD)
    assert TABLE not in inspect(engine).get_table_names()
    with engine.begin() as conn:
        now = datetime.now(UTC)
        conn.execute(
            UserRecord.__table__.insert().values(
                id="fixture", email="demo@example.invalid", password_hash="demo", created_at=now
            )
        )
        conn.execute(
            ResearchRecord.__table__.insert().values(
                id="old",
                user_id="fixture",
                question="demo",
                summary="kept",
                status="insufficient-evidence",
                created_at=now,
            )
        )
        before = conn.execute(text("select * from research_records")).all()
    for cycle in range(2):
        command.upgrade(config, "head")
        structure(engine)
        with engine.begin() as conn:
            conn.exec_driver_sql("PRAGMA foreign_keys=ON")
            assert conn.exec_driver_sql("PRAGMA foreign_keys").scalar() == 1
            assert conn.execute(text("select * from research_records")).all() == before
            assert conn.execute(text("select * from research_decision_traces")).all() == []
            conn.exec_driver_sql("insert into research_decision_traces values ('old','{}')")
            if cycle:
                conn.exec_driver_sql("delete from research_records where id='old'")
                assert (
                    conn.exec_driver_sql("select count(*) from research_decision_traces").scalar()
                    == 0
                )
        if not cycle:
            command.downgrade(config, OLD)
            assert TABLE not in inspect(engine).get_table_names()
            with Session(engine) as session:
                assert session.get(ResearchRecord, "old").summary == "kept"
    engine.dispose()


@pytest.mark.parametrize("compatible", [True, False])
def test_t16_existing_table_requires_exact_structure(tmp_path, monkeypatch, compatible):
    config, engine = isolated(tmp_path, monkeypatch)
    command.upgrade(config, OLD)
    if compatible:
        Base.metadata.create_all(engine)
        structure(engine)
        command.upgrade(config, "head")
        structure(engine)
    else:
        with engine.begin() as conn:
            conn.exec_driver_sql(
                "CREATE TABLE research_decision_traces (research_id VARCHAR(36) NOT NULL PRIMARY KEY REFERENCES research_records(id),payload_json TEXT NOT NULL)"
            )
        with pytest.raises(RuntimeError, match="incompatible"):
            command.upgrade(config, "head")
        assert TABLE in inspect(engine).get_table_names()
    engine.dispose()
