"""Group 1 batch: nginx-only htpasswd group, bcrypt htpasswd, uninstall.sh, optional PM2 user."""

from __future__ import annotations

import os
import stat
import subprocess
from pathlib import Path

import pytest

from core import nginx_htpasswd as ht
from modules.system_monitor import logic as sm

REPO = Path(__file__).resolve().parents[2]
INSTALL_SH = REPO / "scripts" / "install.sh"
UNINSTALL_SH = REPO / "scripts" / "uninstall.sh"
IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# ---------------------------------------------------------------------------
# bcrypt
# ---------------------------------------------------------------------------


def test_hash_htpasswd_password_is_bcrypt_2y():
    import bcrypt

    hashed = ht.hash_htpasswd_password("s3cret-pass")
    assert hashed.startswith("$2y$")
    assert len(hashed) == 60
    assert bcrypt.checkpw(b"s3cret-pass", hashed.encode())
    assert not bcrypt.checkpw(b"wrong", hashed.encode())


def test_hash_htpasswd_password_long_falls_back_to_apr1():
    hashed = ht.hash_htpasswd_password("x" * 100)
    assert hashed.startswith("$apr1$")


def test_writers_use_bcrypt_and_keep_old_apr1_untouched(tmp_path, monkeypatch):
    from modules.panel_settings import logic as panel_logic
    from modules.web_manager import logic as wm_logic

    monkeypatch.setattr(ht, "detect_nginx_user", lambda nginx_conf=None: "www-data")
    monkeypatch.setattr(ht.shutil, "chown", lambda *a, **k: None)

    monkeypatch.setenv("COPANEL_TEST_CONFIG_DIR", str(tmp_path))
    out = Path(wm_logic.write_site_htpasswd("example.com", "alice", "pw-one"))
    assert out.read_text(encoding="utf-8").startswith("alice:$2y$")

    # An existing $apr1$ file is not rewritten unless the password changes.
    old = tmp_path / "web_auth" / "legacy.htpasswd"
    old.write_text("bob:$apr1$abcd$efgh\n", encoding="utf-8")
    ht.secure_htpasswd_file(old)
    assert old.read_text(encoding="utf-8").startswith("bob:$apr1$")

    panel = tmp_path / "panel_access.htpasswd"
    monkeypatch.setattr(panel_logic, "HTPASSWD_PATH", panel)
    monkeypatch.setattr(panel_logic, "CONFIG_DIR", tmp_path)
    panel_logic._write_nginx_htpasswd("copanel", "pw-two")
    assert panel.read_text(encoding="utf-8").startswith("copanel:$2y$")


# ---------------------------------------------------------------------------
# nginx-only group
# ---------------------------------------------------------------------------


def _fake_group_db(monkeypatch, groups):
    """groups: {name: (gid, [members])}"""
    import grp

    def getgrnam(name):
        if name not in groups:
            raise KeyError(name)
        gid, mem = groups[name]
        return grp.struct_group((name, "x", gid, list(mem)))

    monkeypatch.setattr(ht.grp, "getgrnam", getgrnam)


def test_htpasswd_group_prefers_dedicated_group_when_configured(tmp_path, monkeypatch):
    conf = tmp_path / "nginx.conf"
    conf.write_text("user www-data copanel-nginx;\n", encoding="utf-8")
    monkeypatch.setenv("COPANEL_TEST_NGINX_CONF", str(conf))
    monkeypatch.setattr(ht, "detect_nginx_user", lambda nginx_conf=None: "www-data")
    _fake_group_db(monkeypatch, {"copanel-nginx": (999, [])})
    assert ht.nginx_worker_group_is_dedicated() is True
    assert ht.htpasswd_group() == "copanel-nginx"


def test_htpasswd_group_falls_back_to_nginx_user(tmp_path, monkeypatch):
    conf = tmp_path / "nginx.conf"
    conf.write_text("user www-data;\n", encoding="utf-8")
    monkeypatch.setenv("COPANEL_TEST_NGINX_CONF", str(conf))
    monkeypatch.setattr(ht, "detect_nginx_user", lambda nginx_conf=None: "www-data")
    _fake_group_db(monkeypatch, {"copanel-nginx": (999, [])})
    assert ht.nginx_worker_group_is_dedicated() is False
    assert ht.htpasswd_group() == "www-data"

    # Group missing even though directive mentions it -> fallback.
    conf.write_text("user www-data copanel-nginx;\n", encoding="utf-8")
    _fake_group_db(monkeypatch, {})
    assert ht.htpasswd_group() == "www-data"


