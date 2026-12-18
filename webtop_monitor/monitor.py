"""Discover all kids across the parent's accounts, poll the event sources,
diff against saved state, and hand new events to the notifier."""

from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import logging
import re
from html import unescape
from zoneinfo import ZoneInfo

from .client import AuthError, WebtopClient, WebtopError
from .config import Config
from .display import rtl
from .models import Account, Child, Event
from .notifier import Notifier, update_heading
from .state import State

log = logging.getLogger("webtop.monitor")


def _hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:10]


class Monitor:
    def __init__(self, config: Config, client: WebtopClient,
                 state: State, notifier: Notifier):
        self.config = config
        self.client = client
        self.state = state
        self.notifier = notifier

    # --- discovery ---

    def _wanted(self, child: Child) -> bool:
        flt = self.config.children_filter
        return not flt or child.first_name in flt or child.full_name in flt

    def discover(self) -> list[tuple[Account, list[Child]]]:
        """For each account, switch into it and list its children."""
        result: list[tuple[Account, list[Child]]] = []
        accounts = self.client.get_accounts()
        log.info("Found %d account(s).", len(accounts))
        for account in accounts:
            self.client.change_user(account.student_id)
            children, flags = self.client.init_dashboard(account)
            kids = [c for c in children if self._wanted(c)]
            log.info(
                "Account '%s' (%s): %d kid(s) -> %s",
                rtl(account.school_name),
                account.institution_code,
                len(kids),
                rtl(", ".join(c.full_name for c in kids)) or "(none matched)",
            )
            result.append((account, kids))
        return result

    # --- startup snapshot of "today" ---

    def startup_summary(self) -> None:
        """Print today's items for every kid, regardless of seen-state.

        This is a read-only snapshot so you can see the current picture the
        moment the app starts, separate from the new-event notifications.
        """
        today = dt.date.today().isoformat()
        log.info("==== Today's summary (%s) ====", today)
        for account, kids in self.discover():
            self.client.change_user(account.student_id)
            for child in kids:
                lines = self._today_lines(child, today)
                header = rtl(f"{child.full_name} ({child.school_name})")
                if lines:
                    log.info("%s:", header)
                    for line in lines:
                        log.info("   %s", rtl(line))
                else:
                    log.info("%s: %s", header, rtl("אין עדכונים להיום"))
        log.info("==== End of today's summary ====")

    def daily_summary(self) -> str:
        """Render today's schedule/homework for all kids as one message text.

        Unlike startup_summary (console-only log), this returns the text so
        it can be sent through the configured notifier (e.g. WhatsApp).
        """
        today = dt.date.today().isoformat()
        lines = [update_heading(today)]
        for account, kids in self.discover():
            self.client.change_user(account.student_id)
            for child in kids:
                lines.append("")
                lines.append(f"{child.full_name} ({account.school_name})")
                kid_lines = self._today_lines(child, today)
                if kid_lines:
                    lines.extend(f"• {line}" for line in kid_lines)
                else:
                    lines.append("• אין עדכונים להיום")
        if len(lines) <= 1:
            lines.append("לא נמצאו ילדים.")
        return "\n".join(lines)

    def _today_lines(self, child: Child, today: str) -> list[str]:
        lines: list[str] = []

        # Messages / schedule changes / events / exams for today.
        try:
            cm = self.client.get_changes_and_messages_today(child)
            for label, key in (
                ("הודעה", "messages"),
                ("שינוי מערכת", "changes"),
                ("אירוע", "events"),
                ("מבחן", "exams"),
            ):
                for item in cm.get(key) or []:
                    lines.append(f"{label}: {_item_text(item)}")
        except WebtopError as exc:
            log.debug("changes/messages for %s failed: %s", child.full_name, exc)

        # Discipline events dated today.
        if self.config.watches("discipline_events"):
            try:
                for row in self.client.get_discipline_events(child):
                    if _date(row.get("eventDate")) == today:
                        subj = row.get("subjectName") or ""
                        line = f"{row.get('eventType') or 'משמעת'}: {subj}".strip()
                        lines.append(_with_comments(line, row))
            except WebtopError as exc:
                log.debug("discipline for %s failed: %s", child.full_name, exc)

        # Homework posted for today.
        if self.config.watches("homework"):
            try:
                seen_hw: set[str] = set()
                for row in self.client.get_homework(child):
                    hw = (row.get("homeworkData") or "").strip()
                    if not hw:
                        continue
                    # GetHomeWork repeats one assignment once per class hour.
                    line = f"שיעורי בית {row.get('lesson') or ''}: {hw}"
                    if line in seen_hw:
                        continue
                    seen_hw.add(line)
                    lines.append(line)
            except WebtopError as exc:
                log.debug("homework for %s failed: %s", child.full_name, exc)

        return lines

    # --- one polling pass ---

    def poll_once(self) -> list[Event]:
        first_run = self.state.is_first_run()
        if first_run:
            log.info("First run: recording a baseline, no notifications sent.")

        events: list[Event] = []
        grades: list[Event] = []
        for account, kids in self.discover():
            # Re-activate this account before its per-kid calls, because
            # discovery may have switched away from it.
            self.client.change_user(account.student_id)

            if self.config.watches("menu_counters"):
                # Real inbox messages and bell text replace the bare
                # "+N" counters. Fall back to a counter only if that
                # listing itself failed (or the bell rose with no new row).
                _inbox, inbox_ok = self._inbox_events(account)
                _notifs, notif_ok = self._notification_events(account)
                events += _inbox
                events += _notifs
                events += self._counter_events(
                    account,
                    include_messages=not inbox_ok,
                    include_notifications=not notif_ok,
                )

            for child in kids:
                if self.config.watches("discipline_events"):
                    events += self._discipline_events(child)
                if self.config.watches("grades"):
                    new_grades, valued = self._grade_events(child)
                    events += new_grades
                    grades += valued
                if self.config.watches("homework"):
                    events += self._homework_events(child)

        if first_run:
            to_send = []
        else:
            to_send = present_events(self._hold_grade_bells(events, grades))
        for ev in events:
            self.state.mark_seen(ev.key)

        if first_run:
            self.state.save()
            log.info("Baseline recorded (%d items).", len(events))
            return []

        if not to_send:
            self.state.save()
            log.info("No new events.")
            return []

        for ev in to_send:
            self.notifier.send(ev)
        # Save only after the group message is accepted. A failed send must
        # leave these keys unseen so the next poll retries them.
        if not self.notifier.flush():
            log.error(
                "Notification failed; %d event(s) left unseen and will be retried.",
                len(events),
            )
            return events
        self.state.save()
        return events

    # --- per-source detection ---

    def _new(self, key: str) -> bool:
        """True if this key has not been seen before (and remember nothing yet
        - marking happens after the whole pass)."""
        return not self.state.is_seen(key)

    def _discipline_events(self, child: Child) -> list[Event]:
        out: list[Event] = []
        try:
            rows = self.client.get_discipline_events(child)
        except WebtopError as exc:
            log.warning("discipline events for %s failed: %s",
                        child.full_name, exc)
            return out
        for row in rows:
            event_id = row.get("eventID")
            if event_id is None:
                continue
            # eventID rotates on Webtop (observed 2026-11-05: same "אי הכנת ש.ב"
            # note reappeared as 22744016 -> 22761506 -> 22796790 within ~30min).
            # Dedup on a content fingerprint, same pattern as inbox/bell rows.
            key = f"discipline:{child.full_name}:{event_id}"
            fp_key = f"discipline:{child.full_name}:fp:{discipline_fingerprint(row)}"
            code = row.get("eventCode")
            code_key = (
                f"discipline:{child.full_name}:code:{code}" if code else ""
            )
            if (
                self.state.is_seen(key)
                or self.state.is_seen(fp_key)
                or (code_key and self.state.is_seen(code_key))
                or legacy_seen(self.state, "discipline:", f":{event_id}")
            ):
                self.state.mark_seen(key)
                self.state.mark_seen(fp_key)
                if code_key:
                    self.state.mark_seen(code_key)
                continue
            details = _lesson_details(row)
            # Persist fingerprint keys up-front so a later rotated eventID for
            # the same note is treated as already seen even if flush fails mid-way.
            self.state.mark_seen(fp_key)
            if code_key:
                self.state.mark_seen(code_key)
            out.append(
                Event(
                    key=key,
                    kind="discipline",
                    child_name=child.full_name,
                    title=row.get("eventType") or "אירוע משמעת",
                    details=details,
                    when=_date(row.get("eventDate")),
                    extra=row,
                )
            )
        return out

    def _homework_events(self, child: Child) -> list[Event]:
        out: list[Event] = []
        try:
            rows = self.client.get_homework(child)
        except WebtopError as exc:
            log.warning("homework for %s failed: %s", child.full_name, exc)
            return out
        today = _school_today().isoformat()
        for row in rows:
            homework = (row.get("homeworkData") or "").strip()
            if not homework:
                continue
            lesson = row.get("lesson") or ""
            digest = _hash(lesson + homework)
            # The date is not part of the key: the same assignment is posted
            # on later days too, and child.id rotates.
            key = f"homework:{child.full_name}:{digest}"
            if (
                self.state.is_seen(key)
                or legacy_seen(self.state, "homework:", f":{digest}")
                or any(event.key == key for event in out)
            ):
                self.state.mark_seen(key)
                continue
            out.append(
                Event(
                    key=key,
                    kind="homework",
                    child_name=child.full_name,
                    title=f"שיעורי בית: {lesson}".strip(),
                    details=homework,
                    when=today,
                    extra=row,
                )
            )
        return out

    def _grade_events(self, child: Child) -> tuple[list[Event], list[Event]]:
        """(new grades, every graded row). Only rows with a value count:
        a row without one stays unseen and alerts once the value is posted."""
        new: list[Event] = []
        valued: list[Event] = []
        try:
            rows = self.client.get_grades(child)
        except WebtopError as exc:
            log.warning("grades for %s failed: %s", child.full_name, exc)
            return new, valued
        # Keyed by name + content: child.id and evaluationID both rotate.
        prefix = f"grades:{child.full_name}:"
        seeding = not self.state.has_prefix(prefix)
        for row in rows:
            if row.get("isDeleted") or not _grade_value(row):
                continue
            ev = grade_event(child, row)
            valued.append(ev)
            if seeding:
                # Historical backlog: record silently.
                self.state.mark_seen(ev.key)
            elif self._new(ev.key) and all(e.key != ev.key for e in new):
                new.append(ev)
        if seeding:
            # Sentinel so kids with zero grades aren't re-seeded every poll.
            self.state.mark_seen(f"{prefix}__seeded")
            log.info("Seeded %d existing grades for %s (no notifications).",
                     len(valued), rtl(child.full_name))
        return new, valued

    def _hold_grade_bells(self, events: list[Event], grades: list[Event],
                          now: dt.datetime | None = None) -> list[Event]:
        """Grade bells wait up to 6h for GetGrades to show the value.

        A bell whose grade has a value is dropped (the grade card carries
        it). After 6h without a value the bell goes out with a note.
        """
        now = now or dt.datetime.now(dt.timezone.utc)
        pending = self.state.pending
        out: list[Event] = []
        for ev in events:
            if is_grade_bell(ev):
                pending.setdefault(ev.key, {
                    "since": now.isoformat(), "event": dataclasses.asdict(ev),
                })
            else:
                out.append(ev)
        for key, item in list(pending.items()):
            bell = Event(**item["event"])
            if bell_grade_value(bell, grades):
                del pending[key]
            elif now - dt.datetime.fromisoformat(item["since"]) >= _GRADE_HOLD:
                del pending[key]
                bell.details = "\n".join(
                    p for p in (bell.details, _GRADE_NOT_YET) if p
                )
                out.append(bell)
        return out

    def _inbox_events(self, account: Account) -> tuple[list[Event], bool]:
        """New parent-inbox messages, with the opened body and file names.

        The first time an account's inbox is seen, current messages are
        recorded and not sent. Later polls notify only ids that were not
        in that baseline. Returns (events, ok). ok is False when the inbox
        could not be listed, so the caller can fall back to the unread
        counter.
        """
        prefix = f"inbox:{account.institution_code}:"
        try:
            rows = self.client.get_messages_inbox()
        except WebtopError as exc:
            log.warning("inbox for %s failed: %s", account.school_name, exc)
            return [], False
        if not self.state.has_prefix(prefix):
            for row in rows:
                message_id = row.get("messageId")
                if not message_id:
                    continue
                self.state.mark_seen(f"{prefix}{message_id}")
                self.state.mark_seen(f"{prefix}fp:{inbox_fingerprint(row)}")
            self.state.mark_seen(f"{prefix}__seeded")
            log.info(
                "Seeded %d existing inbox messages for %s (no notifications).",
                len(rows), rtl(account.school_name),
            )
            return [], True

        fresh: list[dict] = []
        seen_in_page: set[str] = set()
        skipped_old = 0
        for row in rows:
            message_id = row.get("messageId")
            if not message_id or message_id in seen_in_page:
                continue
            seen_in_page.add(message_id)
            id_key = f"{prefix}{message_id}"
            fp_key = f"{prefix}fp:{inbox_fingerprint(row)}"
            # messageId is encrypted and rotates (observed nightly). The
            # fingerprint is subject + sender + date, which stays put.
            if self.state.is_seen(id_key) or self.state.is_seen(fp_key):
                self.state.mark_seen(id_key)
                self.state.mark_seen(fp_key)
                continue
            if not is_recent_school_day(row.get("sendingDate"), _MAX_NOTIFY_AGE_DAYS):
                self.state.mark_seen(id_key)
                self.state.mark_seen(fp_key)
                skipped_old += 1
                continue
            fresh.append(row)
        if skipped_old:
            log.info(
                "Skipped %d old inbox message(s) for institution %s.",
                skipped_old, account.institution_code,
            )
        # Cap one poll so a short backlog cannot become a huge message.
        # Older rows were already recorded above and will not be retried.
        out: list[Event] = []
        for row in fresh[:5]:
            message_id = row["messageId"]
            detail: dict = {}
            try:
                detail = self.client.get_inbox_message(message_id)
            except WebtopError as exc:
                log.warning("opening message for %s failed: %s",
                            account.school_name, exc)
            self.state.mark_seen(f"{prefix}fp:{inbox_fingerprint(row)}")
            out.append(inbox_message_event(account, row, detail))
        return out, True

    def _notification_events(self, account: Account) -> tuple[list[Event], bool]:
        """New bell-preview rows, with the message text.

        The first time an account's bell is seen, current rows are recorded
        and not sent. Later polls notify only new ids. Returns (events, ok).
        ok is False when the preview could not be listed, or the unread
        count rose but none of the preview rows are new, so the caller can
        fall back to the "+N" counter.
        """
        prefix = f"notif:{account.institution_code}:"
        try:
            data = self.client.get_preview_notifications()
        except WebtopError as exc:
            log.warning("notifications for %s failed: %s",
                        account.school_name, exc)
            return [], False
        rows = flatten_notifications(data)
        if not self.state.has_prefix(prefix):
            seeded = 0
            for row in rows:
                nid = notification_id(row)
                if not nid:
                    continue
                self.state.mark_seen(f"{prefix}{nid}")
                if notification_text(row):
                    self.state.mark_seen(
                        f"{prefix}fp:{notification_fingerprint(row)}"
                    )
                seeded += 1
            self.state.mark_seen(f"{prefix}__seeded")
            log.info(
                "Seeded %d existing bell items for %s (not sent).",
                seeded, rtl(account.school_name),
            )
            return [], True

        fresh: list[dict] = []
        seen_in_page: set[str] = set()
        for row in rows:
            nid = notification_id(row)
            if not nid or nid in seen_in_page:
                continue
            seen_in_page.add(nid)
            text_body = notification_text(row)
            id_key = f"{prefix}{nid}"
            fp_key = f"{prefix}fp:{notification_fingerprint(row)}" if text_body else ""
            if self.state.is_seen(id_key) or (fp_key and self.state.is_seen(fp_key)):
                self.state.mark_seen(id_key)
                if fp_key:
                    self.state.mark_seen(fp_key)
                continue
            if not text_body:
                continue
            when = row.get("date") or row.get("notificationDate")
            if not is_recent_school_day(when, _MAX_NOTIFY_AGE_DAYS):
                self.state.mark_seen(id_key)
                self.state.mark_seen(fp_key)
                continue
            fresh.append(row)
        out: list[Event] = []
        for row in fresh[:5]:
            self.state.mark_seen(f"{prefix}fp:{notification_fingerprint(row)}")
            out.append(notification_event(account, row))

        previous = int(
            (self.state.counters.get(str(account.institution_code)) or {})
            .get("unreadNotifications") or 0
        )
        try:
            counters = self.client.get_menu_counters()
        except WebtopError:
            counters = {}
        now = int((counters or {}).get("unreadNotifications") or 0)
        if now > previous and not fresh:
            return [], False
        hidden = (now - previous) - len(fresh) if now > previous else 0
        if hidden > 0:
            out.append(
                Event(
                    key=f"counter:{account.institution_code}:unreadNotifications:{now}:overflow",
                    kind="notifications",
                    child_name=account.school_name,
                    title=f"ועוד {hidden} התראות שלא נכנסו לרשימה (סה\"כ {now})",
                    details="",
                )
            )
        return out, True

    def _counter_events(self, account: Account,
                        include_messages: bool = True,
                        include_notifications: bool = True) -> list[Event]:
        out: list[Event] = []
        try:
            counters = self.client.get_menu_counters()
        except WebtopError as exc:
            log.warning("counters for %s failed: %s",
                        account.school_name, exc)
            return out

        acc_key = str(account.institution_code)
        previous = self.state.counters.get(acc_key, {})
        self.state.counters[acc_key] = counters  # always store latest

        watched: dict[str, str] = {}
        if include_notifications:
            watched["unreadNotifications"] = "התראות חדשות"
        if include_messages:
            watched["unreadMessages"] = "הודעות חדשות"
        for field_name, label in watched.items():
            now = int(counters.get(field_name, 0) or 0)
            before = int(previous.get(field_name, 0) or 0)
            if now > before:
                delta = now - before
                # Counter events are de-duped by (account, field, value) so a
                # rise to N only ever notifies once.
                key = f"counter:{acc_key}:{field_name}:{now}"
                if not self._new(key):
                    continue
                out.append(
                    Event(
                        key=key,
                        kind="counters",
                        child_name=account.school_name,
                        title=f"{label}: +{delta} (total {now})",
                        details="",
                    )
                )
        return out



