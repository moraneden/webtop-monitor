"""Thin HTTP client for the Webtop (smartschool) parent API.

All endpoints are POST, return JSON shaped like::

    {"status": true, "data": ..., "errorDescription": null}

The session is authenticated with cookies copied from a logged-in browser
(Webtop login is behind reCAPTCHA, so programmatic username/password login is
not supported here).
"""

from __future__ import annotations

import base64
import json
import logging
import secrets
import time
from pathlib import Path
from urllib.parse import urlparse

import requests
from Crypto.Cipher import AES
from Crypto.Util.Padding import pad

from .models import Account, Child

log = logging.getLogger("webtop.client")

# Cookies are scoped to the parent domain so they're sent to every
# *.smartschool.co.il host and so Set-Cookie updates (from ChangeUser) replace
# them in the jar instead of duplicating.
_COOKIE_DOMAIN = ".smartschool.co.il"

# AES key/iv the Webtop web app uses for the login "Data" blob (recovered
# from the shipped main.*.js: encryptStringToServer). Data = AES-CBC(
# smartKey, iv) over JSON.stringify(username + str(loginCounter)); a fresh
# login has loginCounter=0.
_LOGIN_KEY = b"01234567890000000150778345678901"
_LOGIN_IV = b"6543210987654321"


def _login_data(username: str) -> str:
    """Build the obfuscated Data field the login endpoint expects."""
    plaintext = json.dumps(f"{username}0").encode("utf-8")
    cipher = AES.new(_LOGIN_KEY, AES.MODE_CBC, _LOGIN_IV)
    return base64.b64encode(cipher.encrypt(pad(plaintext, AES.block_size))).decode()

# Spoofed device fingerprint sent with LoginByUserNameAndPassword (mirrors
# what the Webtop web client sends; shape taken from webtop-bot).
DEVICE_JSON = (
    '{"isMobile":false,"isTablet":false,"isDesktop":true,'
    '"getDeviceType":"Desktop","os":"Windows","osVersion":"10",'
    '"browser":"Chrome","browserVersion":"147.0.0.0",'
    '"browserMajorVersion":147,"screen_resolution":"1920 x 1080",'
    '"cookies":true,"userAgent":"Mozilla/5.0 (Windows NT 10.0; Win64; x64) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36"}'
)


def _device_id() -> str:
    """Stable random 40-hex device identifier, persisted per install."""
    file = Path(__file__).with_name(".device_id")
    try:
        value = file.read_text(encoding="ascii").strip()
        if len(value) == 40 and all(c in "0123456789abcdef" for c in value):
            return value
    except OSError:
        pass
    value = secrets.token_hex(20)
    try:
        file.write_text(value, encoding="ascii")
    except OSError:
        log.warning("Could not persist device id; using a temporary value")
    return value


# Re-login throttling: never hammer the login endpoint when credentials are
# rejected or the server is down.
_LOGIN_MIN_INTERVAL = 30        # s between login attempts (base backoff)
_LOGIN_MAX_BACKOFF = 5 * 60     # s cap after consecutive failures


class WebtopError(RuntimeError):
    """Raised when the API returns a non-OK payload."""


class AuthError(WebtopError):
    """Raised when the session cookie looks expired / unauthorized."""


