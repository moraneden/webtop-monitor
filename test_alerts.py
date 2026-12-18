"""Bell text and same-lesson behavior marks in the WhatsApp update."""

from __future__ import annotations

import unittest

from webtop_monitor.models import Account, Event
from webtop_monitor.monitor import (
    Monitor,
    _school_today,
    group_discipline_events,
    group_grade_events,
    group_homework_events,
    notification_event,
    present_events,
)
from webtop_monitor.notifier import WhatsAppNotifier


def _account() -> Account:
    return Account(
        student_id="s",
        school_name="בית ספר אלון",
        login="",
        institution_code=100001,
    )


def _mark(event_id: int, event_type: str, hour: int = 5) -> Event:
    row = {
        "eventID": event_id,
        "eventType": event_type,
        "subjectName": "אומנות",
        "teacherName": "צ'רבאצקי גרה",
        "hourNum": hour,
        "eventDate": "2026-10-28T00:00:00",
    }
    return Event(
        key=f"discipline:kid:{event_id}",
        kind="discipline",
        child_name="מיה כהן",
        title=event_type,
        details=f"אומנות / צ'רבאצקי גרה · שיעור {hour}",
        when="2026-10-28",
        extra=row,
    )


class _State:
    def __init__(self, counters=None):
        self.seen_keys: set[str] = set()
        self.counters = counters or {}
        self.pending: dict[str, dict] = {}

    def is_seen(self, key: str) -> bool:
        return key in self.seen_keys

    def mark_seen(self, key: str) -> None:
        self.seen_keys.add(key)

    def has_prefix(self, prefix: str) -> bool:
        return any(key.startswith(prefix) for key in self.seen_keys)


class _Client:
    def __init__(self, preview, counters):
        self.preview = preview
        self.counters = counters

    def get_preview_notifications(self):
        return self.preview

    def get_menu_counters(self):
        return self.counters


class TestAlerts(unittest.TestCase):
    def test_same_lesson_marks_become_one_block(self):
        events = [
            _mark(1, "מוכן ובזמן"),
            _mark(2, "לומד עצמאי"),
            _mark(3, "ביצוע משימות"),
            _mark(4, "מוכן ובזמן", hour=2),
        ]
        events[3].extra = dict(events[3].extra, subjectName="מתמטיקה")
        grouped = group_discipline_events(events)
        self.assertEqual(len(grouped), 2)
        art = grouped[0]
        self.assertEqual(art.title, "אומנות · שיעור 5")
        self.assertIn("• מוכן ובזמן", art.details)
        self.assertIn("• לומד עצמאי", art.details)
        self.assertIn("• ביצוע משימות", art.details)
        self.assertIn("צ'רבאצקי גרה", art.details)
        self.assertEqual(grouped[1].title, "מוכן ובזמן")

    def test_bell_text_replaces_count_and_skips_same_marks(self):
        rows = [
            {
                "itemId": "a",
                "moduleName": "lessonEvents",
                "date": _school_today().isoformat() + "T13:22:00",
                "message": "מיה, נרשם לך ביצוע משימות באומנות בתאריך 28/10/2026 בשיעור 5",
            },
            {
                "itemId": "b",
                "moduleName": "lessonEvents",
                "date": _school_today().isoformat() + "T13:22:00",
                "message": "מיה, נרשם לך לומד עצמאי באומנות בתאריך 28/10/2026 בשיעור 5",
            },
            {
                "itemId": "c",
                "moduleName": "grades",
                "date": _school_today().isoformat() + "T13:22:00",
                "message": "נועה, נרשם לך ציון במדעים",
            },
        ]
        state = _State(counters={"100001": {"unreadNotifications": 110}})
        state.mark_seen("notif:100001:__seeded")
        client = _Client(
            {"personalNotifications": rows, "pedegogicalNotification": None},
            {"unreadNotifications": 113},
        )
        monitor = Monitor.__new__(Monitor)
        monitor.state = state
        monitor.client = client
        found, ok = monitor._notification_events(_account())
        self.assertTrue(ok)
        self.assertEqual(len(found), 3)
        self.assertNotIn("התראות חדשות", found[0].title)

        shown = present_events(found[:2] + [
            _mark(1, "מוכן ובזמן"),
            _mark(2, "לומד עצמאי"),
            _mark(3, "ביצוע משימות"),
        ] + found[2:])
        kinds = [ev.kind for ev in shown]
        self.assertEqual(kinds, ["discipline", "notifications"])
        self.assertIn("ציון במדעים", shown[1].title)

        notifier = WhatsAppNotifier(target="g@g.us", dry_run=True)
        for ev in shown:
            notifier.send(ev)
        notifier.flush()
        text = notifier._dry_out[0]
        self.assertIn("🔔 התראות", text)
        self.assertIn("נועה, נרשם לך ציון במדעים", text)
        self.assertIn("אומנות · שיעור 5", text)
        self.assertIn("• ביצוע משימות", text)
        self.assertNotIn("התראות חדשות:", text)
        self.assertNotIn("נרשם לך ביצוע משימות", text)

    def test_preview_failure_keeps_counter(self):
        class Boom:
            def get_preview_notifications(self):
                from webtop_monitor.client import WebtopError
                raise WebtopError("down")

        monitor = Monitor.__new__(Monitor)
        monitor.state = _State()
        monitor.client = Boom()
        found, ok = monitor._notification_events(_account())
        self.assertEqual(found, [])
        self.assertFalse(ok)

    def test_notification_event_keeps_multiline_body(self):
        ev = notification_event(_account(), {
            "itemId": "hw",
            "date": "2026-10-28T11:46:00",
            "moduleName": "lessonSubjectHomework",
            "message": "נועה, עודכנו שיעורי-בית \"עמוד 26\"\nעמוד 28",
        })
        self.assertEqual(ev.kind, "notifications")
        self.assertIn("עמוד 26", ev.title)
        self.assertEqual(ev.details, "עמוד 28")
        self.assertEqual(ev.when, "2026-10-28")



