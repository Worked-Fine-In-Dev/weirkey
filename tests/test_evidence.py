from sqlalchemy import update
from sqlalchemy.orm import Session

from weirkey import evidence
from weirkey.models import EvidenceChainHead, EvidenceEvent


def test_chain_appends_and_verifies(session: Session) -> None:
    e1 = evidence.record(session, "a", payload={"x": 1})
    e2 = evidence.record(session, "b", payload={"y": [1, 2]})
    session.commit()

    assert (e1.seq, e2.seq) == (1, 2)
    assert e1.prev_hash == evidence.GENESIS_HASH
    assert e2.prev_hash == e1.hash
    result = evidence.verify_chain(session)
    assert result.valid and result.events_checked == 2


def test_tampering_is_detected(session: Session) -> None:
    for i in range(3):
        evidence.record(session, "evt", payload={"i": i})
    session.commit()

    session.execute(update(EvidenceEvent).where(EvidenceEvent.seq == 2).values(payload={"i": 999}))
    session.commit()
    session.expire_all()

    result = evidence.verify_chain(session)
    assert not result.valid
    assert result.first_invalid_seq == 2


def test_deleted_event_is_detected(session: Session) -> None:
    for i in range(3):
        evidence.record(session, "evt", payload={"i": i})
    session.commit()
    session.query(EvidenceEvent).filter(EvidenceEvent.seq == 2).delete()
    session.commit()

    result = evidence.verify_chain(session)
    assert not result.valid
    assert result.first_invalid_seq == 3


def test_concurrent_appends_stay_gap_free(app) -> None:  # type: ignore[no-untyped-def]
    from concurrent.futures import ThreadPoolExecutor

    def append(i: int) -> None:
        with app.state.session_factory() as s:
            evidence.record(s, "evt", payload={"i": i})
            s.commit()

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(append, range(40)))

    with app.state.session_factory() as s:
        result = evidence.verify_chain(s)
    assert result.valid and result.events_checked == 40


def test_truncated_tail_is_detected(session: Session) -> None:
    for i in range(3):
        evidence.record(session, "evt", payload={"i": i})
    session.commit()
    session.query(EvidenceEvent).filter(EvidenceEvent.seq == 3).delete()
    session.commit()

    result = evidence.verify_chain(session)
    assert not result.valid
    assert result.first_invalid_seq == 3


def test_events_appended_after_head_are_ignored(session: Session) -> None:
    for i in range(2):
        evidence.record(session, "evt", payload={"i": i})
    session.commit()
    first = session.query(EvidenceEvent).filter(EvidenceEvent.seq == 1).one()
    session.query(EvidenceChainHead).update({"seq": 1, "hash": first.hash})
    session.commit()
    result = evidence.verify_chain(session)
    assert result.valid and result.events_checked == 1
