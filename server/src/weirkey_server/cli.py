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


def list_connectors() -> None:
    """Print each connector and whether WEIRKEY_CONNECTORS enables it, without serving."""
    from weirkey_server import connectors  # noqa: PLC0415
    from weirkey_server.config import Settings  # noqa: PLC0415

    available = connectors.plugins()
    enabled = {c.name: c for c in connectors.select(Settings().connectors, available)}
    for name in [*connectors.BUILTIN, *sorted(available)]:
        c = enabled.get(name)
        state = "enabled" if c else "off"
        if c and c.runners is not None:
            state += f" (runners: {', '.join(c.runners) or 'none'})"
        plugin = ""
        if name in available:
            dist = available[name].dist
            plugin = f"  [{dist.name} {dist.version}]" if dist else "  [plugin]"
        print(f"{name:12} {state}{plugin}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="weirkey-server", description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--no-migrate", action="store_true", help="skip database migrations")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("serve", help="apply migrations, then serve the API (the default)")
    commands.add_parser("connectors", help="list connectors and which are enabled")
    args = parser.parse_args(argv)
    if args.command == "connectors":
        list_connectors()
        return
    if not args.no_migrate:
        upgrade()
    uvicorn.run("weirkey_server.main:app", host=args.host, port=args.port)
