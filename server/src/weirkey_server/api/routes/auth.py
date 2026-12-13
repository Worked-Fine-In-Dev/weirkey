from fastapi import APIRouter, Request

from weirkey_server.oidc import OidcAuth
from weirkey_server.schemas import AuthConfigOut, OidcConfigOut

router = APIRouter(prefix="/v1/auth", tags=["auth"])


@router.get("/config", response_model=AuthConfigOut)
def auth_config(request: Request) -> AuthConfigOut:
    """How people can sign in. Needs no token, so `weirkey login` can find the provider."""
    oidc: OidcAuth | None = request.app.state.oidc
    if oidc is None:
        return AuthConfigOut(oidc=None)
    return AuthConfigOut(
        oidc=OidcConfigOut(issuer=oidc.issuer, client_id=oidc.client_id, user_claim=oidc.user_claim)
    )
