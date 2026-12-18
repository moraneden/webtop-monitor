"""Unit tests for the notifier layer, especially WhatsApp dry-run.

No network access and no subprocess execution: the dry-run WhatsApp
notifier only captures messages in memory.
"""

from __future__ import annotations

import unittest

from webtop_monitor.models import Event
from webtop_monitor.notifier import (
    ConsoleNotifier,
    WhatsAppNotifier,
    build_notifier,
)


def _event() -> Event:
    return Event(key="test-key", kind="homework",
                 child_name="בדיקה בן", title="מטלה",
                 when="2026-10-23", details="עמוד 12")


class TestWhatsAppDryRun(unittest.TestCase):
    def test_send_raw_captures_without_cli(self):
        n = WhatsAppNotifier(target="1203630...@g.us", dry_run=True)
        self.assertTrue(n.send_raw("שלום"))
        self.assertEqual(n._dry_out, ["שלום"])

    def test_flush_batches_events_into_one_message(self):
        n = WhatsAppNotifier(target="g@g.us", dry_run=True)
        n.send(_event())
        n.send(_event())
        n.flush()
        self.assertEqual(len(n._dry_out), 1)
        self.assertTrue(n._dry_out[0].startswith("🔔 עדכונים · "))
        self.assertRegex(n._dry_out[0].split("\n", 1)[0],
                         r"^🔔 עדכונים · \d{2}/\d{2}$")
        self.assertIn("שיעורי בית", n._dry_out[0])
        # Two events joined into one batched message.
        self.assertEqual(n._dry_out[0].count("בדיקה בן"), 2)
        self.assertIn("(23/10)", n._dry_out[0])
        self.assertNotIn("2026-10-23", n._dry_out[0])


    def test_flush_empty_is_noop(self):
        n = WhatsAppNotifier(target="g@g.us", dry_run=True)
        n.flush()
        self.assertEqual(n._dry_out, [])

    def test_missing_target_raises(self):
        with self.assertRaises(ValueError):
            WhatsAppNotifier(target="")

    def test_build_notifier_fallback_and_dry_run(self):
        self.assertIsInstance(build_notifier("whatsapp", ""), ConsoleNotifier)
        n = build_notifier("whatsapp", "t@g.us", dry_run=True)
        self.assertIsInstance(n, WhatsAppNotifier)
        self.assertTrue(n.dry_run)
        with self.assertRaises(ValueError):
            build_notifier("carrier-pigeon", "x")


if __name__ == "__main__":
    unittest.main()
