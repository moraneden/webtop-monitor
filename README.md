# Webtop School Monitor

A small Python app that watches your kids' [Webtop / smartschool](https://webtop.smartschool.co.il)
parent account and "reacts" to new school events (behavior/discipline notes,
homework, new messages and notifications). WhatsApp delivery is intentionally
left as a stub for now, so today it just logs each new event to the console.

It handles **multiple kids across multiple schools** automatically: it lists
every account on your parent login, switches into each one, and discovers all
the children under it.

## How it works

```
login session (browser cookie)
        |
  GetMultipleUsersForUser   -> your accounts (one per school)
        |  for each account: ChangeUser
  InitDashboard             -> the kids under that account
        |  for each kid:
  GetPupilDiciplineEvents   -> lateness / missing homework / behavior
  GetGrades                 -> new grades (ציונים שוטפים)
  GetHomeWork               -> homework posted
  GetMenuCounters           -> unread messages / notifications (per account)
        |
  diff vs state.json  ->  only NEW things  ->  Notifier (console; WhatsApp later)
```

Each event has a stable key, saved in `state.json`, so you're notified exactly
once. The very first run just records a baseline (no flood of old events);
grades seed their own baseline per kid the first time `watch.grades` is
enabled, so only grades posted afterwards notify.

### Grades (watch.grades)

Uses `dashboard/GetGrades` with `{id, ClassCode}` (same session state as the
other dashboard endpoints). Each row is keyed by `evaluationID`, so a grade
notifies once. The first time grades are fetched for a kid, existing grades
are recorded into `state.json` silently — no WhatsApp flood of the backlog.

## Setup

```bash
cd webtop_monitor
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp config.example.yaml config.yaml
```

### Authentication

Preferred: set `username` + `password` in `config.yaml`. The client then logs in
directly via the Webtop `LoginByUserNameAndPassword` API (spoofed
`deviceDataJson` + stable `UniqueId`, empty captcha — no reCAPTCHA needed),
stores the returned `webToken` cookie in the session jar, and automatically
re-logins on HTTP 401/403 or when the session is older than
`session_ttl_seconds` (default 3h), with exponential backoff between login
attempts. No more manual cookie refreshing.

Fallback (still works): paste the browser `cookie:` header into `config.yaml`
under `cookie:`

Webtop's login is protected by Google reCAPTCHA, so this app does **not** log
in with a username/password. Instead it reuses your browser session:

1. Log in to <https://webtop.smartschool.co.il> in Chrome.
2. Open DevTools (F12) -> **Network**.
3. Click any request to `webtopserver.smartschool.co.il`.
4. In **Request Headers**, copy the whole value of the `cookie:` header.
5. Paste it into `config.yaml` under `cookie:`.

The cookie expires after a while. When you start seeing "session cookie is
probably expired", repeat the steps above.

## Run

```bash
python main.py --once     # single pass, good for cron
python main.py            # run forever, polling every poll_interval_seconds
python main.py -v         # verbose / debug logging
```

Example cron entry (every 15 minutes):

```
*/15 * * * * cd /path/to/webtop_monitor && .venv/bin/python main.py --once >> monitor.log 2>&1
```

## Adding WhatsApp later

Implement `WhatsAppNotifier.send()` in `webtop_monitor/notifier.py` and set
`notifier: whatsapp` in `config.yaml`. The rest of the app already calls
`send(event)` for every new event, so nothing else needs to change.

## Files

| File | Purpose |
|------|---------|
| `webtop_monitor/client.py` | HTTP wrapper for the Webtop API |
| `webtop_monitor/monitor.py` | discovery + polling + diffing |
| `webtop_monitor/state.py` | "already seen" store (`state.json`) |
| `webtop_monitor/notifier.py` | console notifier + WhatsApp stub |
| `webtop_monitor/models.py` | data classes (`Account`, `Child`, `Event`) |
| `webtop_monitor/config.py` | config loading |
| `main.py` | entry point |

## Production deployment (systemd user units)

Created 2026-10-23 in `~/.config/systemd/user/`:

| Unit | Purpose | Schedule |
|------|---------|----------|
| `webtop-monitor.service` / `.timer` | `main.py --once` — poll for new events, WhatsApp-notify only new ones (dedup via shared `state.json`) | every 5 min (`OnCalendar=*:0/5`, `Persistent=true`) |
| `webtop-daily-summary.service` / `.timer` | `main.py --daily-summary` — today's schedule/homework to the WhatsApp group | **timer disabled 2026-12-03** — on request only: `systemctl --user start webtop-daily-summary.service` |

### Ops

- Status/next runs: `systemctl --user list-timers 'webtop-*'`
- Logs: `journalctl --user -u webtop-monitor.service -n 30 --no-pager` (same for the summary unit)
- Stop (no more messages): `systemctl --user stop webtop-monitor.timer webtop-daily-summary.timer`
- Disable (survives reboot off): `systemctl --user disable --now webtop-monitor.timer webtop-daily-summary.timer`
- One-off manual poll: `systemctl --user start webtop-monitor.service`
- After editing units: `systemctl --user daemon-reload`
- Credentials come from `.env` next to `config.yaml` (loaded by the app itself, not systemd) — never copy them into unit files.

## Security note

`config.yaml`, `state.json`, and `*.har` are gitignored: the cookie is a live
credential and the HAR you recorded contains your password, login tokens, and
your kids' phone numbers. Keep them out of source control, and consider
rotating your Webtop password since it appears in the recorded HAR.
