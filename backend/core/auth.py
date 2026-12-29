"""
Shared authentication & authorization dependencies.

Use these instead of duplicating ``get_current_user`` in every module router.

Examples:
    from core.auth import require_user, require_admin, require_module

    router = APIRouter(dependencies=[Depends(require_module("web_manager"))])

    @router.post("/sites")
    def create_site(user = Depends(require_admin)):
        ...
"""
from __future__ import annotations

import json
import os
from typing import Any, Callable, Dict, List, Optional

from fastapi import Header, Query, Request
from fastapi.responses import JSONResponse

from .api import ApiError
from .security import verify_token
from .stream_tickets import consume_ticket
from . import user_model


# Public HTTP endpoints exempt from the global API auth gate.
# Login, login-page branding, and OAuth browser redirects must stay reachable
# without a Bearer token. Everything else under ``/api/*`` requires auth.
_PUBLIC_PATHS = {
    "/api/auth/login",
    "/api/panel_settings/branding/public",
    "/api/backup_manager/oauth/google/callback",
    "/api/cloud_sync/oauth/google/callback",
}

# When CoPanel is started in development without a database (e.g. a test
# harness) it can be useful to skip auth. Off by default in production.
_AUTH_DISABLED = os.environ.get("COPANEL_DISABLE_AUTH") == "1"


def fastapi_docs_enabled() -> bool:
    """Interactive OpenAPI is off unless ``COPANEL_ENABLE_DOCS=1``."""
    return os.environ.get("COPANEL_ENABLE_DOCS") == "1"


def fastapi_docs_kwargs() -> Dict[str, Optional[str]]:
    if fastapi_docs_enabled():
        return {}
    return {"docs_url": None, "redoc_url": None, "openapi_url": None}


def auth_disabled() -> bool:
    """True when ``COPANEL_DISABLE_AUTH=1`` (test / local harness only)."""
    return _AUTH_DISABLED


def _normalize_permitted(value: Any) -> List[str]:
    if isinstance(value, list):
        return [str(v) for v in value]
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [str(v) for v in parsed]
        except json.JSONDecodeError:
            return []
    return []


def _token_version_ok(payload: Dict[str, Any], user: Dict[str, Any]) -> bool:
    """Reject tokens issued before a password change or logout-all."""
    if "token_version" not in payload:
        return False
    try:
        claimed = int(payload["token_version"])
        actual = int(user.get("token_version") or 0)
    except (TypeError, ValueError):
        return False
    return claimed == actual


