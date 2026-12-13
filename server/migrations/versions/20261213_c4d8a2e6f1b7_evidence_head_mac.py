"""evidence head mac

Revision ID: c4d8a2e6f1b7
Revises: 5b9d2e7a4c18
Create Date: 2026-12-13 10:00:00.000000
"""

import hashlib
import hmac
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

from weirkey_server.config import get_settings

revision: str = "c4d8a2e6f1b7"
down_revision: str | None = "5b9d2e7a4c18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("evidence_chain_head", schema=None) as batch_op:
        batch_op.add_column(sa.Column("mac", sa.String(64), nullable=True))
    # Authenticate the existing head so a keyed chain still verifies after the upgrade.
    # Offline (--sql) runs can't read the head: sign it by running the upgrade online.
    key = get_settings().evidence_key
    if key is None or context.is_offline_mode():
        return
    conn = op.get_bind()
    head = conn.execute(sa.text("SELECT seq, hash FROM evidence_chain_head WHERE id = 1")).first()
    if head is None:
        return
    body = f"weirkey-evidence-head:v1:{head.seq}:{head.hash}"
    mac = hmac.new(key.get_secret_value().encode(), body.encode(), hashlib.sha256).hexdigest()
    conn.execute(sa.text("UPDATE evidence_chain_head SET mac = :mac WHERE id = 1"), {"mac": mac})


def downgrade() -> None:
    with op.batch_alter_table("evidence_chain_head", schema=None) as batch_op:
        batch_op.drop_column("mac")
