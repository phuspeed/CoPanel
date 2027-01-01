"""Nginx custom-rule preservation on site restore (web_manager 1.4.1)."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from unittest.mock import MagicMock
from fastapi import FastAPI
from fastapi.testclient import TestClient
from types import SimpleNamespace
from core.auth import require_admin
from modules.web_manager import site_routes
from tests.test_site_restore import _make_tar_gz, isolated_restore_dir

from modules.web_manager import logic, nginx_vhost_merge as merge, site_restore

PHUCHUNG = Path(__file__).parent / "fixtures_phuchung_nginx.conf"
NGINX = shutil.which("nginx") or "/usr/sbin/nginx"

HEADER = [
    "    listen 80;",
    "    server_name phuchung.store www.phuchung.store;",
    "    root /var/www/phuchung.store;",
]
PHP_BLOCK = (
    "location ~ \\.php$ {\n"
    "    include fastcgi_params;\n"
    "    fastcgi_pass unix:/run/php/php8.3-fpm.sock;\n"
    "    fastcgi_param SCRIPT_FILENAME $document_root$fastcgi_script_name;\n"
    "    fastcgi_read_timeout 300;\n"
    "}"
)


def _merge(src: str, site_type: str = "wordpress", **kw):
    return merge.build_merged_vhost(
        src,
        header_lines=HEADER,
        template_text="TEMPLATE",
        template_php_block=PHP_BLOCK,
        php_socket="/run/php/php8.3-fpm.sock",
        site_type=site_type,
        **kw,
    )


def _nginx_test(tmp_path: Path, vhost: str, name: str = "site.conf") -> subprocess.CompletedProcess:
    conf_dir = tmp_path / "nginx"
    conf_dir.mkdir(exist_ok=True)
    (conf_dir / "snippets").mkdir(exist_ok=True)
    shutil.copy("/etc/nginx/snippets/fastcgi-php.conf", conf_dir / "snippets" / "fastcgi-php.conf")
    shutil.copy("/etc/nginx/fastcgi.conf", conf_dir / "fastcgi.conf")
    shutil.copy("/etc/nginx/fastcgi_params", conf_dir / "fastcgi_params")
    shutil.copy("/etc/nginx/mime.types", conf_dir / "mime.types")
    (conf_dir / name).write_text(vhost)
    main = conf_dir / "nginx.conf"
    main.write_text(
        "pid " + str(conf_dir / "nginx.pid") + ";\n"
        "error_log " + str(conf_dir / "error.log") + ";\n"
        "events {}\n"
        "http {\n"
        "    access_log off;\n"
        "    client_body_temp_path " + str(conf_dir / "cb") + ";\n"
        "    proxy_temp_path " + str(conf_dir / "pt") + ";\n"
        "    fastcgi_temp_path " + str(conf_dir / "ft") + ";\n"
        "    include " + str(conf_dir / name) + ";\n"
        "}\n"
    )
    proc = subprocess.run([NGINX, "-t", "-p", str(conf_dir), "-c", str(main)], capture_output=True, text=True)
    if proc.returncode != 0 and "syntax is ok" in proc.stderr and "Permission denied" in proc.stderr and os.geteuid() != 0:
        # Unprivileged runners cannot bind port 80/443; the syntax check itself passed.
        proc = subprocess.CompletedProcess(proc.args, 0, proc.stdout, proc.stderr)
    return proc


def test_phuchung_custom_rules_are_kept_and_identity_dropped():
    src = PHUCHUNG.read_text()
    res = _merge(src)
    out = res.text
    assert res.ok and res.custom_detected
    for kept in [
        "rewrite ^/sitemap\\.xml$ /index.php?the_seo_framework_sitemap=1 last;",
        "set $skip_cache 0;",
        'if ($query_string != "") {',
        "if ($request_method = POST) {",
        'if ($request_uri ~* "/wp-admin/|/xmlrpc.php|wp-.*.php|/feed/|index.php|sitemap(_index)?.xml") {',
        'if ($http_cookie ~* "comment_author|wordpress_[a-f0-9]+|wp-postpass|wordpress_no_cache|wordpress_logged_in") {',
        'try_files "/wp-content/cache/all/$uri/index.html" $uri $uri/ /index.php?$args;',
        "expires 120d;",
        'add_header Cache-Control "public, no-transform";',
        "location ~* /wp-content/uploads/.*\\.php$ {",
        "gzip on;",
        "gzip_types text/plain",
        "client_max_body_size 136M;",
        "include snippets/fastcgi-php.conf;",
    ]:
        assert kept in out, kept
    for dropped in ["listen 443", "listen [::]", "ssl_", "letsencrypt", "managed by Certbot", "return 301", "php8.4"]:
        assert dropped not in out, dropped
    assert "fastcgi_pass unix:/run/php/php8.3-fpm.sock;" in out
    assert out.count("listen ") == 1 and "listen 80;" in out
    assert "root /var/www/phuchung.store;" in out
    assert "location ~ /\\.(?!well-known) {" in out
    assert "location ~ /\\. {" not in out
    assert out.count("server {") == 1
    assert any("redirect" in d for d in res.dropped)
    assert any("php8.4" in c and "php8.3" in c for c in res.changed)


def test_comments_and_quoted_braces():
    src = '''
# comment with { brace and server {
server {
    listen 80;
    server_name a.example; # trailing { comment
    root /var/www/a;
    add_header X-Test "a{b}c;d # not comment";
    location /x { return 200 "literal } brace"; }
}
'''
    res = _merge(src, site_type="php")
    assert res.ok
    assert 'add_header X-Test "a{b}c;d # not comment";' in res.text
    assert 'return 200 "literal } brace";' in res.text
    tree, ok = merge.parse(res.text)
    assert ok


def test_multiple_server_blocks_picks_main():
    src = '''
server { listen 80; server_name a.example; return 301 https://$host$request_uri; }
server {
    listen 443 ssl;
    server_name a.example;
    root /srv/a;
    gzip on;
    location / { try_files $uri /index.php?$args; }
}
server { listen 8080; server_name b.example; return 404; }
'''
    tree, ok = merge.parse(src)
    assert ok
    main = merge.pick_main_server(merge._servers(tree))
    assert any(c.name == "root" for c in main.children)
    res = _merge(src, site_type="php")
    assert "gzip on;" in res.text
    assert "return 301" not in res.text and "return 404" not in res.text
    assert "listen 8080" not in res.text


def test_no_vhost_and_unbalanced():
    res = _merge("")
    assert not res.ok and not res.custom_detected and res.text == "TEMPLATE"
    res = _merge("server { listen 80; root /x; ")
    assert not res.ok


def test_missing_includes_and_auth_files_are_skipped(tmp_path):
    src = '''
server {
    listen 80;
    server_name a.example;
    root /srv/a;
    include /etc/nginx/does-not-exist.conf;
    auth_basic "x";
    auth_basic_user_file /etc/nginx/missing.htpasswd;
    location / { try_files $uri =404; }
}
'''
    res = _merge(src, site_type="static")
    assert "does-not-exist" not in res.text
    assert "missing.htpasswd" not in res.text
    assert len(res.notes) == 2


def test_missing_fastcgi_snippet_uses_template_php_block(tmp_path):
    res = _merge(PHUCHUNG.read_text(), fastcgi_php_snippet=str(tmp_path / "nope.conf"))
    assert "snippets/fastcgi-php.conf" not in res.text
    assert "fastcgi_read_timeout 300;" in res.text
    assert "fastcgi_pass unix:/run/php/php8.3-fpm.sock;" in res.text


def test_plain_template_like_vhost_is_not_custom():
    src = site_restore.generate_nginx_vhost(
        domain="plain.example", aliases=[], doc_root="/var/www/plain.example",
        site_type="php", php_version="8.4", php_socket="/run/php/php8.4-fpm.sock",
    )
    res = _merge(src, site_type="php")
    assert res.ok
    assert not res.custom_detected


@pytest.mark.skipif(not os.path.exists(NGINX), reason="nginx not installed")
def test_nginx_t_accepts_merged_and_hardened_templates(tmp_path):
    res = _merge(PHUCHUNG.read_text())
    proc = _nginx_test(tmp_path, res.text)
    assert proc.returncode == 0, proc.stderr
    for st in ("wordpress", "php"):
        tpl = site_restore.generate_nginx_vhost(
            domain="t.example", aliases=[], doc_root="/var/www/t.example",
            site_type=st, php_version="8.4", php_socket="/run/php/php8.4-fpm.sock",
        )
        assert "location ~ /\\.(?!well-known) {" in tpl
        assert ("wp-content/uploads" in tpl) == (st == "wordpress")
        proc = _nginx_test(tmp_path, tpl, "tpl.conf")
        assert proc.returncode == 0, proc.stderr


@pytest.mark.skipif(not os.path.exists(NGINX), reason="nginx not installed")
def test_ssl_manager_adds_443_to_merged_vhost(tmp_path, monkeypatch):
    from modules.ssl_manager.logic import SSLManager

    res = _merge(PHUCHUNG.read_text())
    vhost = tmp_path / "phuchung.store.conf"
    vhost.write_text(res.text)
    monkeypatch.setattr(SSLManager, "find_nginx_vhost_path", staticmethod(lambda d: vhost))
    monkeypatch.setattr("modules.ssl_manager.logic._reload_nginx", lambda: None)
    cert = tmp_path / "fullchain.pem"
    key = tmp_path / "privkey.pem"
    cert.write_text("x")
    key.write_text("x")
    SSLManager.enable_ssl_in_nginx_vhost("phuchung.store", str(cert), str(key))
    text = vhost.read_text()
    assert "listen 443 ssl;" in text
    assert "listen 80;" in text  # redirect block
    assert "rewrite ^/sitemap\\.xml$" in text
    assert 'try_files "/wp-content/cache/all/$uri/index.html"' in text
    proc = _nginx_test(tmp_path, text.replace(str(cert), str(cert)), "ssl.conf")
    # self-signed? dummy pem fails cert load only at runtime, -t loads certs. Use real cert if possible.
    if proc.returncode != 0:
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(key),
                        "-out", str(cert), "-days", "1", "-subj", "/CN=phuchung.store"], check=True, capture_output=True)
        proc = _nginx_test(tmp_path, vhost.read_text(), "ssl.conf")
    assert proc.returncode == 0, proc.stderr


# ---------------------------------------------------------------------------
# Restore integration: merged vhost, fallback, preview endpoint
# ---------------------------------------------------------------------------
def _upload_backup(isolated_dir: Path, entries: dict) -> str:
    upload = site_restore.init_upload("b.tar.gz", 1024, "admin")
    uid = upload["upload_id"]
    arc = isolated_dir / f"{uid}.tar.gz"
    _make_tar_gz(arc, entries)
    meta_path = isolated_dir / f"{uid}.json"
    meta = json.loads(meta_path.read_text())
    meta["total_size"] = arc.stat().st_size
    meta["bytes_written"] = arc.stat().st_size
    meta_path.write_text(json.dumps(meta))
    site_restore.complete_upload(uid)
    return uid


def _fake_nginx(tmp_path, monkeypatch):
    sites_avail = tmp_path / "nginx" / "sites-available"
    sites_enab = tmp_path / "nginx" / "sites-enabled"
    sites_avail.mkdir(parents=True)
    sites_enab.mkdir(parents=True)
    fake_np = SimpleNamespace(style="debian", sites_available=str(sites_avail), sites_enabled=str(sites_enab))
    monkeypatch.setattr(logic, "ensure_nginx_dirs", lambda: fake_np)
    monkeypatch.setattr(logic, "ensure_php_fpm_socket", lambda v: f"/run/php/php{v}-fpm.sock")
    monkeypatch.setattr(site_restore, "_installed_php_fpm_versions", lambda: ["8.3"])
    monkeypatch.setattr(site_restore, "_default_target_php", lambda inst: "8.3")
    monkeypatch.setattr(site_restore, "_existing_domains", lambda: [])
    monkeypatch.setattr(site_restore.ownership, "apply_tree", lambda *a, **kw: None)
    return sites_avail


def _wp_entries():
    return {
        "manifest.json": json.dumps({"format_version": 1, "domain": "phuchung.store", "site_type": "wordpress"}).encode(),
        "files/index.php": b"<?php echo 'wp'; ?>",
        "files/wp-config.php": b"<?php\n",
        "vhost/nginx/phuchung.store.conf": PHUCHUNG.read_bytes(),
    }


def test_restore_writes_merged_vhost(tmp_path, isolated_restore_dir, monkeypatch):
    uid = _upload_backup(isolated_restore_dir, _wp_entries())
    sites = _fake_nginx(tmp_path, monkeypatch)
    root = tmp_path / "www" / "phuchung.store"
    monkeypatch.setattr(site_restore, "validate_doc_root", lambda p: str(root))
    monkeypatch.setattr(logic, "nginx_reload_test", lambda: None)
    plan = site_restore.preview_vhost_plan(uid, domain="phuchung.store", php_version="8.3")
    assert plan["default_keep_custom"] is True
    assert "rewrite ^/sitemap\\.xml$" in plan["merged"]["vhost"]
    job = MagicMock(id="job-merge")
    job.cancel_requested.return_value = False
    result = site_restore.execute_restore(
        job, uid, domain="phuchung.store", php_version="8.3", target_root=str(root),
        restore_database=False, user={"id": 1, "username": "admin", "role": "admin"},
    )
    written = next(sites.glob("phuchung.store*")).read_text()
    assert "fastcgi_pass unix:/run/php/php8.3-fpm.sock;" in written
    assert "expires 120d;" in written
    assert result["vhost_mode"] == "custom"


def test_restore_falls_back_to_template_when_merged_vhost_fails(tmp_path, isolated_restore_dir, monkeypatch):
    uid = _upload_backup(isolated_restore_dir, _wp_entries())
    sites = _fake_nginx(tmp_path, monkeypatch)
    root = tmp_path / "www" / "phuchung.store"
    monkeypatch.setattr(site_restore, "validate_doc_root", lambda p: str(root))
    calls = []

    def _test():
        current = next(sites.glob("phuchung.store*")).read_text()
        calls.append(current)
        if "skip_cache" in current:
            raise subprocess.CalledProcessError(1, ["nginx", "-t"], stderr="nginx: [emerg] unknown directive")

    monkeypatch.setattr(logic, "nginx_reload_test", _test)
    job = MagicMock(id="job-fallback")
    job.cancel_requested.return_value = False
    result = site_restore.execute_restore(
        job, uid, domain="phuchung.store", php_version="8.3", target_root=str(root),
        restore_database=False, user={"id": 1, "username": "admin", "role": "admin"},
    )
    assert result["vhost_mode"] == "template_fallback"
    final = next(sites.glob("phuchung.store*")).read_text()
    assert "skip_cache" not in final
    assert "try_files $uri $uri/ /index.php?$query_string;" in final
    assert any("failed nginx -t" in n for n in result["notes"])
    assert root.exists()


def test_restore_without_vhost_uses_template(tmp_path, isolated_restore_dir, monkeypatch):
    entries = _wp_entries()
    del entries["vhost/nginx/phuchung.store.conf"]
    uid = _upload_backup(isolated_restore_dir, entries)
    plan = site_restore.preview_vhost_plan(uid, domain="phuchung.store", php_version="8.3")
    assert plan["default_keep_custom"] is False
    assert plan["merged"]["ok"] is False


def test_vhost_preview_endpoint_admin_only(tmp_path, isolated_restore_dir, monkeypatch):
    uid = _upload_backup(isolated_restore_dir, _wp_entries())
    monkeypatch.setattr(logic, "ensure_php_fpm_socket", lambda v: f"/run/php/php{v}-fpm.sock")
    monkeypatch.setattr(site_restore, "_installed_php_fpm_versions", lambda: ["8.3"])
    app = FastAPI()
    app.include_router(site_routes.router)
    client = TestClient(app)
    route = next(r for r in site_routes.router.routes if getattr(r, "path", "") == "/sites/restore/upload/{upload_id}/vhost-preview")
    assert any(d.call is require_admin for d in route.dependant.dependencies)
    app.dependency_overrides[require_admin] = lambda: {"id": 1, "username": "admin", "role": "admin"}
    res = client.post(f"/sites/restore/upload/{uid}/vhost-preview", json={"domain": "phuchung.store", "php_version": "8.3"})
    assert res.status_code == 200, res.text
    assert res.json()["plan"]["default_keep_custom"] is True
