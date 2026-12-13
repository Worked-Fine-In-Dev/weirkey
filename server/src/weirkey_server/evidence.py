import hashlib
import hmac
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from weirkey_server.models import EvidenceChainHead, EvidenceEvent, utcnow

GENESIS_HASH = "0" * 64


def _canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _as_utc(ts: datetime) -> datetime:
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)


def compute_hash(
    *,
    seq: int,
    prev_hash: str,
    event_type: str,
    request_id: str | None,
    actor_id: str | None,
    payload: dict[str, Any],
    created_at: datetime,
    key: bytes | None = None,
) -> str:
    body = _canonical(
        {
            "seq": seq,
            "prev_hash": prev_hash,
            "event_type": event_type,
            "request_id": request_id,
            "actor_id": actor_id,
            "payload": payload,
            "created_at": _as_utc(created_at).isoformat(),
        }
    )
    if key is None:
        return hashlib.sha256(body.encode()).hexdigest()
    return hmac.new(key, body.encode(), hashlib.sha256).hexdigest()


def head_mac(key: bytes, seq: int, digest: str) -> str:
    body = f"weirkey-evidence-head:v1:{seq}:{digest}"
    return hmac.new(key, body.encode(), hashlib.sha256).hexdigest()


def _head_ok(head: EvidenceChainHead, key: bytes) -> bool:
    return hmac.compare_digest(head.mac or "", head_mac(key, head.seq, head.hash))


def _key(session: Session) -> bytes | None:
    key: bytes | None = session.info.get("evidence_key")
    return key


_LOCK_HEAD = select(EvidenceChainHead).where(EvidenceChainHead.id == 1).with_for_update()


def _create_head_if_missing(session: Session) -> None:
    # Concurrent first appends both see no head; ON CONFLICT lets the loser fall through.
    insert = postgresql.insert if session.get_bind().dialect.name == "postgresql" else sqlite.insert
    key = _key(session)
    mac = head_mac(key, 0, GENESIS_HASH) if key is not None else None
    stmt = insert(EvidenceChainHead).values(id=1, seq=0, hash=GENESIS_HASH, mac=mac)
    session.execute(stmt.on_conflict_do_nothing(index_elements=["id"]))


def record(
    session: Session,
    event_type: str,
    *,
    request_id: str | None = None,
    actor_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> EvidenceEvent:
    """Append an event to the chain. Caller owns the transaction."""
    payload = json.loads(_canonical(payload or {}))
    head = session.scalars(_LOCK_HEAD).one_or_none()
    if head is None:
        _create_head_if_missing(session)
        head = session.scalars(_LOCK_HEAD).one()

    seq = head.seq + 1
    created_at = utcnow()
    key = _key(session)
    digest = compute_hash(
        seq=seq,
        prev_hash=head.hash,
        event_type=event_type,
        request_id=request_id,
        actor_id=actor_id,
        payload=payload,
        created_at=created_at,
        key=key,
    )
    event = EvidenceEvent(
        seq=seq,
        event_type=event_type,
        request_id=request_id,
        actor_id=actor_id,
        payload=payload,
        prev_hash=head.hash,
        hash=digest,
        created_at=created_at,
    )
    # A head that fails its MAC stays unsigned, so later appends can't launder a rewound head.
    sign = key is not None and _head_ok(head, key)
    head.seq, head.hash = seq, digest
    head.mac = head_mac(key, seq, digest) if key is not None and sign else None
    session.add(event)
    session.flush()
    return event


@dataclass
class VerifyResult:
    valid: bool
    events_checked: int
    first_invalid_seq: int | None = None
    error: str | None = None
    keyed: bool = False


def verify_chain(session: Session) -> VerifyResult:
    # Hold the head lock so no append commits between reading the events and the head.
    head = session.get(EvidenceChainHead, 1, with_for_update=True)
    head_seq, head_hash = (head.seq, head.hash) if head else (0, GENESIS_HASH)
    key = _key(session)
    prev_hash = GENESIS_HASH
    expected_seq = 1
    count = 0
    for event in session.scalars(select(EvidenceEvent).order_by(EvidenceEvent.seq)):
        if event.seq != expected_seq:
            return VerifyResult(
                False, count, event.seq, f"gap: expected seq {expected_seq}", key is not None
            )
        if event.prev_hash != prev_hash:
            return VerifyResult(
                False, count, event.seq, "prev_hash does not match", key is not None
            )
        digest = compute_hash(
            seq=event.seq,
            prev_hash=event.prev_hash,
            event_type=event.event_type,
            request_id=event.request_id,
            actor_id=event.actor_id,
            payload=event.payload,
            created_at=event.created_at,
            key=key,
        )
        if digest != event.hash:
            return VerifyResult(
                False, count, event.seq, "hash does not match contents", key is not None
            )
        prev_hash = event.hash
        expected_seq += 1
        count += 1
    if (head_seq, head_hash) != (count, prev_hash):
        return VerifyResult(
            False, count, count + 1, "chain head does not match last event", key is not None
        )
    # Without this, a database writer could delete the newest events and move the head back.
    if key is not None and head is not None and not _head_ok(head, key):
        return VerifyResult(False, count, count + 1, "chain head MAC does not match", True)
    return VerifyResult(True, count, keyed=key is not None)
