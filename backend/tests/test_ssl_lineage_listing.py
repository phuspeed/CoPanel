"""Regression tests for the phuchung.store vhost and separate unused certificate lineages."""
import shutil
import subprocess
from pathlib import Path

import pytest

from core import sysexec
from modules.ssl_manager import logic, orphans
from tests.test_ssl_orphan_delete import cleanup  # noqa: F401
from tests.test_ssl_vhost_domains import env  # noqa: F401


PHUCHUNG = r"""server {
    listen 443 ssl;
    listen [::]:443 ssl;
    ssl_certificate /etc/letsencrypt/live/phuchung.store/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/phuchung.store/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers on;
    server_name phuchung.store www.phuchung.store;
    root /var/www/phuchung.store;
    index index.php index.html index.htm;
    client_max_body_size 136M;
    gzip on;
    gzip_types text/plain text/css application/json application/javascript text/xml application/xml application/xml+rss text/javascript image/svg+xml;
    rewrite ^/sitemap\.xml$ /index.php?the_seo_framework_sitemap=1 last;
    location / {
        try_files "/wp-content/cache/all/$uri/index.html" $uri $uri/ /index.php?$args;
    }
    location ~* /wp-content/uploads/.*\.php$ { deny all; }
    location ~ /\.(?!well-known) { deny all; }
    location ~ \.php$ {
        include fastcgi_params;
        fastcgi_pass unix:/run/php/php8.3-fpm.sock;
        fastcgi_param SCRIPT_FILENAME $document_root$fastcgi_script_name;
        fastcgi_read_timeout 300;
    }
    location ~* \.(webm|ogg|mp4|ico|pdf|flv|avif|jpg|jpeg|png|gif|webp|js|css|swf|x-html|xml|woff|woff2|otf|ttf|svg|eot)(\.gz)?$ {
        expires 120d;
        add_header Cache-Control "public, no-transform";
        log_not_found off;
    }
}
server {
    listen 80;
    listen [::]:80;
    server_name phuchung.store www.phuchung.store;
    return 301 https://$host$request_uri;
}
"""
ORIGINAL_NGINX_BINARY = orphans._nginx_binary


def map_live(cleanup, monkeypatch):
    previous = logic.Path

    def mapped(*args):
        if len(args) == 1 and str(args[0]) == "/etc/letsencrypt/live":
            return cleanup.env.live
        return previous(*args)

    monkeypatch.setattr(logic, "Path", mapped)


@pytest.fixture
def phuchung(cleanup, monkeypatch):
    c = cleanup
    map_live(c, monkeypatch)
    (c.nginx / "fastcgi_params").write_text("fastcgi_param QUERY_STRING $query_string;\n")
    c.env.write_cert("phuchung.store", ["phuchung.store", "www.phuchung.store"])
    c.env.write_cert("copanel.io.vn", ["copanel.io.vn"])
    (c.env.live / "README").write_text("Certbot certificates")
    path = c.nginx / "sites-available" / "phuchung.store.conf"
    path.write_text(PHUCHUNG.replace("/etc/letsencrypt/live", str(c.env.live)), encoding="utf-8")
    (c.nginx / "sites-enabled" / "copanel.io.vn.conf").write_text(
        f"server {{ listen 443 ssl; server_name copanel.io.vn; "
        f"ssl_certificate {c.env.live}/copanel.io.vn/fullchain.pem; }}"
    )
    c.phuchung = path
    return c


def enable(c, mode):
    target = c.nginx / "sites-enabled" / c.phuchung.name
    if mode == "symlink":
        target.symlink_to("../sites-available/" + c.phuchung.name)
    else:
        shutil.copyfile(c.phuchung, target)


