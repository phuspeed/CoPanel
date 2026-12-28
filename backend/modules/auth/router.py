"""
Authentication and User Management FastAPI Router.

NOTE: This router still keeps its own ``get_current_user`` for backwards
compatibility - other modules that imported it directly continue to work.
New modules should prefer ``core.auth.require_user`` / ``require_admin``.
"""
import json
import threading
import time
from typing import Dict, Any, List, Optional
from fastapi import APIRouter, Depends, Header, Request
from pydantic import BaseModel

from core.api import ApiError, ok
from core.audit import record_audit
from core.auth import require_admin, require_user, user_from_verified_payload
from core.security import verify_password, create_access_token, verify_token
from core import user_model
from core.user_home import ensure_permitted_folders

# Username lockout is primary: 10 failures / 15 minutes for that username.
# IP is a short burst throttle on *failed* attempts only so a shared NAT/CDN
# hop cannot 429 every other account. Valid credentials for an unlocked
# username always succeed. Behind Cloudflare/another CDN, nginx must set
# real_ip so X-Real-IP / X-Forwarded-For is the client, not the edge.
_LOGIN_WINDOW_SEC = 15 * 60
_LOGIN_MAX_FAILURES = 10
_IP_BURST_WINDOW_SEC = 60
_IP_BURST_MAX_FAILURES = 30
_login_failures: Dict[str, List[float]] = {}
_login_lock = threading.Lock()


def _reset_login_attempts() -> None:
    """Test helper: drop every recorded login failure."""
    with _login_lock:
        _login_failures.clear()


def _prune_attempts(now: float, stamps: List[float]) -> List[float]:
    return [stamp for stamp in stamps if now - stamp < _LOGIN_WINDOW_SEC]


def _user_attempt_key(username: str) -> str:
    user_key = (username or "").strip().lower()[:128] or "-"
    return f"user:{user_key}"


def _ip_attempt_key(ip: str) -> str:
    ip_key = (ip or "unknown").strip()[:128] or "unknown"
    return f"ip:{ip_key}"


def _attempt_keys(ip: str, username: str) -> List[str]:
    return [_ip_attempt_key(ip), _user_attempt_key(username)]


def _valid_ip(value: str) -> Optional[str]:
    """Return a normalized IP string, or None when ``value`` is not an IP."""
    import ipaddress

    candidate = (value or "").strip()
    if candidate.startswith("[") and "]" in candidate:
        candidate = candidate[1 : candidate.index("]")]
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def _client_ip(request: Request) -> str:
    """Peer address. Trust forwarding headers only from the local nginx proxy.

    nginx sets ``X-Real-IP`` to ``$remote_addr`` (overwriting anything the
    client sent), while ``X-Forwarded-For`` is *appended* to, so its first
    entry can be spoofed by the client. Prefer ``X-Real-IP`` and fall back to
    the last ``X-Forwarded-For`` hop (the one nginx appended).
    """
    peer = request.client.host if request.client and request.client.host else "unknown"
    if peer in {"127.0.0.1", "::1", "localhost"}:
        real_ip = _valid_ip(request.headers.get("x-real-ip") or "")
        if real_ip:
            return real_ip
        hops = [h for h in (request.headers.get("x-forwarded-for") or "").split(",") if h.strip()]
        if hops:
            forwarded = _valid_ip(hops[-1])
            if forwarded:
                return forwarded
    return peer


def _login_is_limited(ip: str, username: str) -> bool:
    """True when this username is locked. IP is not a global lockout."""
    now = time.monotonic()
    user_key = _user_attempt_key(username)
    with _login_lock:
        if len(_login_failures) > 10000:
            _login_failures.clear()
        stamps = _prune_attempts(now, _login_failures.get(user_key, []))
        if stamps:
            _login_failures[user_key] = stamps
        elif user_key in _login_failures:
            del _login_failures[user_key]
        return len(stamps) >= _LOGIN_MAX_FAILURES


def _ip_burst_limited(ip: str) -> bool:
    now = time.monotonic()
    ip_key = _ip_attempt_key(ip)
    with _login_lock:
        stamps = [s for s in _login_failures.get(ip_key, []) if now - s < _IP_BURST_WINDOW_SEC]
        if stamps:
            _login_failures[ip_key] = _prune_attempts(now, _login_failures.get(ip_key, []))
        return len(stamps) >= _IP_BURST_MAX_FAILURES


