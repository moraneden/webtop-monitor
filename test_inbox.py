"""Inbox message text that the WhatsApp alert sends."""

from __future__ import annotations

import unittest

from webtop_monitor.models import Account
from webtop_monitor.monitor import html_to_text, inbox_message_event
from webtop_monitor.notifier import WhatsAppNotifier


def _account() -> Account:
    return Account(student_id="s", school_name="תיכון ברוש",
                   login="", institution_code=100002)


class TestInboxMessageText(unittest.TestCase):
    def test_html_becomes_plain_lines(self):
        raw = (
            "<p>הורים יקרים,</p><ul><li><p>הנחיות התחברות</p></li>"
            "<li><p>איפוס סיסמה</p></li></ul><p>בברכה,<br />אלה</p>"
        )
        text = html_to_text(raw)
        self.assertIn("הורים יקרים,", text)
        self.assertIn("• הנחיות התחברות", text)
        self.assertIn("בברכה,\nאלה", text)

    def test_whatsapp_block_includes_body_and_files(self):
        header = {
            "messageId": "abc",
            "subject": "ימי למידה מרחוק",
            "student_F_name": "אלה",
            "student_L_name": "אודי",
            "sendingDate": "2026-10-25T16:48:00",
            "filesWereAttached": 1,
        }
        detail = {
            "messageData": {
                "subject": "ימי למידה מרחוק",
                "privateName": "אלה",
                "lastName": "אודי",
                "sendingDate": "2026-10-25T16:48:00",
                "messageContent": "<p>נא להתחבר מראש.</p>",
                "filesList": [
                    {"fileName": "מכתב-להורים.docx", "fileUrl": "secret"},
                    {"fileName": "איפוס-סיסמה.pdf"},
                ],
            }
        }
        event = inbox_message_event(_account(), header, detail)
        self.assertEqual(event.kind, "messages")
        self.assertNotIn("secret", event.details)
        notifier = WhatsAppNotifier(target="g@g.us", dry_run=True)
        notifier.send(event)
        notifier.flush()
        text = notifier._dry_out[0]
        self.assertIn("✉️ הודעות", text)
        self.assertIn("תיכון ברוש", text)
        self.assertIn("ימי למידה מרחוק", text)
        self.assertIn("מאת אלה אודי", text)
        self.assertIn("נא להתחבר מראש.", text)
        self.assertIn("• מכתב-להורים.docx", text)
        self.assertIn("• איפוס-סיסמה.pdf", text)
        self.assertNotIn("הודעות חדשות:", text)


if __name__ == "__main__":
    unittest.main()


class _MemState:
    def __init__(self):
        self.seen_keys: set[str] = {"inbox:100001:__seeded"}

    def is_seen(self, key: str) -> bool:
        return key in self.seen_keys

    def mark_seen(self, key: str) -> None:
        self.seen_keys.add(key)

    def has_prefix(self, prefix: str) -> bool:
        return any(key.startswith(prefix) for key in self.seen_keys)


class _InboxClient:
    def __init__(self, rows):
        self.rows = rows
        self.opened: list[str] = []

    def get_messages_inbox(self):
        return self.rows

    def get_inbox_message(self, message_id):
        self.opened.append(message_id)
        return {"messageData": {"subject": "חדש", "messageContent": "<p>שלום</p>",
                                "sendingDate": self.rows[0]["sendingDate"]}}


def _inbox_monitor(rows, state=None):
    from webtop_monitor.monitor import Monitor
    monitor = Monitor.__new__(Monitor)
    monitor.state = state or _MemState()
    monitor.client = _InboxClient(rows)
    return monitor


class TestInboxAge(unittest.TestCase):
    def test_old_mail_is_recorded_and_not_sent(self):
        from webtop_monitor.models import Account
        from webtop_monitor.monitor import inbox_fingerprint
        row = {
            "messageId": "new-encrypted-id",
            "subject": "לימוד תכנות באמצעות מישחוק במיינקרפט",
            "sendingDate": "2026-07-09T12:00:00",
            "student_F_name": "אורית",
            "student_L_name": "לנדאו",
            "filesWereAttached": 1,
        }
        account = Account("s", "בית ספר אלון", "", 100001)
        monitor = _inbox_monitor([row])
        found, ok = monitor._inbox_events(account)
        self.assertTrue(ok)
        self.assertEqual(found, [])
        self.assertEqual(monitor.client.opened, [])
        self.assertIn("inbox:100001:new-encrypted-id", monitor.state.seen_keys)
        self.assertIn(
            "inbox:100001:fp:" + inbox_fingerprint(row),
            monitor.state.seen_keys,
        )

    def test_rotated_id_of_a_known_message_is_not_sent(self):
        from webtop_monitor.models import Account
        from webtop_monitor.monitor import _school_today, inbox_fingerprint
        today = _school_today().isoformat()
        row = {
            "messageId": "rotated-id",
            "subject": "הודעה חדשה",
            "sendingDate": f"{today}T08:00:00",
            "student_F_name": "הדס",
            "student_L_name": "בסון",
            "filesWereAttached": 0,
        }
        state = _MemState()
        state.mark_seen("inbox:100001:fp:" + inbox_fingerprint(row))
        account = Account("s", "בית ספר אלון", "", 100001)
        monitor = _inbox_monitor([row], state)
        found, ok = monitor._inbox_events(account)
        self.assertTrue(ok)
        self.assertEqual(found, [])
        self.assertEqual(monitor.client.opened, [])

    def test_recent_unseen_message_is_sent(self):
        from webtop_monitor.models import Account
        from webtop_monitor.monitor import _school_today
        today = _school_today().isoformat()
        row = {
            "messageId": "really-new",
            "subject": "הודעה מהבוקר",
            "sendingDate": f"{today}T08:00:00",
            "student_F_name": "הדס",
            "student_L_name": "בסון",
            "filesWereAttached": 0,
        }
        account = Account("s", "בית ספר אלון", "", 100001)
        monitor = _inbox_monitor([row])
        found, ok = monitor._inbox_events(account)
        self.assertTrue(ok)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].kind, "messages")
        self.assertEqual(monitor.client.opened, ["really-new"])
