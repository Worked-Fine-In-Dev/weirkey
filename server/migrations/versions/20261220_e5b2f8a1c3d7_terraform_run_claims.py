"""terraform run claims

Revision ID: e5b2f8a1c3d7
Revises: d7a3c9e1f05b
Create Date: 2026-12-20 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e5b2f8a1c3d7"
down_revision: str | None = "d7a3c9e1f05b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("terraform_runs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True))
    # Runs opened before this keep working with the key they have until they end.
    op.execute("UPDATE terraform_runs SET claimed_at = updated_at WHERE key_hash IS NOT NULL")


def downgrade() -> None:
    with op.batch_alter_table("terraform_runs", schema=None) as batch_op:
        batch_op.drop_column("claimed_at")
