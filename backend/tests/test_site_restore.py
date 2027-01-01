"""Tests for Web Manager manual site backup import & restore."""
from __future__ import annotations

import gzip
import io
import json
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.auth import require_admin, require_module
from modules.web_manager import logic, site_restore, site_routes


def _make_tar_gz(path: Path, entries: dict[str, bytes], symlinks: dict[str, str] | None = None, hardlinks: dict[str, str] | None = None, fifo: str | None = None) -> Path:
    with tarfile.open(path, "w:gz") as tf:
        for name, data in entries.items():
            ti = tarfile.TarInfo(name=name)
            ti.size = len(data)
            ti.mode = 0o644
            tf.addfile(ti, io.BytesIO(data))
        for name, target in (symlinks or {}).items():
            ti = tarfile.TarInfo(name=name)
            ti.type = tarfile.SYMTYPE
            ti.linkname = target
            tf.addfile(ti)
        for name, target in (hardlinks or {}).items():
            ti = tarfile.TarInfo(name=name)
            ti.type = tarfile.LNKTYPE
            ti.linkname = target
            tf.addfile(ti)
        if fifo:
            ti = tarfile.TarInfo(name=fifo)
            ti.type = tarfile.FIFOTYPE
            tf.addfile(ti)
    return path


def _sql_gz(sql: str) -> bytes:
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb") as gz:
        gz.write(sql.encode("utf-8"))
    return buf.getvalue()


@pytest.fixture
def isolated_restore_dir(tmp_path, monkeypatch):
    d = tmp_path / "site_restores"
    d.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(site_restore, "restore_dir", lambda: d)
    return d


# ---------------------------------------------------------------------------
# 1. Manifest & inspection tests (v2, v1 real phuchung.store, no-manifest)
# ---------------------------------------------------------------------------

def test_inspect_v1_real_manifest_and_php_policy(tmp_path, monkeypatch):
    """Real-world v1 manifest from phuchung.store with PHP 7.4 vhost on a PHP 8.4 target."""
    v1_manifest = {
        "domain": "phuchung.store",
        "engine": "nginx",
        "vhost": "phuchung.store.conf",
        "site_folder": "/var/www/phuchung.store",
        "document_root": "/var/www/phuchung.store",
        "database": "phuchungstore",
        "files": 27380,
        "skipped": [],
        "created_at": 1798796971,
    }
    vhost_conf = """server {
    listen 443 ssl;
    server_name phuchung.store www.phuchung.store;
    root /var/www/phuchung.store;
    location ~ \\.php$ {
        fastcgi_pass unix:/run/php/php7.4-fpm.sock;
    }
    location /custom-api {
        proxy_pass http://127.0.0.1:9000;
    }
}
"""
    archive = _make_tar_gz(tmp_path / "phuchung.store-20270101.tar.gz", {
        "manifest.json": json.dumps(v1_manifest).encode(),
        "vhost/nginx/phuchung.store.conf": vhost_conf.encode(),
        "files/wp-config.php": b"<?php define('DB_NAME', 'phuchungstore'); ?>",
        "files/wp-includes/version.php": b"<?php $wp_version = '6.7'; ?>",
        "database/phuchungstore.sql.gz": _sql_gz("-- MySQL dump\nCREATE TABLE wp_options (id INT);"),
    })

    monkeypatch.setattr(site_restore, "_installed_php_fpm_versions", lambda: ["8.4", "8.2"])
    monkeypatch.setattr(site_restore, "_default_target_php", lambda inst: "8.4")
    monkeypatch.setattr(site_restore, "_existing_domains", lambda: ["other.example.com"])
    monkeypatch.setattr(site_restore, "_db_engine_available", lambda eng: eng == "mysql")

    preview = site_restore.inspect_archive(archive)
    assert preview["format_version"] == 1
    assert preview["has_manifest"] is True
    assert preview["domain"] == "phuchung.store"
    assert preview["site_type"] == "wordpress"
    assert preview["source_php_version"] == "7.4"
    assert preview["installed_php_versions"] == ["8.4", "8.2"]
    assert preview["default_php_version"] == "8.4"
    assert preview["php_blocked"] is False
    assert preview["has_database"] is True
    assert preview["db_engine"] == "mysql"
    assert "/custom-api" in preview["vhost_hints"]["custom_locations"]
    assert any("PHP 7.4" in w and "PHP 8.4" in w for w in preview["warnings"])