_MESSAGE_BODY_LIMIT = 1500

# Inbox / bell rows older than this (Israel calendar days) are recorded and
# not sent. Webtop re-encrypts ids about once a day; without the cutoff the
# whole first inbox page is delivered again, five messages at a time.
_MAX_NOTIFY_AGE_DAYS = 2
_SCHOOL_TZ = ZoneInfo("Asia/Jerusalem")

# A grade bell often arrives before GetGrades shows the value.
_GRADE_HOLD = dt.timedelta(hours=6)
_GRADE_NOT_YET = "הציון עדיין לא פורסם — נעדכן כשיתפרסם"

_NOTIF_BUCKETS = (
    "personalNotifications",
    "pedegogicalNotification",
    "systemMessages",
    "systemNotifications",
)


def present_events(events: list[Event]) -> list[Event]:
    """What actually goes into the WhatsApp message.

    Same-lesson behavior marks collapse into one block. Homework for the same
    kid + subject keeps the longest text. Grades for the same kid + subject +
    teacher collapse into one block. A bell row that only repeats a behavior
    mark, homework card, or grade already in this poll is dropped.
    """
    discipline = [ev for ev in events if ev.kind == "discipline"]
    homework = [ev for ev in events if ev.kind == "homework"]
    grades = [ev for ev in events if ev.kind == "grades"]
    visible: list[Event] = []
    for ev in events:
        if ev.kind == "notifications" and (
            notification_repeats_discipline(ev, discipline)
            or notification_repeats_homework(ev, homework)
            or notification_repeats_grades(ev, grades)
        ):
            continue
        visible.append(ev)
    return group_grade_events(
        group_homework_events(group_discipline_events(visible))
    )


