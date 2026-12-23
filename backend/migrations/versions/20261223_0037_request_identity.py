import json

import sqlalchemy as sa
from alembic import op

revision = "20261223_0037"
down_revision = "20261205_0036"
branch_labels = None
depends_on = None

columns = {
    "kind": 32,
    "origin": 32,
    "original_json": 0,
    "context_json": 0,
    "target_id": 128,
    "conclusion": 64,
    "active_key": 255,
}


def upgrade():
    for name, size in columns.items():
        op.add_column(
            "entry_requests", sa.Column(name, sa.String(size) if size else sa.Text(), nullable=True)
        )
    op.create_index("ix_entry_requests_active_key", "entry_requests", ["active_key"], unique=True)
    op.create_table(
        "model_inventory",
        sa.Column("key", sa.String(255), primary_key=True),
        sa.Column("details", sa.Text(), nullable=False),
        sa.Column("confirmed", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    conn = op.get_bind()
    rows = conn.execute(
        sa.text(
            "SELECT r.id,r.name,r.entity_type,r.source_url,r.reason,d.id AS linked FROM entry_requests r LEFT JOIN decision_evidence_requests d ON d.id=r.id"
        )
    )
    for row in rows:
        kind = "visitor"
        if row.reason.startswith(("官方目录发现新模型：", "Official release discovery:")):
            kind = "release"
        elif row.reason.startswith("用户请求核验") or row.name.startswith("核验："):
            kind = "verification"
        elif row.reason.startswith("决策资料补充请求"):
            kind = "evidence"
        origin = "unknown"
        if row.linked:
            if kind == "evidence":
                origin = "decision-evidence"
            kind = "evidence"
        original = json.dumps(
            {
                "name": row.name,
                "entityType": row.entity_type,
                "sourceUrl": row.source_url,
                "reason": row.reason,
            }
        )
        conn.execute(
            sa.text(
                "UPDATE entry_requests SET kind=:kind,origin=:origin,original_json=:original WHERE id=:id"
            ),
            {"kind": kind, "origin": origin, "original": original, "id": row.id},
        )


def downgrade():
    conn = op.get_bind()
    if conn.scalar(sa.text("SELECT count(*) FROM model_inventory")) or conn.scalar(
        sa.text(
            "SELECT count(*) FROM entry_requests WHERE kind IS NOT NULL OR target_id IS NOT NULL OR context_json IS NOT NULL OR active_key IS NOT NULL OR conclusion IS NOT NULL OR original_json IS NOT NULL OR origin IS NOT NULL"
        )
    ):
        raise RuntimeError("保留新增数据，请先备份并核对请求和对账记录")
    op.drop_table("model_inventory")
    op.drop_index("ix_entry_requests_active_key", table_name="entry_requests")
    for name in columns:
        op.drop_column("entry_requests", name)
