"""Let staff split a verification request into parts judged one by one."""

import sqlalchemy as sa
from alembic import op

revision = "20261205_0036"
down_revision = "20261205_0035"
branch_labels = None
depends_on = None


# Plain add/drop column, like 0035, so SQLite keeps its existing triggers.
def upgrade():
    op.add_column("entry_requests", sa.Column("verification_parts_json", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("entry_requests", "verification_parts_json")
