from pathlib import Path

import pytest
from sqlalchemy import create_engine, inspect

from weirkey_server import cli
from weirkey_server.config import get_settings


def test_upgrade_creates_the_schema(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"sqlite:///{tmp_path / 'serve.db'}"
    monkeypatch.setenv("WEIRKEY_DATABASE_URL", url)
    get_settings.cache_clear()
    try:
        cli.upgrade()
    finally:
        get_settings.cache_clear()
    tables = inspect(create_engine(url)).get_table_names()
    assert {"requests", "alembic_version"} <= set(tables)


def test_main_migrates_then_serves(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[object] = []
    monkeypatch.setattr(cli, "upgrade", lambda: calls.append("upgrade"))
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **kw: calls.append((app, kw)))
    cli.main(["--host", "0.0.0.0", "--port", "9000"])  # noqa: S104
    assert calls == ["upgrade", ("weirkey_server.main:app", {"host": "0.0.0.0", "port": 9000})]  # noqa: S104

    calls.clear()
    cli.main(["--no-migrate"])
    assert calls == [("weirkey_server.main:app", {"host": "127.0.0.1", "port": 8000})]


def test_upgrade_authenticates_an_existing_evidence_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text

    from weirkey_server import evidence

    key, digest = "e" * 32, "a" * 64
    url = f"sqlite:///{tmp_path / 'serve.db'}"
    monkeypatch.setenv("WEIRKEY_DATABASE_URL", url)
    monkeypatch.setenv("WEIRKEY_EVIDENCE_KEY", key)
    cfg = Config()
    cfg.set_main_option("script_location", str(cli.migrations_dir()))
    get_settings.cache_clear()
    engine = create_engine(url)
    try:
        command.upgrade(cfg, "5b9d2e7a4c18")
        with engine.begin() as conn:
            conn.execute(
                text("INSERT INTO evidence_chain_head (id, seq, hash) VALUES (1, 7, :hash)"),
                {"hash": digest},
            )
        command.upgrade(cfg, "head")
    finally:
        get_settings.cache_clear()
    with engine.connect() as conn:
        mac = conn.execute(text("SELECT mac FROM evidence_chain_head")).scalar_one()
    assert mac == evidence.head_mac(key.encode(), 7, digest)


def test_upgrade_backfills_earlier_linkers_from_evidence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import text

    url = f"sqlite:///{tmp_path / 'serve.db'}"
    monkeypatch.setenv("WEIRKEY_DATABASE_URL", url)
    cfg = Config()
    cfg.set_main_option("script_location", str(cli.migrations_dir()))
    get_settings.cache_clear()
    engine = create_engine(url)
    try:
        command.upgrade(cfg, "6e1a9d3b7f25")
        with engine.begin() as conn:
            for actor_id, ext, set_by in [
                ("a", None, None),
                ("y", None, None),
                ("x", "slack:UX", "y"),
                ("legacy", "slack:UL", None),
                ("self", "slack:US", "self"),
                ("self-legacy", "slack:USL", None),
            ]:
                conn.execute(
                    text(
                        "INSERT INTO actors (id, kind, name, external_id, external_id_set_by_id,"
                        " is_admin, is_approver, disabled, created_at)"
                        " VALUES (:id, 'HUMAN', :id, :ext, :set_by, 1, 0, 0, '2026-01-01')"
                    ),
                    {"id": actor_id, "ext": ext, "set_by": set_by},
                )
            conn.execute(
                text(
                    "INSERT INTO evidence_events (seq, event_type, actor_id, payload, prev_hash,"
                    " hash, created_at) VALUES (1, 'actor.updated', 'a', :payload, '0', '1',"
                    " '2026-01-01')"
                ),
                {"payload": '{"actor": "x", "changes": {"external_id": "slack:UA"}}'},
            )
            conn.execute(
                text(
                    "INSERT INTO evidence_events (seq, event_type, actor_id, payload, prev_hash,"
                    " hash, created_at) VALUES (2, 'actor.updated', 'self-legacy', :payload, '1',"
                    " '2', '2026-01-01')"
                ),
                {"payload": '{"actor": "self-legacy", "changes": {"external_id": "slack:USL"}}'},
            )
        command.upgrade(cfg, "head")
        with engine.connect() as conn:
            rows = set(
                conn.execute(
                    text("SELECT actor_id, controller_id, external_id FROM actor_control_history")
                )
            )
    finally:
        get_settings.cache_clear()
    assert rows == {("x", "a", "slack:UA"), ("x", "y", "slack:UX"), ("legacy", None, "slack:UL")}
