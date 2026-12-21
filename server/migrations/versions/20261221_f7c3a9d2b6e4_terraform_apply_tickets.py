"""terraform apply tickets

Revision ID: f7c3a9d2b6e4
Revises: f3c6a9d2b8e4
Create Date: 2026-12-21 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f7c3a9d2b6e4"
down_revision: str | None = "f3c6a9d2b8e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("terraform_runs", schema=None) as batch_op:
        batch_op.add_column(sa.Column("ticket_hash", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("plan_digest", sa.String(length=64), nullable=True))
        batch_op.add_column(
            sa.Column("apply_opened", sa.Boolean(), server_default=sa.false(), nullable=False)
        )


def downgrade() -> None:
    with op.batch_alter_table("terraform_runs", schema=None) as batch_op:
        batch_op.drop_column("apply_opened")
        batch_op.drop_column("plan_digest")
        batch_op.drop_column("ticket_hash")
