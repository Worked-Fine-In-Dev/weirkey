from fastapi import APIRouter, Request

from weirkey_server.api.deps import AdminDep
from weirkey_server.connectors import Connector
from weirkey_server.schemas import ConnectorOut

router = APIRouter(prefix="/v1/connectors", tags=["connectors"])


@router.get("", response_model=list[ConnectorOut])
def list_connectors(_: AdminDep, request: Request) -> list[Connector]:
    """The connectors this server has enabled: the system kinds it can carry out requests for.

    Admins only: it names the plugin packages and versions installed."""
    enabled: list[Connector] = request.app.state.connectors
    return enabled