def test_inspect_v2_manifest_and_php_blocked_when_none_installed(tmp_path, monkeypatch):
    v2_manifest = {
        "format_version": 2,
        "copanel_version": "1.1.30",
        "domain": "shop.example.com",
        "aliases": ["www.shop.example.com"],
        "site_type": "laravel",
        "php_version": "8.3",
        "docroot_rel": "public",
        "db_engine": "postgresql",
        "db_name": "shopdb",
        "db_charset": "UTF8",
        "database": "shopdb",
        "files": 10,
        "skipped": [],
    }
    archive = _make_tar_gz(tmp_path / "shop.tar.gz", {
        "manifest.json": json.dumps(v2_manifest).encode(),
        "files/artisan": b"#!/usr/bin/env php",
        "files/.env": b"DB_CONNECTION=pgsql\nDB_DATABASE=shopdb\n",
        "files/public/index.php": b"<?php echo 'ok';",
        "database/shopdb.sql.gz": _sql_gz("-- PostgreSQL database dump\nCREATE TABLE t (id INT);"),
    })

    monkeypatch.setattr(site_restore, "_installed_php_fpm_versions", lambda: [])
    monkeypatch.setattr(site_restore, "_default_target_php", lambda inst: None)
    monkeypatch.setattr(site_restore, "_existing_domains", lambda: [])
    monkeypatch.setattr(site_restore, "_db_engine_available", lambda eng: eng == "postgresql")

    preview = site_restore.inspect_archive(archive)
    assert preview["format_version"] == 2
    assert preview["site_type"] == "laravel"
    assert preview["docroot_rel"] == "public"
    assert preview["db_engine"] == "postgresql"
    assert preview["php_blocked"] is True
    assert any("PHP-FPM" in w for w in preview["warnings"])


def test_inspect_no_manifest_static_site_not_php_blocked(tmp_path, monkeypatch):
    archive = _make_tar_gz(tmp_path / "landing.example.org-20270101.tar.gz", {
        "files/index.html": b"<h1>Hello Static</h1>",
        "files/style.css": b"body { color: black; }",
    })

    monkeypatch.setattr(site_restore, "_installed_php_fpm_versions", lambda: [])
    monkeypatch.setattr(site_restore, "_default_target_php", lambda inst: None)
    monkeypatch.setattr(site_restore, "_existing_domains", lambda: [])
    monkeypatch.setattr(site_restore, "_db_engine_available", lambda eng: False)

    preview = site_restore.inspect_archive(archive)
    assert preview["format_version"] == 0
    assert preview["has_manifest"] is False
    assert preview["site_type"] == "static"
    assert preview["php_blocked"] is False
    assert preview["has_database"] is False


# ---------------------------------------------------------------------------
# 2. Safe extraction & archive security tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad_path", [
    "files/../../etc/evil.txt",
    "/etc/passwd",
    "files/sub/../../../escape.php",
    "files/bad\\slash.txt",
])
def test_extract_rejects_path_traversal(tmp_path, bad_path):
    archive = _make_tar_gz(tmp_path / "evil.tar.gz", {bad_path: b"pwned"})
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(ValueError):
        site_restore.extract_site_files(archive, dest)


def test_validate_member_relpath_rejects_nul():
    with pytest.raises(ValueError):
        site_restore._validate_member_relpath("files/null\x00byte.txt", "files")


def test_extract_rejects_escaping_symlink(tmp_path):
    archive = _make_tar_gz(
        tmp_path / "symlink.tar.gz",
        {"files/index.html": b"ok"},
        symlinks={"files/leak": "/etc/shadow"},
    )
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(ValueError, match="symlink|escapes"):
        site_restore.extract_site_files(archive, dest)


def test_extract_allows_safe_internal_symlink(tmp_path):
    archive = _make_tar_gz(
        tmp_path / "goodlink.tar.gz",
        {"files/real.txt": b"hello"},
        symlinks={"files/alias.txt": "real.txt"},
    )
    dest = tmp_path / "dest"
    dest.mkdir()
    summary = site_restore.extract_site_files(archive, dest)
    assert summary["files"] == 1
    assert summary["symlinks"] == 1
    assert (dest / "alias.txt").is_symlink()
    assert (dest / "alias.txt").read_text() == "hello"


