"""Print the API's OpenAPI spec: `python -m weirkey_server.openapi > server/openapi.json`."""

import json
from typing import Any

from weirkey_server.api.app import create_app
from weirkey_server.config import Settings


def spec() -> dict[str, Any]:
    return create_app(
        Settings(database_url="sqlite://", connectors=None, allow_unkeyed_evidence=True)
    ).openapi()


def main() -> None:
    print(json.dumps(spec(), indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