def fake_dump(c, monkeypatch, extra=()):
    calls = []
    original = sysexec.run
    monkeypatch.setattr(orphans, "_nginx_binary", lambda: "/usr/sbin/nginx")

    def dump():
        files = [c.nginx / "nginx.conf"]
        files += sorted((c.nginx / "conf.d").glob("*.conf"))
        files += sorted((c.nginx / "sites-enabled").iterdir())
        files += sorted((c.nginx / "snippets").glob("*"))
        files += [Path(p) for p in extra]
        return "".join(
            f"# configuration file {p}:\n{p.read_text(encoding='utf-8')}\n"
            for p in files
        )

    state = {"result": None}

    def run(cmd, **kwargs):
        if "-T" in cmd:
            calls.append((list(cmd), kwargs))
            result = state["result"]
            if isinstance(result, BaseException):
                raise result
            if callable(result):
                return result(cmd)
            if result is not None:
                return result
            return subprocess.CompletedProcess(cmd, 0, dump(), "nginx: configuration file test is successful")
        return original(cmd, **kwargs)

    monkeypatch.setattr(logic.sysexec, "run", run)
    return calls, state


def listing(c):
    response = c.client.get("/api/ssl_manager/certificates", headers=c.admin)
    assert response.status_code == 200, response.text
    data = response.json()
    rows = data["data"]
    assert len({row["domain"] for row in rows}) == len(rows)
    return {row["domain"]: row for row in rows}, data.get("warning")


@pytest.mark.parametrize("detection", ["dump", "files"])
@pytest.mark.parametrize("www", [False, True])
@pytest.mark.parametrize("mode", ["symlink", "copy"])
@pytest.mark.parametrize("default", ["none", "http", "https"])
def test_phuchung_exact_vhost_keeps_separate_lineages_unambiguous(
    phuchung, monkeypatch, detection, www, mode, default
):
    c = phuchung
    assert c.phuchung.read_text(encoding="utf-8").replace(str(c.env.live), "/etc/letsencrypt/live") == PHUCHUNG
    if www:
        c.env.write_cert("www.phuchung.store", ["www.phuchung.store"])
    enable(c, mode)
    if default != "none":
        content = (
            "server {\n"
            "    listen 80 default_server;\n"
            "    listen [::]:80 default_server;\n"
            "    server_name _;\n"
            "    return 444;\n"
            "}\n"
        )
        if default == "https":
            content += (
                "server {\n"
                "    listen 443 ssl default_server;\n"
                "    listen [::]:443 ssl default_server;\n"
                "    server_name _;\n"
                "    ssl_reject_handshake on;\n"
                "}\n"
            )
        (c.nginx / "sites-available" / "default").write_text(content)
        (c.nginx / "sites-enabled" / "default").symlink_to("../sites-available/default")

    calls = []
    if detection == "dump":
        calls, _ = fake_dump(c, monkeypatch)

    rows, warning = listing(c)
    assert not warning
    assert "README" not in rows
    for name in ("phuchung.store", "copanel.io.vn"):
        assert rows[name]["lineage"] == name
        assert rows[name]["active"] is True
        assert rows[name]["usage"] == "in_use"
        assert not rows[name]["orphan"]
        assert rows[name]["orphan_certificates"] == []

    if www:
        alias = rows["www.phuchung.store"]
        assert alias["lineage"] == "www.phuchung.store"
        assert alias["separate_certificate"] is True
        assert alias["usage"] == "unused"
        assert [item["name"] for item in alias["orphan_certificates"]] == ["www.phuchung.store"]
    else:
        assert "www.phuchung.store" not in rows

    lineages = {p.name for p in c.env.live.iterdir() if p.is_dir()}
    assert {row["lineage"] for row in rows.values() if row.get("lineage")} == lineages

    response = c.client.delete("/api/ssl_manager/certificates/phuchung.store", headers=c.admin)
    assert response.status_code == 409
    assert c.env.calls == []

    if www:
        response = c.client.delete("/api/ssl_manager/certificates/www.phuchung.store", headers=c.admin)
        assert response.status_code == 200, response.text
        assert c.env.calls == [["delete", "--cert-name", "www.phuchung.store", "--non-interactive"]]
    assert (c.env.live / "phuchung.store" / "fullchain.pem").exists()
    if detection == "dump":
        assert calls
        for cmd, kwargs in calls:
            assert cmd == ["/usr/sbin/nginx", "-T", "-c", str(c.nginx / "nginx.conf")]
            assert kwargs.get("as_root") is True


