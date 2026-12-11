import json
from pathlib import Path

from weirkey_server.openapi import spec

SPEC = Path(__file__).parents[1] / "openapi.json"


def test_committed_spec_is_current() -> None:
    assert json.loads(SPEC.read_text()) == spec(), (
        "server/openapi.json is out of date; run: "
        "uv run python -m weirkey_server.openapi > server/openapi.json"
    )