def test_secure_htpasswd_chowns_to_dedicated_group(tmp_path, monkeypatch):
    cfg = tmp_path / "config"
    cfg.mkdir()
    path = cfg / "panel_access.htpasswd"
    path.write_text("a:b\n", encoding="utf-8")
    monkeypatch.setattr(ht, "ensure_nginx_only_group", lambda nginx_conf=None: True)
    monkeypatch.setattr(ht, "htpasswd_group", lambda nginx_conf=None: "copanel-nginx")
    chowned = []
    monkeypatch.setattr(ht.shutil, "chown", lambda p, user=None, group=None: chowned.append((user, group)))
    ht.secure_htpasswd_file(path)
    assert _mode(path) == 0o640
    assert chowned == [("root", "copanel-nginx")]


def test_non_root_does_not_modify_nginx_conf(tmp_path, monkeypatch):
    if IS_ROOT:
        pytest.skip("needs non-root")
    conf = tmp_path / "nginx.conf"
    conf.write_text("user www-data;\n", encoding="utf-8")
    monkeypatch.setenv("COPANEL_TEST_NGINX_CONF", str(conf))
    monkeypatch.setattr(ht, "_group_exists", lambda name: False)
    ht.ensure_nginx_only_group()
    assert conf.read_text(encoding="utf-8") == "user www-data;\n"


def test_custom_worker_group_is_left_alone(tmp_path, monkeypatch):
    conf = tmp_path / "nginx.conf"
    conf.write_text("user www-data customgrp;\n", encoding="utf-8")
    monkeypatch.setattr(ht, "_user_exists", lambda name: True)
    monkeypatch.setattr(ht, "_primary_group_name", lambda user: "www-data")
    monkeypatch.setattr(ht, "_group_exists", lambda name: name != "copanel-nginx")
    monkeypatch.setattr(ht, "_is_root", lambda: True)
    assert ht.ensure_nginx_only_group(conf) is False
    assert conf.read_text(encoding="utf-8") == "user www-data customgrp;\n"


def test_find_user_line_parses_optional_group():
    lines = ["# user nobody;", "worker_processes auto;", "user  nginx nginx;"]
    idx, m = ht._find_user_line(lines)
    assert idx == 2 and m.group("user") == "nginx" and m.group("group") == "nginx"
    _, m = ht._find_user_line(["user www-data;"])
    assert m.group("group") is None


def _root_env(tmp_path):
    subprocess.run(["sudo", "groupadd", "-f", "copanel-nginx"], check=True)
    home = tmp_path / "copanel"
    (home / "config" / "web_auth").mkdir(parents=True)
    panel = home / "config" / "panel_access.htpasswd"
    panel.write_text("admin:hash\n", encoding="utf-8")
    site = home / "config" / "web_auth" / "example.com.htpasswd"
    site.write_text("user:hash\n", encoding="utf-8")
    conf = tmp_path / "nginx.conf"
    conf.write_text("user www-data;\nworker_processes auto;\n", encoding="utf-8")
    return home, panel, site, conf


