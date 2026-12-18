"""Load and validate configuration from a YAML file."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

import yaml


@dataclass
class Config:
    cookie: str = ""
    username: str = ""
    password: str = ""
    # Re-login proactively after this many seconds of session age (the
    # Webtop token tends to be invalidated server-side after ~3 hours).
    session_ttl_seconds: int = 3 * 3600
    base_url: str = "https://webtopserver.smartschool.co.il/server/api"
    web_origin: str = "https://webtop.smartschool.co.il"
    poll_interval_seconds: int = 300
    state_file: str = "state.json"
    children_filter: list[str] = field(default_factory=list)
    notifier: str = "console"
    notify_target: str = ""
    # When true, the WhatsApp notifier logs what it would send instead of
    # invoking the OpenClaw CLI. Used by tests and manual verification.
    notifier_dry_run: bool = False
    rtl_console: bool = True
    summary_on_start: bool = True
    watch: dict[str, bool] = field(default_factory=dict)

    def watches(self, source: str) -> bool:
        """Whether a given event source is enabled (defaults to on)."""
        return bool(self.watch.get(source, True))


def load_config(path: str) -> Config:
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"Config file not found: {path}. "
            "Copy config.example.yaml to config.yaml and fill it in."
        )
    with open(path, "r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    # Optional .env next to the config file; env vars take precedence.
    env_path = os.path.join(os.path.dirname(os.path.abspath(path)), ".env")
    if os.path.exists(env_path):
        with open(env_path, "r", encoding="utf-8") as ef:
            for line in ef:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
    if os.environ.get("WEBTOP_USERNAME"):
        raw["username"] = os.environ["WEBTOP_USERNAME"]
    if os.environ.get("WEBTOP_PASSWORD"):
        raw["password"] = os.environ["WEBTOP_PASSWORD"]

    cookie = (raw.get("cookie") or "").strip()
    username = (raw.get("username") or "").strip()
    password = str(raw.get("password") or "")
    if not cookie and not (username and password):
        raise ValueError(
            "No authentication configured: set either 'cookie' (browser session) "
            "or both 'username' and 'password' in the config file."
        )

    return Config(
        cookie=cookie,
        username=username,
        password=password,
        session_ttl_seconds=int(raw.get("session_ttl_seconds", 3 * 3600)),
        base_url=raw.get("base_url", Config.base_url),
        web_origin=raw.get("web_origin", Config.web_origin),
        poll_interval_seconds=int(raw.get("poll_interval_seconds", 300)),
        state_file=raw.get("state_file", "state.json"),
        children_filter=list(raw.get("children_filter") or []),
        notifier=raw.get("notifier", "console"),
        notify_target=str(raw.get("notify_target") or ""),
        notifier_dry_run=bool(raw.get("notifier_dry_run", False)),
        rtl_console=bool(raw.get("rtl_console", True)),
        summary_on_start=bool(raw.get("summary_on_start", True)),
        watch=dict(raw.get("watch") or {}),
    )
