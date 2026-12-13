"""credential controllers

Revision ID: 9e4b7c2a1f63
Revises: 3f8a1c6d2e90
Create Date: 2026-12-12 21:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "9e4b7c2a1f63"
down_revision: str | None = "3f8a1c6d2e90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FK = "fk_actors_external_id_set_by_id_actors"


def upgrade() -> None:
    with op.batch_alter_table("actors", schema=None) as batch_op:
        batch_op.add_column(sa.Column("external_id_set_by_id", sa.String(36), nullable=True))
        batch_op.create_foreign_key(FK, "actors", ["external_id_set_by_id"], ["id"])
    with op.batch_alter_table("requests", schema=None) as batch_op:
        batch_op.add_column(sa.Column("credential_controller_ids", sa.JSON(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("requests", schema=None) as batch_op:
        batch_op.drop_column("credential_controller_ids")
    with op.batch_alter_table("actors", schema=None) as batch_op:
        batch_op.drop_constraint(FK, type_="foreignkey")
        batch_op.drop_column("external_id_set_by_id")