@pytest.mark.skipif(subprocess.run(["sudo", "-n", "true"]).returncode != 0, reason="needs sudo")
def test_install_and_backend_repair_as_root_use_nginx_only_group(tmp_path):
    home, panel, site, conf = _root_env(tmp_path)
    env = {**os.environ, "CoPanel_HOME": str(home), "COPANEL_TEST_NGINX_CONF": str(conf)}
    cmd = f'source "{INSTALL_SH}" && CoPanel_HOME="{home}" && copanel_expose_nginx_htpasswd'
    res = subprocess.run(["sudo", "-E", "bash", "-c", cmd], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert "user www-data copanel-nginx;" in conf.read_text(encoding="utf-8")
    for f in (panel, site):
        st = subprocess.run(["stat", "-c", "%U:%G %a", str(f)], capture_output=True, text=True).stdout.strip()
        assert st == "root:copanel-nginx 640", st
    members = subprocess.run(["getent", "group", "copanel-nginx"], capture_output=True, text=True).stdout.strip().split(":")[-1]
    assert "www-data" not in members.split(",")
    # Worker keeps its own primary group as supplementary.
    www = subprocess.run(["getent", "group", "www-data"], capture_output=True, text=True).stdout.strip().split(":")[-1]
    assert "www-data" in www.split(",")

    # Backend repair (as root) keeps the dedicated group.
    subprocess.run(["sudo", "chown", "root:www-data", str(site)], check=True)
    code = (
        "import sys; sys.path.insert(0, %r)\n"
        "from core.nginx_htpasswd import repair_nginx_htpasswd_permissions\n"
        "from pathlib import Path\n"
        "repair_nginx_htpasswd_permissions(Path(%r))\n"
    ) % (str(REPO / "backend"), str(home / "config"))
    res = subprocess.run(
        ["sudo", "-E", str(REPO.parent / "copanel-venv" / "bin" / "python"), "-c", code],
        env=env,
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, res.stderr
    st = subprocess.run(["stat", "-c", "%U:%G %a", str(site)], capture_output=True, text=True).stdout.strip()
    assert st == "root:copanel-nginx 640", st


@pytest.mark.skipif(subprocess.run(["sudo", "-n", "true"]).returncode != 0, reason="needs sudo")
def test_install_falls_back_when_worker_group_is_custom(tmp_path):
    home, panel, site, conf = _root_env(tmp_path)
    subprocess.run(["sudo", "groupadd", "-f", "copanel-customgrp"], check=True)
    conf.write_text("user www-data copanel-customgrp;\n", encoding="utf-8")
    env = {**os.environ, "CoPanel_HOME": str(home), "COPANEL_TEST_NGINX_CONF": str(conf)}
    cmd = f'source "{INSTALL_SH}" && CoPanel_HOME="{home}" && copanel_expose_nginx_htpasswd'
    res = subprocess.run(["sudo", "-E", "bash", "-c", cmd], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert conf.read_text(encoding="utf-8") == "user www-data copanel-customgrp;\n"
    st = subprocess.run(["stat", "-c", "%U:%G %a", str(panel)], capture_output=True, text=True).stdout.strip()
    assert st == "root:www-data 640", st


# ---------------------------------------------------------------------------
# uninstall.sh
# ---------------------------------------------------------------------------


def test_uninstall_syntax():
    res = subprocess.run(["bash", "-n", str(UNINSTALL_SH)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


def _uninstall_fixture(tmp_path):
    root = tmp_path / "rootfs"
    home = root / "opt" / "copanel"
    (home / "config" / "web_auth").mkdir(parents=True)
    (home / "config" / "ssl").mkdir(parents=True)
    (home / "backend").mkdir()
    (home / "config" / "web_auth" / "site.htpasswd").write_text("alice:$2y$xx\n", encoding="utf-8")
    (home / "config" / "web_auth" / "site.htpasswd").chmod(0o640)
    (home / "config" / "ssl" / "site.pem").write_text("cert\n", encoding="utf-8")
    (home / "config" / "jwt_secret").write_text("secret\n", encoding="utf-8")
    (root / "etc" / "nginx" / "sites-available").mkdir(parents=True)
    (root / "etc" / "nginx" / "sites-enabled").mkdir(parents=True)
    (root / "etc" / "nginx" / "sites-available" / "site").write_text(
        "server {\n"
        "    auth_basic_user_file /opt/copanel/config/web_auth/site.htpasswd;\n"
        "    ssl_certificate /opt/copanel/config/ssl/site.pem;\n"
        "}\n",
        encoding="utf-8",
    )
    (root / "etc" / "nginx" / "sites-enabled" / "site").symlink_to("../sites-available/site")
    (root / "etc" / "nginx" / "sites-available" / "copanel").write_text("server {}\n", encoding="utf-8")
    (root / "etc" / "nginx" / "sites-enabled" / "copanel").symlink_to("../sites-available/copanel")
    (root / "etc" / "systemd" / "system").mkdir(parents=True)
    (root / "etc" / "systemd" / "system" / "copanel.service").write_text("[Service]\n", encoding="utf-8")
    (root / "etc" / "systemd" / "system" / "copanel-update.service").write_text("[Service]\n", encoding="utf-8")
    (root / "var" / "lib" / "copanel-update").mkdir(parents=True)
    (root / "var" / "lib" / "copanel-update" / "status.json").write_text("{}", encoding="utf-8")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name in ("systemctl", "nginx"):
        p = bindir / name
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)
    env = {**os.environ, "PATH": f"{bindir}:{os.environ.get('PATH', '')}", "COPANEL_UNINSTALL_ROOT": str(root)}
    return root, env


def test_uninstall_safe_mode_keeps_referenced_paths_and_cleans_updater(tmp_path):
    root, env = _uninstall_fixture(tmp_path)
    env["COPANEL_UNINSTALL_MODE"] = "1"
    res = subprocess.run(["bash", str(UNINSTALL_SH)], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr + res.stdout
    kept = root / "opt" / "copanel" / "config" / "web_auth" / "site.htpasswd"
    assert kept.exists()
    assert kept.read_text(encoding="utf-8").startswith("alice:")
    assert _mode(kept) == 0o640
    assert (root / "opt" / "copanel" / "config" / "ssl" / "site.pem").read_text(encoding="utf-8") == "cert\n"
    # Unreferenced panel files are gone.
    assert not (root / "opt" / "copanel" / "config" / "jwt_secret").exists()
    assert not (root / "opt" / "copanel" / "backend").exists()
    assert not (root / "var" / "lib" / "copanel-update").exists()
    assert not (root / "etc" / "systemd" / "system" / "copanel-update.service").exists()
    assert not (root / "etc" / "systemd" / "system" / "copanel.service").exists()
    assert not (root / "etc" / "nginx" / "sites-enabled" / "copanel").exists()
    assert (root / "etc" / "nginx" / "sites-enabled" / "site").exists()


def test_uninstall_safe_mode_without_references_removes_home(tmp_path):
    root, env = _uninstall_fixture(tmp_path)
    (root / "etc" / "nginx" / "sites-available" / "site").write_text("server {}\n", encoding="utf-8")
    env["COPANEL_UNINSTALL_MODE"] = "1"
    res = subprocess.run(["bash", str(UNINSTALL_SH)], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr + res.stdout
    assert not (root / "opt" / "copanel").exists()
    assert not (root / "var" / "lib" / "copanel-update").exists()


def test_uninstall_purge_warning_is_accurate():
    text = UNINSTALL_SH.read_text(encoding="utf-8")
    assert "delete all user data" not in text
    assert "all associated user files" not in text
    assert "wipe out everything" not in text
    assert "website files and databases were not deleted" in text


def test_uninstall_purge_removes_everything_under_home(tmp_path):
    root, env = _uninstall_fixture(tmp_path)
    env["COPANEL_UNINSTALL_MODE"] = "2"
    env["COPANEL_UNINSTALL_CONFIRM"] = "yes"
    bindir = tmp_path / "bin"
    for name in ("apt-get", "yum"):
        p = bindir / name
        p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        p.chmod(0o755)
    res = subprocess.run(["bash", str(UNINSTALL_SH)], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr + res.stdout
    assert not (root / "opt" / "copanel").exists()
    assert not (root / "var" / "lib" / "copanel-update").exists()


# ---------------------------------------------------------------------------
# PM2 optional non-root user
# ---------------------------------------------------------------------------


def test_pm2_default_is_root_behaviour(monkeypatch):
    monkeypatch.delenv("COPANEL_PM2_USER", raising=False)
    assert sm.pm2_command(["jlist"]) == ["pm2", "jlist"]
    monkeypatch.setenv("COPANEL_PM2_USER", "root")
    assert sm.pm2_command(["jlist"]) == ["pm2", "jlist"]


def test_pm2_non_root_user_uses_runuser(monkeypatch):
    import pwd

    monkeypatch.setenv("COPANEL_PM2_USER", "box")
    try:
        pw = pwd.getpwnam("box")
    except KeyError:
        pytest.skip("user box missing")
    monkeypatch.setattr(sm.shutil, "which", lambda name: "/usr/sbin/runuser" if name == "runuser" else None)
    cmd = sm.pm2_command(["restart", "--", "app"])
    assert cmd[:4] == ["/usr/sbin/runuser", "-u", "box", "--"]
    assert f"PM2_HOME={pw.pw_dir}/.pm2" in cmd
    assert cmd[-4:] == ["pm2", "restart", "--", "app"]


def test_pm2_invalid_user_never_falls_back_to_root(monkeypatch):
    monkeypatch.setenv("COPANEL_PM2_USER", "no-such-user-xyz")
    assert sm.pm2_command(["jlist"]) is None
    monkeypatch.setenv("COPANEL_PM2_USER", "bad user;rm")
    assert sm.pm2_command(["jlist"]) is None
    monkeypatch.setattr(sm.shutil, "which", lambda name: None)
    monkeypatch.setattr(sm.subprocess, "run", lambda *a, **k: pytest.fail("pm2 must not run"))
    monkeypatch.setenv("COPANEL_PM2_USER", "no-such-user-xyz")
    monkeypatch.setattr(sm.shutil, "which", lambda name: "/usr/bin/pm2" if name == "pm2" else None)
    assert sm.SystemMonitor.get_pm2_processes() == []
