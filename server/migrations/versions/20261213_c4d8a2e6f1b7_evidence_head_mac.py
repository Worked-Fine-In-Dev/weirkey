"""evidence head mac

Revision ID: c4d8a2e6f1b7
Revises: 5b9d2e7a4c18
Create Date: 2026-12-13 10:00:00.000000
"""

import hashlib
import hmac
import json
from collections.abc import Sequence
from datetime import datetime

import sqlalchemy as sa
from alembic import context, op

from weirkey_server.config import get_settings
from weirkey_server.evidence import compute_hash

revision: str = "c4d8a2e6f1b7"
down_revision: str | None = "5b9d2e7a4c18"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    key = get_settings().evidence_key
    key_bytes = key.get_secret_value().encode() if key is not None else None
    if key_bytes is not None and context.is_offline_mode():
        # Skipping would leave an existing head unsigned for good, failing every verify.
        raise RuntimeError(
            "c4d8a2e6f1b7 signs the evidence chain head with WEIRKEY_EVIDENCE_KEY, which --sql "
            "can't do: run this revision online, or unset the key if the database has no evidence"
        )
    conn = op.get_bind()
    head = None
    if key_bytes is not None:
        head = conn.execute(
            sa.text("SELECT seq, hash FROM evidence_chain_head WHERE id = 1")
        ).first()
        if head is not None and head.seq:
            last = conn.execute(
                sa.text(
                    "SELECT seq, prev_hash, event_type, request_id, actor_id, payload, created_at, "
                    "hash FROM evidence_events WHERE seq = :seq"
                ),
                {"seq": head.seq},
            ).first()
            if last is not None:
                payload = (
                    json.loads(last.payload) if isinstance(last.payload, str) else last.payload
                )
                created_at = (
                    datetime.fromisoformat(last.created_at)
                    if isinstance(last.created_at, str)
                    else last.created_at
                )
                expected = compute_hash(
                    seq=last.seq,
                    prev_hash=last.prev_hash,
                    event_type=last.event_type,
                    request_id=last.request_id,
                    actor_id=last.actor_id,
                    payload=payload,
                    created_at=created_at,
                    key=key_bytes,
                )
                if not hmac.compare_digest(last.hash, expected):
                    raise RuntimeError(
                        "WEIRKEY_EVIDENCE_KEY does not match the key that signed the existing "
                        "evidence log: restore the original key before running migrations"
                    )
    with op.batch_alter_table("evidence_chain_head", schema=None) as batch_op:
        batch_op.add_column(sa.Column("mac", sa.String(64), nullable=True))
    # Authenticate the existing head so a keyed chain still verifies after the upgrade.
    if key_bytes is None or head is None:
        return
    body = f"weirkey-evidence-head:v1:{head.seq}:{head.hash}"
    mac = hmac.new(key_bytes, body.encode(), hashlib.sha256).hexdigest()
    conn.execute(sa.text("UPDATE evidence_chain_head SET mac = :mac WHERE id = 1"), {"mac": mac})


def downgrade() -> None:
    with op.batch_alter_table("evidence_chain_head", schema=None) as batch_op:
        batch_op.drop_column("mac")
