"""Create a database with its dedicated user: no overwrite, full rollback.

The ``mysql`` / ``psql`` clients are replaced by small in-memory fakes here.
``test_database_with_user_real.py`` runs the same flow against real servers.
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.api import install_exception_handlers
from modules.database_manager import logic, postgres
from modules.database_manager.logic import DBManager
from modules.database_manager.postgres import PostgresManager
from modules.database_manager.provision import create_database_with_user
from modules.database_manager.router import router


def _done(code: int = 0, out: str = "", err: str = "") -> subprocess.CompletedProcess:
    return subprocess.CompletedProcess([], code, out, err)


class FakeMySQL:
    """Enough of MariaDB to answer the statements database_manager sends."""

    def __init__(self) -> None:
        self.databases: set[str] = set()
        self.users: dict[tuple[str, str], str] = {}
        self.grants: list[tuple[str, str, str]] = []
        self.log: list[str] = []
        self.fail_on: str | None = None

    def __call__(self, sql: str, timeout: int = 30) -> subprocess.CompletedProcess:
        out = ""
        for stmt in filter(None, (part.strip() for part in sql.split(";"))):
            self.log.append(stmt)
            if self.fail_on and re.search(self.fail_on, stmt):
                return _done(1, err=f"ERROR 1045 (28000): refused near '{stmt}'")
            if m := re.match(r"SELECT 1 FROM information_schema.SCHEMATA WHERE BINARY SCHEMA_NAME='(\w+)'", stmt):
                out = "1\n1\n" if m[1] in self.databases else ""
            elif m := re.match(r"SELECT 1 FROM mysql.user WHERE User='(\w+)'", stmt):
                out = "1\n1\n" if any(u == m[1] for u, _ in self.users) else ""
            elif m := re.match(r"SELECT REPLACE\(Db, CHAR\(92\), ''\) FROM mysql.db WHERE User='(\w+)'", stmt):
                names = [db.replace("\\", "") for u, _, db in self.grants if u == m[1]]
                out = "".join(f"{line}\n" for line in ["Db", *names]) if names else ""
            elif m := re.match(r"CREATE DATABASE (IF NOT EXISTS )?`(\w+)`", stmt):
                if m[2] in self.databases and not m[1]:
                    return _done(1, err=f"ERROR 1007 (HY000): Can't create database '{m[2]}'; database exists")
                self.databases.add(m[2])
            elif m := re.match(r"CREATE USER (IF NOT EXISTS )?'(\w+)'@'([^']+)' IDENTIFIED BY '(.*)'$", stmt):
                key = (m[2], m[3])
                if key in self.users:
                    if not m[1]:
                        return _done(1, err="ERROR 1396 (HY000): Operation CREATE USER failed")
                else:
                    self.users[key] = m[4]
            elif m := re.match(r"ALTER USER '(\w+)'@'([^']+)' IDENTIFIED BY '(.*)'$", stmt):
                self.users[(m[1], m[2])] = m[3]
            elif m := re.match(r"GRANT ALL PRIVILEGES ON `([\w\\]+)`\.\* TO '(\w+)'@'([^']+)'", stmt):
                self.grants.append((m[2], m[3], m[1]))
            elif m := re.match(r"DROP DATABASE IF EXISTS `(\w+)`", stmt):
                self.databases.discard(m[1])
            elif m := re.match(r"DROP USER IF EXISTS '(\w+)'@'([^']+)'", stmt):
                self.users.pop((m[1], m[2]), None)
            elif stmt != "FLUSH PRIVILEGES":
                raise AssertionError(f"unexpected SQL: {stmt}")
        return _done(0, out)

    def changes(self) -> list[str]:
        return [s for s in self.log if not s.startswith("SELECT")]


class FakePostgres:
    def __init__(self) -> None:
        self.databases: dict[str, str] = {}
        self.roles: dict[str, str] = {}
        self.log: list[str] = []
        self.inputs: list[str] = []
        self.fail_on: str | None = None

    def __call__(self, sql: str) -> subprocess.CompletedProcess:
        self.inputs.append(sql)
        stmt = sql.strip().splitlines()[-1].rstrip(";")
        self.log.append(stmt)
        if self.fail_on and re.search(self.fail_on, stmt):
            return _done(1, err=f"ERROR:  refused\nLINE 1: {stmt}")
        if m := re.match(r"SELECT 1 FROM pg_database WHERE datname='(\w+)'", stmt):
            return _done(0, "1\n" if m[1] in self.databases else "")
        if m := re.match(r"SELECT 1 FROM pg_roles WHERE rolname='(\w+)'", stmt):
            return _done(0, "1\n" if m[1] in self.roles else "")
        if m := re.match(r'CREATE DATABASE "(\w+)"', stmt):
            if m[1] in self.databases:
                return _done(1, err="ERROR:  database already exists")
            self.databases[m[1]] = "postgres"
        elif m := re.match(r"CREATE USER \"(\w+)\" WITH PASSWORD '(.*)'$", stmt):
            if m[1] in self.roles:
                return _done(1, err="ERROR:  role already exists")
            self.roles[m[1]] = m[2]
        elif m := re.match(r'ALTER DATABASE "(\w+)" OWNER TO "(\w+)"', stmt):
            self.databases[m[1]] = m[2]
        elif m := re.match(r'DROP DATABASE IF EXISTS "(\w+)"', stmt):
            self.databases.pop(m[1], None)
        elif m := re.match(r'DROP USER IF EXISTS "(\w+)"', stmt):
            if m[1] in self.databases.values():
                return _done(1, err="ERROR:  role cannot be dropped, it owns a database")
            self.roles.pop(m[1], None)
        return _done()


@pytest.fixture
def mysql(monkeypatch):
    fake = FakeMySQL()
    monkeypatch.setattr(logic, "IS_WINDOWS", False)
    monkeypatch.setattr(logic.shutil, "which", lambda _name: "/usr/bin/mysql")
    monkeypatch.setattr(logic, "_mysql_stdin", fake)
    return fake


@pytest.fixture
def pg(monkeypatch):
    fake = FakePostgres()
    monkeypatch.setattr(postgres, "IS_WINDOWS", False)
    monkeypatch.setattr(postgres, "_has_psql", lambda: True)
    monkeypatch.setattr(postgres, "_psql", fake)
    return fake


def _mysql_run(name, user=None, password=None):
    return create_database_with_user(DBManager.provisioner(), name, user, password)


def _pg_run(name, user=None, password=None):
    return create_database_with_user(PostgresManager.provisioner(), name, user, password)


# ----- MySQL / MariaDB ---------------------------------------------------

def test_mysql_defaults_user_to_database_name_and_generates_password(mysql):
    res = _mysql_run("shop")
    assert res["status"] == "success", res
    conn = res["connection"]
    assert conn["host"] == "localhost" and conn["database"] == "shop" and conn["user"] == "shop"
    assert len(conn["password"]) >= 12
    assert set(mysql.users) == {("shop", "localhost"), ("shop", "127.0.0.1")}
    assert not any("IF NOT EXISTS" in s or s.startswith("ALTER USER") for s in mysql.log)


def test_mysql_grant_treats_underscore_literally(mysql):
    assert _mysql_run("my_app", "my_app", "Secret123")["status"] == "success"
    assert {db for _, _, db in mysql.grants} == {"my\\_app"}
    # Site Wizard's ownership check must still see the plain name.
    assert set(DBManager.user_databases("my_app")) == {"my_app"}


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "10.0.0.5", "%"])
def test_mysql_existing_user_on_any_host_is_rejected_untouched(mysql, host):
    mysql.users[("owner", host)] = "original"
    res = _mysql_run("newdb", "owner", "Different1")
    assert res["code"] == "USER_EXISTS"
    assert mysql.changes() == []
    assert mysql.users == {("owner", host): "original"}


def test_mysql_existing_database_is_rejected_before_anything(mysql):
    mysql.databases.add("shop")
    res = _mysql_run("shop", "fresh_user")
    assert res["code"] == "DB_EXISTS"
    assert mysql.changes() == []
    assert mysql.databases == {"shop"}


@pytest.mark.parametrize("name", ["db", "user", "database"])
def test_mysql_names_that_look_like_column_headers_are_detected(mysql, name):
    mysql.databases.add(name)
    mysql.users[(name, "localhost")] = "x"
    assert DBManager.database_exists(name)
    assert DBManager.mysql_user_exists(name)
    assert _mysql_run(name, "someone")["code"] == "DB_EXISTS"
    assert _mysql_run("other", name)["code"] == "USER_EXISTS"


@pytest.mark.parametrize(
    "fail_on",
    [r"^CREATE USER .*@'localhost'", r"^CREATE USER .*@'127.0.0.1'", r"^GRANT ", r"^FLUSH"],
)
def test_mysql_failure_rolls_everything_back(mysql, fail_on):
    mysql.databases.add("untouched")
    mysql.users[("untouched", "localhost")] = "keep"
    mysql.fail_on = fail_on
    res = _mysql_run("shop", "shop", "TopSecret99")
    assert res["code"] == "CREATE_FAILED", res
    assert "TopSecret99" not in res["message"]
    assert mysql.databases == {"untouched"}
    assert mysql.users == {("untouched", "localhost"): "keep"}


def test_mysql_database_creation_failure_drops_nothing(mysql):
    mysql.fail_on = r"^CREATE DATABASE"
    assert _mysql_run("shop")["code"] == "CREATE_FAILED"
    assert not any(s.startswith("DROP") for s in mysql.log)


def test_mysql_user_appearing_after_the_check_is_not_overwritten(mysql, monkeypatch):
    mysql.users[("racer", "localhost")] = "original"
    monkeypatch.setattr(DBManager, "_account_on_server", staticmethod(lambda _u: False))
    res = _mysql_run("shop", "racer", "Different1")
    assert res["code"] == "CREATE_FAILED"
    assert mysql.users == {("racer", "localhost"): "original"}
    assert mysql.databases == set()


def test_mysql_rollback_failure_is_reported(mysql):
    mysql.fail_on = r"^(GRANT|DROP DATABASE)"
    res = _mysql_run("shop")
    assert res["code"] == "ROLLBACK_FAILED"
    assert "database 'shop'" in res["message"]
    assert mysql.users == {}


def test_mysql_failed_existence_check_creates_nothing(mysql):
    mysql.fail_on = r"^SELECT"
    assert _mysql_run("shop")["code"] == "CHECK_FAILED"
    assert mysql.changes() == []


@pytest.mark.parametrize("password", ["p'a\\\"ss$(id);--", "with space"])
def test_mysql_password_is_escaped_and_redacted(mysql, password):
    mysql.fail_on = r"^CREATE USER"
    res = _mysql_run("shop", "shop", password)
    assert res["status"] == "error"
    assert password not in res["message"]


@pytest.mark.parametrize(
    "name, user, password, code",
    [
        ("bad name", None, None, "INVALID_NAME"),
        ("x`; DROP DATABASE y", None, None, "INVALID_NAME"),
        ("mysql", None, None, "INVALID_NAME"),
        ("a" * 33, None, None, "INVALID_USER"),
        ("shop", "a'@'%", None, "INVALID_USER"),
        ("shop", "shop", "line\nbreak", "INVALID_PASSWORD"),
        ("shop", "shop", "mật khẩu", "INVALID_PASSWORD"),
        ("shop", "shop", "x" * 129, "INVALID_PASSWORD"),
    ],
)
def test_invalid_input_never_reaches_the_server(mysql, name, user, password, code):
    assert _mysql_run(name, user, password)["code"] == code
    assert mysql.log == []


def test_mysql_not_installed(monkeypatch):
    monkeypatch.setattr(logic, "IS_WINDOWS", False)
    monkeypatch.setattr(logic.shutil, "which", lambda _name: None)
    monkeypatch.delenv("COPANEL_MOCK", raising=False)
    assert _mysql_run("shop")["code"] == "ENGINE_UNAVAILABLE"


# ----- Existing callers (Web Manager, Site Wizard) keep the same SQL -----

def test_create_database_sql_unchanged(mysql):
    assert DBManager.create_database("shop")["status"] == "success"
    assert mysql.log == ["CREATE DATABASE IF NOT EXISTS `shop` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"]


def test_create_user_sql_unchanged(mysql):
    assert DBManager.create_user("u1", "localhost", "pw", "my_db")["status"] == "success"
    assert mysql.log == [
        "CREATE USER IF NOT EXISTS 'u1'@'localhost' IDENTIFIED BY 'pw'",
        "ALTER USER 'u1'@'localhost' IDENTIFIED BY 'pw'",
        "GRANT ALL PRIVILEGES ON `my_db`.* TO 'u1'@'localhost'",
        "CREATE USER IF NOT EXISTS 'u1'@'127.0.0.1' IDENTIFIED BY 'pw'",
        "ALTER USER 'u1'@'127.0.0.1' IDENTIFIED BY 'pw'",
        "GRANT ALL PRIVILEGES ON `my_db`.* TO 'u1'@'127.0.0.1'",
        "FLUSH PRIVILEGES",
    ]


def test_site_wizard_user_sql_unchanged(mysql):
    res = DBManager.ensure_site_user("u1", "localhost", "pw", "my_db")
    assert res["created"] is True
    assert mysql.changes() == [
        "CREATE USER 'u1'@'localhost' IDENTIFIED BY 'pw'",
        "CREATE USER 'u1'@'127.0.0.1' IDENTIFIED BY 'pw'",
        "GRANT ALL PRIVILEGES ON `my_db`.* TO 'u1'@'localhost'",
        "GRANT ALL PRIVILEGES ON `my_db`.* TO 'u1'@'127.0.0.1'",
        "FLUSH PRIVILEGES",
    ]


def test_site_wizard_can_reuse_a_user_made_by_the_new_flow(mysql):
    assert _mysql_run("blog_db", "blog_user", "Original123")["status"] == "success"
    res = DBManager.ensure_site_user("blog_user", "localhost", "ignored123", "blog_db")
    assert res["status"] == "success" and res["password_unchanged"] is True
    assert set(mysql.users.values()) == {"Original123"}
    other = DBManager.ensure_site_user("blog_user", "localhost", "ignored123", "other_db")
    assert other["status"] == "error" and "blog_db" in other["message"]


# ----- PostgreSQL --------------------------------------------------------

def test_postgres_success_makes_user_the_owner_without_logging_password(pg):
    res = _pg_run("shop", None, "Secret'123")
    assert res["status"] == "success", res
    assert pg.databases == {"shop": "shop"}
    create = next(sql for sql in pg.inputs if "CREATE USER" in sql)
    assert create.index("log_min_error_statement TO PANIC") < create.index("CREATE USER")
    assert "Secret''123" in create


def test_postgres_existing_role_and_database_are_rejected(pg):
    pg.roles["owner"] = "original"
    pg.databases["taken"] = "owner"
    assert _pg_run("fresh", "owner")["code"] == "USER_EXISTS"
    assert _pg_run("taken", "fresh")["code"] == "DB_EXISTS"
    assert all(stmt.startswith("SELECT") for stmt in pg.log)


@pytest.mark.parametrize("fail_on", [r"^CREATE USER", r"^GRANT ", r"^ALTER DATABASE"])
def test_postgres_failure_rolls_back(pg, fail_on):
    pg.fail_on = fail_on
    res = _pg_run("shop", "shop", "TopSecret99")
    assert res["code"] == "CREATE_FAILED", res
    assert "TopSecret99" not in res["message"]
    assert pg.databases == {} and pg.roles == {}


def test_postgres_rejects_names_it_would_truncate(pg):
    assert _pg_run("a" * 64, "shop")["code"] == "INVALID_NAME"
    assert pg.log == []


def test_postgres_not_installed_does_not_fake_success(monkeypatch):
    monkeypatch.setattr(postgres, "IS_WINDOWS", False)
    monkeypatch.setattr(postgres, "_has_psql", lambda: False)
    monkeypatch.delenv("COPANEL_MOCK", raising=False)
    assert _pg_run("shop")["code"] == "ENGINE_UNAVAILABLE"


# ----- Mock mode ---------------------------------------------------------

@pytest.mark.parametrize("engine", ["mysql", "postgres"])
def test_mock_mode(monkeypatch, tmp_path: Path, engine):
    monkeypatch.setenv("COPANEL_MOCK", "1")
    monkeypatch.setattr(logic.shutil, "which", lambda _name: None)
    monkeypatch.setattr(logic, "MOCK_DB_FILE", tmp_path / "db.json")
    monkeypatch.setattr(logic, "MOCK_USER_FILE", tmp_path / "users.json")
    monkeypatch.setattr(postgres, "_has_psql", lambda: False)
    monkeypatch.setattr(postgres, "MOCK_PG_FILE", tmp_path / "pg.json")
    monkeypatch.setattr(postgres, "MOCK_PG_USERS", tmp_path / "pg_users.json")
    run = _mysql_run if engine == "mysql" else _pg_run
    assert run("shop")["status"] == "success"
    assert run("shop", "other")["code"] == "DB_EXISTS"
    assert run("second", "shop")["code"] == "USER_EXISTS"


# ----- HTTP API ----------------------------------------------------------

@pytest.fixture
def client():
    app = FastAPI()
    install_exception_handlers(app)
    app.include_router(router, prefix="/api/database_manager")
    # Other tests toggle the global auth flag, so override the gate explicitly.
    app.dependency_overrides[router.dependencies[0].dependency] = lambda: {"username": "admin"}
    return TestClient(app)


def test_api_returns_connection_details(client, mysql):
    res = client.post("/api/database_manager/engines/mysql/databases/with-user", json={"name": "shop"})
    assert res.status_code == 200, res.text
    assert res.json()["connection"]["user"] == "shop"


def test_api_conflict_is_409_with_code(client, mysql):
    mysql.databases.add("shop")
    res = client.post("/api/database_manager/engines/mysql/databases/with-user", json={"name": "shop"})
    assert res.status_code == 409
    assert res.json()["error"]["code"] == "DB_EXISTS"


def test_api_failure_is_400_and_hides_password(client, pg):
    pg.fail_on = r"^CREATE USER"
    res = client.post(
        "/api/database_manager/engines/postgres/databases/with-user",
        json={"name": "shop", "password": "TopSecret99"},
    )
    assert res.status_code == 400
    assert res.json()["error"]["code"] == "CREATE_FAILED"
    assert "TopSecret99" not in res.text


def test_api_plain_create_is_unchanged(client, mysql):
    res = client.post("/api/database_manager/engines/mysql/databases", json={"name": "shop"})
    assert res.json() == {"status": "success", "message": "Database 'shop' created successfully."}
    assert mysql.users == {}
