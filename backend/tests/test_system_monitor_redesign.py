"""Unit tests for the redesigned System Monitor backend (grouping, connections, services, auth)."""
from __future__ import annotations

import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock

import psutil
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import auth as core_auth
from modules.system_monitor import logic as sm_logic
from modules.system_monitor import router as sm_router


def _make_client(monkeypatch, role: str = "superadmin", modules=None) -> TestClient:
    app = FastAPI()
    app.include_router(sm_router.router, prefix="/api/system_monitor")

    fake_user = {
        "id": 1,
        "username": "admin" if role == "superadmin" else "viewer",
        "role": role,
        "permitted_modules": modules if modules is not None else ["system_monitor"],
    }

    monkeypatch.setattr(core_auth, "_AUTH_DISABLED", False)
    monkeypatch.setattr(core_auth, "_resolve_user", lambda *_a, **_kw: fake_user)
    monkeypatch.setattr(sm_router, "record_audit", lambda *a, **kw: None)
    return TestClient(app)


# ── App Grouping ────────────────────────────────────────────────────────────


def test_normalize_app_group_key_workers():
    assert sm_logic.normalize_app_group_key("php-fpm8.2") == "php-fpm"
    assert sm_logic.normalize_app_group_key("php-fpm: pool www") == "php-fpm"
    assert sm_logic.normalize_app_group_key("nginx: worker process") == "nginx"
    assert sm_logic.normalize_app_group_key("nginx: master process") == "nginx"
    assert sm_logic.normalize_app_group_key("nodejs") == "node"
    assert sm_logic.normalize_app_group_key("node") == "node"
    assert sm_logic.normalize_app_group_key("mariadbd") == "mariadb"
    assert sm_logic.normalize_app_group_key("kworker/u8:1") == "kworker"
    assert sm_logic.normalize_app_group_key("python3.12") == "python3"
    assert sm_logic.normalize_app_group_key("", "/usr/bin/redis-server *:6379") == "redis-server"


def test_group_processes_sums_resources_and_tracks_protected():
    procs = [
        {"pid": 100, "name": "nginx: master process", "username": "root", "cpu_percent": 0.5, "memory_percent": 0.2, "rss": 10_000, "num_threads": 1, "status": "sleeping"},
        {"pid": 101, "name": "nginx: worker process", "username": "www-data", "cpu_percent": 3.5, "memory_percent": 1.1, "rss": 40_000, "num_threads": 2, "status": "running"},
        {"pid": 200, "name": "php-fpm8.2", "username": "www-data", "cpu_percent": 12.0, "memory_percent": 4.0, "rss": 90_000, "num_threads": 1, "status": "running"},
        {"pid": 201, "name": "php-fpm: pool www", "username": "www-data", "cpu_percent": 8.0, "memory_percent": 3.5, "rss": 80_000, "num_threads": 1, "status": "sleeping"},
        {"pid": 1, "name": "systemd", "username": "root", "cpu_percent": 0.1, "memory_percent": 0.3, "rss": 20_000, "num_threads": 1, "status": "sleeping"},
    ]
    groups = sm_logic.group_processes(procs, protected_pids={1})
    assert len(groups) == 3
    # Sorted by cpu + mem desc: php-fpm first, nginx second, systemd third
    assert groups[0]["group"] == "php-fpm"
    assert groups[0]["count"] == 2
    assert groups[0]["cpu_percent"] == 20.0
    assert groups[0]["memory_percent"] == 7.5
    assert groups[0]["rss"] == 170_000
    assert groups[0]["num_threads"] == 2
    assert groups[0]["users"] == ["www-data"]
    assert groups[0]["protected"] is False
    assert groups[0]["has_running"] is True

    assert groups[1]["group"] == "nginx"
    assert groups[1]["count"] == 2
    assert groups[1]["users"] == ["root", "www-data"]
    assert groups[1]["children"][0]["pid"] == 101

    assert groups[2]["group"] == "systemd"
    assert groups[2]["protected"] is True


# ── Connections Parsing ─────────────────────────────────────────────────────