def _discipline_group_key(ev: Event) -> tuple:
    extra = ev.extra or {}
    return (
        ev.child_name,
        ev.when,
        extra.get("subjectName") or "",
        extra.get("teacherName") or "",
        str(extra.get("hourNum") or ""),
    )


def group_discipline_events(events: list[Event]) -> list[Event]:
    """One card per kid + day + subject + teacher + lesson."""
    buckets: dict[tuple, list[Event]] = {}
    for ev in events:
        if ev.kind != "discipline":
            continue
        buckets.setdefault(_discipline_group_key(ev), []).append(ev)
    emitted: set[tuple] = set()
    out: list[Event] = []
    for ev in events:
        if ev.kind != "discipline":
            out.append(ev)
            continue
        key = _discipline_group_key(ev)
        if key in emitted:
            continue
        emitted.add(key)
        out.append(_merge_discipline(buckets[key]))
    return out


def _merge_discipline(rows: list[Event]) -> Event:
    if len(rows) == 1:
        return rows[0]
    first = rows[0]
    extra = first.extra or {}
    subject = extra.get("subjectName") or ""
    teacher = extra.get("teacherName") or ""
    hour = extra.get("hourNum")
    title_bits = [subject]
    if _positive_hour(hour):
        title_bits.append(f"שיעור {int(hour)}")
    title = " · ".join(bit for bit in title_bits if bit) or first.title
    types: list[str] = []
    for row in rows:
        label = (row.title or "").strip()
        if label and label not in types:
            types.append(label)
    lines: list[str] = []
    if teacher:
        lines.append(teacher)
    lines.extend(f"• {label}" for label in types)
    return Event(
        key=first.key,
        kind="discipline",
        child_name=first.child_name,
        title=title,
        details="\n".join(lines),
        when=first.when,
        extra=extra,
    )


