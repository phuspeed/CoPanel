"""phpMyAdmin must share the panel's Nginx access gate."""
from __future__ import annotations

import base64
import http.client
import http.server
import json
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
from pathlib import Path

import pytest

from modules.package_manager import phpmyadmin_gate as g
from modules.package_manager import phpmyadmin_nginx as pma
from modules.panel_settings import logic as panel

REPO = Path(__file__).resolve().parents[2]
NGINX = shutil.which("nginx") or next(
    (p for p in ("/usr/sbin/nginx", "/usr/local/sbin/nginx") if Path(p).is_file()), None
)


def installer_template() -> str:
    text = (REPO / "scripts" / "install.sh").read_text(encoding="utf-8")
    section = text[text.index("\nsetup_nginx() {"):]
    marker = "cat > \"$NGINX_CONF\" << 'EOF'\n"
    start = section.index(marker) + len(marker)
    end = section.index("\nEOF\n", start)
    return (
        section[start:end + 1]
        .replace("__COPANEL_PHP_FPM_SOCK__", "/run/php/php8.4-fpm.sock")
        .replace("__COPANEL_PMA_ROOT__", "/usr/share/phpmyadmin")
    )


def block(content: str, header: str) -> str:
    start = content.index(header)
    opening = content.index("{", start)
    return content[opening:pma._block_end(content, opening) + 1]


def exempt_blocks(content: str):
    return [
        block(content, h)
        for h in (
            "location /api/platform/events {",
            "location /api/ {",
            "location /health {",
        )
    ]


def assert_gated(content: str, htpasswd: str):
    for header in ("location = /phpmyadmin {", "location ^~ /phpmyadmin/ {"):
        body = block(content, header)
        assert body.count(g.PMA_GATE_BEGIN) == 1, body
        assert body.count(g.PMA_GATE_END) == 1, body
        assert 'auth_basic "CoPanel";' in body
        assert f"auth_basic_user_file {htpasswd};" in body
        assert "auth_basic off" not in body


def assert_ungated(content: str):
    for header in ("location = /phpmyadmin {", "location ^~ /phpmyadmin/ {"):
        body = block(content, header)
        assert "auth_basic" not in body, body
        assert g.PMA_GATE_BEGIN not in body


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = tmp_path / "config"
    cfg.mkdir()
    ht = cfg / "panel_access.htpasswd"
    store = cfg / "panel_settings.json"
    site = tmp_path / "site.conf"
    site.write_text(installer_template(), encoding="utf-8")
    store.write_text(json.dumps({"nginx_gate": {"enabled": False}}), encoding="utf-8")
    monkeypatch.setenv("COPANEL_TEST_CONFIG_DIR", str(cfg))
    monkeypatch.setattr(panel, "IS_WINDOWS", False)
    monkeypatch.setattr(panel, "CONFIG_DIR", cfg)
    monkeypatch.setattr(panel, "STORE_PATH", store)
    monkeypatch.setattr(panel, "HTPASSWD_PATH", ht)
    monkeypatch.setattr(panel, "NGINX_SITE", site)
    monkeypatch.setattr(panel, "_nginx_site_path", lambda: site)
    monkeypatch.setattr(pma, "find_nginx_site", lambda: site)

    state = {
        "site": site, "ht": ht, "store": store, "cfg": cfg,
        "calls": [], "fail": None,
    }

    def run(cmd, *args, **kwargs):
        cmd = list(cmd)
        state["calls"].append(cmd)
        is_test = cmd[0] in ("nginx", NGINX) and "-t" in cmd
        is_reload = cmd == ["systemctl", "reload", "nginx"]
        fail = (state["fail"] == "test" and is_test) or (
            state["fail"] == "reload" and is_reload
        )
        if fail and state["fail"] == "reload":
            state["fail"] = None
        if not (is_test or is_reload or (cmd[:2] == ["systemctl", "daemon-reload"])):
            raise AssertionError(f"unexpected command: {cmd}")
        return subprocess.CompletedProcess(cmd, 1 if fail else 0, "", "simulated failure" if fail else "")

    monkeypatch.setattr(panel, "_run_privileged", run)
    monkeypatch.setattr(pma.sysexec, "run", run)

    def write_ht(username, password):
        ht.write_text(f"{username}:test-placeholder\n", encoding="utf-8")
        return str(ht)

    monkeypatch.setattr(panel, "_write_nginx_htpasswd", write_ht)
    return state


