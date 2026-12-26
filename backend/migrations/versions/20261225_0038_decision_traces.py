"""Optional private diagnostics for new decision reports only."""

import sqlalchemy as sa
from alembic import op

revision = "20261225_0038"
down_revision = "20261223_0037"
branch_labels = None
depends_on = None
TABLE = "research_decision_traces"


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if inspector.has_table(TABLE):
        columns = {c["name"]: c for c in inspector.get_columns(TABLE)}
        keys = inspector.get_foreign_keys(TABLE)
        if not (
            set(columns) == {"research_id", "payload_json"}
            and all(not c["nullable"] and c["default"] is None for c in columns.values())
            and isinstance(columns["research_id"]["type"], sa.VARCHAR)
            and columns["research_id"]["type"].length == 36
            and isinstance(columns["payload_json"]["type"], sa.Text)
            and inspector.get_pk_constraint(TABLE)["constrained_columns"] == ["research_id"]
            and len(keys) == 1
            and keys[0]["constrained_columns"] == ["research_id"]
            and keys[0]["referred_table"] == "research_records"
            and keys[0]["referred_columns"] == ["id"]
            and keys[0].get("options", {}).get("ondelete") == "CASCADE"
            and not inspector.get_unique_constraints(TABLE)
            and not inspector.get_check_constraints(TABLE)
            and not any(index["unique"] for index in inspector.get_indexes(TABLE))
        ):
            raise RuntimeError("incompatible research_decision_traces table")
        return
    op.create_table(
        TABLE,
        sa.Column(
            "research_id",
            sa.String(36),
            sa.ForeignKey("research_records.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("payload_json", sa.Text(), nullable=False),
    )


def downgrade():
    op.drop_table(TABLE)
