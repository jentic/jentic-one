"""Workload identity federation issuer documents (OIDC discovery + JWKS).

``GET /federation/{name}/.well-known/openid-configuration`` and
``GET /federation/{name}/jwks.json`` serve the federation issuer's discovery
document and JWKS when ``auth.federation.enabled`` and
``auth.federation.serve_discovery`` are both on **and** ``{name}`` is the
issuer's own path segment (the issuer is ``https://<host>/federation/<name>``).
In every other case they answer the framework's plain route-not-found 404, so
the gate state cannot be told from an unknown path (the same posture as the
``/mcp``-scoped discovery documents in ``discovery.py``).

Both documents are public by design (a relying party fetches them without
credentials), hold public keys only, and are schema-hidden. The bytes are the
ones ``jentic-one federation-documents`` writes for static hosting.
"""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import Any
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from jentic_one.shared.auth.federation.documents import federation_documents
from jentic_one.shared.config import FEDERATION_ISSUER_PATH_RE, FederationConfig
from jentic_one.shared.context import Context
from jentic_one.shared.web.deps import get_ctx

_CACHE_CONTROL = "public, max-age=300"


def _served_name(config: FederationConfig) -> str | None:
    """The ``{name}`` this process answers for, or ``None`` when it serves nothing."""
    if not (config.enabled and config.serve_discovery and config.issuer):
        return None
    match = FEDERATION_ISSUER_PATH_RE.match(urlparse(config.issuer).path)
    return match.group(1) if match else None


class _FederationDocumentRoute(APIRoute):
    """Route class owning the federation gate, run before any dependency.

    A disabled surface, a process that does not serve discovery, or a
    ``{name}`` other than the issuer's answers exactly the framework's
    route-not-found body, so none of these states is observable.
    """

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            ctx: Context = request.app.state.ctx
            served = _served_name(ctx.config.auth.federation)
            if served is None or request.path_params.get("name") != served:
                return JSONResponse(status_code=404, content={"detail": "Not Found"})
            return await original(request)

        return handler


router = APIRouter(route_class=_FederationDocumentRoute)


def _json(body: bytes) -> Response:
    return Response(
        content=body,
        media_type="application/json",
        headers={"Cache-Control": _CACHE_CONTROL},
    )


@router.get(
    "/federation/{name}/.well-known/openid-configuration",
    include_in_schema=False,
    summary="Federation issuer OpenID discovery document",
)
async def federation_openid_configuration(name: str, ctx: Context = Depends(get_ctx)) -> Response:
    """The federation issuer's discovery document (``issuer``, ``jwks_uri``, algorithms)."""
    return _json(federation_documents(ctx.config.auth.federation).discovery)


@router.get(
    "/federation/{name}/jwks.json",
    include_in_schema=False,
    summary="Federation issuer JSON Web Key Set",
)
async def federation_jwks(name: str, ctx: Context = Depends(get_ctx)) -> Response:
    """The federation issuer's public signing keys."""
    return _json(federation_documents(ctx.config.auth.federation).jwks)
