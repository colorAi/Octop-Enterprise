"""Minimal HTTP listener on port 80 — redirect to HTTPS."""

from __future__ import annotations

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import RedirectResponse
from starlette.routing import Route


def build_http_companion_app(*, https_port: int) -> Starlette:
    """Redirect plain HTTP requests to HTTPS."""

    async def redirect_https(request: Request) -> RedirectResponse:
        host = (request.headers.get("host") or "localhost").split(":")[0]
        path = request.url.path or "/"
        base = f"https://{host}" if https_port == 443 else f"https://{host}:{https_port}"
        target = f"{base}{path}"
        if request.url.query:
            target = f"{target}?{request.url.query}"
        return RedirectResponse(target, status_code=301)

    return Starlette(
        routes=[
            Route("/", redirect_https),
            Route("/{path:path}", redirect_https),
        ]
    )
