"""Unit tests for the password-login + auto-re-login integration.

No network access: every HTTP call is stubbed. Nothing here prints or
asserts on real credential values.
"""

from __future__ import annotations

import json
import sys
import unittest
from unittest.mock import patch

from webtop_monitor.client import AuthError, WebtopClient

BASE = "https://webtopserver.smartschool.co.il/server/api"
ORIGIN = "https://webtop.smartschool.co.il"


class FakeResponse:
    def __init__(self, status_code=200, body=None):
        self.status_code = status_code
        self._body = body or {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


def login_ok_response():
    return FakeResponse(200, {
        "status": True,
        "data": {"token": "T" * 64, "userId": 123,
                 "studentId": "s", "schoolId": 1},
    })


def data_ok_response():
    return FakeResponse(200, {"status": True, "data": []})


class PasswordLoginTests(unittest.TestCase):
    def setUp(self):
        self.calls = []

        def fake_post(url, json=None, timeout=None):
            self.calls.append({"url": url, "json": json})
            return self._responses.pop(0)

        self._responses = []
        with patch.object(WebtopClient, "__init__", lambda self: None):
            self.client = WebtopClient()
        self.client.base_url = BASE
        self.client.timeout = 30
        self.client.username = "user@example.com"
        self.client.password = "secret-value"
        self.client.session_ttl_seconds = 10800
        self.client._device_id = "a" * 40
        self.client._login_time = 0.0
        self.client._last_login_attempt = 0.0
        self.client._login_failures = 0
        import requests as _rq
        self.client.session = _rq.Session()
        self.client.session.post = fake_post

    def test_login_builds_correct_request(self):
        self._responses = [login_ok_response()]
        self.assertTrue(self.client._try_login())
        call = self.calls[0]
        self.assertEqual(
            call["url"], f"{BASE}/user/LoginByUserNameAndPassword")
        payload = call["json"]
        self.assertEqual(payload["UserName"], "user@example.com")
        self.assertEqual(payload["captcha"], "")          # empty captcha passes
        self.assertEqual(len(payload["UniqueId"]), 40)    # spoofed device id
        self.assertEqual(json.loads(payload["deviceDataJson"])["os"],
                         "Windows")
        self.assertIn("webToken",
                      [c.name for c in self.client.session.cookies])

    def test_401_triggers_auto_relogin_and_retry(self):
        # First data call 401s, login succeeds, retry returns 200.
        self._responses = [FakeResponse(401), login_ok_response(),
                           data_ok_response()]
        self.client._login_time = 1e9  # session considered fresh
        self.client.session.cookies.set("webToken", "stale",
                                        domain=".smartschool.co.il")
        result = self.client._post("user/GetMultipleUsersForUser", {})
        self.assertEqual(result, [])
        self.assertEqual(self.calls[0]["url"],
                         f"{BASE}/user/GetMultipleUsersForUser")
        self.assertEqual(self.calls[1]["url"],
                         f"{BASE}/user/LoginByUserNameAndPassword")
        self.assertEqual(self.calls[2]["url"],
                         f"{BASE}/user/GetMultipleUsersForUser")

    def test_backoff_blocks_immediate_second_login(self):
        import time as _time
        self.client._login_failures = 0
        self.client._last_login_attempt = _time.monotonic()
        self.assertFalse(self.client._try_login())   # throttled, no HTTP call
        self.assertEqual(self.calls, [])

    def test_no_credentials_401_raises_auth_error(self):
        self.client.username = ""
        self.client.password = ""
        self._responses = [FakeResponse(401)]
        with self.assertRaises(AuthError):
            self.client._post("user/GetMultipleUsersForUser", {})
        # No login attempt was made and no credentials exist.
        self.assertEqual(len(self.calls), 1)

    def test_ttl_expiry_forces_proactive_login(self):
        self._responses = [login_ok_response(), data_ok_response()]
        self.client._login_time = 1.0  # ancient => TTL exceeded
        self.client._post("user/GetMultipleUsersForUser", {})
        self.assertEqual(self.calls[0]["url"],
                         f"{BASE}/user/LoginByUserNameAndPassword")


if __name__ == "__main__":
    sys.exit(unittest.main())