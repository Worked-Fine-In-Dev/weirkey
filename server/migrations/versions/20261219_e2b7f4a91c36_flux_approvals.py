"""flux approvals

Revision ID: e2b7f4a91c36
Revises: d7a3c9e1f05b
Create Date: 2026-12-19 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "e2b7f4a91c36"
down_revision: str | None = "d7a3c9e1f05b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "flux_approvals",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("request_id", sa.String(length=36), nullable=False),
        sa.Column("namespace", sa.String(length=63), nullable=False),
        sa.Column("terraform", sa.String(length=253), nullable=False),
        sa.Column("in_cluster", sa.Boolean(), nullable=False),
        sa.Column("context", sa.String(length=253), nullable=True),
        sa.Column("plan", sa.String(length=200), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["request_id"], ["requests.id"], name=op.f("fk_flux_approvals_request_id_requests")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_flux_approvals")),
    )
    with op.batch_alter_table("flux_approvals", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_flux_approvals_request_id"), ["request_id"], unique=False
        )
        batch_op.create_index(batch_op.f("ix_flux_approvals_seen_at"), ["seen_at"], unique=False)


def downgrade() -> None:
    with op.batch_alter_table("flux_approvals", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_flux_approvals_seen_at"))
        batch_op.drop_index(batch_op.f("ix_flux_approvals_request_id"))
    op.drop_table("flux_approvals")
