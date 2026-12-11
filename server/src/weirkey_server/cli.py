"""`weirkey-server`: apply database migrations, then serve the API."""

import argparse
from pathlib import Path

import uvicorn
from alembic import command
from alembic.config import Config


def migrations_dir() -> Path:
    here = Path(__file__).parent
    packaged = here / "migrations"
    return packaged if packaged.is_dir() else here.parents[1] / "migrations"


def upgrade() -> None:
    cfg = Config()
    cfg.set_main_option("script_location", str(migrations_dir()))
    command.upgrade(cfg, "head")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="weirkey-server", description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-migrate", action="store_true", help="skip database migrations")
    args = parser.parse_args(argv)
    if not args.no_migrate:
        upgrade()
    uvicorn.run("weirkey_server.main:app", host=args.host, port=args.port)
