"""Login audit rows carry the client IP; lockout replies explain the wait."""
from __future__ import annotations

import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

from core import user_model
from core.api import install_exception_handlers
from core.audit import query_audit
from modules.auth import router as auth_mod
from modules.auth.router import (
    _LOGIN_MAX_FAILURES,
    _client_ip,
    _reset_login_attempts,
    router,
)

_USER = "audit-ip-user"
_PW = "correct-horse-audit-1"


def _request(peer: str, headers: dict) -> Request:
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/auth/login",
        "client": (peer, 12345),
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
    }
    return Request(scope)


def _rows(action: str, target: str):
    return [r for r in query_audit(limit=500) if r.get("target") == target and r.get("action") == action]


class ClientIpTests(unittest.TestCase):
    def test_loopback_prefers_nginx_real_ip_over_spoofable_xff(self):
        req = _request(
            "127.0.0.1",
            {"X-Forwarded-For": "1.2.3.4, 198.51.100.7", "X-Real-IP": "198.51.100.7"},
        )
        self.assertEqual(_client_ip(req), "198.51.100.7")

    def test_loopback_falls_back_to_last_xff_hop(self):
        req = _request("127.0.0.1", {"X-Forwarded-For": "1.2.3.4, 198.51.100.9"})
        self.assertEqual(_client_ip(req), "198.51.100.9")

    def test_loopback_ignores_invalid_header_values(self):
        req = _request("::1", {"X-Real-IP": "not-an-ip", "X-Forwarded-For": "junk"})
        self.assertEqual(_client_ip(req), "::1")

    def test_non_loopback_peer_headers_are_not_trusted(self):
        req = _request("203.0.113.8", {"X-Real-IP": "1.1.1.1", "X-Forwarded-For": "1.1.1.1"})
        self.assertEqual(_client_ip(req), "203.0.113.8")


class LoginAuditAndLockoutTests(unittest.TestCase):
    def setUp(self):
        _reset_login_attempts()
        existing = user_model.get_user_by_username(_USER)
        if existing:
            user_model.delete_user(int(existing["id"]))
        user_model.create_user(_USER, _PW, "user", "[]", "[]")
        app = FastAPI()
        install_exception_handlers(app)
        app.include_router(router, prefix="/api/auth")
        self.client = TestClient(app)

    def tearDown(self):
        _reset_login_attempts()

    def _login(self, password: str, username: str = _USER):
        return self.client.post(
            "/api/auth/login", json={"username": username, "password": password}
        )

    def test_login_ok_and_fail_store_client_ip(self):
        bad = self._login("wrong-password")
        self.assertEqual(bad.status_code, 401, bad.text)
        good = self._login(_PW)
        self.assertEqual(good.status_code, 200, good.text)

        fails = _rows("auth.login.fail", _USER)
        oks = _rows("auth.login.ok", _USER)
        self.assertTrue(fails)
        self.assertTrue(oks)
        self.assertEqual(fails[0]["ip"], "testclient")
        self.assertEqual(oks[0]["ip"], "testclient")

    def test_lockout_returns_clear_message_with_remaining_minutes(self):
        for _ in range(_LOGIN_MAX_FAILURES):
            self.assertEqual(self._login("wrong-password").status_code, 401)
        # Even the correct password is refused while locked, with an explanation.
        locked = self._login(_PW)
        self.assertEqual(locked.status_code, 429, locked.text)
        err = locked.json()["error"]
        self.assertEqual(err["code"], "RATE_LIMITED")
        self.assertIn("temporarily locked", err["message"])
        self.assertIn("try again in about", err["message"])
        self.assertEqual(err["details"]["reason"], "account_locked")
        minutes = err["details"]["retry_after_minutes"]
        self.assertGreaterEqual(minutes, 1)
        self.assertLessEqual(minutes, 15)
        self.assertIn(f"{minutes} minute", err["message"])

        locked_rows = _rows("auth.login.locked", _USER)
        self.assertTrue(locked_rows)
        self.assertEqual(locked_rows[0]["ip"], "testclient")

    def test_lockout_remaining_time_shrinks_with_age(self):

        for _ in range(_LOGIN_MAX_FAILURES):
            self._login("wrong-password")
        key = auth_mod._user_attempt_key(_USER)
        with auth_mod._login_lock:
            auth_mod._login_failures[key] = [s - 10 * 60 for s in auth_mod._login_failures[key]]
        locked = self._login("wrong-password")
        self.assertEqual(locked.status_code, 429, locked.text)
        self.assertEqual(locked.json()["error"]["details"]["retry_after_minutes"], 5)
        self.assertIn("about 5 minutes", locked.json()["error"]["message"])


if __name__ == "__main__":
    unittest.main()
