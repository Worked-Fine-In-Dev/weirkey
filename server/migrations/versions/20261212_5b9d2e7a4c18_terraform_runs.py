"""terraform runs

Revision ID: 5b9d2e7a4c18
Revises: 3f8a1c6d2e90
Create Date: 2026-12-12 10:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "5b9d2e7a4c18"
down_revision: str | None = "3f8a1c6d2e90"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "terraform_runs",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("request_id", sa.String(length=36), nullable=False),
        sa.Column("runner", sa.String(length=32), nullable=False),
        sa.Column("lock_key", sa.String(length=500), nullable=True),
        sa.Column("action", sa.String(length=32), nullable=False),
        sa.Column("targets", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(length=16), nullable=False),
        sa.Column("ref", sa.String(length=255), nullable=True),
        sa.Column("workspace", sa.String(length=200), nullable=True),
        sa.Column("commit", sa.String(length=64), nullable=True),
        sa.Column("apply_token_hash", sa.String(length=64), nullable=True),
        sa.Column("changes", sa.JSON(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["request_id"], ["requests.id"], name=op.f("fk_terraform_runs_request_id_requests")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_terraform_runs")),
        sa.UniqueConstraint("lock_key", name=op.f("uq_terraform_runs_lock_key")),
    )
    with op.batch_alter_table("terraform_runs", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_terraform_runs_request_id"), ["request_id"], unique=False
        )


def downgrade() -> None:
    with op.batch_alter_table("terraform_runs", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_terraform_runs_request_id"))
    op.drop_table("terraform_runs")
