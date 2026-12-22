"""enrolled tokens

Revision ID: a4d8e2c6f1b9
Revises: f7c3a9d2b6e4
Create Date: 2026-12-21 13:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a4d8e2c6f1b9"
down_revision: str | None = "f7c3a9d2b6e4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("api_tokens", schema=None) as batch_op:
        batch_op.add_column(sa.Column("enrolled_by_id", sa.String(length=36), nullable=True))
        batch_op.create_foreign_key(
            "fk_api_tokens_enrolled_by_id_actors", "actors", ["enrolled_by_id"], ["id"]
        )


def downgrade() -> None:
    # Older servers can't tell enrolled tokens apart, so they couldn't revoke them later.
    tokens = sa.table(
        "api_tokens", sa.column("revoked", sa.Boolean), sa.column("enrolled_by_id", sa.String)
    )
    op.execute(tokens.update().where(tokens.c.enrolled_by_id.is_not(None)).values(revoked=True))
    with op.batch_alter_table("api_tokens", schema=None) as batch_op:
        batch_op.drop_constraint("fk_api_tokens_enrolled_by_id_actors", type_="foreignkey")
        batch_op.drop_column("enrolled_by_id")