def test_extract_rejects_hardlink_and_fifo(tmp_path):
    arc_hl = _make_tar_gz(
        tmp_path / "hl.tar.gz",
        {"files/a.txt": b"a"},
        hardlinks={"files/b.txt": "files/a.txt"},
    )
    dest1 = tmp_path / "d1"
    dest1.mkdir()
    with pytest.raises(ValueError, match="Hard link"):
        site_restore.extract_site_files(arc_hl, dest1)

    arc_fifo = _make_tar_gz(tmp_path / "fifo.tar.gz", {"files/a.txt": b"a"}, fifo="files/pipe")
    dest2 = tmp_path / "d2"
    dest2.mkdir()
    with pytest.raises(ValueError, match="Device or FIFO"):
        site_restore.extract_site_files(arc_fifo, dest2)


def test_extract_enforces_byte_cap(tmp_path, monkeypatch):
    monkeypatch.setattr(site_restore, "MAX_EXTRACT_BYTES", 1024)
    archive = _make_tar_gz(tmp_path / "big.tar.gz", {"files/a.bin": b"x" * 2048})
    dest = tmp_path / "dest"
    dest.mkdir()
    with pytest.raises(ValueError, match="limit|size"):
        site_restore.extract_site_files(archive, dest)


# ---------------------------------------------------------------------------
# 3. Config rewriting (wp-config.php & Laravel .env) with special characters
# ---------------------------------------------------------------------------

def test_rewrite_wp_config_special_chars(tmp_path):
    wp = tmp_path / "wp-config.php"
    wp.write_text(
        "<?php\n"
        "define( 'DB_NAME', 'old_db' );\n"
        "define( 'DB_USER', 'old_user' );\n"
        "define( 'DB_PASSWORD', 'old_pass' );\n"
        "define( 'DB_HOST', '10.0.0.5' );\n",
        encoding="utf-8",
    )
    tricky_pw = "p$1\\'abc\$2"
    assert site_restore.rewrite_wp_config(wp, "new_db", "new_user", tricky_pw) is True
    out = wp.read_text(encoding="utf-8")
    assert "'DB_NAME', 'new_db'" in out
    assert "'DB_USER', 'new_user'" in out
    assert "'DB_HOST', 'localhost'" in out
    assert "p$1\\\\\\'abc\\\\$2" in out


def test_rewrite_laravel_env(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "APP_NAME=Demo\n"
        "APP_URL=https://old.example.com\n"
        "DB_HOST=192.168.1.5\n"
        "DB_DATABASE=old_app\n"
        "DB_USERNAME=old_u\n"
        "DB_PASSWORD=old_p\n",
        encoding="utf-8",
    )
    assert site_restore.rewrite_laravel_env(env, "new_app", "new_u", "s3cr$t#pw", new_domain="new.example.com", old_domain="old.example.com") is True
    out = env.read_text(encoding="utf-8")
    assert "DB_HOST=127.0.0.1" in out
    assert "DB_DATABASE=new_app" in out
    assert "DB_USERNAME=new_u" in out
    assert 'DB_PASSWORD="s3cr\\$t#pw"' in out
    assert "APP_URL=https://new.example.com" in out


# ---------------------------------------------------------------------------
# 4. Nginx vhost regeneration & rollback on nginx -t failure
# ---------------------------------------------------------------------------

def test_generate_nginx_vhost_ignores_uploaded_config():
    conf = site_restore.generate_nginx_vhost(
        domain="restored.example.com",
        aliases=["www.restored.example.com"],
        doc_root="/var/www/restored.example.com",
        site_type="wordpress",
        php_version="8.4",
        php_socket="/run/php/php8.4-fpm.sock",
    )
    assert "server_name restored.example.com www.restored.example.com;" in conf
    assert "root /var/www/restored.example.com;" in conf
    assert "unix:/run/php/php8.4-fpm.sock;" in conf
    assert "try_files $uri $uri/ /index.php?$query_string;" in conf


