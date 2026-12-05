"""Record whether an approved fact is stated by its source or inferred from it."""

import sqlalchemy as sa
from alembic import op

revision = "20261205_0035"
down_revision = "20261127_0034"
branch_labels = None
depends_on = None


# Plain add/drop column, like 0033: batch mode would rebuild review_jobs on
# SQLite and drop the catalog revision triggers that 0032 installed on it.
def upgrade():
    # "stated": the source says it; "inferred": a reviewer derived it from the source.
    op.add_column(
        "review_jobs",
        sa.Column("approval_basis", sa.String(16), nullable=False, server_default="stated"),
    )
    op.add_column("review_jobs", sa.Column("inference_note", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("review_jobs", "inference_note")
    op.drop_column("review_jobs", "approval_basis")
