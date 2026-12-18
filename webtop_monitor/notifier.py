"""Notifiers are how the app "reacts" to a new event.

Console notifier logs each event; the WhatsApp notifier sends messages by
shelling out to the OpenClaw CLI (``openclaw message send``), so no extra
Python dependencies are needed. Events seen during one poll are batched into
a single message via :meth:`Notifier.flush` (a no-op for console).
"""

from __future__ import annotations

import datetime as dt
import logging
import subprocess

from .display import rtl_block
from .models import Event

log = logging.getLogger("webtop.notifier")

# Kind -> short Hebrew label used as the first line of each event block.
_KIND_LABELS = {
    "discipline": "📋 משמעת",
    "grades": "💯 ציון חדש",
    "homework": "📚 שיעורי בית",
    "messages": "✉️ הודעות",
    "counters": "✉️ הודעות",
    "notifications": "🔔 התראות",
}


def _short_day(today: str | None = None) -> str:
    """Calendar day as DD/MM (Israel-facing, compact for WhatsApp)."""
    if today is None:
        d = dt.date.today()
    else:
        text = today.strip()
        if "T" in text:
            text = text.split("T", 1)[0]
        try:
            d = dt.date.fromisoformat(text)
        except ValueError:
            return today
    return f"{d.day:02d}/{d.month:02d}"


def _short_when(when: str) -> str:
    """2026-11-20 or 20/11/2026 -> 20/11; leave other strings alone."""
    text = (when or "").strip()
    if not text:
        return ""
    if "T" in text:
        text = text.split("T", 1)[0]
    if len(text) == 10 and text[4] == "-" and text[7] == "-":
        y, m, d = text.split("-")
        return f"{d}/{m}"
    if len(text) == 10 and text[2] == "/" and text[5] == "/":
        d, m, _y = text.split("/")
        return f"{d}/{m}"
    return text


def update_heading(today: str | None = None) -> str:
    """Title for a group message. These go out whenever new alerts arrive."""
    return f"🔔 עדכונים · {_short_day(today)}"


class Notifier:
    def send(self, event: Event) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def send_raw(self, text: str) -> None:  # pragma: no cover - interface
        """Send an arbitrary (already formatted) message."""
        raise NotImplementedError

    def flush(self) -> bool:
        """Deliver anything batched by send(). True when nothing is pending."""
        return True


class ConsoleNotifier(Notifier):
    """Log each new event to the console."""

    def send(self, event: Event) -> None:
        log.info("NEW EVENT\n%s", rtl_block(event.format()))

    def send_raw(self, text: str) -> None:
        log.info("MESSAGE\n%s", rtl_block(text))


class WhatsAppNotifier(Notifier):
    """Send messages via the OpenClaw CLI (``openclaw message send``).

    Uses subprocess with no shell, so event text can never inject shell
    syntax. If the CLI fails (missing binary, channel down, auth), the error
    is logged and flush() returns False. The monitor then leaves the events
    unseen so the next poll retries.
    """

    def __init__(self, target: str = "", channel: str = "whatsapp",
                 cli: str = "openclaw", timeout: int = 180,
                 dry_run: bool = False) -> None:
        if not target:
            raise ValueError(
                "WhatsApp notifier needs 'notify_target' (group JID) in config."
            )
        self.target = target
        self.channel = channel
        self.cli = cli
        self.timeout = timeout
        self.dry_run = dry_run
        self._batch: list[str] = []
        self._dry_out: list[str] = []  # captured messages when dry_run=True

    # --- low-level CLI send ---

    def _cli_send(self, text: str) -> bool:
        if self.dry_run:
            log.info("[dry-run] would send to %s:\n%s", self.target, text)
            self._dry_out.append(text)
            return True
        cmd = [
            self.cli, "message", "send",
            "--channel", self.channel,
            "--target", self.target,
            "--message", text,
        ]
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True, timeout=self.timeout
            )
        except FileNotFoundError:
            log.error("OpenClaw CLI not found (%s); message not sent.", self.cli)
            return False
        except subprocess.TimeoutExpired:
            log.error("OpenClaw CLI timed out after %ss; message not sent.",
                      self.timeout)
            return False
        if proc.returncode != 0:
            log.error("OpenClaw CLI failed (exit %d): %s",
                      proc.returncode, proc.stderr.strip() or proc.stdout.strip())
            return False
        log.info("WhatsApp message sent to %s.", self.target)
        return True

    # --- Notifier interface ---

    def send(self, event: Event) -> None:
        """Queue one event; delivered together by flush() (one message)."""
        label = _KIND_LABELS.get(event.kind, f"[{event.kind}]")
        block = [label]
        block.append(f"{event.child_name}")
        if event.title:
            block.append(event.title)
        if event.when:
            block.append(f"({_short_when(event.when)})")
        if event.details:
            block.append(event.details)
        self._batch.append("\n".join(block))

    def send_raw(self, text: str) -> bool:
        return self._cli_send(text)

    def flush(self) -> bool:
        if not self._batch:
            return True
        text = update_heading() + "\n\n" + "\n\n".join(self._batch)
        self._batch = []
        return self._cli_send(text)


def build_notifier(name: str, notify_target: str = "",
                    dry_run: bool = False) -> Notifier:
    name = (name or "console").lower()
    if name == "console":
        return ConsoleNotifier()
    if name == "whatsapp":
        try:
            return WhatsAppNotifier(target=notify_target, dry_run=dry_run)
        except ValueError:
            log.warning(
                "notify_target missing; falling back to console notifier."
            )
            return ConsoleNotifier()
    raise ValueError(f"Unknown notifier: {name!r}")
