"""Only administrators may delete Let's Encrypt certificates unused by active Nginx."""
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import auth
from modules.ssl_manager import logic, orphans
from modules.ssl_manager import router as ssl_router
from tests.test_ssl_vhost_domains import env  # noqa: F401


@pytest.fixture
def cleanup(env, tmp_path, monkeypatch):
    nginx = tmp_path / "nginx"
    for name in ("sites-enabled", "sites-available", "conf.d", "snippets"):
        (nginx / name).mkdir(parents=True)
    (nginx / "nginx.conf").write_text(
        f"http {{\n include {nginx}/conf.d/*.conf;\n include {nginx}/sites-enabled/*;\n}}\n"
    )
    monkeypatch.setattr(orphans, "NGINX_ROOT", nginx)
    # Existing cases exercise the file-scan fallback unless a test enables nginx -T.
    monkeypatch.setattr(orphans, "_nginx_binary", lambda: None)
    previous_path = logic.Path

    def mapped(*args):
        if len(args) == 1 and str(args[0]) == "/etc/nginx/sites-available":
            return nginx / "sites-available"
        if len(args) == 1 and str(args[0]) == "/etc/nginx/ssl":
            return nginx / "ssl"
        return previous_path(*args)

    monkeypatch.setattr(logic, "Path", mapped)

    for name in ("active.example.com", "old.example.com", "www.active.example.com"):
        env.write_cert(name, [name])

    active = nginx / "sites-available" / "active.example.com.conf"
    active.write_text(
        f"server {{\n listen 443 ssl;\n ssl_certificate {env.live}/active.example.com/fullchain.pem;\n"
        f" ssl_certificate_key {env.live}/active.example.com/privkey.pem;\n"
        f" server_name active.example.com;\n}}\n"
    )
    (nginx / "sites-enabled" / "custom-name").symlink_to(active)
    (nginx / "sites-available" / "old.example.com.conf").write_text(
        f"server {{ ssl_certificate {env.live}/old.example.com/fullchain.pem; server_name old.example.com; }}\n"
    )

    original = logic._certbot

    def certbot(args, timeout=180):
        result = original(args, timeout=timeout)
        if args[0] == "delete":
            shutil.rmtree(env.live / args[2])
        return result

    monkeypatch.setattr(logic, "_certbot", certbot)

    users = {
        "admin": {"id": 1, "username": "admin", "role": "superadmin"},
        "user": {"id": 2, "username": "user", "role": "user", "permitted_modules": ["ssl_manager"]},
    }

    def resolve(authorization=None, **kwargs):
        from core.api import ApiError
        token = (authorization or "").replace("Bearer ", "")
        if token not in users:
            raise ApiError("UNAUTHORIZED", "Authentication required.", http_status=401)
        return users[token]

    monkeypatch.setattr(auth, "_resolve_user", resolve)
    app = FastAPI()
    app.include_router(ssl_router.router, prefix="/api/ssl_manager")
    client = TestClient(app)
    return SimpleNamespace(
        nginx=nginx, env=env, client=client, admin={"Authorization": "Bearer admin"},
        user={"Authorization": "Bearer user"},
    )


def orphan_names(cleanup, headers=None):
    response = cleanup.client.get("/api/ssl_manager/certificates", headers=headers or cleanup.admin)
    assert response.status_code == 200, response.text
    return {
        item["name"]
        for row in response.json()["data"]
        for item in row.get("orphan_certificates", [])
    }


def test_detects_orphans_ignoring_disabled_sites_and_following_enabled_symlinks(cleanup):
    assert orphan_names(cleanup) == {"old.example.com", "www.active.example.com"}
    rows = cleanup.client.get("/api/ssl_manager/certificates", headers=cleanup.admin).json()["data"]
    active = next(row for row in rows if row["domain"] == "active.example.com")
    assert not active.get("orphan")
    assert active["orphan_certificates"] == []
    alias = next(row for row in rows if row["domain"] == "www.active.example.com")
    assert alias["lineage"] == "www.active.example.com"
    assert alias["orphan"] is True
    assert alias["orphan_certificates"][0]["name"] == "www.active.example.com"
    assert alias["orphan_certificates"][0]["is_primary"] is True
    old = next(row for row in rows if row["domain"] == "old.example.com")
    assert old["orphan"] is True

    user_rows = cleanup.client.get("/api/ssl_manager/certificates", headers=cleanup.user).json()["data"]
    assert all(row["can_delete"] is False for row in user_rows)