def _hw(key: str, details: str, lesson: str = "מתמטיקה") -> Event:
    return Event(
        key=key,
        kind="homework",
        child_name="דני כהן",
        title=f"שיעורי בית: {lesson}",
        details=details,
        when="2026-11-01",
        extra={"lesson": lesson, "homeworkData": details},
    )


class TestHomeworkDedup(unittest.TestCase):
    def test_bell_homework_dropped_when_card_present(self):
        short = (
            "עמ 39: 10 א,ב, 11, 12, 13\n"
            "עמ 41: 3,4"
        )
        long = short + "\nבנוסף לסיים את המבחן בכאילו"
        notifs = [
            notification_event(_account(), {
                "itemId": "n1",
                "moduleName": "lessonSubjectHomework",
                "date": "2026-11-01T08:20:00",
                "message": (
                    "דני, עודכנו עבורך שיעורי-בית \"" + short.replace("\n", "\n") +
                    "\" בשיעור מתמטיקה בתאריך 01/11/2026 בשיעור 1. 8:15-9:00"
                ),
            }),
            notification_event(_account(), {
                "itemId": "n2",
                "moduleName": "lessonSubjectHomework",
                "date": "2026-11-01T09:10:00",
                "message": (
                    "דני, עודכנו עבורך שיעורי-בית \"" + long +
                    "\" בשיעור מתמטיקה בתאריך 01/11/2026 בשיעור 2. 9:00-9:50"
                ),
            }),
        ]
        # Fix account school name vs child — notification_event uses school_name.
        # Override child matching uses first name from homework child_name.
        events = notifs + [_hw("hw1", short), _hw("hw2", long)]
        shown = present_events(events)
        kinds = [ev.kind for ev in shown]
        self.assertEqual(kinds, ["homework"])
        self.assertEqual(shown[0].details, long)
        self.assertNotIn("התראות", " ".join(ev.title for ev in shown))

    def test_unrelated_homework_kept_separately(self):
        a = _hw("a", "עמ 10 תרגיל 1", "מתמטיקה")
        b = _hw("b", "קרא פרק 3", "היסטוריה")
        shown = group_homework_events([a, b])
        self.assertEqual(len(shown), 2)

    def test_overlapping_same_subject_keeps_longest(self):
        short = "עמ 39: 10 א,ב"
        long = short + "\nעמ 41: 3,4"
        shown = group_homework_events([_hw("s", short), _hw("l", long)])
        self.assertEqual(len(shown), 1)
        self.assertEqual(shown[0].details, long)


def _grade(key: str, title: str, grade: int, when: str,
           subject: str = "מדעים", teacher: str = "צור שמידט",
           school: str = "תיכון ברוש") -> Event:
    first, last = teacher.split(" ", 1)
    return Event(
        key=key,
        kind="grades",
        child_name="דני כהן",
        title=f"{subject} — {grade}",
        details=teacher,
        when=when,
        extra={
            "evaluationID": key,
            "title": title,
            "subject": subject,
            "grade": grade,
            "teacherFirstName": first,
            "teacherLastName": last,
            "date": f"{when}T00:00:00",
            "school_name": school,
        },
    )


