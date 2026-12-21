"""approval credential controllers

Revision ID: f3c6a9d2b8e4
Revises: e5b2f8a1c3d7
Create Date: 2026-12-20 23:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "f3c6a9d2b8e4"
down_revision: str | None = "e5b2f8a1c3d7"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Existing approvals stay NULL: which credential they used wasn't recorded.
    with op.batch_alter_table("approvals", schema=None) as batch_op:
        batch_op.add_column(sa.Column("credential_controller_ids", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("approvals", schema=None) as batch_op:
        batch_op.drop_column("credential_controller_ids")
