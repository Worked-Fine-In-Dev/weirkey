from pydantic import SecretStr
from sqlalchemy import update
from sqlalchemy.orm import Session

from weirkey_server import evidence
from weirkey_server.models import EvidenceChainHead, EvidenceEvent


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


def test_events_beyond_head_are_detected(session: Session) -> None:
    for i in range(2):
        evidence.record(session, "evt", payload={"i": i})
    session.commit()
    first = session.query(EvidenceEvent).filter(EvidenceEvent.seq == 1).one()
    session.query(EvidenceChainHead).update({"seq": 1, "hash": first.hash})
    session.commit()
    result = evidence.verify_chain(session)
    assert not result.valid


def _forge(session: Session) -> None:
    """Rewrite event 2 and recompute every later hash and the head, as a database writer could."""
    events = session.query(EvidenceEvent).order_by(EvidenceEvent.seq).all()
    events[1].payload = {"i": 999}
    prev = events[0].hash
    for e in events[1:]:
        e.prev_hash = prev
        e.hash = evidence.compute_hash(
            seq=e.seq,
            prev_hash=prev,
            event_type=e.event_type,
            request_id=e.request_id,
            actor_id=e.actor_id,
            payload=e.payload,
            created_at=e.created_at,
        )
        prev = e.hash
    session.execute(update(EvidenceChainHead).values(hash=prev))
    session.commit()
    session.expire_all()


def test_keyed_chain_detects_recomputed_hashes(app) -> None:  # type: ignore[no-untyped-def]
    from weirkey_server.db import make_session_factory

    factory = make_session_factory(app.state.engine, evidence_key=b"k" * 32)
    with factory() as s:
        for i in range(3):
            evidence.record(s, "evt", payload={"i": i})
        s.commit()
        assert evidence.verify_chain(s).keyed
        _forge(s)
        result = evidence.verify_chain(s)
    assert not result.valid and result.first_invalid_seq == 2


def test_unkeyed_chain_cannot_detect_recomputed_hashes(session: Session) -> None:
    for i in range(3):
        evidence.record(session, "evt", payload={"i": i})
    session.commit()
    _forge(session)
    result = evidence.verify_chain(session)
    assert result.valid and not result.keyed


def _keyed(app):  # type: ignore[no-untyped-def]
    from weirkey_server.db import make_session_factory

    return make_session_factory(app.state.engine, evidence_key=b"k" * 32)


def test_keyed_chain_detects_truncated_tail_with_rewound_head(app) -> None:  # type: ignore[no-untyped-def]
    with _keyed(app)() as s:
        for i in range(3):
            evidence.record(s, "evt", payload={"i": i})
        s.commit()
        assert evidence.verify_chain(s).valid
        second = s.query(EvidenceEvent).filter(EvidenceEvent.seq == 2).one()
        s.query(EvidenceEvent).filter(EvidenceEvent.seq == 3).delete()
        s.query(EvidenceChainHead).update({"seq": 2, "hash": second.hash, "mac": None})
        s.commit()
        s.expire_all()
        result = evidence.verify_chain(s)
    assert not result.valid and result.keyed
    assert result.first_invalid_seq == 3 and result.error == "chain head MAC does not match"


def test_keyed_head_mac_from_another_key_is_rejected(app) -> None:  # type: ignore[no-untyped-def]
    with _keyed(app)() as s:
        for i in range(2):
            evidence.record(s, "evt", payload={"i": i})
        s.commit()
        head = s.get(EvidenceChainHead, 1)
        assert head is not None and head.mac == evidence.head_mac(b"k" * 32, 2, head.hash)
        s.query(EvidenceChainHead).update({"mac": evidence.head_mac(b"x" * 32, 2, head.hash)})
        s.commit()
        s.expire_all()
        assert not evidence.verify_chain(s).valid


def test_unkeyed_chain_stores_no_head_mac(session: Session) -> None:
    evidence.record(session, "evt")
    session.commit()
    head = session.get(EvidenceChainHead, 1)
    assert head is not None and head.mac is None
    assert evidence.verify_chain(session).valid