class WebtopClient:
    def __init__(self, base_url: str, web_origin: str, cookie: str = "",
                 timeout: int = 30, username: str = "", password: str = "",
                 session_ttl_seconds: int = 3 * 3600):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.username = username
        self.password = password
        self.session_ttl_seconds = session_ttl_seconds
        self._device_id = _device_id()
        self._login_time = 0.0           # monotonic time of last successful login
        self._last_login_attempt = 0.0    # throttles login attempts
        self._login_failures = 0
        self.session = requests.Session()
        self.session.headers.update(
            {
                "accept": "application/json, text/plain, */*",
                "content-type": "application/json",
                "language": "he",
                "origin": web_origin,
                "referer": web_origin + "/",
                "user-agent": (
                    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/148.0.0.0 Safari/537.36"
                ),
            }
        )
        # IMPORTANT: load the cookie into the jar (not as a static header).
        # ChangeUser switches the active kid via a Set-Cookie response; a fixed
        # cookie header would shadow the jar and the switch would never stick.
        self._load_cookies(cookie)

    def _load_cookies(self, cookie_header: str) -> None:
        count = 0
        for part in cookie_header.split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            name, _, value = part.partition("=")
            self.session.cookies.set(
                name.strip(), value.strip(), domain=_COOKIE_DOMAIN, path="/"
            )
            count += 1
        log.debug("Loaded %d cookie(s) into the session jar.", count)

    # --- password login (replaces manual browser-cookie refresh) ---

    @property
    def can_login(self) -> bool:
        return bool(self.username and self.password)

    def _login_backoff(self) -> float:
        """Minimum seconds between login attempts (exponential, capped)."""
        backoff = _LOGIN_MIN_INTERVAL * (2 ** min(self._login_failures, 4))
        return min(backoff, _LOGIN_MAX_BACKOFF)

    def _try_login(self) -> bool:
        """Attempt a username/password login; True on success. Throttled;
        never logs credentials or token values."""
        if not self.can_login:
            return False
        now = time.monotonic()
        if now - self._last_login_attempt < self._login_backoff():
            log.debug("Skipping login attempt (backoff %.0fs).",
                      self._login_backoff())
            return False
        self._last_login_attempt = now
        url = f"{self.base_url}/user/LoginByUserNameAndPassword"
        payload = {
            "UserName": self.username,
            "Password": self.password,
            "Data": _login_data(self.username),
            "RememberMe": True,
            "BiometricLogin": "",     # must be a JSON string, not a bool
            "UniqueId": self._device_id,
            "captcha": "",           # captcha is only enforced conditionally
            "deviceDataJson": DEVICE_JSON,
        }
        try:
            resp = self.session.post(url, json=payload, timeout=self.timeout)
        except requests.RequestException as exc:
            self._login_failures += 1
            log.warning("Webtop login request failed: %s", exc)
            return False
        if resp.status_code != 200:
            self._login_failures += 1
            log.warning("Webtop login rejected (HTTP %d), next backoff %.0fs.",
                        resp.status_code, self._login_backoff())
            return False
        try:
            body = resp.json()
        except ValueError:
            self._login_failures += 1
            log.warning("Webtop login returned non-JSON (HTTP %d).",
                        resp.status_code)
            return False
        if not body.get("status", False):
            self._login_failures += 1
            log.warning("Webtop login failed: %s",
                        body.get("errorDescription") or "unknown error")
            return False
        token = (body.get("data") or {}).get("token", "")
        if not token:
            self._login_failures += 1
            log.warning("Webtop login succeeded but returned no token.")
            return False
        self.session.cookies.set("webToken", token,
                                 domain=_COOKIE_DOMAIN, path="/")
        self._login_time = time.monotonic()
        self._login_failures = 0
        log.info("Logged in to Webtop with username/password (userId=%s).",
                  (body.get("data") or {}).get("userId"))
        return True

    def _ensure_session(self) -> None:
        """Proactively (re)login when the webToken cookie is missing or stale."""
        if not self.can_login:
            return
        has_token = any(c.name == "webToken" for c in self.session.cookies)
        age = time.monotonic() - self._login_time if self._login_time else None
        if not has_token or (age is not None
                             and age > self.session_ttl_seconds):
            log.info("Session %s; logging in.",
                      "missing" if not has_token
                      else f"aged {age / 60:.0f} min (TTL exceeded)")
            self._try_login()

    def _post(self, path: str, payload: dict, _retried: bool = False) -> object:
        self._ensure_session()
        url = f"{self.base_url}/{path.lstrip('/')}"
        resp = self.session.post(url, json=payload, timeout=self.timeout)
        if resp.status_code in (401, 403):
            # With credentials, auto re-login once and retry; otherwise the
            # caller must refresh the browser cookie manually.
            if not _retried and self._try_login():
                return self._post(path, payload, _retried=True)
            raise AuthError(
                f"{path} returned HTTP {resp.status_code}. "
                "Your session cookie is probably expired - refresh it."
            )
        resp.raise_for_status()
        try:
            body = resp.json()
        except ValueError as exc:  # not JSON -> almost always an auth redirect
            raise AuthError(
                f"{path} did not return JSON. The session cookie is likely "
                "expired or invalid."
            ) from exc
        if not body.get("status", False):
            raise WebtopError(
                f"{path} failed: {body.get('errorDescription') or body}"
            )
        return body.get("data")

    # --- account / child discovery ---

    def get_accounts(self) -> list[Account]:
        data = self._post("user/GetMultipleUsersForUser", {}) or []
        return [
            Account(
                student_id=item["studentId"],
                school_name=item.get("school_name", ""),
                login=item.get("studentLogin", ""),
                institution_code=int(item.get("institutionCode", 0)),
            )
            for item in data
        ]

    def change_user(self, student_id: str) -> dict:
        """Switch the active session to one of the accounts."""
        data = self._post(
            "user/ChangeUser",
            {"StudentId": student_id, "institutionCode": None, "userType": None},
        ) or {}
        log.debug(
            "ChangeUser -> school=%r institution=%s",
            data.get("schoolName"), data.get("institutionCode"),
        )
        return data

    def init_dashboard(self, account: Account) -> tuple[list[Child], dict]:
        """Return the children visible under the currently active account
        plus the dashboard permission flags."""
        data = self._post("dashboard/InitDashboard", {}) or {}
        children = [
            Child(
                id=c["id"],
                first_name=c.get("firstName", ""),
                last_name=c.get("lastName", ""),
                class_code=int(c.get("classCode", 0)),
                class_num=int(c.get("classNum", 0)),
                institution_code=account.institution_code,
                school_name=account.school_name,
            )
            for c in data.get("childrens", [])
        ]
        flags = {k: v for k, v in data.items() if k.startswith("allow")}
        log.debug(
            "InitDashboard for %r -> %d child(ren): %s",
            account.school_name,
            len(children),
            ", ".join(f"{c.full_name}(class {c.class_code})" for c in children),
        )
        return children, flags

    # --- event sources ---

    def get_menu_counters(self) -> dict:
        return self._post("Menu/GetMenuCounters", {"id": True}) or {}

    def get_preview_notifications(self) -> dict:
        """Unread bell items (the preview the site shows on the bell icon).

        Keys: personalNotifications, pedegogicalNotification, systemMessages.
        Each personal row has itemId, message, date, moduleName. This does
        not mark anything read.
        """
        data = self._post("Menu/GetPreviewUnreadNotifications", {}) or {}
        return data if isinstance(data, dict) else {}

    def get_discipline_events(self, child: Child) -> list[dict]:
        data = self._post(
            "dashboard/GetPupilDiciplineEvents",
            {"id": child.id, "ClassCode": child.class_code},
        ) or {}
        table = data.get("dataTable") or {}
        return table.get("diciplineEvents") or []

    def get_grades(self, child: Child) -> list[dict]:
        """Current grades (ציונים שוטפים) for a kid, newest posted evaluations.

        Works in the same session state as the other dashboard/* endpoints
        (i.e. after ChangeUser). Each row carries evaluationID, subject,
        grade/gradeTranslation, weight, teacher names and date.
        """
        data = self._post(
            "dashboard/GetGrades",
            {"id": child.id, "ClassCode": child.class_code},
        ) or {}
        return data.get("dataTable") or []

    def get_homework(self, child: Child) -> list[dict]:
        data = self._post(
            "dashboard/GetHomeWork",
            {
                "id": child.id,
                "ClassCode": child.class_code,
                "ClassNumber": child.class_num,
            },
        ) or {}
        return data.get("dataTable") or []

    def get_changes_and_messages_today(self, child: Child) -> dict:
        """Today's messages, schedule changes, events and exams for a kid."""
        selected = f"{child.class_code}|{child.class_num}|{child.id}"
        return self._post(
            "shotef/ChangesAndMessagesDataForToday",
            {
                "institutionCode": child.institution_code,
                "selectedValue": selected,
                "typeView": 1,
                "todayOnly": True,
                "studentId": child.id,
                "ClassCode": child.class_code,
            },
        ) or {}


    def get_messages_inbox(self, page: int = 1) -> list[dict]:
        """Inbox headers, newest first.

        Each row has messageId, subject, sendingDate, sender name fields and
        filesWereAttached. The body lives in get_inbox_message.
        """
        data = self._post(
            "messageBox/GetMessagesInbox",
            {
                "PageId": page,
                "LabelId": 0,
                "HasRead": None,
                "SearchQuery": "",
            },
        )
        return data if isinstance(data, list) else []

    def get_inbox_message(self, message_id: str) -> dict:
        """Full inbox message: messageData (body, files) plus signature."""
        data = self._post(
            "messageBox/GetMessagesInboxData",
            {"messageId": message_id},
        )
        return data if isinstance(data, dict) else {}

