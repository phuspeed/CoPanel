"""
PostgreSQL adapter for database_manager.

Mirrors the MySQL :class:`DBManager` API so the wizard / dashboard can
treat the two engines uniformly. The actual implementation just shells out
to ``psql`` via ``sudo -u postgres`` on Linux; on Windows it falls back to
the same JSON mock store the MySQL adapter uses.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import secrets
import string
from pathlib import Path
from typing import Any, Dict, List

from core.validators import validate_db_name, validate_db_username

from .provision import MockProvisioner, _redact, require_ok

IS_WINDOWS = os.name == "nt"
MOCK_PG_FILE = (
    Path("./test_nginx/postgres_databases.json")
    if IS_WINDOWS
    else Path("/var/lib/copanel/postgres_databases.json")
)
MOCK_PG_USERS = (
    Path("./test_nginx/postgres_users.json")
    if IS_WINDOWS
    else Path("/var/lib/copanel/postgres_users.json")
)


def _has_psql() -> bool:
    return bool(shutil.which("psql")) and not IS_WINDOWS


def _psql(sql: str) -> subprocess.CompletedProcess:
    """Run SQL via stdin so passwords are not visible in process arguments."""
    cmd = ["sudo", "-u", "postgres", "psql", "-v", "ON_ERROR_STOP=1", "-tA"]
    return subprocess.run(
        cmd,
        input=sql if sql.endswith("\n") else sql + "\n",
        capture_output=True,
        text=True,
        timeout=30,
        shell=False,
    )


def _escape_pg_literal(value: str) -> str:
    return value.replace("'", "''")


def _psql_ok(sql: str) -> str:
    res = _psql(sql)
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or "psql failed")
    return (res.stdout or "").strip()


def _create_role_sql(username: str, password: str) -> str:
    return f"CREATE USER \"{username}\" WITH PASSWORD '{_escape_pg_literal(password)}';"


def _grant_database_sql(dbname: str, username: str) -> str:
    return f"GRANT ALL PRIVILEGES ON DATABASE \"{dbname}\" TO \"{username}\";"


# PostgreSQL logs a failing statement verbatim by default, password included.
_NO_STATEMENT_LOG = (
    "SET log_min_error_statement TO PANIC;\n"
    "SET log_statement TO 'none';\n"
    "SET log_min_duration_statement TO -1;\n"
)


def _load_mock(path: Path, default: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(default), encoding="utf-8")
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return []


def _save_mock(path: Path, data: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


class PostgresManager:
    @staticmethod
    def detect_status() -> Dict[str, Any]:
        installed = bool(_has_psql() or (not IS_WINDOWS and os.path.exists("/var/lib/postgresql")))
        if IS_WINDOWS:
            return {"installed": True, "running": True, "mode": "mock", "engine": "postgres"}
        running = False
        if installed:
            try:
                res = subprocess.run(["systemctl", "is-active", "postgresql"], capture_output=True, text=True)
                running = res.stdout.strip() == "active"
            except Exception:
                running = False
        return {"installed": installed, "running": running, "mode": "native" if _has_psql() else "mock", "engine": "postgres"}

    @staticmethod
    def generate_password(length: int = 18) -> str:
        alphabet = string.ascii_letters + string.digits + "!@#$%^&*()-_=+"
        return "".join(secrets.choice(alphabet) for _ in range(max(12, min(length, 64))))

    @staticmethod
    def provisioner():
        """Engine used by ``provision.create_database_with_user``."""
        if IS_WINDOWS or (os.environ.get("COPANEL_MOCK") == "1" and not _has_psql()):
            return MockProvisioner(
                validate_name=_PostgresProvisioner.validate_name,
                generate_password=PostgresManager.generate_password,
                databases=lambda: _load_mock(MOCK_PG_FILE, []),
                users=lambda: _load_mock(MOCK_PG_USERS, []),
                create_database=PostgresManager.create_database,
                create_user=lambda db, user, pwd: PostgresManager.create_user(user, pwd, db),
                delete_database=PostgresManager.delete_database,
                delete_user=PostgresManager.delete_user,
            )
        return _PostgresProvisioner()

    @staticmethod
    def list_databases() -> List[Dict[str, Any]]:
        if not _has_psql():
            return _load_mock(MOCK_PG_FILE, [{"name": "demo_pg", "size": "1.0 MB"}])
        try:
            res = _psql("SELECT datname FROM pg_database WHERE datistemplate = false;")
            if res.returncode != 0:
                return _load_mock(MOCK_PG_FILE, [])
            names = [line.strip() for line in res.stdout.splitlines() if line.strip()]
            ignore = {"postgres", "template0", "template1"}
            return [{"name": n, "size": "N/A"} for n in names if n not in ignore]
        except Exception:
            return _load_mock(MOCK_PG_FILE, [])

    @staticmethod
    def create_database(name: str) -> Dict[str, Any]:
        try:
            name = validate_db_name(name)
        except ValueError as exc:
            return {"status": "error", "message": str(exc)}
        if not _has_psql():
            dbs = _load_mock(MOCK_PG_FILE, [])
            if any(db["name"] == name for db in dbs):
                return {"status": "error", "message": "Database already exists."}
            dbs.append({"name": name, "size": "0 MB"})
            _save_mock(MOCK_PG_FILE, dbs)
            return {"status": "success", "message": f"Database '{name}' created (mock)."}
        res = _psql(f"CREATE DATABASE \"{name}\";")
        if res.returncode != 0:
            return {"status": "error", "message": res.stderr.strip() or "Failed to create database"}
        return {"status": "success", "message": f"Database '{name}' created successfully."}

    @staticmethod
    def delete_database(name: str) -> Dict[str, Any]:
        try:
            name = validate_db_name(name)
        except ValueError as exc:
            return {"status": "error", "message": str(exc)}
        if not _has_psql():
            dbs = _load_mock(MOCK_PG_FILE, [])
            _save_mock(MOCK_PG_FILE, [d for d in dbs if d["name"] != name])
            return {"status": "success", "message": f"Database '{name}' deleted (mock)."}
        res = _psql(f"DROP DATABASE IF EXISTS \"{name}\";")
        if res.returncode != 0:
            return {"status": "error", "message": res.stderr.strip()}
        return {"status": "success", "message": f"Database '{name}' deleted successfully."}

    @staticmethod
    def list_users() -> List[Dict[str, Any]]:
        if not _has_psql():
            return _load_mock(MOCK_PG_USERS, [])
        try:
            res = _psql("SELECT usename FROM pg_user;")
            if res.returncode != 0:
                return _load_mock(MOCK_PG_USERS, [])
            return [{"user": line.strip(), "host": "localhost"} for line in res.stdout.splitlines() if line.strip()]
        except Exception:
            return _load_mock(MOCK_PG_USERS, [])

    @staticmethod
    def create_user(username: str, password: str, dbname: str) -> Dict[str, Any]:
        try:
            username = validate_db_username(username)
            dbname = validate_db_name(dbname)
        except ValueError as exc:
            return {"status": "error", "message": str(exc)}
        if not password or "\x00" in password:
            return {"status": "error", "message": "Username and password required."}
        if not _has_psql():
            users = _load_mock(MOCK_PG_USERS, [])
            if any(u["user"] == username for u in users):
                return {"status": "error", "message": "User already exists."}
            users.append({"user": username, "host": "localhost", "db": dbname})
            _save_mock(MOCK_PG_USERS, users)
            return {"status": "success", "message": f"User '{username}' created (mock)."}
        for sql in (
            _NO_STATEMENT_LOG + _create_role_sql(username, password),
            _grant_database_sql(dbname, username),
            f'\\connect "{dbname}"\nGRANT USAGE, CREATE ON SCHEMA public TO "{username}";',
        ):
            res = _psql(sql)
            if res.returncode != 0:
                return {"status": "error", "message": _redact(res.stderr.strip(), password)}
        return {"status": "success", "message": f"User '{username}' created and granted on '{dbname}'."}

    @staticmethod
    def delete_user(username: str) -> Dict[str, Any]:
        try:
            username = validate_db_username(username)
        except ValueError as exc:
            return {"status": "error", "message": str(exc)}
        if not _has_psql():
            users = _load_mock(MOCK_PG_USERS, [])
            _save_mock(MOCK_PG_USERS, [u for u in users if u["user"] != username])
            return {"status": "success", "message": f"User '{username}' deleted (mock)."}
        res = _psql(f"SELECT 1 FROM pg_roles WHERE rolname = '{_escape_pg_literal(username)}';")
        if res.returncode != 0:
            return {"status": "error", "message": res.stderr.strip()}
        if (res.stdout or "").strip() == "1":
            # Since PostgreSQL 15 a new user gets privileges on schema public (and may
            # own tables there), so DROP ROLE alone fails with "some objects depend on it".
            # Hand owned objects to the admin role and drop the remaining grants in
            # every database, then drop the role.
            res = _psql("SELECT datname FROM pg_database WHERE datallowconn AND NOT datistemplate;")
            if res.returncode != 0:
                return {"status": "error", "message": res.stderr.strip()}
            for db in [line.strip() for line in (res.stdout or "").splitlines() if line.strip()]:
                quoted_db = db.replace('"', '""')
                res = _psql(
                    '\\connect "' + quoted_db + '"\n'
                    f'REASSIGN OWNED BY "{username}" TO CURRENT_USER;\n'
                    f'DROP OWNED BY "{username}";'
                )
                if res.returncode != 0:
                    return {"status": "error", "message": res.stderr.strip()}
        res = _psql(f"DROP USER IF EXISTS \"{username}\";")
        if res.returncode != 0:
            return {"status": "error", "message": res.stderr.strip()}
        return {"status": "success", "message": f"User '{username}' deleted."}

    @staticmethod
    def set_user_password(username: str, password: str) -> Dict[str, Any]:
        try:
            username = validate_db_username(username)
        except ValueError as exc:
            return {"status": "error", "message": str(exc)}
        if not password or "\x00" in password:
            return {"status": "error", "message": "Username and password required."}
        if not _has_psql():
            users = _load_mock(MOCK_PG_USERS, [])
            if not any(u["user"] == username for u in users):
                return {"status": "error", "message": "User not found."}
            return {"status": "success", "message": f"Password updated for '{username}' (mock)."}
        safe_pwd = _escape_pg_literal(password)
        res = _psql(f"ALTER USER \"{username}\" WITH PASSWORD '{safe_pwd}';")
        if res.returncode != 0:
            return {"status": "error", "message": res.stderr.strip() or "Failed to update password"}
        return {"status": "success", "message": f"Password updated for '{username}'."}


class _PostgresProvisioner:
    accounts = ("localhost",)
    generate_password = staticmethod(PostgresManager.generate_password)

    @staticmethod
    def validate_name(name: str) -> str:
        name = validate_db_name(name)
        # PostgreSQL silently truncates longer identifiers, which would break rollback.
        if len(name) > 63:
            raise ValueError("PostgreSQL database names are limited to 63 characters.")
        return name

    def unavailable(self):
        return None if _has_psql() else "PostgreSQL is not installed (psql not found)."

    def database_exists(self, name: str) -> bool:
        return _psql_ok(f"SELECT 1 FROM pg_database WHERE datname='{name}';") == "1"

    def user_exists(self, user: str) -> bool:
        return _psql_ok(f"SELECT 1 FROM pg_roles WHERE rolname='{user}';") == "1"

    def create_database(self, name: str) -> None:
        _psql_ok(f'CREATE DATABASE "{name}";')

    def create_account(self, name: str, user: str, account: str, password: str) -> None:
        _psql_ok(_NO_STATEMENT_LOG + _create_role_sql(user, password))

    def grant(self, name: str, user: str) -> None:
        _psql_ok(_grant_database_sql(name, user))
        # Ownership is what lets the user create tables in ``public`` on PostgreSQL 15+.
        _psql_ok(f'ALTER DATABASE "{name}" OWNER TO "{user}";')

    def drop_database(self, name: str) -> None:
        require_ok(PostgresManager.delete_database(name))

    def drop_account(self, user: str, account: str) -> None:
        require_ok(PostgresManager.delete_user(user))
