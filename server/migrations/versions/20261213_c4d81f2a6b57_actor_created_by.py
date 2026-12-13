"""actor created_by

Revision ID: c4d81f2a6b57
Revises: 5b9d2e7a4c18
Create Date: 2026-12-13 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "c4d81f2a6b57"
down_revision: str | None = "5b9d2e7a4c18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FK = "fk_actors_created_by_id_actors"


def upgrade() -> None:
    with op.batch_alter_table("actors", schema=None) as batch_op:
        batch_op.add_column(sa.Column("created_by_id", sa.String(36), nullable=True))
        batch_op.create_foreign_key(FK, "actors", ["created_by_id"], ["id"])
    # Creating an actor always minted its first token, so that token's issuer created it.
    op.execute(
        """
        UPDATE actors SET created_by_id = (
            SELECT t.issued_by_id FROM api_tokens t
            WHERE t.actor_id = actors.id
              AND t.issued_by_id IS NOT NULL
              AND t.issued_by_id <> actors.id
            ORDER BY t.created_at, t.id
            LIMIT 1
        )
        """
    )


def downgrade() -> None:
    with op.batch_alter_table("actors", schema=None) as batch_op:
        batch_op.drop_constraint(FK, type_="foreignkey")
        batch_op.drop_column("created_by_id")