def old_live(env) -> str:
    """A 1.1.30 vhost: gate only inside location /."""
    content = env["site"].read_text(encoding="utf-8")
    content = panel._apply_nginx_gate(content, str(env["ht"]))
    content = g.sync_phpmyadmin_gate(content, None)
    env["site"].write_text(content, encoding="utf-8")
    env["ht"].write_text("copanel:test-placeholder\n", encoding="utf-8")
    env["store"].write_text(json.dumps({"nginx_gate": {"enabled": True}}), encoding="utf-8")
    return content


def test_enable_disable_and_idempotence(env):
    site, ht = env["site"], str(env["ht"])
    assert_ungated(site.read_text())
    panel.configure_nginx_gate(True, "copanel", secrets.token_urlsafe(16))
    enabled = site.read_text()
    assert_gated(enabled, ht)
    assert 'auth_basic "CoPanel";' in block(enabled, "    location / {")
    for body in exempt_blocks(enabled):
        assert "auth_basic off;" in body
        assert g.PMA_GATE_BEGIN not in body

    assert panel._apply_nginx_gate(enabled, ht) == enabled
    rewritten = pma.rewrite_nginx_text(enabled, "/run/php/php8.4-fpm.sock", "/usr/share/phpmyadmin")
    assert rewritten == enabled
    env["calls"].clear()
    assert panel.maybe_repair_phpmyadmin_gate() is None
    assert env["calls"] == []

    panel.configure_nginx_gate(False, None, None)
    disabled = site.read_text()
    assert_ungated(disabled)
    assert "# BEGIN COPANEL NGINX GATE" not in disabled
    for body in exempt_blocks(disabled):
        assert "auth_basic off;" in body
        assert "auth_basic_user_file" not in body
    again = panel._remove_nginx_gate_block(disabled)
    assert_ungated(again)
    assert_ungated(pma.rewrite_nginx_text(disabled, "/run/php/php8.4-fpm.sock", "/usr/share/phpmyadmin"))


@pytest.mark.parametrize("repair", ["startup", "phpmyadmin", "package_manager_startup"])
def test_existing_live_vhost_is_repaired(env, monkeypatch, repair):
    before = old_live(env)
    site = env["site"]

    def run_repair():
        if repair == "startup":
            return panel.maybe_repair_phpmyadmin_gate()
        if repair == "phpmyadmin":
            return pma.apply_nginx_site("/run/php/php8.4-fpm.sock", "/usr/share/phpmyadmin")
        monkeypatch.delenv("COPANEL_TEST_CONFIG_DIR", raising=False)
        monkeypatch.setattr(
            g, "default_saved_gate", lambda: g.saved_gate(env["store"], env["ht"])
        )
        monkeypatch.setattr(pma, "find_docroot", lambda: "/usr/share/phpmyadmin")
        monkeypatch.setattr(pma, "list_live_sockets", lambda: ["/run/php/php8.4-fpm.sock"])
        return pma.maybe_repair_phpmyadmin()

    assert run_repair()
    after = site.read_text()
    assert_gated(after, str(env["ht"]))
    assert exempt_blocks(after) == exempt_blocks(before)
    assert block(after, "    location / {") == block(before, "    location / {")
    tests = [i for i, c in enumerate(env["calls"]) if "-t" in c]
    reloads = [i for i, c in enumerate(env["calls"]) if c == ["systemctl", "reload", "nginx"]]
    assert tests and reloads and tests[0] < reloads[0]

    env["calls"].clear()
    run_repair()
    assert site.read_text() == after
    assert env["calls"] == []


def test_new_phpmyadmin_install_inherits_gate(env):
    before = old_live(env)
    start = before.index(pma.LOC_BEGIN)
    end = before.index(pma.LOC_END) + len(pma.LOC_END) + 1
    without = before[:start] + before[end:]
    env["site"].write_text(without)
    pma.apply_nginx_site("/run/php/php8.4-fpm.sock", "/usr/share/phpmyadmin")
    assert_gated(env["site"].read_text(), str(env["ht"]))


def test_legacy_phpmyadmin_location_is_gated(env):
    before = old_live(env)
    legacy = before.replace("location ^~ /phpmyadmin/ {", "location /phpmyadmin {")
    env["site"].write_text(legacy)
    panel.maybe_repair_phpmyadmin_gate()
    assert g.PMA_GATE_BEGIN in block(env["site"].read_text(), "location /phpmyadmin {")
    pma.apply_nginx_site("/run/php/php8.4-fpm.sock", "/usr/share/phpmyadmin")
    assert_gated(env["site"].read_text(), str(env["ht"]))


