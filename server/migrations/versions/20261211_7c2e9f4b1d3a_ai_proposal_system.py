"""ai proposal system

Revision ID: 7c2e9f4b1d3a
Revises: a451c13e7574
Create Date: 2026-12-11 00:10:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "7c2e9f4b1d3a"
down_revision: str | None = "a451c13e7574"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("ai_proposals", schema=None) as batch_op:
        batch_op.add_column(sa.Column("system_id", sa.String(length=36), nullable=True))
        batch_op.create_foreign_key(
            "fk_ai_proposals_system_id_systems", "systems", ["system_id"], ["id"]
        )


def downgrade() -> None:
    with op.batch_alter_table("ai_proposals", schema=None) as batch_op:
        batch_op.drop_constraint("fk_ai_proposals_system_id_systems", type_="foreignkey")
        batch_op.drop_column("system_id")