def user_from_verified_payload(payload: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Map a decoded JWT to a user, enforcing ``token_version``."""
    if not payload or "sub" not in payload:
        return None
    user = user_model.get_user_by_username(str(payload["sub"]))
    if not user or not _token_version_ok(payload, user):
        return None
    return user


def _user_from_bearer_token(token: Optional[str]) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    return user_from_verified_payload(verify_token(token))


def _user_from_token(authorization: Optional[str]) -> Optional[Dict[str, Any]]:
    if not authorization:
        return None
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return _user_from_bearer_token(parts[1])


# Query-string auth is only for transports that cannot send Authorization
# (EventSource, WebSocket upgrade). Only short-lived single-use ``?ticket=``
# values (see ``core.stream_tickets``) are accepted there; full JWTs in the
# query string are rejected so they never land in access logs.
_QUERY_TOKEN_PATHS = frozenset({"/api/platform/events"})
_QUERY_TOKEN_PREFIXES = (
    "/api/backup_manager/stream_task",
    "/api/terminal/ws",
    # Native browser download of a website backup (large file, no fetch/blob).
    "/api/web_manager/sites/backup/download",
    # AppStore modules (EventSource / WebSocket)
    "/api/cloud_sync/stream_pair",
    "/api/web_browser/ws",
)


def query_token_allowed(path: str) -> bool:
    """True when a ``?ticket=`` query value may authenticate ``path``."""
    if path in _QUERY_TOKEN_PATHS:
        return True
    return any(path == prefix or path.startswith(prefix + "/") for prefix in _QUERY_TOKEN_PREFIXES)


def _resolve_user(
    authorization: Optional[str] = None,
    access_token: Optional[str] = None,
    token: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve caller from Bearer header and, when provided, a query token."""
    if _AUTH_DISABLED:
        return {"id": 0, "username": "dev", "role": "superadmin", "permitted_modules": "[\"all\"]"}
    user = (
        _user_from_token(authorization)
        or _user_from_bearer_token(access_token)
        or _user_from_bearer_token(token)
    )
    if not user:
        raise ApiError("UNAUTHORIZED", "Authentication required.", http_status=401)
    return user


def require_user(
    authorization: str = Header(None),
) -> Dict[str, Any]:
    """Standard dependency: Bearer header only. Raises 401 if missing/invalid."""
    return _resolve_user(authorization)


def require_admin(
    authorization: str = Header(None),
) -> Dict[str, Any]:
    """Dependency that ensures the caller is a superadmin."""
    user = _resolve_user(authorization)
    if user.get("role") != "superadmin":
        raise ApiError("FORBIDDEN", "Administrator privileges required.", http_status=403)
    return user


def require_module(module_id: str) -> Callable[..., Dict[str, Any]]:
    """Dependency factory that ensures the caller can access ``module_id``.

    Superadmins always pass; other users must include the module id (or
    ``"all"``) in their ``permitted_modules`` list.
    """

    def _dep(
        authorization: str = Header(None),
    ) -> Dict[str, Any]:
        user = _resolve_user(authorization)
        if user.get("role") == "superadmin":
            return user
        permitted = _normalize_permitted(user.get("permitted_modules"))
        if "all" in permitted or module_id in permitted:
            return user
        raise ApiError(
            "FORBIDDEN",
            f"Access to module '{module_id}' is not granted.",
            http_status=403,
            details={"module": module_id},
        )

    return _dep


def optional_user(authorization: str = Header(None)) -> Optional[Dict[str, Any]]:
    """Returns the user if a valid token is present, else ``None``."""
    return _user_from_token(authorization)


def optional_user_sse(
    request: Request,
    authorization: str = Header(None),
) -> Optional[Dict[str, Any]]:
    """EventSource cannot send Authorization headers; accept a stream ``ticket``.

    The global middleware consumes the ticket and stores the user on
    ``request.state``; fall back to consuming it here when the middleware is
    not installed (e.g. minimal test apps).
    """
    user = _user_from_token(authorization)
    if user:
        return user
    user = getattr(request.state, "stream_user", None)
    if user:
        return user
    return consume_ticket(request.query_params.get("ticket"))


def user_from_access_token(access_token: Optional[str]) -> Optional[Dict[str, Any]]:
    """Resolve a user from a raw bearer token string (Authorization header)."""
    return _user_from_bearer_token(access_token)


def user_from_stream_ticket(ticket: Optional[str]) -> Optional[Dict[str, Any]]:
    """Resolve + consume a short-lived stream ticket (WebSocket / SSE query)."""
    return consume_ticket(ticket)


def user_has_module(user: Dict[str, Any], module_id: str) -> bool:
    """Return True if ``user`` may access ``module_id``."""
    if user.get("role") == "superadmin":
        return True
    permitted = _normalize_permitted(user.get("permitted_modules"))
    return "all" in permitted or module_id in permitted


async def api_auth_middleware(request: Request, call_next):
    """Reject unauthenticated access to ``/api/*`` except public paths.

    This is the primary defense against login-UI / DevTools bypass: even if the
    SPA is forced to render, mutating or reading panel data still requires a
    valid JWT. Module routers should still use ``require_module`` for RBAC.
    """
    if _AUTH_DISABLED:
        return await call_next(request)

    if request.method == "OPTIONS":
        return await call_next(request)

    path = request.url.path
    if not path.startswith("/api/") and path != "/api":
        return await call_next(request)

    if path in _PUBLIC_PATHS:
        return await call_next(request)

    authorization = request.headers.get("authorization")
    user = _user_from_token(authorization)
    if not user and query_token_allowed(path):
        user = consume_ticket(request.query_params.get("ticket"))
        if user:
            request.state.stream_user = user
    if not user and request.query_params.get("media_token"):
        from .stream_tickets import user_from_media_token

        user = user_from_media_token(request.query_params.get("media_token"), path)
        if user:
            request.state.stream_user = user
    if not user:
        return JSONResponse(
            status_code=401,
            content={
                "status": "error",
                "error": {
                    "code": "UNAUTHORIZED",
                    "message": "Authentication required.",
                    "details": None,
                },
            },
        )

    return await call_next(request)