def test_manual_workaround_is_migrated_and_removed(env):
    before = old_live(env)
    manual = f'        auth_basic "CoPanel";\n        auth_basic_user_file {env["ht"]};\n'
    for header in ("    location = /phpmyadmin {\n", "    location ^~ /phpmyadmin/ {\n"):
        before = before.replace(header, header + manual)
    env["site"].write_text(before)
    panel.maybe_repair_phpmyadmin_gate()
    after = env["site"].read_text()
    assert_gated(after, str(env["ht"]))
    assert after.count("auth_basic_user_file ") == 3
    panel.configure_nginx_gate(False, None, None)
    assert_ungated(env["site"].read_text())


def test_disabled_startup_removes_stale_phpmyadmin_gate(env):
    old_live(env)
    panel.maybe_repair_phpmyadmin_gate()
    content = panel._strip_all_nginx_gate_blocks(env["site"].read_text())
    env["site"].write_text(content)
    env["store"].write_text(json.dumps({"nginx_gate": {"enabled": False}}))
    assert panel.maybe_repair_phpmyadmin_gate()
    assert_ungated(env["site"].read_text())


def test_saved_gate_protects_phpmyadmin_after_overwrite(env):
    old_live(env)
    env["site"].write_text(installer_template())
    pma.apply_nginx_site("/run/php/php8.4-fpm.sock", "/usr/share/phpmyadmin")
    assert_gated(env["site"].read_text(), str(env["ht"]))


@pytest.mark.parametrize("failure", ["test", "reload"])
@pytest.mark.parametrize("action", ["startup", "phpmyadmin", "enable", "disable"])
def test_failure_rolls_back(env, failure, action):

    if action == "enable":
        before = env["site"].read_text()
    else:
        before = old_live(env)
    env["fail"] = failure

    def run():
        if action == "startup":
            assert panel.maybe_repair_phpmyadmin_gate() is None
        elif action == "phpmyadmin":
            pma.apply_nginx_site("/run/php/php8.4-fpm.sock", "/usr/share/phpmyadmin")
        elif action == "enable":
            panel.configure_nginx_gate(True, "copanel", secrets.token_urlsafe(16))
        else:
            panel.configure_nginx_gate(False, None, None)

    if action == "startup":
        run()
    else:
        with pytest.raises(RuntimeError):
            run()
    assert env["site"].read_text() == before
    if failure == "test":
        assert ["systemctl", "reload", "nginx"] not in env["calls"]
    if action == "disable":
        assert env["ht"].is_file()
        assert json.loads(env["store"].read_text())["nginx_gate"]["enabled"] is True


def installer_prepare():
    text = (REPO / "scripts" / "install.sh").read_text(encoding="utf-8")
    start = text.index("\nprepare_nginx_gate_before_start() {") + 1
    end = text.index("\nrestore_nginx_gate_from_settings() {", start)
    return text[start:end]


def run_installer_prepare(env):
    home = env["cfg"].parent / "home"
    helper_dir = home / "backend" / "modules" / "package_manager"
    helper_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy(REPO / "backend/modules/package_manager/phpmyadmin_gate.py", helper_dir)
    if not (home / "config").exists():
        (home / "config").mkdir()
    for item in (env["ht"], env["store"]):
        if item.exists():
            shutil.copy(item, home / "config" / item.name)
    script = (
        "set -e\n"
        + installer_prepare()
        + '\nprepare_nginx_gate_before_start "$1"\n'
    )
    return subprocess.run(
        ["bash", "-c", script, "bash", str(env["site"])],
        env={**os.environ, "CoPanel_HOME": str(home)},
        capture_output=True, text=True, timeout=30,
    )