@pytest.mark.parametrize("www_used", [False, True])
def test_www_only_lineage_is_listed_under_its_own_name(phuchung, monkeypatch, www_used):
    c = phuchung
    shutil.rmtree(c.env.live / "phuchung.store")
    c.env.write_cert("www.phuchung.store", ["www.phuchung.store"])
    if www_used:
        c.phuchung.write_text(
            c.phuchung.read_text().replace(
                f"{c.env.live}/phuchung.store/", f"{c.env.live}/www.phuchung.store/"
            )
        )
        enable(c, "symlink")
    fake_dump(c, monkeypatch)
    rows, warning = listing(c)
    assert not warning
    assert rows["www.phuchung.store"]["usage"] == ("in_use" if www_used else "unused")
    assert "phuchung.store" not in rows


def test_nginx_dump_protects_certificate_from_additional_loaded_file(phuchung, monkeypatch, tmp_path):
    c = phuchung
    enable(c, "copy")
    external = tmp_path / "external-nginx.conf"
    external.write_text(
        f"location ~ /\\.(?!well-known) {{ deny all; }}\n"
        f'set $selected "{c.env.live}/old.example.com/fullchain.pem";\n'
    )
    fake_dump(c, monkeypatch, extra=[external])
    rows, warning = listing(c)
    assert not warning
    assert rows["old.example.com"]["usage"] == "in_use"
    response = c.client.delete("/api/ssl_manager/certificates/old.example.com", headers=c.admin)
    assert response.status_code == 409
    assert c.env.calls == []


@pytest.mark.parametrize("failure", [
    "nonzero", "empty", "unrecognized", "wrong-main", "timeout", "exception",
    "malformed", "dynamic",
])
def test_nginx_detection_failure_refuses_deletion(phuchung, monkeypatch, failure):
    c = phuchung
    enable(c, "symlink")
    _, state = fake_dump(c, monkeypatch)
    header = f"# configuration file {c.nginx}/nginx.conf:\n"
    if failure == "nonzero":
        state["result"] = subprocess.CompletedProcess([], 1, header + "http {}\n", "invalid configuration")
    elif failure == "empty":
        state["result"] = subprocess.CompletedProcess([], 0, "", "")
    elif failure == "unrecognized":
        state["result"] = subprocess.CompletedProcess([], 0, "unexpected output", "")
    elif failure == "wrong-main":
        state["result"] = subprocess.CompletedProcess([], 0, "# configuration file /other/nginx.conf:\nhttp {}\n", "")
    elif failure == "timeout":
        state["result"] = sysexec.CommandError("Command timed out")
    elif failure == "exception":
        state["result"] = OSError("execution failed")
    elif failure == "malformed":
        state["result"] = subprocess.CompletedProcess([], 0, header + 'server { root "unterminated; }', "")
    elif failure == "dynamic":
        state["result"] = subprocess.CompletedProcess([], 0, header + "server { ssl_certificate $certificate; }\n", "")

    rows, warning = listing(c)
    assert warning
    assert rows["phuchung.store"]["usage"] == "unknown"
    assert rows["old.example.com"]["usage"] == "unknown"
    assert all(not row.get("orphan_certificates") for row in rows.values())
    response = c.client.delete("/api/ssl_manager/certificates/old.example.com", headers=c.admin)
    assert response.status_code == 409, response.text
    assert c.env.calls == []
    assert (c.env.live / "old.example.com").exists()


@pytest.mark.parametrize("result", [None, [], "old.example.com", {1}, RuntimeError("unexpected"), TypeError("unexpected")])
def test_invalid_or_unexpected_delete_guard_result_fails_closed(phuchung, monkeypatch, result):
    c = phuchung

    def detect(*args, **kwargs):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(orphans, "active_referenced_lineages", detect)
    response = c.client.delete("/api/ssl_manager/certificates/old.example.com", headers=c.admin)
    assert response.status_code == 409
    assert c.env.calls == []
    rows, warning = listing(c)
    assert warning
    assert all(not row.get("orphan_certificates") for row in rows.values())