def test_parse_ss_output_tcp_udp_ipv4_ipv6():
    sample = """
tcp   LISTEN 0      511          0.0.0.0:80         0.0.0.0:*     users:(("nginx",pid=1012,fd=6))
tcp   LISTEN 0      511             [::]:443           [::]:*     users:(("nginx",pid=1012,fd=7))
tcp   ESTAB  0      0      192.168.1.10:22    203.0.113.5:54321   users:(("sshd",pid=2201,fd=4))
udp   UNCONN 0      0      127.0.0.53%lo:53         0.0.0.0:*     users:(("systemd-resolve",pid=412,fd=13))
tcp   LISTEN 0      128        127.0.0.1:8686       0.0.0.0:*
"""
    rows = sm_logic.parse_ss_output(sample)
    assert len(rows) == 5

    assert rows[0]["protocol"] == "TCP"
    assert rows[0]["local_address"] == "0.0.0.0"
    assert rows[0]["local_port"] == 80
    assert rows[0]["state"] == "LISTEN"
    assert rows[0]["pid"] == 1012
    assert rows[0]["process_name"] == "nginx"

    assert rows[1]["protocol"] == "TCP6"
    assert rows[1]["local_address"] == "::"
    assert rows[1]["local_port"] == 443

    assert rows[2]["state"] == "ESTABLISHED"
    assert rows[2]["remote_address"] == "203.0.113.5"
    assert rows[2]["remote_port"] == 54321
    assert rows[2]["pid"] == 2201

    assert rows[3]["protocol"] == "UDP"
    assert rows[3]["local_address"] == "127.0.0.53"
    assert rows[3]["local_port"] == 53
    assert rows[3]["state"] == "LISTEN"

    assert rows[4]["local_port"] == 8686
    assert rows[4]["pid"] is None
    assert rows[4]["process_name"] == ""


def test_get_connections_falls_back_to_ss_on_access_denied(monkeypatch):
    monkeypatch.setattr(psutil, "net_connections", lambda kind="inet": (_ for _ in ()).throw(psutil.AccessDenied(0)))
    monkeypatch.setattr(sm_logic.shutil, "which", lambda name: "/usr/bin/ss" if name == "ss" else None)

    fake_out = (
        'tcp LISTEN 0 128 0.0.0.0:3000 0.0.0.0:* users:(("node",pid=555,fd=10))\n'
        'tcp ESTAB  0 0   10.0.0.2:3000 10.0.0.9:42100 users:(("node",pid=555,fd=11))\n'
    )
    monkeypatch.setattr(
        sm_logic.subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(returncode=0, stdout=fake_out, stderr=""),
    )

    all_data = sm_logic.SystemMonitor.get_connections(listening_only=False)
    assert all_data["source"] == "ss"
    assert all_data["listening_count"] == 1
    assert all_data["established_count"] == 1
    assert len(all_data["items"]) == 2

    listen_data = sm_logic.SystemMonitor.get_connections(listening_only=True)
    assert len(listen_data["items"]) == 1
    assert listen_data["items"][0]["local_port"] == 3000


# ── Service Validation & Protection ─────────────────────────────────────────


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("nginx", "nginx.service"),
        ("nginx.service", "nginx.service"),
        ("php8.2-fpm", "php8.2-fpm.service"),
        ("php8.2-fpm.service", "php8.2-fpm.service"),
        ("getty@tty1.service", "getty@tty1.service"),
        ("redis_6379", "redis_6379.service"),
    ],
)
def test_validate_service_unit_valid(raw, expected):
    assert sm_logic.validate_service_unit(raw) == expected


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "   ",
        "-rf",
        "--all",
        "../sshd.service",
        "foo/bar.service",
        "nginx;rm -rf /",
        "nginx && id",
        "backup.timer",
        "docker.socket",
        "multi-user.target",
        "a" * 140,
    ],
)
def test_validate_service_unit_invalid(bad):
    assert sm_logic.validate_service_unit(bad) is None


@pytest.mark.parametrize(
    "unit,expected",
    [
        ("sshd.service", True),
        ("ssh.service", True),
        ("openssh-server.service", True),
        ("copanel.service", True),
        ("copanel-backend.service", True),
        ("systemd-journald.service", True),
        ("systemd-networkd.service", True),
        ("dbus.service", True),
        ("getty@tty1.service", True),
        ("nginx.service", False),
        ("php8.2-fpm.service", False),
        ("mariadb.service", False),
        ("redis-server.service", False),
    ],
)
def test_is_protected_service(unit, expected):
    protected, _reason = sm_logic.is_protected_service(unit)
    assert protected is expected


def test_parse_systemctl_list_units_merges_enabled_and_sorts():
    units_out = """
nginx.service              loaded active   running A high performance web server
php8.2-fpm.service         loaded failed   failed  The PHP 8.2 FastCGI Process Manager
sshd.service               loaded active   running OpenBSD Secure Shell server
copanel.service            loaded active   running CoPanel Control Panel
"""
    files_out = """
nginx.service              enabled
php8.2-fpm.service         enabled
sshd.service               enabled
copanel.service            enabled
mariadb.service            disabled
getty@.service             static
"""
    items = sm_logic.parse_systemctl_list_units(units_out, files_out)
    names = [i["name"] for i in items]
    # Failed first, then active alphabetical, then inactive
    assert names[0] == "php8.2-fpm"
    assert "getty@" not in names
    assert "mariadb" in names

    by_name = {i["name"]: i for i in items}
    assert by_name["sshd"]["protected"] is True
    assert by_name["copanel"]["protected"] is True
    assert by_name["nginx"]["protected"] is False
    assert by_name["nginx"]["enabled_state"] == "enabled"
    assert by_name["mariadb"]["enabled_state"] == "disabled"
    assert by_name["mariadb"]["active_state"] == "inactive"


