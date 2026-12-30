import base64
from contextlib import contextmanager

import pytest

# Use a synchronous transport with TestClient to simulate a proxy/WAF in front of the panel.
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from modules.auth.router import get_current_user
from modules.file_manager import router as fm

ADMIN = {"id": 1, "username": "admin", "role": "superadmin"}
NAMES = ["wp-config.php", ".env", ".env.local", "wp-load.php", ".htaccess", "xmlrpc.php", "config.inc.php", "tiếng-việt.txt"]
PHP = "<?php\ndefine('DB_NAME', 'demo');\necho $_GET['x'] ?? 'xin chào';\n"


@contextmanager
def make_client(user):
    inner = FastAPI()
    inner.include_router(fm.router, prefix="/api/file_manager")
    inner.dependency_overrides[get_current_user] = lambda: user

    async def proxy(scope, receive, send):
        if scope["type"] == "http":
            from urllib.parse import unquote
            url = unquote(scope["path"] + "?" + scope["query_string"].decode())
            if "wp-config" in url or ".env" in url:
                await HTMLResponse("<!DOCTYPE html><html><body>Blocked</body></html>", status_code=403)(scope, receive, send)
                return
        await inner(scope, receive, send)

    with TestClient(proxy) as client:
        yield client


def test_old_urls_reproduce_waf_block(tmp_path):
    f = tmp_path / "wp-config.php"
    f.write_text(PHP, encoding="utf-8")
    with make_client(ADMIN) as client:
        for action in ("read", "download"):
            res = client.get("/api/file_manager/" + action, params={"path": str(f)})
            assert res.status_code == 403
            assert res.text.startswith("<!DOCTYPE")


@pytest.mark.parametrize("name", NAMES)
def test_file_operations_use_body_and_remain_compatible(tmp_path, name):
    folder = tmp_path / "site"
    folder.mkdir()
    f = folder / name
    f.write_text(PHP, encoding="utf-8")
    with make_client(ADMIN) as client:
        base = "/api/file_manager/"
        res = client.post(base + "read", json={"path": str(f)})
        assert res.status_code == 200, res.text
        assert res.json()["content"] == PHP

        res = client.post(base + "download", json={"path": str(f)})
        assert res.status_code == 200
        assert res.content == PHP.encode("utf-8")
        assert "attachment" in res.headers["content-disposition"]

        changed = PHP + "// saved\n"
        res = client.post(base + "write", json={"path": str(f), "content_b64": base64.b64encode(changed.encode()).decode()})
        assert res.status_code == 200, res.text
        assert f.read_text(encoding="utf-8") == changed

        sensitive = tmp_path / ("wp-config-.env-" + name)
        sensitive.mkdir()
        (sensitive / ".env").write_text("A=1")
        res = client.post(base + "list", json={"path": str(sensitive), "must_exist": True})
        assert res.status_code == 200, res.text
        assert [x["name"] for x in res.json()["files"]] == [".env"]

        res = client.post(base + "search", json={"path": str(sensitive), "q": ".env"})
        assert res.status_code == 200, res.text
        assert len(res.json()["results"]) == 1

        res = client.post(
            base + "upload",
            params={"on_conflict": "overwrite"},
            data={"path": str(sensitive), "relative_path": "sub/wp-config.php"},
            files={"file": ("wp-config.php", PHP.encode("utf-8"))},
        )
        assert res.status_code == 200, res.text
        assert (sensitive / "sub" / "wp-config.php").read_text(encoding="utf-8") == PHP


def test_legacy_endpoints_still_work(tmp_path):
    f = tmp_path / "wp-load.php"
    f.write_text(PHP, encoding="utf-8")
    with make_client(ADMIN) as client:
        base = "/api/file_manager/"
        assert client.get(base + "list", params={"path": str(tmp_path)}).status_code == 200
        assert client.get(base + "read", params={"path": str(f)}).json()["content"] == PHP
        assert client.get(base + "download", params={"path": str(f)}).content == PHP.encode()
        assert client.get(base + "search", params={"path": str(tmp_path), "q": "wp-load"}).status_code == 200
        res = client.post(base + "write", json={"path": str(f), "content": "legacy"})
        assert res.status_code == 200 and f.read_text() == "legacy"
        res = client.post(base + "upload", params={"path": str(tmp_path)}, files={"file": ("new.txt", b"new")})
        assert res.status_code == 200 and (tmp_path / "new.txt").read_bytes() == b"new"


def test_invalid_writes_do_not_erase_file(tmp_path):
    f = tmp_path / "wp-config.php"
    f.write_text("keep")
    with make_client(ADMIN) as client:
        for body in ({"path": str(f)}, {"path": str(f), "content_b64": "%%%"}, {"path": str(f), "content_b64": "/w=="}):
            assert client.post("/api/file_manager/write", json=body).status_code in (400, 422)
            assert f.read_text() == "keep"
        res = client.post("/api/file_manager/write", json={"path": str(f), "content_b64": ""})
        assert res.status_code == 200 and f.read_text() == ""


@pytest.mark.parametrize("action", ["read", "download", "list", "search"])
def test_post_variants_enforce_sandbox(tmp_path, action):
    home = tmp_path / "home"
    home.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    user = {"id": 2, "username": "alice", "role": "user", "permitted_folders": [str(home)], "permitted_modules": ["file_manager"]}
    with make_client(user) as client:
        res = client.post("/api/file_manager/" + action, json={"path": str(outside)})
        assert res.status_code == 403
