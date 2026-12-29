"""Additive maintenance traceability."""

import sqlalchemy as sa
from alembic import op

revision = "20261228_0039"
down_revision = "20261225_0038"
branch_labels = None
depends_on = None


def create(name, *args):
    inspector = sa.inspect(op.get_bind())
    if not inspector.has_table(name):
        return op.create_table(name, *args)
    actual = {
        c["name"]: (c["type"]._type_affinity, c["nullable"]) for c in inspector.get_columns(name)
    }
    expected = {
        c.name: (c.type._type_affinity, c.nullable) for c in args if isinstance(c, sa.Column)
    }
    if actual != expected or inspector.get_pk_constraint(name)["constrained_columns"] != ["id"]:
        raise RuntimeError(f"incompatible table {name}")


def upgrade():
    if not sa.inspect(op.get_bind()).has_table("research_actions"):
        op.create_table(
            "research_actions",
            sa.Column(
                "research_id",
                sa.String(36),
                sa.ForeignKey("research_records.id", ondelete="CASCADE"),
                primary_key=True,
            ),
            sa.Column("payload_json", sa.Text, nullable=False),
        )
    if sa.inspect(op.get_bind()).has_table("sources"):
        op.add_column("sources", sa.Column("purpose", sa.Text, nullable=True))
    if sa.inspect(op.get_bind()).has_table("sources"):
        op.add_column("sources", sa.Column("disposition", sa.Text, nullable=True))
    if sa.inspect(op.get_bind()).has_table("sources"):
        op.add_column("sources", sa.Column("disposition_reason", sa.Text, nullable=True))
    if sa.inspect(op.get_bind()).has_table("sources"):
        op.add_column("sources", sa.Column("disposition_by", sa.Text, nullable=True))
    if sa.inspect(op.get_bind()).has_table("sources"):
        op.add_column(
            "sources", sa.Column("disposition_at", sa.DateTime(timezone=True), nullable=True)
        )
    if sa.inspect(op.get_bind()).has_table("sources"):
        op.add_column("sources", sa.Column("replaced_by_source_id", sa.Text, nullable=True))
    if sa.inspect(op.get_bind()).has_table("sources"):
        op.add_column(
            "sources", sa.Column("revision", sa.Integer, server_default="0", nullable=True)
        )
    if sa.inspect(op.get_bind()).has_table("review_jobs"):
        op.add_column("review_jobs", sa.Column("related_claim_id", sa.Text, nullable=True))
    if sa.inspect(op.get_bind()).has_table("review_jobs"):
        op.add_column("review_jobs", sa.Column("dedup_status", sa.Text, nullable=True))
    create(
        "source_fetch_attempts",
        sa.Column("id", sa.Integer, primary_key=True, nullable=False),
        sa.Column("run_id", sa.Text, sa.ForeignKey("ingestion_runs.id"), nullable=False),
        sa.Column("source_id", sa.Text, nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("role", sa.Text, nullable=False),
        sa.Column("entry_key", sa.Text, nullable=False),
        sa.Column("sanitized_url", sa.Text, nullable=False),
        sa.Column("http_status", sa.Integer, nullable=True),
        sa.Column("outcome", sa.Text, nullable=False),
        sa.Column("final_host", sa.Text, nullable=True),
        sa.Column("parsed", sa.Boolean, nullable=True),
        sa.Column("adopted", sa.Boolean, nullable=False),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
    )
    create(
        "source_disposition_events",
        sa.Column("id", sa.Integer, primary_key=True, nullable=False),
        sa.Column("source_id", sa.Text, nullable=False),
        sa.Column("action", sa.Text, nullable=False),
        sa.Column("previous_state_json", sa.Text, nullable=False),
        sa.Column("new_state_json", sa.Text, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("replaced_by_source_id", sa.Text, nullable=True),
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    create(
        "extraction_continuations",
        sa.Column("id", sa.Integer, primary_key=True, nullable=False),
        sa.Column("snapshot_id", sa.Text, nullable=False),
        sa.Column("snapshot_hash", sa.Text, nullable=False),
        sa.Column("planned_segments", sa.Integer, nullable=False),
        sa.Column("completed_segments", sa.Integer, nullable=False),
        sa.Column("held_candidates_json", sa.Text, nullable=False),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("status", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    create(
        "spec_adoption_events",
        sa.Column("id", sa.Integer, primary_key=True, nullable=False),
        sa.Column("entity_id", sa.Text, nullable=False),
        sa.Column("field", sa.Text, nullable=False),
        sa.Column("previous_value", sa.Text, nullable=True),
        sa.Column("new_value", sa.Text, nullable=False),
        sa.Column("claim_id", sa.Text, nullable=False),
        sa.Column("actor", sa.Text, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    create(
        "research_evidence_notices",
        sa.Column("id", sa.Integer, primary_key=True, nullable=False),
        sa.Column(
            "research_id",
            sa.Text,
            sa.ForeignKey("research_records.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("condition_key", sa.Text, nullable=False),
        sa.Column("evidence_version", sa.Text, nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("research_id", "condition_key", "evidence_version"),
    )


def downgrade():
    op.drop_table("research_actions")
    op.drop_table("research_evidence_notices")
    op.drop_table("spec_adoption_events")
    op.drop_table("extraction_continuations")
    op.drop_table("source_disposition_events")
    op.drop_table("source_fetch_attempts")
    if sa.inspect(op.get_bind()).has_table("sources"):
        op.drop_column("sources", "purpose")
    if sa.inspect(op.get_bind()).has_table("sources"):
        op.drop_column("sources", "disposition")
    if sa.inspect(op.get_bind()).has_table("sources"):
        op.drop_column("sources", "disposition_reason")
    if sa.inspect(op.get_bind()).has_table("sources"):
        op.drop_column("sources", "disposition_by")
    if sa.inspect(op.get_bind()).has_table("sources"):
        op.drop_column("sources", "disposition_at")
    if sa.inspect(op.get_bind()).has_table("sources"):
        op.drop_column("sources", "replaced_by_source_id")
    if sa.inspect(op.get_bind()).has_table("sources"):
        op.drop_column("sources", "revision")
    if sa.inspect(op.get_bind()).has_table("review_jobs"):
        op.drop_column("review_jobs", "related_claim_id")
    if sa.inspect(op.get_bind()).has_table("review_jobs"):
        op.drop_column("review_jobs", "dedup_status")
