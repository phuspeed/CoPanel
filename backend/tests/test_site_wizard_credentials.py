import asyncio
import json
import secrets

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import auth
from core.api import install_exception_handlers
from core.jobs import jobs
from core.user_model import get_db_connection
from modules.platform import router as platform
from modules.site_wizard import credentials
from modules.site_wizard import router as wizard


@pytest.fixture
def env(monkeypatch):
    users = {
        "alice": {"id": 11, "username": "alice", "role": "user", "permitted_modules": ["site_wizard"]},
        "bob": {"id": 12, "username": "bob", "role": "user", "permitted_modules": ["site_wizard"]},
        "root": {"id": 1, "username": "root", "role": "superadmin"},
    }
    monkeypatch.setattr(auth, "_AUTH_DISABLED", False)
    monkeypatch.setattr(
        auth,
        "_resolve_user",
        lambda authorization=None, access_token=None, token=None: _user(users, authorization),
    )
    submitted = []
    original = jobs.submit

    def submit(**kwargs):
        job = original(**kwargs)
        submitted.append((job, kwargs["handler"]))
        return job

    monkeypatch.setattr(jobs, "submit", submit)
    monkeypatch.setattr(wizard.jobs, "find_active", lambda **kw: None)

    values = {"db": secrets.token_urlsafe(18), "wp": secrets.token_urlsafe(18)}

    async def fake_run(job, req):
        result = {"template_id": req.template_id, "database": None, "deployment": {}, "summary": "ok"}
        if req.create_database:
            result["database"] = {"name": "db", "user": "dbuser", "password": values["db"]}
        if req.template_id == "wordpress":
            result["deployment"] = {"admin_user": "admin", "admin_password": values["wp"]}
        return result

    monkeypatch.setattr(wizard, "run_wizard", fake_run)
    app = FastAPI()
    install_exception_handlers(app)
    app.include_router(wizard.router, prefix="/api/site_wizard")
    app.include_router(platform.router, prefix="/api/platform")
    client = TestClient(app)

    def run(template="wordpress", create_database=True):
        res = client.post(
            "/api/site_wizard/run",
            json={"domain": "cred-" + secrets.token_hex(4) + ".example.com", "template_id": template,
                  "create_database": create_database, "issue_ssl": False},
            headers=h("alice"),
        )
        assert res.status_code == 200, res.text
        job, handler = submitted[-1]
        request = None
        async def execute():
            await jobs._run(job, handler, (), {})
        # Resolve the submitted arguments from the recorded submission below.
        request = captured[-1]
        asyncio.run(jobs._run(job, handler, (request,), {}))
        return job

    captured = []
    inner = jobs.submit

    def capture(**kwargs):
        captured.append(kwargs["args"][0])
        return inner(**kwargs)

    monkeypatch.setattr(jobs, "submit", capture)
    yield client, run, values
    for job, _ in submitted:
        credentials_entry = credentials._entries.pop(job.id, None)
        if credentials_entry and credentials_entry.timer:
            credentials_entry.timer.cancel()


def _user(users, authorization):
    from core.api import ApiError

    name = (authorization or "").replace("Bearer ", "")
    if name not in users:
        raise ApiError("UNAUTHORIZED", "Authentication required.", http_status=401)
    return users[name]


def h(name):
    return {"Authorization": "Bearer " + name}


@pytest.mark.parametrize(
    "template,create_database",
    [("wordpress", True), ("laravel", True), ("static", True), ("node_proxy", True), ("static", False), ("node_proxy", False)],
)
def test_credentials_shown_once_and_history_redacted(env, template, create_database):
    client, run, values = env
    job = run(template, create_database)
    assert job.status == "success", job.error

    conn = get_db_connection()
    try:
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job.id,)).fetchone()
        stored = json.dumps(dict(row), default=str)
    finally:
        conn.close()
    listing = client.get("/api/platform/jobs", headers=h("alice")).text
    detail = client.get("/api/platform/jobs/" + job.id, headers=h("alice")).text
    for value in values.values():
        leaked = value in stored or value in listing or value in detail or value in json.dumps(job.to_dict(include_logs=True))
        assert not leaked

    url = "/api/site_wizard/jobs/" + job.id + "/credentials"
    assert client.get(url, headers=h("alice")).status_code == 405
    for other in ("bob", "root"):
        assert client.post(url, headers=h(other)).status_code == 404
    assert client.post(url).status_code == 401

    first = client.post(url, headers=h("alice"))
    assert first.status_code == 200
    assert first.headers["cache-control"] == "no-store"
    data = first.json()["data"]
    if create_database:
        assert data["available"] is True
        assert data["credentials"]["database_password"] == values["db"]
    else:
        assert data["available"] is False
    if template == "wordpress":
        assert data["credentials"]["wordpress_password"] == values["wp"]
    else:
        assert "wordpress_password" not in data["credentials"]

    second = client.post(url, headers=h("alice")).json()["data"]
    assert second == {"available": False, "credentials": {}}
    assert job.id not in credentials._entries


def test_credentials_expire(env, monkeypatch):
    client, run, _ = env
    job = run()
    credentials._entries[job.id].deadline = 0
    data = client.post("/api/site_wizard/jobs/" + job.id + "/credentials", headers=h("alice")).json()["data"]
    assert data == {"available": False, "credentials": {}}
    assert job.id not in credentials._entries


def test_recreated_username_cannot_claim():
    job_id = "test-recreated-" + secrets.token_hex(4)
    credentials.separate(job_id, {"id": 11, "username": "alice"}, {"database": {"password": secrets.token_hex(8)}})
    with pytest.raises(credentials.NotOwner):
        credentials.claim(job_id, {"id": 99, "username": "alice"})
    assert credentials.claim(job_id, {"id": 11, "username": "alice"})