def test_missing_nginx_binary_falls_back_to_file_scan(phuchung, monkeypatch):
    c = phuchung
    enable(c, "symlink")
    monkeypatch.setattr(orphans, "_nginx_binary", ORIGINAL_NGINX_BINARY)
    monkeypatch.setattr(orphans.shutil, "which", lambda name: None)
    original_isfile = orphans.os.path.isfile
    monkeypatch.setattr(
        orphans.os.path, "isfile",
        lambda path: False if str(path).endswith("/nginx") else original_isfile(path),
    )
    monkeypatch.setattr(
        logic.sysexec, "run",
        lambda *args, **kwargs: pytest.fail("nginx command should not run when Nginx is unavailable"),
    )
    assert {"phuchung.store", "copanel.io.vn"} <= orphans.active_referenced_lineages()


def test_real_nginx_dumps_regex_heavy_configuration(phuchung, monkeypatch, tmp_path):
    nginx = next(
        (p for p in ("/usr/sbin/nginx", "/usr/bin/nginx", "/usr/local/sbin/nginx") if Path(p).is_file()),
        None,
    )
    if not nginx:
        pytest.skip("Nginx is not installed")
    c = phuchung
    enable(c, "symlink")

    external = tmp_path / "loaded-by-nginx.conf"
    certificate_line = (
        r'location ~ /\.(?!well-known) { deny all; }' + "\n"
        + f"ssl_certificate {c.env.live}/old.example.com/fullchain.pem;\n"
        + f"ssl_certificate_key {c.env.live}/old.example.com/privkey.pem;\n"
    )
    external.write_text("server { listen 127.0.0.1:18444 ssl;\n" + certificate_line + "}\n")

    for name in ("phuchung.store", "old.example.com"):
        directory = c.env.live / name
        subprocess.run(
            [
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(directory / "privkey.pem"),
                "-out", str(directory / "fullchain.pem"),
                "-days", "1", "-subj", f"/CN={name}",
            ],
            check=True, capture_output=True, timeout=30,
        )

    # Use unprivileged ports only in this real-binary test.
    content = c.phuchung.read_text(encoding="utf-8")
    content = content.replace("listen 443 ssl;", "listen 127.0.0.1:18443 ssl;")
    content = content.replace("listen [::]:443 ssl;", "")
    content = content.replace("listen 80;", "listen 127.0.0.1:18080;")
    content = content.replace("listen [::]:80;", "")
    c.phuchung.write_text(content, encoding="utf-8")

    main = c.nginx / "nginx.conf"
    main.write_text(
        f"pid {tmp_path}/nginx.pid;\n"
        f"error_log {tmp_path}/nginx-error.log;\n"
        "events {}\n"
        "http {\n"
        " access_log off;\n"
        f" client_body_temp_path {tmp_path}/client;\n"
        f" proxy_temp_path {tmp_path}/proxy;\n"
        f" fastcgi_temp_path {tmp_path}/fastcgi;\n"
        f" uwsgi_temp_path {tmp_path}/uwsgi;\n"
        f" scgi_temp_path {tmp_path}/scgi;\n"
        f" include {c.nginx}/sites-enabled/phuchung.store.conf;\n"
        f" include {external};\n"
        "}\n"
    )
    calls = []

    def run(cmd, **kwargs):
        calls.append(list(cmd))
        actual = [cmd[0], "-p", str(c.nginx) + "/", *cmd[1:]]
        return subprocess.run(actual, capture_output=True, text=True, timeout=kwargs.get("timeout", 30))

    monkeypatch.setattr(logic.sysexec, "run", run)
    monkeypatch.setattr(orphans, "_nginx_binary", lambda: nginx)

    dumped = orphans._dump_nginx()
    assert dumped is not None
    assert any(r"/\.(?!well-known)" in item for item in dumped)
    assert any(certificate_line in item for item in dumped)
    referenced = orphans.active_referenced_lineages()
    assert {"phuchung.store", "old.example.com"} <= referenced
    assert calls == [[nginx, "-T", "-c", str(main)], [nginx, "-T", "-c", str(main)]]