def test_append_after_rewound_head_keeps_the_chain_invalid(app) -> None:  # type: ignore[no-untyped-def]
    with _keyed(app)() as s:
        for i in range(3):
            evidence.record(s, "evt", payload={"i": i})
        s.commit()
        second = s.query(EvidenceEvent).filter(EvidenceEvent.seq == 2).one()
        s.query(EvidenceEvent).filter(EvidenceEvent.seq == 3).delete()
        s.query(EvidenceChainHead).update({"seq": 2, "hash": second.hash})
        s.commit()
        s.expire_all()
        evidence.record(s, "evt", payload={"i": 3})
        s.commit()
        result = evidence.verify_chain(s)
    assert not result.valid and result.error == "chain head MAC does not match"


def test_keyed_genesis_head_is_signed(app) -> None:  # type: ignore[no-untyped-def]
    with _keyed(app)() as s:
        evidence.record(s, "evt")
        s.rollback()
        evidence._create_head_if_missing(s)
        head = s.get(EvidenceChainHead, 1)
        assert head is not None
        assert head.mac == evidence.head_mac(b"k" * 32, 0, evidence.GENESIS_HASH)


def test_app_refuses_to_start_without_an_evidence_key(settings) -> None:  # type: ignore[no-untyped-def]
    import pytest

    from weirkey_server.api.app import create_app

    unkeyed = settings.model_copy(update={"evidence_key": None, "allow_unkeyed_evidence": False})
    with pytest.raises(ValueError, match="WEIRKEY_EVIDENCE_KEY"):
        create_app(unkeyed)


def test_opt_out_starts_the_app_without_an_evidence_key(settings) -> None:  # type: ignore[no-untyped-def]
    from fastapi.testclient import TestClient

    from weirkey_server.api.app import create_app
    from weirkey_server.db import Base

    app = create_app(
        settings.model_copy(update={"evidence_key": None, "allow_unkeyed_evidence": True})
    )
    Base.metadata.create_all(app.state.engine)
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200


def test_app_refuses_to_start_without_the_key_of_a_signed_chain(settings) -> None:  # type: ignore[no-untyped-def]
    import pytest
    from fastapi.testclient import TestClient

    from weirkey_server.api.app import create_app
    from weirkey_server.db import Base

    keyed = create_app(settings.model_copy(update={"evidence_key": SecretStr("k" * 32)}))
    Base.metadata.drop_all(keyed.state.engine)
    Base.metadata.create_all(keyed.state.engine)
    with keyed.state.session_factory() as s:
        evidence.record(s, "evt")
        s.commit()
    keyed.state.engine.dispose()

    lost = create_app(
        settings.model_copy(update={"evidence_key": None, "allow_unkeyed_evidence": True})
    )
    with pytest.raises(RuntimeError, match="WEIRKEY_EVIDENCE_KEY"), TestClient(lost):
        pass
    with lost.state.session_factory() as s:
        assert s.get(EvidenceChainHead, 1).seq == 1  # type: ignore[union-attr]
    Base.metadata.drop_all(lost.state.engine)


def test_app_refuses_a_key_for_an_unkeyed_chain(settings) -> None:  # type: ignore[no-untyped-def]
    import pytest
    from fastapi.testclient import TestClient

    from weirkey_server.api.app import create_app
    from weirkey_server.db import Base

    unkeyed = create_app(settings)
    Base.metadata.drop_all(unkeyed.state.engine)
    Base.metadata.create_all(unkeyed.state.engine)
    with unkeyed.state.session_factory() as s:
        evidence.record(s, "evt")
        s.commit()
    unkeyed.state.engine.dispose()

    keyed = create_app(settings.model_copy(update={"evidence_key": SecretStr("k" * 32)}))
    with (
        pytest.raises(RuntimeError, match="written without WEIRKEY_EVIDENCE_KEY"),
        TestClient(keyed),
    ):
        pass
    with keyed.state.session_factory() as s:
        assert s.get(EvidenceChainHead, 1).seq == 1  # type: ignore[union-attr]
    Base.metadata.drop_all(keyed.state.engine)