@pytest.mark.parametrize("kind", ["conf.d", "nested", "main", "archive", "key", "indirect", "dynamic"])
def test_references_from_all_active_nginx_locations_prevent_deletion(cleanup, kind):
    c = cleanup
    cert = str(c.env.live / "old.example.com" / "fullchain.pem")
    if kind == "conf.d":
        (c.nginx / "conf.d" / "other.conf").write_text(f'server {{ ssl_certificate "{cert}"; }}')
    elif kind == "nested":
        (c.nginx / "conf.d" / "other.conf").write_text("server { include snippets/ssl.conf; }")
        (c.nginx / "snippets" / "ssl.conf").write_text(f"ssl_certificate '{cert}'; # active\n")
    elif kind == "main":
        with (c.nginx / "nginx.conf").open("a") as f:
            f.write(f"stream {{ server {{ ssl_certificate {cert}; }} }}\n")
    elif kind == "archive":
        archive = c.env.live.parent / "archive" / "old.example.com" / "fullchain1.pem"
        (c.nginx / "conf.d" / "other.conf").write_text(f"server {{ ssl_certificate {archive}; }}")
    elif kind == "key":
        key = c.env.live / "old.example.com" / "privkey.pem"
        (c.nginx / "conf.d" / "other.conf").write_text(f"server {{ ssl_certificate_key {key}; }}")
    elif kind == "indirect":
        link = c.nginx / "linked.pem"
        link.symlink_to(cert)
        (c.nginx / "conf.d" / "other.conf").write_text("server { ssl_certificate linked.pem; }")
    elif kind == "dynamic":
        (c.nginx / "conf.d" / "other.conf").write_text(
            f"server {{ ssl_certificate {c.env.live}/${{host}}/fullchain.pem; }}"
        )
    assert "old.example.com" not in orphan_names(c)
    response = c.client.delete("/api/ssl_manager/certificates/old.example.com", headers=c.admin)
    assert response.status_code == 409, response.text
    assert c.env.calls == []
    assert (c.env.live / "old.example.com").exists()


def test_delete_rechecks_after_listing_and_refuses_newly_used_certificate(cleanup):
    c = cleanup
    assert "old.example.com" in orphan_names(c)
    (c.nginx / "sites-enabled" / "old").symlink_to(c.nginx / "sites-available" / "old.example.com.conf")
    response = c.client.delete("/api/ssl_manager/certificates/old.example.com", headers=c.admin)
    assert response.status_code == 409
    assert c.env.calls == []

    response = c.client.delete("/api/ssl_manager/certificates/active.example.com", headers=c.admin)
    assert response.status_code == 409
    assert c.env.calls == []


def test_admin_deletes_orphan_and_comments_do_not_count(cleanup):
    c = cleanup
    cert = c.env.live / "old.example.com" / "fullchain.pem"
    (c.nginx / "conf.d" / "comment.conf").write_text(f"server {{\n # ssl_certificate {cert};\n}}\n")
    response = c.client.delete("/api/ssl_manager/certificates/old.example.com", headers=c.admin)
    assert response.status_code == 200, response.text
    assert c.env.calls == [["delete", "--cert-name", "old.example.com", "--non-interactive"]]
    assert not (c.env.live / "old.example.com").exists()
    assert (c.env.live / "active.example.com").exists()
    assert orphan_names(c) == {"www.active.example.com"}


def test_delete_requires_admin(cleanup):
    c = cleanup
    url = "/api/ssl_manager/certificates/old.example.com"
    assert c.client.delete(url, headers=c.user).status_code == 403
    assert c.client.delete(url).status_code == 401
    assert c.env.calls == []


@pytest.mark.parametrize("name", ["..", "../old.example.com", "--help", "old.example.com;id", "old.example.com\n", "", "a/b", ".hidden"])
def test_invalid_names_are_rejected(cleanup, name):
    with pytest.raises(orphans.CertificateDeleteError) as exc:
        orphans.delete_orphan_certificate(name)
    assert exc.value.status_code == 400
    assert cleanup.env.calls == []


@pytest.mark.parametrize("failure", ["missing-main", "broken-link", "broken-include", "unreadable"])
def test_incomplete_nginx_scan_fails_closed(cleanup, monkeypatch, failure):
    c = cleanup
    if failure == "missing-main":
        (c.nginx / "nginx.conf").unlink()
    elif failure == "broken-link":
        (c.nginx / "sites-enabled" / "broken").symlink_to(c.nginx / "missing.conf")
    elif failure == "broken-include":
        (c.nginx / "conf.d" / "bad.conf").write_text("include snippets/missing.conf;")
    else:
        from pathlib import Path
        original = Path.read_text

        def read_text(self, *args, **kwargs):
            if self == c.nginx / "nginx.conf":
                raise PermissionError("permission denied")
            return original(self, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)

    listing = c.client.get("/api/ssl_manager/certificates", headers=c.admin)
    assert listing.status_code == 200
    assert listing.json().get("warning")
    assert orphan_names(c) == set()
    response = c.client.delete("/api/ssl_manager/certificates/old.example.com", headers=c.admin)
    assert response.status_code == 409
    assert c.env.calls == []


def test_certbot_delete_failure_is_reported(cleanup, monkeypatch):
    monkeypatch.setattr(
        logic, "_certbot",
        lambda args, timeout=180: subprocess.CompletedProcess(args, 1, "", "deletion failed"),
    )
    response = cleanup.client.delete("/api/ssl_manager/certificates/old.example.com", headers=cleanup.admin)
    assert response.status_code == 400
    assert "deletion failed" in response.text
    assert (cleanup.env.live / "old.example.com").exists()


def test_missing_certificate_cannot_be_deleted(cleanup):
    response = cleanup.client.delete("/api/ssl_manager/certificates/missing.example.com", headers=cleanup.admin)
    assert response.status_code == 404
    assert cleanup.env.calls == []
