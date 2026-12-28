"""``?force=true`` on the panel update check bypasses the 1-hour cache."""
from __future__ import annotations

import time

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import panel_update
from modules.platform.router import router as platform_router


def _reset_cache():
    panel_update._CACHE.clear()
    panel_update._CACHE_AT = 0.0


def _stub(monkeypatch, versions):
    calls = {"n": 0}

    def fake_remote():
        v = versions[min(calls["n"], len(versions) - 1)]
        calls["n"] += 1
        return v, None, None

    monkeypatch.setattr(panel_update, "_fetch_remote_version", fake_remote)
    monkeypatch.setattr(panel_update, "_fetch_release_by_tag", lambda v: None)
    monkeypatch.setattr(panel_update, "_http_get_json", lambda *a, **k: {})
    monkeypatch.setattr(panel_update, "read_local_version", lambda: "1.1.22")
    return calls


def _client():
    app = FastAPI()
    app.include_router(platform_router, prefix="/api/platform")
    return TestClient(app)


def test_force_bypasses_cache_but_plain_check_uses_it(monkeypatch):
    _reset_cache()
    calls = _stub(monkeypatch, ["1.1.22", "1.1.23"])
    client = _client()

    first = client.get("/api/platform/panel-update/check").json()["data"]
    assert first["remote_version"] == "1.1.22"
    cached = client.get("/api/platform/panel-update/check").json()["data"]
    assert cached["remote_version"] == "1.1.22"
    assert calls["n"] == 1

    # Age the cache past the tiny anti-spam window but well inside the hour.
    panel_update._CACHE_AT = time.time() - 60
    forced = client.get("/api/platform/panel-update/check?force=true").json()["data"]
    assert forced["remote_version"] == "1.1.23"
    assert forced["update_available"] is True
    assert calls["n"] == 2
    _reset_cache()


def test_force_within_antispam_window_reuses_last_result(monkeypatch):
    _reset_cache()
    calls = _stub(monkeypatch, ["1.1.22", "1.1.23"])
    client = _client()
    client.get("/api/platform/panel-update/check")
    again = client.get("/api/platform/panel-update/check?force=true").json()["data"]
    assert again["remote_version"] == "1.1.22"
    assert calls["n"] == 1
    _reset_cache()