def test_execute_restore_rolls_back_on_nginx_test_failure(tmp_path, isolated_restore_dir, monkeypatch):
    upload = site_restore.init_upload("fail.tar.gz", 1024, "admin")
    uid = upload["upload_id"]
    arc_path = isolated_restore_dir / f"{uid}.tar.gz"
    _make_tar_gz(arc_path, {
        "manifest.json": json.dumps({
            "format_version": 2,
            "domain": "rollback.example.com",
            "site_type": "php",
            "php_version": "8.4",
            "db_engine": "mysql",
            "database": "olddb",
        }).encode(),
        "files/index.php": b"<?php echo 'hi'; ?>",
        "database/olddb.sql.gz": _sql_gz("CREATE TABLE t (id INT);"),
    })
    meta_path = isolated_restore_dir / f"{uid}.json"
    meta = json.loads(meta_path.read_text())
    meta["total_size"] = arc_path.stat().st_size
    meta["bytes_written"] = arc_path.stat().st_size
    meta_path.write_text(json.dumps(meta))

    monkeypatch.setattr(site_restore, "_installed_php_fpm_versions", lambda: ["8.4"])
    monkeypatch.setattr(site_restore, "_default_target_php", lambda inst: "8.4")
    monkeypatch.setattr(site_restore, "_existing_domains", lambda: [])
    monkeypatch.setattr(site_restore, "_db_engine_available", lambda eng: True)
    site_restore.complete_upload(uid)

    sites_avail = tmp_path / "nginx" / "sites-available"
    sites_enab = tmp_path / "nginx" / "sites-enabled"
    sites_avail.mkdir(parents=True)
    sites_enab.mkdir(parents=True)
    target_root = tmp_path / "www" / "rollback.example.com"

    fake_np = SimpleNamespace(style="debian", sites_available=str(sites_avail), sites_enabled=str(sites_enab))
    monkeypatch.setattr(logic, "ensure_nginx_dirs", lambda: fake_np)
    monkeypatch.setattr(logic, "ensure_php_fpm_socket", lambda v: f"/run/php/php{v}-fpm.sock")
    monkeypatch.setattr(site_restore, "validate_doc_root", lambda p: str(target_root))
    monkeypatch.setattr(site_restore.ownership, "apply_tree", lambda *a, **kw: None)

    dropped = []
    monkeypatch.setattr(
        site_restore,
        "_provision_database",
        lambda engine, domain: {"engine": engine, "database": "cp_rb_db", "user": "cp_rb_u", "password": "secret"},
    )
    monkeypatch.setattr(site_restore, "_import_database_dump", lambda *a, **kw: None)
    monkeypatch.setattr(site_restore, "_drop_database_and_user", lambda eng, db, usr: dropped.append((eng, db, usr)))

    def _fail_nginx():
        raise subprocess.CalledProcessError(1, ["nginx", "-t"], stderr="nginx: configuration file test failed")

    monkeypatch.setattr(logic, "nginx_reload_test", _fail_nginx)

    job = MagicMock(id="job-rollback-1")
    job.cancel_requested.return_value = False
    with pytest.raises(RuntimeError, match="Nginx configuration test failed"):
        site_restore.execute_restore(
            job,
            uid,
            domain="rollback.example.com",
            php_version="8.4",
            target_root=str(target_root),
            restore_database=True,
            user={"id": 1, "username": "admin", "role": "admin"},
        )

    assert not target_root.exists(), "Target root should be removed on rollback"
    assert not (sites_avail / "rollback.example.com").exists(), "Vhost should be removed on rollback"
    assert not (sites_enab / "rollback.example.com").exists(), "Symlink should be removed on rollback"
    assert dropped == [("mysql", "cp_rb_db", "cp_rb_u")], "Provisioned DB & user must be dropped on rollback"


# ---------------------------------------------------------------------------
# 5. API tests: admin-only, chunked upload (>100 MB test), show-once credentials
# ---------------------------------------------------------------------------

def _build_app(user_override: dict | None = None):
    app = FastAPI()
    app.include_router(site_routes.router, prefix="/api/web_manager")
    if user_override is not None:
        if user_override.get("role") == "admin":
            app.dependency_overrides[require_admin] = lambda: user_override
        app.dependency_overrides[require_module] = lambda: (lambda: user_override)
    return app


def test_restore_endpoints_require_admin(isolated_restore_dir, monkeypatch):
    import core.auth as auth_mod
    ApiError = auth_mod.ApiError
    app = _build_app(user_override=None)
    # Regular non-superadmin user must raise ApiError(FORBIDDEN, 403)
    monkeypatch.setattr(auth_mod, "_resolve_user", lambda _auth: {"id": 2, "username": "viewer", "role": "user"})
    with pytest.raises(ApiError) as exc_info:
        auth_mod.require_admin("Bearer dummy")
    assert exc_info.value.status_code == 403