def notification_repeats_discipline(ev: Event, discipline: list[Event]) -> bool:
    """True when a bell row is the same behavior mark already in this poll."""
    if (ev.extra or {}).get("moduleName") != "lessonEvents":
        return False
    text = "\n".join(part for part in (ev.title, ev.details) if part)
    for other in discipline:
        first = (other.child_name or "").split(" ")[0]
        event_type = other.title or ""
        subject = (other.extra or {}).get("subjectName") or ""
        if not first or not event_type:
            continue
        if first in text and event_type in text and (not subject or subject in text):
            return True
    return False


def _homework_lesson(ev: Event) -> str:
    title = (ev.title or "").strip()
    prefix = "שיעורי בית:"
    if title.startswith(prefix):
        return title[len(prefix):].strip()
    return title


def _norm_hw(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").replace("-", " ")).strip()


def group_homework_events(events: list[Event]) -> list[Event]:
    """One card per kid + subject; keep the longest assignment text.

    Webtop often posts the same subject homework on consecutive periods, then
    edits it. Without collapsing, the WhatsApp update lists nearly-identical
    cards back to back.
    """
    buckets: dict[tuple[str, str], list[Event]] = {}
    for ev in events:
        if ev.kind != "homework":
            continue
        buckets.setdefault((ev.child_name or "", _homework_lesson(ev)), []).append(ev)

    chosen: dict[tuple[str, str], Event | None] = {}
    keep_all: set[tuple[str, str]] = set()
    for key, rows in buckets.items():
        longest = max(rows, key=lambda r: len(_norm_hw(r.details)))
        longest_n = _norm_hw(longest.details)
        if all((not _norm_hw(r.details)) or _norm_hw(r.details) in longest_n
               for r in rows):
            chosen[key] = longest
        else:
            keep_all.add(key)

    emitted: set[str] = set()
    out: list[Event] = []
    for ev in events:
        if ev.kind != "homework":
            out.append(ev)
            continue
        key = (ev.child_name or "", _homework_lesson(ev))
        if key in keep_all:
            if ev.key in emitted:
                continue
            emitted.add(ev.key)
            out.append(ev)
            continue
        best = chosen[key]
        assert best is not None
        if best.key in emitted:
            continue
        emitted.add(best.key)
        out.append(best)
    return out


def notification_repeats_homework(ev: Event, homework: list[Event]) -> bool:
    """True when a bell row is the same homework already in this poll."""
    module = (ev.extra or {}).get("moduleName") or ""
    text = "\n".join(part for part in (ev.title, ev.details) if part)
    text_n = _norm_hw(text)
    looks_like_hw = (
        "שיעורי בית" in text_n
        or "שיעוריבית" in text_n.replace(" ", "")
    )
    if module == "lessonSubjectHomework":
        looks_like_hw = True
    elif module and module != "lessonSubjectHomework":
        return False
    if not looks_like_hw:
        return False

    for other in homework:
        first = (other.child_name or "").split(" ")[0]
        lesson = _homework_lesson(other)
        body = _norm_hw(other.details)
        if not first or first not in text:
            continue
        if lesson and lesson not in text:
            continue
        if body and body in text_n:
            return True
        # Bell often wraps the assignment in quotes and may include period info.
        for chunk in re.findall(r'["\'\u201c\u201d]([^"\'\u201c\u201d]{4,})["\'\u201c\u201d]', text):
            chunk_n = _norm_hw(chunk)
            if chunk_n and (chunk_n in body or body in chunk_n):
                return True
        if body:
            compact_text = text_n.replace(" ", "")
            for part in (other.details or "").splitlines():
                part_n = _norm_hw(part)
                if len(part_n) >= 12 and part_n.replace(" ", "") in compact_text:
                    return True
        if lesson:
            return True
    return False


def notification_repeats_grades(ev: Event, grades: list[Event]) -> bool:
    """True when a bell row only announces a grade already in this poll."""
    if not grades:
        return False
    module = (ev.extra or {}).get("moduleName") or ""
    text = "\n".join(part for part in (ev.title, ev.details) if part)
    looks_like_grade = (
        module == "grades"
        or "נרשם לך ציון" in text
        or "ציון ב" in text
    )
    if not looks_like_grade:
        return False
    for other in grades:
        first = (other.child_name or "").split(" ")[0]
        if not first or first not in text:
            continue
        subject = _grade_subject(other)
        eval_title = ((other.extra or {}).get("title") or "").strip()
        if eval_title and eval_title in text:
            return True
        if subject and subject in text:
            return True
        if module == "grades":
            return True
    return False


def is_grade_bell(ev: Event) -> bool:
    return ev.kind == "notifications" and (
        (ev.extra or {}).get("moduleName") == "grades"
        or "נרשם לך ציון" in (ev.title or "")
    )


def bell_grade_value(bell: Event, grades: list[Event]) -> str:
    """The value of the graded row this bell announces, or ""."""
    text = "\n".join(p for p in (bell.title, bell.details) if p)
    day = re.search(r"\d{2}/\d{2}/\d{4}", text)
    for other in grades:
        first = (other.child_name or "").split(" ")[0]
        if not first or first not in text:
            continue
        if day and other.when and _short_date(other.when) != _short_date(day.group()):
            continue
        eval_title = ((other.extra or {}).get("title") or "").strip()
        subject = _grade_subject(other)
        if (eval_title and eval_title in text) or (subject and subject in text):
            value = _grade_value(other.extra or {})
            if value:
                return value
    return ""


def grade_fingerprint(row: dict) -> str:
    """Stable id for a grade row. evaluationID / child id can rotate."""
    return _hash("|".join(str(row.get(k) or "").strip() for k in (
        "subject", "title", "date", "teacherFirstName", "teacherLastName",
    )))


def grade_event(child: Child, row: dict) -> Event:
    details: list[str] = []
    teacher = " ".join(
        p for p in (row.get("teacherFirstName"), row.get("teacherLastName")) if p
    )
    if teacher:
        details.append(teacher)
    weight = row.get("weight")
    if weight:
        details.append(f"משקל {weight}")
    details.extend(_comments(row))
    extra = dict(row)
    extra["school_name"] = child.school_name
    return Event(
        key=f"grades:{child.full_name}:{grade_fingerprint(row)}",
        kind="grades",
        child_name=child.full_name,
        title=f"{row.get('subject') or ''} — {_grade_display(row)}".strip(),
        details=" | ".join(details),
        when=_date(row.get("date")),
        extra=extra,
    )


def _grade_subject(ev: Event) -> str:
    extra = ev.extra or {}
    subject = (extra.get("subject") or "").strip()
    if subject:
        return subject
    title = ev.title or ""
    if " — " in title:
        return title.split(" — ", 1)[0].strip()
    return title.strip()


def _grade_teacher(ev: Event) -> str:
    extra = ev.extra or {}
    teacher = " ".join(
        p for p in (extra.get("teacherFirstName"),
                    extra.get("teacherLastName")) if p
    ).strip()
    if teacher:
        return teacher
    # Fallback: first pipe-segment of the pre-group details line.
    details = (ev.details or "").split("|", 1)[0].strip()
    return details


def _grade_group_key(ev: Event) -> tuple:
    return (
        ev.child_name or "",
        _grade_subject(ev),
        _grade_teacher(ev),
        (ev.extra or {}).get("school_name") or "",
    )


def _short_date(value: str) -> str:
    """2026-11-20 / 20/11/2026 / 2026-11-20T00:00:00 -> 20/11."""
    text = (value or "").strip()
    if not text:
        return ""
    if "T" in text:
        text = text.split("T", 1)[0]
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        _y, m, d = text.split("-")
        return f"{d}/{m}"
    if re.fullmatch(r"\d{2}/\d{2}/\d{4}", text):
        d, m, _y = text.split("/")
        return f"{d}/{m}"
    if re.fullmatch(r"\d{2}/\d{2}", text):
        return text
    return text


def _grade_bullet(ev: Event) -> str:
    extra = ev.extra or {}
    eval_title = (extra.get("title") or "").strip()
    grade_str = _grade_display(extra) if extra else ""
    if not grade_str and " — " in (ev.title or ""):
        grade_str = ev.title.split(" — ", 1)[1].strip()
    when = _short_date(ev.when or _date(extra.get("date")))
    head = eval_title or _grade_subject(ev) or "ציון"
    bit = head
    if when:
        bit = f"{bit} {when}"
    if grade_str:
        bit = f"{bit} — {grade_str}"
    extras: list[str] = []
    weight = extra.get("weight")
    if weight:
        extras.append(f"משקל {weight}")
    for comment in _comments(extra):
        if comment and comment not in extras:
            extras.append(comment)
    if extras:
        bit = f"{bit} | {' | '.join(extras)}"
    return f"• {bit}"


def group_grade_events(events: list[Event]) -> list[Event]:
    """One card per kid + subject + teacher; bullets for each evaluation."""
    buckets: dict[tuple, list[Event]] = {}
    for ev in events:
        if ev.kind != "grades":
            continue
        buckets.setdefault(_grade_group_key(ev), []).append(ev)

    emitted: set[tuple] = set()
    out: list[Event] = []
    for ev in events:
        if ev.kind != "grades":
            out.append(ev)
            continue
        key = _grade_group_key(ev)
        if key in emitted:
            continue
        emitted.add(key)
        rows = buckets[key]
        # Stable order: by evaluation date then key.
        rows = sorted(rows, key=lambda r: (r.when or "", r.key))
        first = rows[0]
        subject = _grade_subject(first)
        teacher = _grade_teacher(first)
        school = (first.extra or {}).get("school_name") or ""
        child = first.child_name or ""
        if school and school not in child:
            child_line = f"{child} · {school}"
        else:
            child_line = child
        title = subject
        if teacher:
            title = f"{subject} ({teacher})" if subject else teacher
        out.append(
            Event(
                key=first.key,
                kind="grades",
                child_name=child_line,
                title=title,
                details="\n".join(_grade_bullet(r) for r in rows),
                when="",
                extra=first.extra,
            )
        )
    return out


def flatten_notifications(data: dict) -> list[dict]:
    rows: list[dict] = []
    for name in _NOTIF_BUCKETS:
        value = data.get(name)
        if isinstance(value, dict):
            value = [value]
        if not isinstance(value, list):
            continue
        for row in value:
            if isinstance(row, dict):
                rows.append(row)
    return rows


def notification_id(row: dict) -> str:
    for key in ("itemId", "resultId", "messageId"):
        val = row.get(key)
        if val is not None and str(val).strip() not in ("", "0", "None"):
            return str(val).strip()
    val = row.get("id")
    if val is not None and str(val).strip() not in ("", "0", "None"):
        return str(val).strip()
    return ""


def legacy_seen(state: State, prefix: str, suffix: str) -> bool:
    """True if a seen key from an older id scheme matches this event."""
    return any(
        key.startswith(prefix) and key.endswith(suffix)
        for key in state.seen_keys
    )


def _school_today() -> dt.date:
    return dt.datetime.now(_SCHOOL_TZ).date()


def is_recent_school_day(value: object, max_age_days: int) -> bool:
    """True when ``value`` is today or within ``max_age_days`` in Israel.

    A missing or unparseable date is treated as recent so a new row is not
    dropped just because the field was empty.
    """
    day = _date(value)
    if not day:
        return True
    try:
        sent = dt.date.fromisoformat(day)
    except ValueError:
        return True
    return (_school_today() - sent).days <= max_age_days



def discipline_fingerprint(row: dict) -> str:
    """Stable id for a discipline row. eventID itself rotates."""
    when = _date(row.get("eventDate"))
    etype = (row.get("eventType") or "").strip()
    subject = (row.get("subjectName") or "").strip()
    teacher = (row.get("teacherName") or "").strip()
    hour = str(row.get("hourNum") or "")
    study_group = str(row.get("studyGroupID") or "")
    period = str(row.get("periodId") or "")
    return _hash("|".join((when, etype, subject, teacher, hour, study_group, period)))

def inbox_fingerprint(row: dict) -> str:
    """Stable id for an inbox row. messageId itself rotates."""
    when = _date(row.get("sendingDate"))
    subject = (row.get("subject") or "").strip()
    sender = " ".join(
        part for part in (row.get("student_F_name"), row.get("student_L_name"))
        if part
    ).strip()
    attached = "1" if row.get("filesWereAttached") else "0"
    return _hash("|".join((when, subject, sender, attached)))


def notification_fingerprint(row: dict) -> str:
    """Stable id for a bell row. itemId itself rotates."""
    when = _date(row.get("date") or row.get("notificationDate"))
    return _hash(when + "\n" + notification_text(row))


def notification_text(row: dict) -> str:
    for key in ("message", "title", "subject", "body", "notificationText"):
        val = row.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def notification_event(account: Account, row: dict) -> Event:
    """One WhatsApp block: the bell text, not the unread count."""
    message = notification_text(row)
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    title = lines[0] if lines else "התראה חדשה"
    details = "\n".join(lines[1:])
    when = _date(row.get("date") or row.get("notificationDate"))
    return Event(
        key=f"notif:{account.institution_code}:{notification_id(row)}",
        kind="notifications",
        child_name=account.school_name,
        title=title,
        details=details,
        when=when,
        extra=row,
    )


def _positive_hour(hour: object) -> bool:
    if isinstance(hour, str) and hour.isdigit():
        hour = int(hour)
    return isinstance(hour, int) and not isinstance(hour, bool) and hour > 0


def _lesson_details(row: dict) -> str:
    subject = row.get("subjectName") or ""
    teacher = row.get("teacherName") or ""
    text = " / ".join(part for part in (subject, teacher) if part)
    hour = row.get("hourNum")
    if _positive_hour(hour):
        lesson = f"שיעור {int(hour)}"
        text = f"{text} · {lesson}" if text else lesson
    return _with_comments(text, row)


def html_to_text(raw: str) -> str:
    """Plain text for a Webtop message body (HTML from the editor)."""
    text = re.sub(r"(?i)<br\s*/?>", "\n", raw)
    text = re.sub(r"(?i)</p>", "\n", text)
    text = re.sub(r"(?i)</li>", "\n", text)
    text = re.sub(r"(?i)<li[^>]*>", "• ", text)
    text = re.sub(r"<[^>]+>", "", text)
    text = unescape(text).replace("\xa0", " ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    lines = [line.strip() for line in text.splitlines()]
    return "\n".join(line for line in lines if line).strip()


def inbox_message_event(account: Account, header: dict, detail: dict) -> Event:
    """One WhatsApp block: subject, sender, body, attachment names."""
    message = (detail or {}).get("messageData") or {}
    subject = (message.get("subject") or header.get("subject") or "הודעה").strip()
    sender = " ".join(
        part for part in (
            message.get("privateName") or header.get("student_F_name"),
            message.get("lastName") or header.get("student_L_name"),
        ) if part
    ).strip()
    when = _date(message.get("sendingDate") or header.get("sendingDate"))
    body = html_to_text(message.get("messageContent") or "")
    if len(body) > _MESSAGE_BODY_LIMIT:
        body = body[:_MESSAGE_BODY_LIMIT].rstrip() + "…"
    if not body:
        body = "לא הצלחתי לקרוא את תוכן ההודעה."

    files: list[str] = []
    for item in message.get("filesList") or []:
        if isinstance(item, dict):
            name = (item.get("fileName") or "").strip()
            if name and name not in files:
                files.append(name)
    parts = []
    if sender:
        parts.append(f"מאת {sender}")
    parts.append(body)
    if files:
        parts.append("קבצים:\n" + "\n".join(f"• {name}" for name in files))
    elif header.get("filesWereAttached"):
        parts.append("יש קבצים מצורפים.")

    return Event(
        key=f"inbox:{account.institution_code}:{header.get('messageId')}",
        kind="messages",
        child_name=account.school_name,
        title=subject,
        details="\n\n".join(parts),
        when=when,
    )


def _grade_value(row: dict) -> str:
    """Numeric grade, translated value or assessment; "" when not posted."""
    for key in ("grade", "gradeTranslation", "assessment"):
        val = row.get(key)
        if val is not None and str(val).strip():
            return str(val).strip()
    return ""


def _grade_display(row: dict) -> str:
    return _grade_value(row) or "טרם נמסר"


_COMMENT_KEYS = (
    "remark",
    "justifiedRemark",
    "comment",
    "componentComment",
    "reExaminationNote",
)


def _comments(row: dict) -> list[str]:
    """Teacher comments attached to a row, when the school filled them in."""
    found: list[str] = []
    for key in _COMMENT_KEYS:
        val = row.get(key)
        if isinstance(val, str):
            text = val.strip()
            if text and text not in found:
                found.append(text)
    return found


def _with_comments(text: str, row: dict) -> str:
    extra = [c for c in _comments(row) if c != text]
    if not extra:
        return text
    if not text:
        return " — ".join(extra)
    return f"{text} — {' — '.join(extra)}"


def _item_text(item: object) -> str:
    """Best-effort short text for a message/change/event/exam dict whose exact
    schema we don't fully know. A separate teacher comment is appended."""
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        primary = ""
        for key in ("title", "subject", "subjectName", "messageTitle",
                    "name", "text", "description", "lessonSubject"):
            val = item.get(key)
            if isinstance(val, str) and val.strip():
                primary = val.strip()
                break
        if not primary:
            for val in item.values():
                if isinstance(val, str) and val.strip():
                    primary = val.strip()
                    break
        return _with_comments(primary, item)
    return str(item)


def _date(value: object) -> str:
    """Trim Webtop's ISO datetime (e.g. 2026-05-28T00:00:00) to a date."""
    if isinstance(value, str) and "T" in value:
        return value.split("T", 1)[0]
    return value if isinstance(value, str) else ""


def run_loop(monitor: Monitor, interval_seconds: int, once: bool = False) -> None:
    import time

    if monitor.config.summary_on_start:
        try:
            monitor.startup_summary()
        except AuthError as exc:
            log.error("Auth problem: %s", exc)
            if once:
                raise
        except Exception as exc:
            log.exception("Startup summary failed: %s", exc)

    while True:
        try:
            monitor.poll_once()
        except AuthError as exc:
            log.error("Auth problem: %s", exc)
            if once:
                raise
        except Exception as exc:  # keep the loop alive on transient failures
            log.exception("Poll failed: %s", exc)
            if once:
                raise
        if once:
            return
        log.info("Sleeping %ds...", interval_seconds)
        time.sleep(interval_seconds)
