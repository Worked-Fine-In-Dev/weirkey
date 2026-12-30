"""The web UI: static files, served with headers that let the page run only these files."""

from importlib import resources

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import RedirectResponse, Response

from weirkey_server.oidc import OidcAuth

router = APIRouter(include_in_schema=False)

_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".png": "image/png",
}
_FILES = {
    f.name: f
    for f in (resources.files("weirkey_server") / "static").iterdir()
    if f.is_file() and f.name[f.name.rfind(".") :] in _TYPES
}


def _csp(request: Request) -> str:
    oidc: OidcAuth | None = request.app.state.oidc
    connect = " ".join(["'self'", *(oidc.browser_origins() if oidc else [])])
    return "; ".join(
        [
            "default-src 'none'",
            "script-src 'self'",
            "style-src 'self'",
            "img-src 'self'",
            f"connect-src {connect}",
            "base-uri 'none'",
            "form-action 'self'",
            "frame-ancestors 'none'",
        ]
    )


def _serve(request: Request, name: str) -> Response:
    file = _FILES.get(name)
    if file is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "not found")
    headers = {
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        # Sign-in returns to the page with a code in the URL; keep it out of Referer headers.
        "Referrer-Policy": "no-referrer",
        "Cross-Origin-Opener-Policy": "same-origin",
        "Cache-Control": "no-cache",
    }
    if name == "index.html":
        headers["Content-Security-Policy"] = _csp(request)
        headers["Cache-Control"] = "no-store"
    media_type = _TYPES[name[name.rfind(".") :]]
    return Response(file.read_bytes(), media_type=media_type, headers=headers)


@router.api_route("/", methods=["GET", "HEAD"])
@router.api_route("/ui", methods=["GET", "HEAD"])
def to_ui() -> RedirectResponse:
    return RedirectResponse("ui/")


@router.api_route("/ui/", methods=["GET", "HEAD"])
def index(request: Request) -> Response:
    return _serve(request, "index.html")


@router.api_route("/favicon.ico", methods=["GET", "HEAD"])
def favicon(request: Request) -> Response:
    return _serve(request, "favicon.png")


@router.api_route("/ui/{name}", methods=["GET", "HEAD"])
def asset(request: Request, name: str) -> Response:
    return _serve(request, name)
