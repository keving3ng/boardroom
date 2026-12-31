"""Alerts for the two loops that retry forever: the Telegram bot's polling and the Workbench sync.

The collector watchdog runs these checks on its own thread, so a loop that hangs or dies is seen as well as
one that keeps failing. A loop that is turned off wants no alert, which closes one left open from before.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from typing import Any, Callable

from boardroom import collectors, sync, telegram
from boardroom.okr_rules import parse_time

TELEGRAM_DOWN = "telegram_down"
SYNC_DOWN = "sync_down"
TELEGRAM_JOB = "telegram-bot"
SYNC_JOB = "workbench-sync"
TELEGRAM_SILENT_FOR = timedelta(minutes=5)
SYNC_MISSED_INTERVALS = 2
# The second run after a success is due exactly two intervals later; this lets it finish before the alert.
SYNC_GRACE = timedelta(seconds=30)
WATCHED_SINCE = "watched_since"

Check = Callable[[sqlite3.Connection, datetime], list[dict[str, Any]]]


def checks(telegram_on: bool, sync_interval: float | None) -> tuple[Check, Check]:
    """The checks for this process. sync_interval is None when the sync is off."""

    def telegram_check(connection: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
        problem = telegram_problem(connection, now) if telegram_on else None
        return reconcile(connection, TELEGRAM_DOWN, TELEGRAM_JOB, problem, now)

    def sync_check(connection: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
        problem = None if sync_interval is None else sync_problem(connection, now, sync_interval)
        return reconcile(connection, SYNC_DOWN, SYNC_JOB, problem, now)

    return telegram_check, sync_check


def reconcile(
    connection: sqlite3.Connection, kind: str, job: str, problem: str | None, now: datetime
) -> list[dict[str, Any]]:
    return collectors.reconcile_alerts(connection, kind, {} if problem is None else {job: problem}, now)


def telegram_problem(connection: sqlite3.Connection, now: datetime) -> str | None:
    last_poll = telegram.get_state(connection, "last_poll_at")
    since = parse_time(last_poll or telegram.get_state(connection, WATCHED_SINCE))
    if since is None:  # never polled: count from the first check, and keep that across restarts
        telegram.set_state(connection, WATCHED_SINCE, collectors.iso(now))
        return None
    if now - since < TELEGRAM_SILENT_FOR:
        return None
    message = f"the Telegram bot has had no successful poll {f'since {last_poll}' if last_poll else 'ever'}"
    last_error = telegram.get_state(connection, "last_error")
    if last_error:
        failed_at = parse_time(last_error.split(" ", 1)[0])
        if last_poll is None or (failed_at is not None and failed_at >= since):
            message += f"; last error: {last_error}"
    return message


def sync_problem(connection: sqlite3.Connection, now: datetime, interval: float) -> str | None:
    success = connection.execute(
        "SELECT id, finished_at FROM sync_runs WHERE status = 'ok' ORDER BY id DESC LIMIT 1").fetchone()
    first = connection.execute("SELECT started_at FROM sync_runs ORDER BY id LIMIT 1").fetchone()
    if first is None:
        return None
    since = parse_time(success[1] if success else first[0])
    if since is not None and now - since <= SYNC_MISSED_INTERVALS * timedelta(seconds=interval) + SYNC_GRACE:
        return None
    failed = connection.execute(
        "SELECT error FROM sync_runs WHERE id > ? AND error IS NOT NULL ORDER BY id DESC LIMIT 1",
        (success[0] if success else 0,),
    ).fetchone()
    cause = f"last error: {failed[0]}" if failed else "the last run did not finish"
    return (f"the Workbench sync has had no successful run {f'since {success[1]}' if success else 'ever'} "
            f"(expected every {interval:g} s); {cause}")