@pytest.mark.parametrize("enabled", [False, True])
def test_installer_prepares_template_before_starting_nginx(env, enabled):
    if enabled:
        old_live(env)
    env["site"].write_text(installer_template())
    result = run_installer_prepare(env)
    assert result.returncode == 0, result.stderr
    content = env["site"].read_text()
    if enabled:
        assert_gated(content, str(env["cfg"].parent / "home" / "config" / "panel_access.htpasswd"))
        assert 'auth_basic "CoPanel";' in block(content, "    location / {")
    else:
        assert_ungated(content)
        assert "# BEGIN COPANEL NGINX GATE" not in content
    for body in exempt_blocks(content):
        assert "auth_basic off;" in body
    assert run_installer_prepare(env).returncode == 0
    assert env["site"].read_text() == content

    text = (REPO / "scripts" / "install.sh").read_text()
    setup = text[text.index("\nsetup_nginx() {"):text.index("\nprepare_nginx_gate_before_start() {")]
    assert setup.index('prepare_nginx_gate_before_start "$NGINX_CONF"') < setup.index("nginx -t")
    assert setup.index("nginx -t") < setup.index("systemctl restart nginx")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def request(port: int, path: str, auth: str = ""):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        headers = {"Authorization": auth} if auth else {}
        conn.request("GET", path, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.getheader("WWW-Authenticate", ""), resp.read().decode("utf-8", "replace")
    finally:
        conn.close()


@pytest.fixture
def live_nginx(env, tmp_path, monkeypatch):
    if not NGINX:
        pytest.skip("nginx is not installed")
    from passlib.hash import apr_md5_crypt

    tmp_path.chmod(0o755)
    prefix = tmp_path
    (prefix / "logs").mkdir()
    docroot = prefix / "pma"
    dist = prefix / "dist"
    docroot.mkdir()
    dist.mkdir()
    (dist / "index.html").write_text("panel-ok")
    (docroot / "app.css").write_text("pma-static-ok")
    (docroot / "index.php").write_text("<?php echo 'pma-php-ok';")

    # Dedicated PHP-FPM instance, independent of any system service.
    fpm_bin = next(
        (
            str(candidate)
            for candidate in sorted(Path("/usr/sbin").glob("php-fpm*"), reverse=True)
            if candidate.is_file() and os.access(candidate, os.X_OK)
        ),
        shutil.which("php-fpm"),
    )
    sockets = []
    fpm = None
    php_socket = str(prefix / "php.sock")
    if fpm_bin:
        fpm_conf = prefix / "php-fpm.conf"
        user = ""
        if os.geteuid() == 0:
            user = "user = www-data\ngroup = www-data\n"
        fpm_conf.write_text(
            "[global]\n"
            "daemonize = no\n"
            f"error_log = {prefix}/php-fpm.log\n"
            "[www]\n"
            + user
            + f"listen = {php_socket}\n"
            "listen.mode = 0666\n"
            "pm = static\n"
            "pm.max_children = 1\n"
        )
        fpm = subprocess.Popen(
            [fpm_bin, "--nodaemonize", "--fpm-config", str(fpm_conf)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(100):
            if Path(php_socket).exists():
                sockets = [Path(php_socket)]
                break
            if fpm.poll() is not None:
                break
            time.sleep(0.05)
        if not sockets:
            fpm.terminate()
            fpm.wait(timeout=5)
            pytest.fail("dedicated PHP-FPM did not start")

    class Backend(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"backend-ok")

        def log_message(self, *args):
            pass

    backend = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Backend)
    thread = threading.Thread(target=backend.serve_forever, daemon=True)
    thread.start()

    password = secrets.token_urlsafe(18)
    hashed = apr_md5_crypt.using(salt="labsalt").hash(password)
    env["ht"].write_text(f"copanel:{hashed}\n")
    env["ht"].chmod(0o644)

    port = free_port()
    content = installer_template()
    content = pma.rewrite_nginx_text(content, php_socket, str(docroot))
    content = panel._apply_nginx_gate(content, str(env["ht"]))
    # Start from the old layout so the startup repair is exercised for real.
    content = g.sync_phpmyadmin_gate(content, None)
    content = content.replace("listen 8686;", f"listen 127.0.0.1:{port};")
    content = content.replace("listen [::]:8686;", "")
    content = content.replace("127.0.0.1:8000", f"127.0.0.1:{backend.server_address[1]}")
    content = content.replace("/opt/copanel/frontend/dist", str(dist))
    content = content.replace(
        "access_log /var/log/nginx/access.log copanel_redacted;", "access_log off;"
    )
    env["site"].write_text(content)
    env["store"].write_text(json.dumps({"nginx_gate": {"enabled": True}}))

    conf = prefix / "nginx-main.conf"
    conf.write_text(
        f"pid {prefix}/nginx.pid;\n"
        f"error_log {prefix}/error.log notice;\n"
        "daemon off;\n"
        "events { worker_connections 64; }\n"
        "http {\n"
        f"client_body_temp_path {prefix}/client;\n"
        f"proxy_temp_path {prefix}/proxy;\n"
        f"fastcgi_temp_path {prefix}/fastcgi;\n"
        f"uwsgi_temp_path {prefix}/uwsgi;\n"
        f"scgi_temp_path {prefix}/scgi;\n"
        f"include {env['site']};\n"
        "}\n"
    )
    base = [NGINX, "-p", str(prefix) + "/", "-c", str(conf)]
    process = None

    def run(cmd, *args, **kwargs):
        cmd = list(cmd)
        env["calls"].append(cmd)
        if cmd[0] in ("nginx", NGINX) and cmd[1:] == ["-t"]:
            return subprocess.run(base + ["-t"], capture_output=True, text=True, timeout=30)
        if cmd == ["systemctl", "reload", "nginx"]:
            result = subprocess.run(base + ["-s", "reload"], capture_output=True, text=True, timeout=30)
            time.sleep(0.25)
            return result
        raise AssertionError(f"unexpected command: {cmd}")

    def write_ht(username, pw):
        env["ht"].write_text(f"{username}:{apr_md5_crypt.using(salt='labsalt').hash(pw)}\n")
        env["ht"].chmod(0o644)
        return str(env["ht"])

    try:
        test = subprocess.run(base + ["-t"], capture_output=True, text=True, timeout=30)
        assert test.returncode == 0, test.stderr
        process = subprocess.Popen(base, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for _ in range(100):
            try:
                request(port, "/health")
                break
            except OSError:
                if process.poll() is not None:
                    pytest.fail("nginx exited: " + (prefix / "error.log").read_text())
                time.sleep(0.05)
        monkeypatch.setattr(panel, "_run_privileged", run)
        monkeypatch.setattr(pma.sysexec, "run", run)
        monkeypatch.setattr(panel, "_write_nginx_htpasswd", write_ht)
        auth = "Basic " + base64.b64encode(f"copanel:{password}".encode()).decode()
        wrong = "Basic " + base64.b64encode(b"copanel:incorrect").decode()
        class Lab(dict):
            def __repr__(self):
                return "<isolated nginx lab>"

        yield Lab({
            **env, "port": port, "auth": auth, "wrong": wrong,
            "password": password, "php": bool(sockets), "php_socket": php_socket,
            "docroot": docroot,
        })
    finally:
        if fpm is not None and fpm.poll() is None:
            fpm.terminate()
            try:
                fpm.wait(timeout=5)
            except subprocess.TimeoutExpired:
                fpm.kill()
                fpm.wait(timeout=5)
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
        backend.shutdown()
        backend.server_close()


def test_real_nginx_repairs_vhost_and_enforces_gate(live_nginx):
    lab = live_nginx
    port = lab["port"]
    assert request(port, "/phpmyadmin/app.css")[0] == 200  # previous behavior

    assert panel.maybe_repair_phpmyadmin_gate() == {"repaired": True, "reload_ok": True}
    assert_gated(lab["site"].read_text(), str(lab["ht"]))

    def check_gated():
        root = request(port, "/")
        assert root[0] == 401
        # Nginx processes return directives before the access phase. This
        # redirect only sends the client to /phpmyadmin/, which is gated.
        redirect = request(port, "/phpmyadmin")
        assert redirect[0] == 301
        for path in ("/phpmyadmin/app.css", "/phpmyadmin/index.php"):
            status, challenge, _ = request(port, path)
            assert status == 401, path
            assert challenge == root[1]
            assert 'realm="CoPanel"' in challenge
            assert request(port, path, lab["wrong"])[0] == 401
        assert request(port, "/", lab["auth"])[0] == 200
        assert request(port, "/phpmyadmin", lab["auth"])[0] == 301
        assert request(port, "/phpmyadmin/app.css", lab["auth"])[0] == 200
        if lab["php"]:
            for path in ("/phpmyadmin/", "/phpmyadmin/index.php"):
                assert request(port, path)[0] == 401
                status, _, body = request(port, path, lab["auth"])
                assert status == 200
                assert body == "pma-php-ok"
        for path in ("/api/", "/api/platform/events", "/health"):
            status, _, body = request(port, path)
            assert status == 200, path
            assert body == "backend-ok"

    check_gated()
    pma.apply_nginx_site(lab["php_socket"], str(lab["docroot"]))
    check_gated()

    # A real nginx validation error must restore the previous file.
    good = lab["site"].read_text()
    broken = g.sync_phpmyadmin_gate(good, None) + "\nthis_is_not_a_directive;\n"
    with pytest.raises(RuntimeError):
        pma._commit_nginx_site(lab["site"], good, broken, "", "")
    assert lab["site"].read_text() == good

    panel.configure_nginx_gate(False, None, None)
    assert_ungated(lab["site"].read_text())
    assert request(port, "/")[0] == 200
    assert request(port, "/phpmyadmin/app.css")[0] == 200

    panel.configure_nginx_gate(True, "copanel", lab["password"])
    check_gated()