class TestGradeCompact(unittest.TestCase):
    def test_grades_group_and_drop_bell(self):
        bell = [
            notification_event(Account(
                student_id="s", school_name="תיכון ברוש",
                login="", institution_code=1,
            ), {
                "itemId": "n1",
                "moduleName": "grades",
                "date": "2026-12-03T10:00:00",
                "message": (
                    "דני, נרשם לך ציון במבדק פתיחה (מטלה להגשה) "
                    "במדעים בתאריך 20/11/2026"
                ),
            }),
            notification_event(Account(
                student_id="s", school_name="תיכון ברוש",
                login="", institution_code=1,
            ), {
                "itemId": "n2",
                "moduleName": "grades",
                "date": "2026-12-03T10:00:00",
                "message": (
                    "דני, נרשם לך ציון בבוחן - מודל האטום (בוחן) "
                    "במדעים בתאריך 25/11/2026"
                ),
            }),
        ]
        grades = [
            _grade("g1", "מבדק פתיחה", 100, "2026-11-20"),
            _grade("g2", "בוחן - מודל האטום", 88, "2026-11-25"),
        ]
        shown = present_events(bell + grades)
        self.assertEqual([ev.kind for ev in shown], ["grades"])
        ev = shown[0]
        self.assertEqual(ev.child_name, "דני כהן · תיכון ברוש")
        self.assertEqual(ev.title, "מדעים (צור שמידט)")
        self.assertIn("• מבדק פתיחה 20/11 — 100", ev.details)
        self.assertIn("• בוחן - מודל האטום 25/11 — 88", ev.details)

        notifier = WhatsAppNotifier(target="g@g.us", dry_run=True)
        notifier.send(ev)
        notifier.flush()
        text = notifier._dry_out[0]
        self.assertTrue(text.startswith("🔔 עדכונים · "))
        self.assertIn("דני כהן · תיכון ברוש", text)
        self.assertNotIn("נרשם לך ציון", text)
        self.assertNotIn("2026-11-20", text)

    def test_grade_bell_kept_without_grade_card(self):
        bell = notification_event(_account(), {
            "itemId": "c",
            "moduleName": "grades",
            "date": _school_today().isoformat() + "T13:22:00",
            "message": "נועה, נרשם לך ציון במדעים",
        })
        shown = present_events([bell])
        self.assertEqual([ev.kind for ev in shown], ["notifications"])
        self.assertIn("ציון במדעים", shown[0].title)

    def test_different_subjects_stay_separate(self):
        shown = group_grade_events([
            _grade("a", "בוחן", 90, "2026-11-01", subject="מתמטיקה",
                   teacher="חגית הנר"),
            _grade("b", "מבדק", 100, "2026-11-02"),
        ])
        self.assertEqual(len(shown), 2)


_KID_BELL = "נועה, נרשם לך ציון במבחן - אנרגיה (מבחן) במדעים בתאריך 25/11/2026"


def _kid_child(child_id: str = "x"):
    from webtop_monitor.models import Child
    return Child(id=child_id, first_name="נועה", last_name="כהן", class_code=1,
                 class_num=1, institution_code=100001, school_name="אלון")


def _kid_row(grade=None, eval_id: int = 1) -> dict:
    return {
        "evaluationID": eval_id,
        "title": "מבחן - אנרגיה",
        "subject": "מדעים",
        "grade": grade,
        "teacherFirstName": "צור",
        "teacherLastName": "שמידט",
        "date": "2026-11-25T00:00:00",
    }


class _GradeClient:
    def __init__(self, rows):
        self.rows = rows

    def get_grades(self, child):
        return self.rows


def _grade_monitor(rows) -> Monitor:
    monitor = Monitor.__new__(Monitor)
    monitor.state = _State()
    monitor.client = _GradeClient(rows)
    return monitor


