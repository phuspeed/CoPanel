"""Regression tests for the salecovps incident: a dangling nginx symlink
(`sites-enabled/000-default -> sites-available/default`) left behind when the
`default` site was deleted in Site Manager made `install.sh` Step 5 fail with
`open() "/etc/nginx/sites-enabled/000-default" failed`, and the panel stayed
down because Step 2 had stopped the copanel service.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
BACKEND = REPO / "backend"
INSTALL_SH = REPO / "scripts" / "install.sh"
if str(BACKEND) not in sys.path:
    sys.path.insert(0, str(BACKEND))

from modules.web_manager import logic  # noqa: E402
import core.panel_update_runner as runner  # noqa: E402


def _paths(root: Path) -> logic.NginxPaths:
    sa = root / "sites-available"
    se = root / "sites-enabled"
    sa.mkdir(parents=True, exist_ok=True)
    se.mkdir(parents=True, exist_ok=True)
    return logic.NginxPaths(sites_available=str(sa), sites_enabled=str(se), style="debian")


def _dangling(directory: Path) -> list[str]:
    return sorted(p.name for p in directory.iterdir() if p.is_symlink() and not p.exists())


# ── Site Manager ────────────────────────────────────────────────────────────


def test_incident_delete_default_site_removes_alias_000_default(tmp_path: Path):
    np = _paths(tmp_path)
    sa, se = Path(np.sites_available), Path(np.sites_enabled)
    (sa / "default").write_text("server {}\n", encoding="utf-8")
    (se / "000-default").symlink_to(sa / "default")
    (sa / "example.conf").write_text("server {}\n", encoding="utf-8")
    (se / "example.conf").symlink_to("../sites-available/example.conf")

    assert logic.nginx_site_is_enabled(np, "default") is True
    logic.remove_nginx_site(np, "default")

    assert not (sa / "default").exists()
    assert not os.path.lexists(se / "000-default"), "alias link left dangling"
    assert _dangling(se) == []
    # Unrelated site untouched.
    assert (se / "example.conf").is_symlink() and (se / "example.conf").exists()
    assert (sa / "example.conf").is_file()


def test_alias_links_relative_and_chained_are_detected(tmp_path: Path):
    np = _paths(tmp_path)
    sa, se = Path(np.sites_available), Path(np.sites_enabled)
    (sa / "default").write_text("server {}\n", encoding="utf-8")
    (se / "000-default").symlink_to("../sites-available/default")
    (se / "010-default").symlink_to(se / "000-default")  # link to the alias
    (sa / "default2").write_text("server {}\n", encoding="utf-8")
    (se / "default2-link").symlink_to(sa / "default2")  # different file, similar name
    (se / "plain-file").write_text("server {}\n", encoding="utf-8")

    links = {Path(p).name for p in logic._nginx_enabled_links_to_site(np, "default")}
    assert links == {"000-default", "010-default"}
    assert logic.nginx_site_is_enabled(np, "default") is True

    logic.disable_nginx_site(np, "default")
    assert not os.path.lexists(se / "000-default")
    assert not os.path.lexists(se / "010-default")
    assert logic.nginx_site_is_enabled(np, "default") is False
    assert (se / "default2-link").is_symlink()
    assert (se / "plain-file").is_file()


def test_enable_does_not_duplicate_existing_alias(tmp_path: Path):
    np = _paths(tmp_path)
    sa, se = Path(np.sites_available), Path(np.sites_enabled)
    (sa / "default").write_text("server {}\n", encoding="utf-8")
    (se / "000-default").symlink_to(sa / "default")

    logic.enable_nginx_site(np, "default")
    assert not os.path.lexists(se / "default")
    assert (se / "000-default").is_symlink()

    # Without any link, enable creates the usual same-named link.
    logic.disable_nginx_site(np, "default")
    logic.enable_nginx_site(np, "default")
    assert (se / "default").is_symlink()
    assert os.path.realpath(se / "default") == os.path.realpath(sa / "default")


def test_remove_keeps_same_name_behaviour_and_regular_files(tmp_path: Path):
    np = _paths(tmp_path)
    sa, se = Path(np.sites_available), Path(np.sites_enabled)
    (sa / "a.conf").write_text("server {}\n", encoding="utf-8")
    (se / "a.conf").symlink_to(sa / "a.conf")
    (se / "b-copy").write_text("server {}\n", encoding="utf-8")  # regular file, not a link
    logic.remove_nginx_site(np, "a.conf")
    assert not os.path.lexists(se / "a.conf")
    assert not (sa / "a.conf").exists()
    assert (se / "b-copy").is_file()


# ── Installer cleanup ───────────────────────────────────────────────────────


def _bash(script: str, env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["bash", "-c", script],
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
    )


def test_installer_cleanup_removes_only_dangling_links(tmp_path: Path):
    se = tmp_path / "sites-enabled"
    cd = tmp_path / "conf.d"
    sa = tmp_path / "sites-available"
    for d in (se, cd, sa):
        d.mkdir()
    (sa / "default").write_text("x", encoding="utf-8")
    (sa / "site").write_text("x", encoding="utf-8")
    (se / "000-default").symlink_to(sa / "missing-default")
    (se / "rel-broken").symlink_to("../sites-available/gone")
    (se / "default").symlink_to(sa / "default")
    (se / "site").symlink_to("../sites-available/site")
    (se / "regular").write_text("server {}", encoding="utf-8")
    (se / "copanel").symlink_to(sa / "copanel-missing")
    (cd / "broken.conf").symlink_to(tmp_path / "nope.conf")
    (cd / "ok.conf").write_text("x", encoding="utf-8")
    (cd / "ok-link.conf").symlink_to(cd / "ok.conf")

    res = _bash(
        f'source "{INSTALL_SH}"; copanel_remove_dangling_nginx_links',
        {"COPANEL_NGINX_SITES_ENABLED_DIR": str(se), "COPANEL_NGINX_CONF_D_DIR": str(cd)},
    )
    assert res.returncode == 0, res.stderr
    out = res.stdout + res.stderr
    for gone in ("000-default", "rel-broken", "copanel"):
        assert not os.path.lexists(se / gone), gone
        assert gone in out
    assert not os.path.lexists(cd / "broken.conf")
    for kept in ("default", "site", "regular"):
        assert os.path.lexists(se / kept), kept
    assert (cd / "ok.conf").is_file() and (cd / "ok-link.conf").is_symlink()
    assert "Removed dangling nginx symlink" in out


def test_installer_cleanup_defaults_are_real_nginx_dirs():
    res = _bash(
        f'source "{INSTALL_SH}"; unset COPANEL_NGINX_SITES_ENABLED_DIR COPANEL_NGINX_CONF_D_DIR; '
        "copanel_nginx_sites_enabled_dir; echo; copanel_nginx_conf_d_dir"
    )
    assert res.stdout.split() == ["/etc/nginx/sites-enabled", "/etc/nginx/conf.d"]


# ── Installer failure restarts the panel ────────────────────────────────────


def _stub_systemctl(tmp_path: Path, active: bool) -> tuple[Path, Path, Path]:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    state = tmp_path / "svc-state"
    state.write_text("active" if active else "inactive", encoding="utf-8")
    calls = tmp_path / "svc-calls"
    stub = bindir / "systemctl"
    stub.write_text(
        "#!/bin/sh\n"
        f'STATE="{state}"\n'
        f'CALLS="{calls}"\n'
        'echo "$*" >> "$CALLS"\n'
        'case "$1" in\n'
        '  is-active) [ "$(cat "$STATE")" = active ] && exit 0 || exit 3 ;;\n'
        '  status) echo "copanel.service"; exit 0 ;;\n'
        '  stop) echo inactive > "$STATE"; exit 0 ;;\n'
        '  start|restart) echo active > "$STATE"; exit 0 ;;\n'
        "esac\n"
        "exit 0\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    return bindir, state, calls


def _run_fake_install(tmp_path: Path, body: str, prev_trap: str = "") -> subprocess.CompletedProcess:
    # Source install.sh (main is not run when sourced), arm the trap as main does,
    # run Step 2's stop logic through a copy of the same condition, then fail.
    script = tmp_path / "fake-install.sh"
    script.write_text(
        "#!/bin/bash\n"
        "set -e\n"
        f"{prev_trap}"
        f'source "{INSTALL_SH}"\n'
        "copanel_install_arm_exit_trap\n"
        f"{body}\n",
        encoding="utf-8",
    )
    return subprocess.run(["bash", str(script)], capture_output=True, text=True, env={**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"})


STOP_BLOCK = '''
if systemctl is-active --quiet copanel; then
    log_info "Stopping active CoPanel service for installation..."
    systemctl stop copanel || true
    COPANEL_INSTALL_STOPPED_COPANEL=1
fi
'''


def test_failed_install_after_stopping_copanel_starts_it_again(tmp_path: Path):
    _, state, calls = _stub_systemctl(tmp_path, active=True)
    res = _run_fake_install(tmp_path, STOP_BLOCK + "echo step5\nexit 7\n")
    assert res.returncode == 7, res.stdout + res.stderr
    assert state.read_text().strip() == "active"
    assert "start copanel" in calls.read_text()
    assert "Starting copanel again" in res.stdout


def test_failed_install_keeps_exit_code_and_runs_previous_exit_trap(tmp_path: Path):
    _, state, _ = _stub_systemctl(tmp_path, active=True)
    marker = tmp_path / "prev-trap"
    res = _run_fake_install(
        tmp_path,
        STOP_BLOCK + "exit 5\n",
        prev_trap=f"trap 'echo prev:$? > \"{marker}\"' EXIT\n",
    )
    assert res.returncode == 5, res.stdout + res.stderr
    assert state.read_text().strip() == "active"
    assert marker.read_text().strip() == "prev:5"


def test_successful_install_does_not_touch_service_in_trap(tmp_path: Path):
    _, state, calls = _stub_systemctl(tmp_path, active=True)
    res = _run_fake_install(tmp_path, STOP_BLOCK + "COPANEL_INSTALL_SERVICES_STARTED=1\nexit 0\n")
    assert res.returncode == 0
    assert "start copanel" not in calls.read_text()


def test_failure_does_not_start_service_that_was_not_running(tmp_path: Path):
    _, state, calls = _stub_systemctl(tmp_path, active=False)
    res = _run_fake_install(tmp_path, STOP_BLOCK + "exit 4\n")
    assert res.returncode == 4
    assert state.read_text().strip() == "inactive"
    assert "start copanel" not in calls.read_text()


def test_step2_marks_service_stopped_and_step7_clears_flag():
    text = INSTALL_SH.read_text(encoding="utf-8")
    stop_at = text.index('log_info "Stopping active CoPanel service for installation..."')
    assert "COPANEL_INSTALL_STOPPED_COPANEL=1" in text[stop_at:stop_at + 200]
    start_at = text.index("start_services() {")
    assert "COPANEL_INSTALL_SERVICES_STARTED=1" in text[start_at:start_at + 300]
    assert "copanel_install_arm_exit_trap" in text[text.index("main() {"):]


# ── Panel update runner fallback ────────────────────────────────────────────


def test_runner_fallback_starts_panel_left_down(tmp_path: Path, monkeypatch):
    bindir, state, calls = _stub_systemctl(tmp_path, active=True)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    state.write_text("inactive", encoding="utf-8")  # installer died after stopping it
    log_path = tmp_path / "log"
    with open(log_path, "wb") as log:
        assert runner.ensure_panel_running_after_failure(True, -9, log) is True
    assert state.read_text().strip() == "active"
    assert b"starting it again" in log_path.read_bytes()


def test_runner_fallback_noop_cases(tmp_path: Path, monkeypatch):
    bindir, state, calls = _stub_systemctl(tmp_path, active=False)
    monkeypatch.setenv("PATH", f"{bindir}:{os.environ['PATH']}")
    with open(tmp_path / "log", "wb") as log:
        assert runner.ensure_panel_running_after_failure(False, 1, log) is False
        assert runner.ensure_panel_running_after_failure(True, 0, log) is False
        assert runner.ensure_panel_running_after_failure(None, 1, log) is False
    assert "start copanel" not in (calls.read_text() if calls.exists() else "")