def test_app_refuses_a_different_key_for_a_signed_chain(settings) -> None:  # type: ignore[no-untyped-def]
    import pytest
    from fastapi.testclient import TestClient

    from weirkey_server.api.app import create_app
    from weirkey_server.db import Base

    keyed = create_app(settings.model_copy(update={"evidence_key": SecretStr("k" * 32)}))
    Base.metadata.drop_all(keyed.state.engine)
    Base.metadata.create_all(keyed.state.engine)
    with keyed.state.session_factory() as s:
        evidence.record(s, "evt")
        s.commit()
    keyed.state.engine.dispose()

    wrong = create_app(settings.model_copy(update={"evidence_key": SecretStr("x" * 32)}))
    with (
        pytest.raises(RuntimeError, match="WEIRKEY_EVIDENCE_KEY does not match"),
        TestClient(wrong),
    ):
        pass
    with wrong.state.session_factory() as s:
        assert s.get(EvidenceChainHead, 1).seq == 1  # type: ignore[union-attr]
        # Even if head.mac were re-signed with the wrong key, startup still rejects it because
        # the last event was signed with the original key.
        head = s.get(EvidenceChainHead, 1)
        assert head is not None
        head.mac = evidence.head_mac(b"x" * 32, head.seq, head.hash)
        s.commit()
    with (
        pytest.raises(RuntimeError, match="WEIRKEY_EVIDENCE_KEY does not match"),
        TestClient(wrong),
    ):
        pass
    Base.metadata.drop_all(wrong.state.engine)


def test_head_mac_migration_rejects_wrong_key_and_recovers_with_original(
    tmp_path, monkeypatch
) -> None:  # type: ignore[no-untyped-def]
    from pathlib import Path

    import pytest
    import sqlalchemy as sa
    from alembic import command
    from alembic.config import Config

    from weirkey_server.config import get_settings
    from weirkey_server.evidence import compute_hash
    from weirkey_server.models import utcnow

    db_url = f"sqlite:///{tmp_path / 'mig.db'}"
    monkeypatch.setenv("WEIRKEY_DATABASE_URL", db_url)
    get_settings.cache_clear()

    server_dir = Path(__file__).resolve().parents[1]
    cfg = Config(str(server_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(server_dir / "migrations"))
    command.upgrade(cfg, "5b9d2e7a4c18")

    orig_key = "k" * 32
    wrong_key = "x" * 32
    now = utcnow()
    digest = compute_hash(
        seq=1,
        prev_hash="0" * 64,
        event_type="evt",
        request_id=None,
        actor_id=None,
        payload={"ok": True},
        created_at=now,
        key=orig_key.encode(),
    )
    engine = sa.create_engine(db_url)
    with engine.begin() as conn:
        conn.execute(
            sa.text(
                "INSERT INTO evidence_events "
                "(seq, prev_hash, event_type, request_id, actor_id, payload, created_at, hash) "
                "VALUES (1, :prev, 'evt', NULL, NULL, :payload, :created_at, :hash)"
            ),
            {
                "prev": "0" * 64,
                "payload": '{"ok":true}',
                "created_at": now.isoformat(),
                "hash": digest,
            },
        )
        conn.execute(
            sa.text("INSERT INTO evidence_chain_head (id, seq, hash) VALUES (1, 1, :hash)"),
            {"hash": digest},
        )
    engine.dispose()

    monkeypatch.setenv("WEIRKEY_EVIDENCE_KEY", wrong_key)
    get_settings.cache_clear()
    with pytest.raises(RuntimeError, match="WEIRKEY_EVIDENCE_KEY does not match"):
        command.upgrade(cfg, "c4d8a2e6f1b7")

    monkeypatch.setenv("WEIRKEY_EVIDENCE_KEY", orig_key)
    get_settings.cache_clear()
    command.upgrade(cfg, "c4d8a2e6f1b7")

    engine = sa.create_engine(db_url)
    with engine.connect() as conn:
        mac = conn.execute(sa.text("SELECT mac FROM evidence_chain_head WHERE id = 1")).scalar_one()
    engine.dispose()
    assert mac == evidence.head_mac(orig_key.encode(), 1, digest)
    get_settings.cache_clear()


def test_app_starts_with_the_key_of_a_signed_chain(app) -> None:  # type: ignore[no-untyped-def]
    from fastapi.testclient import TestClient

    from weirkey_server.api.app import create_app

    with _keyed(app)() as s:
        evidence.record(s, "evt")
        s.commit()
    keyed = create_app(app.state.settings.model_copy(update={"evidence_key": SecretStr("k" * 32)}))
    with TestClient(keyed) as client:
        assert client.get("/healthz").status_code == 200