def _record_login_failure(ip: str, username: str) -> None:
    now = time.monotonic()
    with _login_lock:
        for key in _attempt_keys(ip, username):
            stamps = _prune_attempts(now, _login_failures.get(key, []))
            stamps.append(now)
            _login_failures[key] = stamps


def _clear_login_failures(ip: str, username: str) -> None:
    """Clear the username bucket only; keep IP burst history."""
    with _login_lock:
        _login_failures.pop(_user_attempt_key(username), None)


def _lockout_retry_after(username: str) -> int:
    """Seconds until the username lockout lifts (oldest counted failure ages out)."""
    now = time.monotonic()
    user_key = _user_attempt_key(username)
    with _login_lock:
        stamps = sorted(_prune_attempts(now, _login_failures.get(user_key, [])))
    if len(stamps) < _LOGIN_MAX_FAILURES:
        return 0
    # Once the failure at this index expires, fewer than the max remain.
    expires_at = stamps[len(stamps) - _LOGIN_MAX_FAILURES] + _LOGIN_WINDOW_SEC
    return max(1, int(expires_at - now + 0.999))


def _ip_burst_retry_after(ip: str) -> int:
    now = time.monotonic()
    ip_key = _ip_attempt_key(ip)
    with _login_lock:
        stamps = sorted(s for s in _login_failures.get(ip_key, []) if now - s < _IP_BURST_WINDOW_SEC)
    if len(stamps) < _IP_BURST_MAX_FAILURES:
        return 0
    expires_at = stamps[len(stamps) - _IP_BURST_MAX_FAILURES] + _IP_BURST_WINDOW_SEC
    return max(1, int(expires_at - now + 0.999))


