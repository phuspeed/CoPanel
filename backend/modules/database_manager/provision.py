"""
Create a database together with its dedicated user, for both engines.

The flow never touches anything that already exists: both names are checked
first, every object is created with a plain ``CREATE`` (which fails rather
than overwrite), and rollback removes only what this call created.

An *engine* object supplies ``accounts``, ``unavailable()``,
``validate_name()``, ``generate_password()``, ``database_exists()``,
``user_exists()``, ``create_database()``, ``create_account()``, ``grant()``,
``drop_database()`` and ``drop_account()``. The existence checks and the
create/grant/drop steps raise on failure.
"""
from __future__ import annotations

import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.validators import validate_db_username

# Printable ASCII only: it survives every client charset and config file format.
_PASSWORD_RE = re.compile(r"[ -~]{1,128}")


def require_ok(result: Dict[str, Any]) -> None:
    """Turn a manager's ``{"status": "error"}`` result into an exception."""
    if result.get("status") != "success":
        raise RuntimeError(result.get("message") or "Operation failed.")


def _error(code: str, message: str) -> Dict[str, Any]:
    return {"status": "error", "code": code, "message": message}


def _redact(message: str, password: str) -> str:
    """Database errors can quote the failing statement, so strip the password."""
    lines = message.strip().splitlines()
    text = lines[0] if lines else "Database command failed."
    variants = {
        password,
        password.replace("'", "''"),
        password.replace("\\", "\\\\").replace("'", "\\'").replace('"', '\\"'),
    }
    for variant in sorted(variants, key=len, reverse=True):
        text = text.replace(variant, "***")
    return text


class MockProvisioner:
    """JSON-file engine for Windows and ``COPANEL_MOCK``, built on a manager's CRUD."""

    accounts = ("localhost",)

    def __init__(
        self,
        *,
        validate_name: Callable[[str], str],
        generate_password: Callable[[], str],
        databases: Callable[[], List[Dict[str, Any]]],
        users: Callable[[], List[Dict[str, Any]]],
        create_database: Callable[[str], Dict[str, Any]],
        create_user: Callable[[str, str, str], Dict[str, Any]],
        delete_database: Callable[[str], Dict[str, Any]],
        delete_user: Callable[[str], Dict[str, Any]],
    ) -> None:
        self.validate_name = validate_name
        self.generate_password = generate_password
        self._databases = databases
        self._users = users
        self._create_database = create_database
        self._create_user = create_user
        self._delete_database = delete_database
        self._delete_user = delete_user

    def unavailable(self) -> Optional[str]:
        return None

    def database_exists(self, name: str) -> bool:
        return any(db.get("name") == name for db in self._databases())

    def user_exists(self, user: str) -> bool:
        return any(row.get("user") == user for row in self._users())

    def create_database(self, name: str) -> None:
        require_ok(self._create_database(name))

    def create_account(self, name: str, user: str, account: str, password: str) -> None:
        require_ok(self._create_user(name, user, password))

    def grant(self, name: str, user: str) -> None:
        pass

    def drop_database(self, name: str) -> None:
        require_ok(self._delete_database(name))

    def drop_account(self, user: str, account: str) -> None:
        require_ok(self._delete_user(user))


def create_database_with_user(
    engine: Any,
    name: str,
    user: Optional[str] = None,
    password: Optional[str] = None,
) -> Dict[str, Any]:
    """Create ``name`` and its user; on any failure leave the server as it was."""
    try:
        name = engine.validate_name((name or "").strip())
    except ValueError as exc:
        return _error("INVALID_NAME", str(exc))
    try:
        user = validate_db_username((user or "").strip() or name)
    except ValueError as exc:
        return _error("INVALID_USER", str(exc))
    password = password or engine.generate_password()
    if not _PASSWORD_RE.fullmatch(password):
        return _error("INVALID_PASSWORD", "Password must be 1-128 printable ASCII characters.")

    unavailable = engine.unavailable()
    if unavailable:
        return _error("ENGINE_UNAVAILABLE", unavailable)

    try:
        if engine.database_exists(name):
            return _error("DB_EXISTS", f"Database '{name}' already exists.")
        if engine.user_exists(user):
            return _error("USER_EXISTS", f"User '{user}' already exists.")
    except Exception as exc:
        return _error("CHECK_FAILED", _redact(str(exc), password))

    undo: List[Tuple[str, Callable[[], None]]] = []
    try:
        engine.create_database(name)
        undo.append((f"database '{name}'", lambda: engine.drop_database(name)))
        for account in engine.accounts:
            engine.create_account(name, user, account, password)
            undo.append(
                (f"user '{user}'@'{account}'", lambda account=account: engine.drop_account(user, account))
            )
        engine.grant(name, user)
    except Exception as exc:
        # Database first: PostgreSQL will not drop a role that still owns one.
        leftovers = []
        for label, step in undo:
            try:
                step()
            except Exception:
                leftovers.append(label)
        message = _redact(str(exc), password)
        if leftovers:
            return _error(
                "ROLLBACK_FAILED",
                f"{message} Could not remove {', '.join(leftovers)}; delete manually.",
            )
        return _error("CREATE_FAILED", message)

    return {
        "status": "success",
        "message": f"Database '{name}' and user '{user}' created.",
        "connection": {"host": "localhost", "database": name, "user": user, "password": password},
    }
