"""actor control history

Revision ID: 8b3f5c1d9a42
Revises: 6e1a9d3b7f25
Create Date: 2026-12-13 11:00:00.000000
"""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

import sqlalchemy as sa
from alembic import op

revision: str = "8b3f5c1d9a42"
down_revision: str | None = "6e1a9d3b7f25"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

BOOTSTRAP_EXTERNAL_ID = "weirkey:bootstrap-admin"


def upgrade() -> None:
    history = op.create_table(
        "actor_control_history",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("actor_id", sa.String(length=36), nullable=False),
        sa.Column("controller_id", sa.String(length=36), nullable=True),
        sa.Column("via", sa.String(length=20), nullable=False),
        sa.Column("external_id", sa.String(length=500), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["actor_id"], ["actors.id"], name=op.f("fk_actor_control_history_actor_id_actors")
        ),
        sa.ForeignKeyConstraint(
            ["controller_id"],
            ["actors.id"],
            name=op.f("fk_actor_control_history_controller_id_actors"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_actor_control_history")),
    )
    with op.batch_alter_table("actor_control_history", schema=None) as batch_op:
        batch_op.create_index(
            batch_op.f("ix_actor_control_history_actor_id"), ["actor_id"], unique=False
        )
    _backfill(history)


def _backfill(history: sa.Table) -> None:
    conn = op.get_bind()
    actors = {
        row.id: row
        for row in conn.execute(
            sa.text("SELECT id, external_id, external_id_set_by_id, created_by_id FROM actors")
        )
    }
    rows: set[tuple[str, str | None, str, str | None]] = set()
    for actor in actors.values():
        if actor.created_by_id:
            rows.add((actor.id, actor.created_by_id, "created", None))
    for actor_id, issuer in conn.execute(
        sa.text(
            "SELECT DISTINCT actor_id, issued_by_id FROM api_tokens WHERE issued_by_id IS NOT NULL"
        )
    ):
        rows.add((actor_id, issuer, "token", None))
    # Earlier links survive only in the evidence log: every admin who set an external_id there.
    events = sa.table(
        "evidence_events",
        sa.column("seq", sa.Integer),
        sa.column("event_type", sa.String),
        sa.column("actor_id", sa.String),
        sa.column("payload", sa.JSON),
    )
    linked: set[tuple[str, str]] = set()
    query = (
        sa.select(events.c.event_type, events.c.actor_id, events.c.payload)
        .where(events.c.event_type.in_(["actor.created", "actor.updated"]))
        .order_by(events.c.seq)
    )
    for event_type, admin_id, payload in conn.execute(query):
        if not isinstance(payload, dict):
            continue
        if event_type == "actor.created" and isinstance(payload.get("actor"), dict):
            target, value = payload["actor"].get("id"), payload["actor"].get("external_id")
        elif isinstance(payload.get("changes"), dict):
            target, value = payload.get("actor"), payload["changes"].get("external_id")
        else:
            continue
        if value and target in actors and admin_id in actors:
            linked.add((target, value))
            if admin_id != target:  # an admin linking their own sign-in gains nothing new
                rows.add((target, admin_id, "external_id", value))
    for actor in actors.values():
        if not actor.external_id or actor.external_id == BOOTSTRAP_EXTERNAL_ID:
            continue
        if actor.external_id_set_by_id:
            if actor.external_id_set_by_id != actor.id:
                rows.add((actor.id, actor.external_id_set_by_id, "external_id", actor.external_id))
        elif (actor.id, actor.external_id) not in linked:
            rows.add((actor.id, None, "external_id", actor.external_id))  # linker unknown
    now = datetime.now(UTC)
    if rows:
        op.bulk_insert(
            history,
            [
                {
                    "id": str(uuid.uuid4()),
                    "actor_id": actor_id,
                    "controller_id": controller_id,
                    "via": via,
                    "external_id": external_id,
                    "created_at": now,
                }
                for actor_id, controller_id, via, external_id in sorted(rows, key=str)
            ],
        )


def downgrade() -> None:
    with op.batch_alter_table("actor_control_history", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_actor_control_history_actor_id"))
    op.drop_table("actor_control_history")
