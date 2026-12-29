"""Opt-in end-to-end checks against real MariaDB/MySQL and PostgreSQL.

Run on a disposable machine with both servers started::

    COPANEL_REAL_DB_TESTS=1 python -m pytest tests/test_database_with_user_real.py

Only objects prefixed ``cpt_`` are created, and they are dropped afterwards.
"""
from __future__ import annotations

import os
import subprocess
import uuid

import pytest

from modules.database_manager import logic, postgres
from modules.database_manager.logic import DBManager
from modules.database_manager.postgres import PostgresManager
from modules.database_manager.provision import create_database_with_user

pytestmark = pytest.mark.skipif(
    os.environ.get("COPANEL_REAL_DB_TESTS") != "1", reason="needs real database servers"
)

ODD_PASSWORD = "p'a\"s\\s $(id) `x`;-- %_!"


def _client(argv, env_name, password, sql):
    return subprocess.run(
        [*argv, sql],
        env={"PATH": os.environ["PATH"], env_name: password},
        capture_output=True,
        text=True,
        timeout=30,
    )


def mysql_login(host, user, password, database, sql="SELECT 1;"):
    argv = ["mysql", "--protocol=TCP" if host != "localhost" else "--protocol=SOCKET",
            "-h", host, "-u", user, "-D", database, "-N", "-B", "-e"]
    return _client(argv, "MYSQL_PWD", password, sql)


def pg_login(user, password, database, sql="SELECT 1;"):
    return _client(["psql", "-w", "-h", "localhost", "-U", user, "-d", database, "-tAc"], "PGPASSWORD", password, sql)


@pytest.fixture
def names():
    base = f"cpt_{uuid.uuid4().hex[:8]}"
    yield base
    for db in (base, f"{base}_b", base.replace("_", "X")):
        DBManager.delete_database(db)
        PostgresManager.delete_database(db)
    for user in (base, f"{base}_u"):
        DBManager.delete_user(user, "localhost")
        DBManager.delete_user(user, "127.0.0.1")
        PostgresManager.delete_user(user)


def _mysql(name, user=None, password=None):
    return create_database_with_user(DBManager.provisioner(), name, user, password)


def _pg(name, user=None, password=None):
    return create_database_with_user(PostgresManager.provisioner(), name, user, password)


@pytest.mark.parametrize("password", [None, ODD_PASSWORD])
def test_mysql_new_user_can_log_in_and_work(names, password):
    res = _mysql(names, None, password)
    assert res["status"] == "success", res
    secret = res["connection"]["password"]
    for host in ("localhost", "127.0.0.1"):
        out = mysql_login(host, names, secret, names, "CREATE TABLE IF NOT EXISTS t(i int); SELECT CURRENT_USER();")
        assert out.returncode == 0, out.stderr
        # With name resolution on, the server reports 127.0.0.1 as localhost.
        assert out.stdout.strip() in (f"{names}@{host}", f"{names}@localhost")


def test_mysql_grant_does_not_reach_lookalike_databases(names):
    assert DBManager.create_database(names.replace("_", "X"))["status"] == "success"
    res = _mysql(names)
    out = mysql_login("localhost", names, res["connection"]["password"], names.replace("_", "X"))
    assert out.returncode != 0 and "denied" in out.stderr.lower()


def test_mysql_existing_user_and_database_are_left_alone(names):
    first = _mysql(names, names, "Original123")
    assert first["status"] == "success", first
    assert _mysql(f"{names}_b", names, "Different123")["code"] == "USER_EXISTS"
    assert _mysql(names, f"{names}_u")["code"] == "DB_EXISTS"
    assert not DBManager.database_exists(f"{names}_b")
    assert not DBManager.mysql_user_exists(f"{names}_u")
    assert mysql_login("localhost", names, "Original123", names).returncode == 0
    assert mysql_login("localhost", names, "Different123", names).returncode != 0


def test_mysql_grant_rejected_by_server_rolls_back(names, monkeypatch):
    monkeypatch.setattr(logic, "_grant_sql", lambda *_a: "GRANT NOT_A_PRIVILEGE ON *.* TO x;")
    res = _mysql(names)
    assert res["code"] == "CREATE_FAILED", res
    assert not DBManager.database_exists(names)
    assert not DBManager.mysql_user_exists(names)


def test_site_wizard_helpers_accept_a_user_made_by_the_new_flow(names):
    assert _mysql(names, names, "Original123")["status"] == "success"
    res = DBManager.ensure_site_user(names, "localhost", "Ignored123", names)
    assert res["status"] == "success" and res["password_unchanged"], res
    assert mysql_login("localhost", names, "Original123", names).returncode == 0


@pytest.mark.parametrize("password", [None, ODD_PASSWORD])
def test_postgres_new_user_can_log_in_and_create_tables(names, password):
    res = _pg(names, None, password)
    assert res["status"] == "success", res
    out = pg_login(names, res["connection"]["password"], names, "CREATE TABLE t(i int); SELECT current_user;")
    assert out.returncode == 0, out.stderr
    assert names in out.stdout


def test_postgres_existing_role_and_database_are_left_alone(names):
    assert _pg(names, names, "Original123")["status"] == "success"
    assert _pg(f"{names}_b", names, "Different123")["code"] == "USER_EXISTS"
    assert _pg(names, f"{names}_u")["code"] == "DB_EXISTS"
    assert pg_login(names, "Original123", names).returncode == 0
    assert pg_login(names, "Different123", names).returncode != 0


def test_postgres_server_refusing_the_role_rolls_back(names):
    res = _pg(names, "public", "Secret123")
    assert res["code"] == "CREATE_FAILED", res
    assert "reserved" in res["message"]
    assert not PostgresManager.provisioner().database_exists(names)


def test_postgres_grant_rejected_by_server_rolls_back(names, monkeypatch):
    monkeypatch.setattr(postgres, "_grant_database_sql", lambda *_a: "GRANT NOT_A_PRIVILEGE ON DATABASE x TO y;")
    res = _pg(names)
    assert res["code"] == "CREATE_FAILED", res
    engine = PostgresManager.provisioner()
    assert not engine.database_exists(names) and not engine.user_exists(names)
