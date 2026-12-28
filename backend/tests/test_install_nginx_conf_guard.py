"""Regression tests for the 1.1.23 installer bug that overwrote /etc/nginx/nginx.conf.

PR #99 added a second ``copanel_nginx_conf_path()`` to scripts/install.sh. Bash
silently lets a later definition replace an earlier one, so Step 5 resolved the
CoPanel site file to /etc/nginx/nginx.conf and wrote the vhost (starting with
``upstream``) over the main nginx config.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections import Counter
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
INSTALL_SH = REPO / "scripts" / "install.sh"
UNINSTALL_SH = REPO / "scripts" / "uninstall.sh"
SUDO_OK = subprocess.run(["sudo", "-n", "true"], capture_output=True).returncode == 0

_FUNC_DEF = re.compile(
    r"^[ \t]*(?:function[ \t]+([A-Za-z_][A-Za-z0-9_:-]*)(?:[ \t]*\([ \t]*\))?"
    r"|([A-Za-z_][A-Za-z0-9_:-]*)[ \t]*\([ \t]*\))"
)
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")


def bash_function_definitions(path: Path) -> list[tuple[str, int]]:
    """Return (name, line) for every bash function definition outside heredocs."""
    found: list[tuple[str, int]] = []
    heredoc_end: str | None = None
    for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if heredoc_end is not None:
            if line.strip() == heredoc_end:
                heredoc_end = None
            continue
        stripped = line.lstrip()
        if stripped.startswith("#"):
            continue
        m = _FUNC_DEF.match(line)
        if m:
            found.append((m.group(1) or m.group(2), lineno))
            continue
        # Track heredocs so template bodies are never mistaken for definitions.
        if "<<" in line and "<<<" not in line:
            h = _HEREDOC.search(line)
            if h:
                heredoc_end = h.group(2)
    return found


@pytest.mark.parametrize("script", [INSTALL_SH, UNINSTALL_SH], ids=lambda p: p.name)
def test_no_duplicate_bash_function_definitions(script: Path):
    defs = bash_function_definitions(script)
    assert defs, f"no function definitions found in {script.name}; parser broken?"
    counts = Counter(name for name, _ in defs)
    dupes = {
        name: [ln for n, ln in defs if n == name]
        for name, count in counts.items()
        if count > 1
    }
    assert not dupes, (
        f"{script.name} defines bash functions more than once; the last definition "
        f"silently wins: {dupes}"
    )


def test_duplicate_detector_catches_a_redefinition(tmp_path: Path):
    sample = tmp_path / "sample.sh"
    sample.write_text(
        "foo() {\n  :\n}\n"
        "cat <<'EOF'\nfoo() { not a definition }\nEOF\n"
        "function foo {\n  :\n}\n"
        "bar () {\n  :\n}\n",
        encoding="utf-8",
    )
    names = [n for n, _ in bash_function_definitions(sample)]
    assert names == ["foo", "foo", "bar"]


def _bash(cmd: str, env: dict | None = None, sudo: bool = False) -> subprocess.CompletedProcess:
    argv = ["bash", "-c", cmd]
    if sudo:
        argv = ["sudo", "-E", *argv]
    return subprocess.run(
        argv,
        env={**os.environ, **(env or {})},
        capture_output=True,
        text=True,
    )


def test_site_path_and_main_conf_path_are_distinct(tmp_path: Path):
    main_conf = tmp_path / "nginx.conf"
    main_conf.write_text("user www-data;\n", encoding="utf-8")
    cmd = (
        f'source "{INSTALL_SH}"; '
        'unset COPANEL_NGINX_LAYOUT; '
        'printf "site=%s\\n" "$(copanel_nginx_conf_path)"; '
        'printf "main=%s\\n" "$(copanel_nginx_main_conf_path)"; '
        'COPANEL_NGINX_LAYOUT=conf.d; printf "confd=%s\\n" "$(copanel_nginx_conf_path)"; '
        'COPANEL_NGINX_LAYOUT=sites; printf "sites=%s\\n" "$(copanel_nginx_conf_path)"'
    )
    res = _bash(cmd, {"COPANEL_TEST_NGINX_CONF": str(main_conf)})
    assert res.returncode == 0, res.stderr
    out = dict(line.split("=", 1) for line in res.stdout.strip().splitlines())
    assert out["site"] in ("/etc/nginx/sites-available/copanel", "/etc/nginx/conf.d/copanel.conf")
    assert Path(out["site"]).name != "nginx.conf"
    assert out["confd"] == "/etc/nginx/conf.d/copanel.conf"
    assert out["sites"] == "/etc/nginx/sites-available/copanel"
    assert out["main"] == str(main_conf)

    res = _bash(f'source "{INSTALL_SH}"; copanel_nginx_main_conf_path', {"COPANEL_TEST_NGINX_CONF": ""})
    assert res.returncode == 0, res.stderr
    if res.stdout.strip():
        assert Path(res.stdout.strip()).name == "nginx.conf"


def _step5_cmd(home: Path, stub_bin: Path, override: str = "") -> str:
    # Run the real setup_nginx (Step 5). Only unrelated helpers are stubbed so
    # the test does not touch the firewall or entrance state. systemctl is
    # stubbed because many test hosts have no systemd as PID 1.
    stub_bin.mkdir(exist_ok=True)
    stub = stub_bin / "systemctl"
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)
    return (
        f'export PATH="{stub_bin}:/usr/local/sbin:/usr/sbin:/usr/bin:/sbin:/bin"; '
        f'source "{INSTALL_SH}"; '
        f'CoPanel_HOME="{home}"; '
        "copanel_entrance_cli() { :; }; "
        "copanel_lock_down_secrets() { :; }; "
        "copanel_configure_firewall() { :; }; "
        "copanel_install_entrance_command() { :; }; "
        f"{override}"
        "setup_nginx"
    )


def _sha(path: Path) -> str:
    return subprocess.run(["sudo", "sha256sum", str(path)], capture_output=True, text=True).stdout.split()[0]


def _cat(path: Path) -> str:
    return subprocess.run(["sudo", "cat", str(path)], capture_output=True, text=True).stdout


@pytest.mark.skipif(not SUDO_OK, reason="needs sudo to write /etc/nginx")
@pytest.mark.skipif(shutil.which("nginx") is None and not Path("/usr/sbin/nginx").exists(), reason="needs nginx")
def test_step5_writes_site_vhost_and_leaves_main_nginx_conf_untouched(tmp_path: Path):
    nginx_dir = Path("/etc/nginx")
    main_conf = nginx_dir / "nginx.conf"
    backup = tmp_path / "nginx-backup"
    subprocess.run(["sudo", "cp", "-a", str(nginx_dir), str(backup)], check=True)
    home = tmp_path / "copanel-home"
    (home / "config").mkdir(parents=True)
    stub_bin = tmp_path / "stub-bin"
    before = _sha(main_conf)
    try:
        env = {"COPANEL_SKIP_PUBLIC_IP": "1"}
        res = _bash(_step5_cmd(home, stub_bin), env, sudo=True)
        assert res.returncode == 0, res.stdout + res.stderr
        assert "Nginx site file: /etc/nginx/nginx.conf" not in res.stdout

        assert _sha(main_conf) == before, "/etc/nginx/nginx.conf was modified by Step 5"
        main_text = _cat(main_conf)
        assert "upstream copanel_backend" not in main_text
        assert re.search(r"^\s*http\s*\{", main_text, re.M), "main nginx.conf lost its http block"

        site = nginx_dir / "sites-available" / "copanel"
        if not site.exists():
            site = nginx_dir / "conf.d" / "copanel.conf"
        site_text = _cat(site)
        assert "upstream copanel_backend" in site_text
        assert "listen" in site_text

        t = subprocess.run(["sudo", "nginx", "-t"], capture_output=True, text=True)
        assert t.returncode == 0, t.stderr

        # Guard: even if the site path ever resolves to nginx.conf again, abort.
        res = _bash(
            _step5_cmd(home, stub_bin, 'copanel_nginx_conf_path() { printf "%s" /etc/nginx/nginx.conf; }; '),
            env,
            sudo=True,
        )
        assert res.returncode != 0
        assert "Refusing to write the CoPanel nginx site" in (res.stdout + res.stderr)
        assert _sha(main_conf) == before
    finally:
        subprocess.run(["sudo", "rm", "-rf", str(nginx_dir)], check=True)
        subprocess.run(["sudo", "cp", "-a", str(backup), str(nginx_dir)], check=True)
        subprocess.run(["sudo", "nginx", "-t"], capture_output=True)
        subprocess.run(["sudo", "systemctl", "reload", "nginx"], capture_output=True)