class TestGradeValue(unittest.TestCase):
    def _bell(self):
        return notification_event(_account(), {
            "itemId": "b1",
            "moduleName": "grades",
            "date": "2026-12-14T10:00:00",
            "message": _KID_BELL,
        })

    def test_late_value_alerts_once_with_value(self):
        import datetime as dt
        monitor = _grade_monitor([_kid_row(None)])
        monitor.state.mark_seen("grades:נועה כהן:__seeded")
        new, valued = monitor._grade_events(_kid_child())
        self.assertEqual((new, valued), ([], []))

        monitor.client = _GradeClient([_kid_row(95)])
        new, valued = monitor._grade_events(_kid_child())
        self.assertEqual(len(new), 1)
        self.assertIn("95", new[0].title)
        for ev in new:
            monitor.state.mark_seen(ev.key)

        # evaluationID and child.id rotate: not a new grade.
        monitor.client = _GradeClient([_kid_row(95, eval_id=2)])
        new, _ = monitor._grade_events(_kid_child("rotated"))
        self.assertEqual(new, [])

        # Bell held earlier resolves against the late value: no "not yet" text.
        t0 = dt.datetime(2026, 12, 14, 10, tzinfo=dt.timezone.utc)
        self.assertEqual(monitor._hold_grade_bells([self._bell()], [], now=t0), [])
        out = monitor._hold_grade_bells([], valued, now=t0 + dt.timedelta(hours=1))
        self.assertEqual(out, [])
        self.assertEqual(monitor.state.pending, {})

    def test_bell_resolves_to_grade_card_with_value(self):
        monitor = _grade_monitor([_kid_row(95)])
        monitor.state.mark_seen("grades:נועה כהן:__seeded")
        new, valued = monitor._grade_events(_kid_child())
        out = monitor._hold_grade_bells([self._bell()] + new, valued)
        shown = present_events(out)
        self.assertEqual([ev.kind for ev in shown], ["grades"])
        self.assertIn("• מבחן - אנרגיה 25/11 — 95", shown[0].details)
        self.assertEqual(monitor.state.pending, {})

    def test_bell_held_then_sent_without_value_after_6h(self):
        import datetime as dt
        from webtop_monitor.monitor import bell_grade_value, is_grade_bell
        bell = self._bell()
        self.assertTrue(is_grade_bell(bell))
        self.assertEqual(bell_grade_value(bell, []), "")

        monitor = _grade_monitor([])
        t0 = dt.datetime(2026, 12, 14, 10, tzinfo=dt.timezone.utc)
        self.assertEqual(monitor._hold_grade_bells([bell], [], now=t0), [])
        self.assertEqual(
            monitor._hold_grade_bells([], [], now=t0 + dt.timedelta(hours=5)), []
        )
        out = monitor._hold_grade_bells([], [], now=t0 + dt.timedelta(hours=6))
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].title, _KID_BELL)
        self.assertIn("הציון עדיין לא פורסם — נעדכן כשיתפרסם", out[0].details)
        self.assertEqual(monitor.state.pending, {})

        notifier = WhatsAppNotifier(target="g@g.us", dry_run=True)
        for ev in present_events(out):
            notifier.send(ev)
        notifier.flush()
        self.assertIn(_KID_BELL, notifier._dry_out[0])
        self.assertIn("הציון עדיין לא פורסם", notifier._dry_out[0])

    def test_bell_value_ignores_other_dates(self):
        from webtop_monitor.monitor import bell_grade_value, grade_event
        row = dict(_kid_row(80), date="2026-11-26T00:00:00")
        self.assertEqual(bell_grade_value(self._bell(), [grade_event(_kid_child(), row)]), "")
        ok = grade_event(_kid_child(), _kid_row(80))
        self.assertEqual(bell_grade_value(self._bell(), [ok]), "80")


if __name__ == "__main__":
    unittest.main()


class TestDisciplineFingerprint(unittest.TestCase):
    def test_discipline_event_id_rotate_does_not_renotify(self):
        from webtop_monitor.monitor import Monitor, discipline_fingerprint
        from webtop_monitor.models import Child

        class _S:
            def __init__(self):
                self.seen_keys: set[str] = set()
                self.counters = {}

            def is_seen(self, key: str) -> bool:
                return key in self.seen_keys

            def mark_seen(self, key: str) -> None:
                self.seen_keys.add(key)

            def has_prefix(self, prefix: str) -> bool:
                return any(k.startswith(prefix) for k in self.seen_keys)

        class _C:
            def __init__(self, rows):
                self.rows = rows

            def get_discipline_events(self, child):
                return self.rows

        class _Cfg:
            def watches(self, name: str) -> bool:
                return name == "discipline_events"

        child = Child(
            id="x",
            first_name="נועה",
            last_name="כהן",
            class_code=1,
            class_num=1,
            institution_code=100001,
            school_name="אלון",
        )
        base = {
            "eventDate": "2026-11-05T00:00:00",
            "eventType": "אי הכנת ש.ב",
            "subjectName": "מתמטיקה",
            "teacherName": "דני אורלי",
            "hourNum": 1,
            "studyGroupID": 17645239,
            "periodId": 9984,
            "eventCode": 797603,
        }
        mon = Monitor(_Cfg(), _C([{**base, "eventID": 111}]), _S(), None)
        first = mon._discipline_events(child)
        self.assertEqual(len(first), 1)
        for ev in first:
            mon.state.mark_seen(ev.key)
        mon.client = _C([{**base, "eventID": 222}])
        self.assertEqual(mon._discipline_events(child), [])
        self.assertEqual(
            discipline_fingerprint(base),
            discipline_fingerprint({**base, "eventID": 999}),
        )