def _minutes_phrase(seconds: int) -> str:
    minutes = max(1, -(-int(seconds) // 60))
    return f"{minutes} minute" if minutes == 1 else f"{minutes} minutes"


def _lockout_error(seconds: int, *, ip_burst: bool = False) -> ApiError:
    wait = _minutes_phrase(seconds)
    if ip_burst:
        message = (
            "Too many failed login attempts from your address. "
            f"Please try again in about {wait}."
        )
        reason = "ip_burst"
    else:
        message = (
            "This account is temporarily locked due to too many failed login attempts. "
            f"Please try again in about {wait}."
        )
        reason = "account_locked"
    return ApiError(
        "RATE_LIMITED",
        message,
        http_status=429,
        details={
            "reason": reason,
            "retry_after_seconds": int(seconds),
            "retry_after_minutes": max(1, -(-int(seconds) // 60)),
        },
    )


def _enforce_login_rate_limit(ip: str, username: str) -> None:
    if _login_is_limited(ip, username):
        retry_after = _lockout_retry_after(username)
        record_audit(
            "auth.login.locked",
            module="auth",
            target=username,
            actor=username,
            status="error",
            ip=ip,
            meta={"retry_after_seconds": retry_after},
        )
        raise _lockout_error(retry_after)


def _require_json_login(request: Request) -> None:
    """Reject form-urlencoded (and other non-JSON) login bodies with 422, not 500."""
    raw = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if raw != "application/json":
        raise ApiError(
            "VALIDATION_ERROR",
            "Login requires Content-Type: application/json.",
            http_status=422,
        )

router = APIRouter()


def _public_user(user: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "id": user["id"],
        "username": user["username"],
        "role": user["role"],
        "permitted_modules": user["permitted_modules"],
        "permitted_folders": user["permitted_folders"],
        "totp_enabled": bool(user.get("totp_enabled")),
    }


class LoginRequest(BaseModel):
    username: str
    password: str
    totp_code: Optional[str] = None


class CreateUserRequest(BaseModel):
    username: str
    password: str
    role: str
    permitted_modules: List[str]
    permitted_folders: List[str]


class UpdateUserRequest(BaseModel):
    role: str
    permitted_modules: List[str]
    permitted_folders: List[str]


def get_current_user(authorization: str = Header(None)) -> Dict[str, Any]:
    """Backwards-compatible dependency used by older modules.

    New code should import :func:`core.auth.require_user` directly.
    """
    if not authorization:
        raise ApiError("UNAUTHORIZED", "Missing authentication header.", http_status=401)
    parts = authorization.split()
    if len(parts) != 2 or parts[0].lower() != "bearer":
        raise ApiError("UNAUTHORIZED", "Invalid authorization header format.", http_status=401)
    payload = verify_token(parts[1])
    user = user_from_verified_payload(payload)
    if not user:
        raise ApiError("UNAUTHORIZED", "Invalid or expired token.", http_status=401)
    return user


@router.post("/login", dependencies=[Depends(_require_json_login)])
def login(req: LoginRequest, request: Request) -> Dict[str, Any]:
    """Authenticates users and produces a JWT access token."""
    client_ip = _client_ip(request)
    _enforce_login_rate_limit(client_ip, req.username)
    user = user_model.get_user_by_username(req.username)
    if not user or not verify_password(req.password, user["password_hash"]):
        _record_login_failure(client_ip, req.username)
        record_audit(
            "auth.login.fail",
            module="auth",
            target=req.username,
            actor=req.username,
            status="error",
            ip=client_ip,
        )
        if _ip_burst_limited(client_ip):
            raise _lockout_error(_ip_burst_retry_after(client_ip), ip_burst=True)
        raise ApiError("INVALID_CREDENTIALS", "Incorrect username or password.", http_status=401)

    if user.get("totp_enabled"):
        code = (req.totp_code or "").strip()
        if not code:
            raise ApiError(
                "TOTP_REQUIRED",
                "Two-factor authentication code required.",
                http_status=401,
                details={"need_2fa": True},
            )
        secret = user.get("totp_secret") or ""
        import pyotp
        if not secret or not pyotp.TOTP(secret).verify(code, valid_window=1):
            record_audit(
                "auth.login.fail",
                module="auth",
                target=req.username,
                actor=req.username,
                status="error",
                ip=client_ip,
                meta={"reason": "totp"},
            )
            _record_login_failure(client_ip, req.username)
            raise ApiError("INVALID_CREDENTIALS", "Invalid two-factor code.", http_status=401)

    _clear_login_failures(client_ip, req.username)
    if user.get("role") == "superadmin":
        user_model.clear_admin_password_file()
    else:
        # Create a missing home / permitted folder at login (never on a GET).
        ensure_permitted_folders(user)
    token = create_access_token(
        data={
            "sub": user["username"],
            "token_version": int(user.get("token_version") or 0),
        }
    )
    record_audit(
        "auth.login.ok",
        module="auth",
        target=user["username"],
        actor=user["username"],
        actor_id=user["id"],
        ip=client_ip,
    )
    return {
        "status": "success",
        "access_token": token,
        "token_type": "bearer",
        "user": _public_user(user),
    }


@router.post("/stream-ticket")
def stream_ticket(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    """Issue a ~60s single-use ticket for EventSource / WebSocket query auth."""
    from core.stream_tickets import TICKET_TTL_SECONDS, TicketRateLimited, issue_ticket

    try:
        ticket = issue_ticket(user)
    except TicketRateLimited as exc:
        raise ApiError("RATE_LIMITED", str(exc), http_status=429)
    return {
        "status": "success",
        "ticket": ticket,
        "expires_in": TICKET_TTL_SECONDS,
    }


class MediaTokenRequest(BaseModel):
    scope: str


@router.post("/media-token")
def media_token(req: MediaTokenRequest, user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    """Reusable, path-scoped token for <audio>/<img> URLs (see core.stream_tickets)."""
    from core.auth import user_has_module
    from core.stream_tickets import (
        MEDIA_TOKEN_TTL_SECONDS,
        TicketRateLimited,
        issue_media_token,
        media_scope_module,
    )

    module = media_scope_module(req.scope)
    if not module or not user_has_module(user, module):
        raise ApiError("FORBIDDEN", "Not allowed for this scope.", http_status=403)
    try:
        token = issue_media_token(user, req.scope)
    except ValueError:
        raise ApiError("BAD_REQUEST", "Unknown media scope.", http_status=400)
    except TicketRateLimited as exc:
        raise ApiError("RATE_LIMITED", str(exc), http_status=429)
    return {"status": "success", "token": token, "expires_in": MEDIA_TOKEN_TTL_SECONDS}


@router.post("/logout")
def logout(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    """Invalidate every token for this user (logout-all)."""
    user_model.bump_token_version(int(user["id"]))
    from core.stream_tickets import revoke_user_tickets

    revoke_user_tickets(str(user.get("username") or ""))
    record_audit(
        "auth.logout",
        module="auth",
        target=user.get("username"),
        actor=user.get("username"),
        actor_id=user.get("id"),
    )
    return {
        "status": "success",
        "message": "Logged out.",
    }


@router.get("/me")
def get_me(user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    """Returns details about the current logged-in user."""
    return {
        "status": "success",
        "user": _public_user(user),
    }


@router.get("/users")
def list_users(user: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    """Retrieves all registered user accounts on the panel."""
    return {
        "status": "success",
        "users": user_model.get_all_users()
    }


@router.post("/users")
def register_user(req: CreateUserRequest, user: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    """Registers a new user profile on the system."""
    try:
        user_id = user_model.create_user(
            username=req.username,
            password_plain=req.password,
            role=req.role,
            permitted_modules=json.dumps(req.permitted_modules),
            permitted_folders=json.dumps(req.permitted_folders)
        )
        ensure_permitted_folders(
            {"username": req.username, "role": req.role, "permitted_folders": req.permitted_folders}
        )
        record_audit(
            "users.create",
            module="auth",
            target=req.username,
            actor=user.get("username"),
            actor_id=user.get("id"),
            meta={"role": req.role},
        )
        return {
            "status": "success",
            "message": f"Successfully created user '{req.username}'",
            "user_id": user_id
        }
    except ValueError as e:
        raise ApiError("CONFLICT", str(e), http_status=400)


@router.put("/users/{user_id}")
def edit_user(user_id: int, req: UpdateUserRequest, user: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    """Updates user roles and permissions."""
    updated = user_model.update_user(
        user_id=user_id,
        role=req.role,
        permitted_modules=json.dumps(req.permitted_modules),
        permitted_folders=json.dumps(req.permitted_folders)
    )
    if not updated:
        raise ApiError("NOT_FOUND", "User not found.", http_status=404)
    target_user = user_model.get_user_by_id(user_id)
    if target_user:
        ensure_permitted_folders(
            {"username": target_user.get("username"), "role": req.role, "permitted_folders": req.permitted_folders}
        )

    record_audit(
        "users.update",
        module="auth",
        target=str(user_id),
        actor=user.get("username"),
        actor_id=user.get("id"),
        meta={"role": req.role},
    )
    return {
        "status": "success",
        "message": f"Successfully updated user ID {user_id}"
    }


@router.delete("/users/{user_id}")
def remove_user(user_id: int, user: Dict[str, Any] = Depends(require_admin)) -> Dict[str, Any]:
    """Deletes a user account."""
    deleted = user_model.delete_user(user_id)
    if not deleted:
        raise ApiError("NOT_FOUND", "User not found.", http_status=404)

    record_audit(
        "users.delete",
        module="auth",
        target=str(user_id),
        actor=user.get("username"),
        actor_id=user.get("id"),
    )
    return {
        "status": "success",
        "message": f"Successfully deleted user ID {user_id}"
    }


class ChangePasswordRequest(BaseModel):
    old_password: str
    new_password: str


@router.post("/change-password")
def user_change_password(req: ChangePasswordRequest, user: Dict[str, Any] = Depends(require_user)) -> Dict[str, Any]:
    """Allows any logged-in user to change their own password, validating the old one."""
    if not verify_password(req.old_password, user["password_hash"]):
        raise ApiError("INVALID_CREDENTIALS", "Incorrect old password.", http_status=400)

    updated = user_model.change_password(user["id"], req.new_password)
    if not updated:
        raise ApiError("INTERNAL_ERROR", "Failed to change password.", http_status=500)
    record_audit(
        "auth.password.change",
        module="auth",
        target=user["username"],
        actor=user["username"],
        actor_id=user["id"],
    )
    return {
        "status": "success",
        "message": "Password changed successfully."
    }
