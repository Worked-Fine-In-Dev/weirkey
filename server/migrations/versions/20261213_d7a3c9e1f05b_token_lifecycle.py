"""token lifecycle

Revision ID: d7a3c9e1f05b
Revises: 8b3f5c1d9a42
Create Date: 2026-12-13 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d7a3c9e1f05b"
down_revision: str | None = "8b3f5c1d9a42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Existing tokens keep working: no expiry, and no sign-in recorded.
    with op.batch_alter_table("api_tokens", schema=None) as batch_op:
        batch_op.add_column(sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(
            sa.Column("issued_via_external_id", sa.String(length=500), nullable=True)
        )
        batch_op.create_index(
            batch_op.f("ix_api_tokens_issued_via_external_id"),
            ["issued_via_external_id"],
            unique=False,
        )


def downgrade() -> None:
    with op.batch_alter_table("api_tokens", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_api_tokens_issued_via_external_id"))
        batch_op.drop_column("issued_via_external_id")
        batch_op.drop_column("last_used_at")
        batch_op.drop_column("expires_at")
