"""terraform run keys

Revision ID: c4e81a7d2b95
Revises: c4d8a2e6f1b7
Create Date: 2026-12-13 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4e81a7d2b95"
down_revision: str | None = "c4d8a2e6f1b7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("terraform_runs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("key_hash", sa.String(length=64), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("terraform_runs", schema=None) as batch_op:
        batch_op.drop_column("key_hash")