def test_chunked_upload_over_100mb_and_credentials_once(tmp_path, isolated_restore_dir, monkeypatch):
    """Verify multi-chunk streaming upload works for >100 MB archives and credentials are shown once."""
    admin = {"id": 42, "username": "admin", "role": "admin"}
    app = _build_app(user_override=admin)
    client = TestClient(app)

    # (a) 105 MB chunked upload across 7 x 16 MB chunks
    total_large = 105 * 1024 * 1024
    chunk_sz = 16 * 1024 * 1024
    r_init = client.post("/api/web_manager/sites/restore/upload/init", json={
        "filename": "large-site.tar.gz",
        "total_size": total_large,
        "chunk_size": chunk_sz,
    })
    assert r_init.status_code == 200
    large_uid = r_init.json()["upload_id"]

    block = b"A" * chunk_sz
    offset = 0
    while offset < total_large:
        end = min(offset + chunk_sz, total_large)
        payload = block if (end - offset) == chunk_sz else b"A" * (end - offset)
        rc = client.put(
            f"/api/web_manager/sites/restore/upload/{large_uid}/chunk?offset={offset}",
            content=payload,
            headers={"Content-Type": "application/octet-stream"},
        )
        assert rc.status_code == 200, rc.text
        offset = end
    assert (isolated_restore_dir / f"{large_uid}.tar.gz").stat().st_size == total_large
    assert client.delete(f"/api/web_manager/sites/restore/upload/{large_uid}").status_code == 200
    assert not (isolated_restore_dir / f"{large_uid}.tar.gz").exists()

    # (b) Real tar.gz uploaded in 3 chunks -> complete -> preview
    real_arc = _make_tar_gz(tmp_path / "demo.tar.gz", {
        "manifest.json": json.dumps({"domain": "chunked.example.com", "files": 1}).encode(),
        "files/index.html": b"<h1>Chunked OK</h1>" * 200,
    })
    raw_bytes = real_arc.read_bytes()
    monkeypatch.setattr(site_restore, "_installed_php_fpm_versions", lambda: ["8.4"])
    monkeypatch.setattr(site_restore, "_default_target_php", lambda inst: "8.4")
    monkeypatch.setattr(site_restore, "_existing_domains", lambda: [])
    monkeypatch.setattr(site_restore, "_db_engine_available", lambda eng: True)

    r2 = client.post("/api/web_manager/sites/restore/upload/init", json={
        "filename": "demo.tar.gz",
        "total_size": len(raw_bytes),
        "chunk_size": 1024 * 1024,
    })
    assert r2.status_code == 200
    uid2 = r2.json()["upload_id"]
    step = max(1, len(raw_bytes) // 3)
    for pos in range(0, len(raw_bytes), step):
        rc = client.put(
            f"/api/web_manager/sites/restore/upload/{uid2}/chunk?offset={pos}",
            content=raw_bytes[pos:pos + step],
        )
        assert rc.status_code == 200
    r_comp = client.post(f"/api/web_manager/sites/restore/upload/{uid2}/complete")
    assert r_comp.status_code == 200
    assert r_comp.json()["preview"]["domain"] == "chunked.example.com"

    # (c) Show-once credentials endpoint
    sanitized = site_restore.separate_credentials("job-cred-1", admin, {
        "database": {"engine": "mysql", "name": "db1", "user": "u1", "password": "SuperSecretPassword!"},
    })
    assert sanitized["database"]["password"] != "SuperSecretPassword!"

    c1 = client.post("/api/web_manager/sites/restore/jobs/job-cred-1/credentials")
    assert c1.status_code == 200
    assert c1.headers.get("cache-control") == "no-store"
    assert c1.json()["available"] is True
    assert c1.json()["credentials"]["database_password"] == "SuperSecretPassword!"

    c2 = client.post("/api/web_manager/sites/restore/jobs/job-cred-1/credentials")
    assert c2.status_code == 200
    assert c2.json()["available"] is False

    site_restore.separate_credentials("job-cred-2", {"id": 99, "username": "other_admin"}, {
        "database": {"engine": "mysql", "name": "db2", "user": "u2", "password": "OtherSecret!"},
    })
    c3 = client.post("/api/web_manager/sites/restore/jobs/job-cred-2/credentials")
    assert c3.status_code == 403