def test_manage_service_blocks_protected_stop_disable_without_subprocess(monkeypatch):
    called = MagicMock()
    monkeypatch.setattr(sm_logic.subprocess, "run", called)
    monkeypatch.setattr(sm_logic.SystemMonitor, "_is_systemd_available", staticmethod(lambda: (True, None)))

    for unit in ("sshd.service", "copanel.service", "systemd-journald.service"):
        for action in ("stop", "disable"):
            ok, code, _detail = sm_logic.SystemMonitor.manage_service(unit, action)
            assert ok is False
            assert code == "protected_unit"
    assert called.call_count == 0


def test_manage_service_standin_executes_argv_list(monkeypatch):
    captured = []

    def _fake_run(cmd, **kw):
        captured.append((cmd, kw))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(sm_logic.subprocess, "run", _fake_run)
    monkeypatch.setattr(sm_logic.shutil, "which", lambda name: "/usr/bin/systemctl" if name == "systemctl" else None)
    monkeypatch.setattr(sm_logic.SystemMonitor, "_is_systemd_available", staticmethod(lambda: (True, None)))

    ok, code, _ = sm_logic.SystemMonitor.manage_service("nginx", "restart")
    assert ok is True
    assert code == "ok"
    assert len(captured) == 1
    cmd, kw = captured[0]
    assert cmd == ["/usr/bin/systemctl", "restart", "--", "nginx.service"]
    assert set(kw.keys()) <= {"capture_output", "text", "timeout"}


def test_get_services_graceful_when_systemd_absent(monkeypatch):
    monkeypatch.setattr(
        sm_logic.SystemMonitor,
        "_is_systemd_available",
        staticmethod(lambda: (False, "Not booted with systemd")),
    )
    res = sm_logic.SystemMonitor.get_services()
    assert res["available"] is False
    assert res["items"] == []
    assert "systemd" in (res["reason"] or "").lower()


# ── Router Endpoints & Access Control ───────────────────────────────────────


def test_router_module_access_and_service_admin_guards(monkeypatch):
    # User without system_monitor permission gets 403
    no_perm = _make_client(monkeypatch, role="user", modules=["file_manager"])
    assert no_perm.get("/api/system_monitor/server-info").status_code == 403
    assert no_perm.get("/api/system_monitor/connections").status_code == 403
    assert no_perm.get("/api/system_monitor/services").status_code == 403

    # Regular user with system_monitor permission can read but cannot mutate services
    reader = _make_client(monkeypatch, role="user", modules=["system_monitor"])
    assert reader.get("/api/system_monitor/server-info").status_code == 200
    assert reader.get("/api/system_monitor/connections").status_code == 200
    assert reader.get("/api/system_monitor/services").status_code == 200
    assert reader.post("/api/system_monitor/services/nginx.service/restart").status_code == 403

    # Superadmin tests with stand-in systemd
    admin = _make_client(monkeypatch, role="superadmin", modules=["system_monitor"])
    monkeypatch.setattr(sm_logic.SystemMonitor, "_is_systemd_available", staticmethod(lambda: (True, None)))
    monkeypatch.setattr(sm_logic.shutil, "which", lambda name: "/usr/bin/systemctl" if name == "systemctl" else None)
    monkeypatch.setattr(
        sm_logic.subprocess,
        "run",
        lambda cmd, **kw: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )

    # Protected unit stop -> 400
    r_prot = admin.post("/api/system_monitor/services/sshd.service/stop")
    assert r_prot.status_code == 400

    # Invalid action -> 400
    r_act = admin.post("/api/system_monitor/services/nginx.service/mask")
    assert r_act.status_code == 400

    # Invalid unit -> 400
    r_bad = admin.post("/api/system_monitor/services/backup.timer/restart")
    assert r_bad.status_code == 400

    # Valid action -> 200
    r_ok = admin.post("/api/system_monitor/services/nginx.service/restart")
    assert r_ok.status_code == 200
    assert r_ok.json()["status"] == "success"

    # Grouped processes endpoint
    r_grp = admin.get("/api/system_monitor/processes?grouped=true&limit=50")
    assert r_grp.status_code == 200
    assert isinstance(r_grp.json()["data"], list)
