"""Entry point: poll Webtop for new school events across all your kids.

Usage:
    python main.py                 # run continuously, polling on an interval
    python main.py --once          # single pass (good for cron)
    python main.py --config x.yaml # use a different config file
"""

from __future__ import annotations

import argparse
import logging
import sys

from webtop_monitor.client import AuthError, WebtopClient
from webtop_monitor.config import load_config
from webtop_monitor.display import configure as configure_display
from webtop_monitor.monitor import Monitor, run_loop
from webtop_monitor.notifier import build_notifier
from webtop_monitor.state import State


def main() -> int:
    parser = argparse.ArgumentParser(description="Webtop school event monitor")
    parser.add_argument("--config", default="config.yaml",
                        help="path to config file (default: config.yaml)")
    parser.add_argument("--once", action="store_true",
                        help="run a single poll and exit")
    parser.add_argument("--daily-summary", action="store_true",
                        help="send today's schedule/homework summary via the "
                             "notifier and exit (no event polling)")
    parser.add_argument("-v", "--verbose", action="store_true",
                        help="debug logging")
    args = parser.parse_args()

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    log = logging.getLogger("webtop")

    try:
        config = load_config(args.config)
    except (FileNotFoundError, ValueError) as exc:
        log.error("%s", exc)
        return 2

    configure_display(config.rtl_console)
    if args.daily_summary:
        config.summary_on_start = False
    client = WebtopClient(config.base_url, config.web_origin, config.cookie,
                          username=config.username, password=config.password,
                          session_ttl_seconds=config.session_ttl_seconds)
    state = State(config.state_file)
    notifier = build_notifier(config.notifier, config.notify_target,
                              dry_run=config.notifier_dry_run)
    monitor = Monitor(config, client, state, notifier)

    if args.daily_summary:
        try:
            text = monitor.daily_summary()
            notifier.send_raw(text)
        except AuthError as exc:
            log.error("Auth problem: %s", exc)
            return 1
        except Exception as exc:
            log.exception("Daily summary failed: %s", exc)
            return 1
        return 0

    try:
        run_loop(monitor, config.poll_interval_seconds, once=args.once)
    except AuthError as exc:
        log.error("Stopped: %s", exc)
        return 1
    except KeyboardInterrupt:
        log.info("Bye.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
