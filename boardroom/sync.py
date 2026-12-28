"""Scheduled pull of Workbench's change feed (GET /api/boardroom/sync) into Boardroom.

Workbench returns changed tasks, new events and new runs with one opaque cursor. Each page's
records and the returned cursor are stored in the same transaction, and the cursor is sent back
on the next pull, so a crash re-fetches a page rather than skipping it. Resolved asks wait in an
outbox and are posted to POST /api/boardroom/asks/{id}/resolve on each run.
"""

from __future__ import annotations

import json
import re
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from boardroom.workbench import RESOURCES, WorkbenchError

INTERVAL_ENV = "BOARDROOM_SYNC_INTERVAL"
DEFAULT_INTERVAL = 300.0
PAGE_SIZE = 200
MAX_PAGES_PER_RUN = 500
ASK_RESOLVED = "ask_resolved"
ID_COLLATION = "workbench_id"
CLIENT_ERROR_STATUSES = range(400, 500)
RETRYABLE_CLIENT_STATUSES = (401, 408, 429)

SYNC_SCHEMA = """
CREATE TABLE IF NOT EXISTS workbench_records (
    resource TEXT NOT NULL,
    id TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    body TEXT NOT NULL,
    synced_at TEXT NOT NULL,
    PRIMARY KEY (resource, id)
);
CREATE INDEX IF NOT EXISTS workbench_records_updated ON workbench_records (resource, updated_at);
CREATE TABLE IF NOT EXISTS sync_feed (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    cursor TEXT NOT NULL,
    advanced_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    records INTEGER NOT NULL DEFAULT 0,
    error TEXT
);
CREATE TABLE IF NOT EXISTS workbench_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sent_at TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    failed_at TEXT
);
"""


class Source(Protocol):
    def changes(self, cursor: str | None, limit: int) -> dict[str, Any]: ...

    def resolve_ask(self, ask_id: str, version: int, outcome: str, approver: str | None) -> None: ...


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def ensure_sync_schema(connection: sqlite3.Connection) -> None:
    """Create the sync tables and register the id collation; the collation lives on the connection, not in the file."""
    connection.create_collation(ID_COLLATION, compare_ids)
    connection.executescript(SYNC_SCHEMA)
    add_outbox_failed_at(connection)
    connection.commit()


def add_outbox_failed_at(connection: sqlite3.Connection) -> None:
    columns = [row[1] for row in connection.execute("PRAGMA table_info(workbench_outbox)")]
    if "failed_at" not in columns:
        connection.execute("ALTER TABLE workbench_outbox ADD COLUMN failed_at TEXT")


def is_refusal(error: WorkbenchError) -> bool:
    return error.status in CLIENT_ERROR_STATUSES and error.status not in RETRYABLE_CLIENT_STATUSES


def feed_cursor(connection: sqlite3.Connection) -> str | None:
    """The cursor Workbench returned with the last stored page; None before the first pull."""
    row = connection.execute("SELECT cursor FROM sync_feed WHERE id = 1").fetchone()
    return None if row is None else row[0]


def record(connection: sqlite3.Connection, resource: str, record_id: str) -> dict[str, Any] | None:
    row = connection.execute(
        "SELECT body FROM workbench_records WHERE resource = ? AND id = ?", (resource, record_id)
    ).fetchone()
    return None if row is None else json.loads(row[0])


def queue_ask_resolved(
    connection: sqlite3.Connection,
    ask_id: str,
    version: int,
    outcome: str,
    telegram_user_id: str | None,
    resolved_by: str | None = None,
    boardroom_ask_id: int | None = None,
) -> int:
    """Put the resolution in the outbox. The caller owns the transaction, so it is saved with the decision or not at all."""
    payload = {"ask_id": ask_id, "version": version, "outcome": outcome, "telegram_user_id": telegram_user_id,
               "resolved_by": resolved_by, "resolved_at": utc_now(), "boardroom_ask_id": boardroom_ask_id}
    cursor = connection.execute(
        "INSERT INTO workbench_outbox (kind, payload, created_at) VALUES (?, ?, ?)",
        (ASK_RESOLVED, json.dumps(payload), payload["resolved_at"]),
    )
    return int(cursor.lastrowid)


def refused_resolution(connection: sqlite3.Connection, boardroom_ask_id: int) -> dict[str, str] | None:
    row = connection.execute(
        "SELECT last_error, failed_at FROM workbench_outbox WHERE kind = ? AND failed_at IS NOT NULL "
        "AND json_extract(payload, '$.boardroom_ask_id') = ?",
        (ASK_RESOLVED, boardroom_ask_id),
    ).fetchone()
    return None if row is None else {"state": "refused", "error": row[0], "refused_at": row[1]}


def list_records(connection: sqlite3.Connection, resource: str, limit: int) -> list[dict[str, Any]]:
    """Newest first: by updated_at, then by id in Workbench order (the workbench_id collation)."""
    rows = connection.execute(
        f"SELECT body FROM workbench_records WHERE resource = ? "
        f"ORDER BY updated_at DESC, id COLLATE {ID_COLLATION} DESC LIMIT ?",
        (resource, limit),
    ).fetchall()
    return [json.loads(row[0]) for row in rows]


INTEGER_ID = re.compile(r"-?[0-9]+")


def id_order(record_id: str) -> tuple[int, int, str]:
    """Order ids the way Workbench does: integer ids by number, before text ids, which sort as text.

    Stored ids are text, so an id made only of digits (optionally signed) is read as an integer.
    """
    if INTEGER_ID.fullmatch(record_id):
        return (0, int(record_id), "")
    return (1, 0, record_id)


def compare_ids(left: str, right: str) -> int:
    """SQLite collation for ids: -1, 0 or 1 by id_order, so SQL orders ids exactly as the sync does."""
    left_order, right_order = id_order(left), id_order(right)
    if left_order < right_order:
        return -1
    if left_order > right_order:
        return 1
    return 0


def _time(value: Any, what: str) -> str:
    """Workbench times are Unix seconds; store them as fixed-format UTC text so they sort as text."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)) or value == "":
        raise WorkbenchError(f"{what} without a time")
    if isinstance(value, str):
        return value
    try:
        moment = datetime.fromtimestamp(float(value), timezone.utc)
    except (OverflowError, OSError, ValueError):
        raise WorkbenchError(f"{what} has a time out of range") from None
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def feed_rows(page: dict[str, Any]) -> list[tuple[str, str, str, dict[str, Any]]]:
    """(resource, id, updated_at, item) for every record on a page; raises before anything is stored."""
    rows: list[tuple[str, str, str, dict[str, Any]]] = []
    for task in page["tasks"]:
        if not isinstance(task, dict) or task.get("id") is None:
            raise WorkbenchError("task without an id")
        rows.append(("tasks", str(task["id"]), _time(task.get("updated_at"), "task"), task))
    for event in page["events"]:
        if not isinstance(event, dict) or event.get("id") is None:
            raise WorkbenchError("event without an id")
        at = _time(event.get("created_at"), "event")
        rows.append(("task_events", str(event["id"]), at, event))
        if event.get("kind") == "dispatch":
            rows.append(("usage", str(event["id"]), at, event))
    for run in page["runs"]:
        if not isinstance(run, dict) or run.get("agent") is None or run.get("run_key") is None:
            raise WorkbenchError("run without an agent or run_key")
        rows.append(("run_metrics", f"{run['agent']}:{run['run_key']}", _time(run.get("recorded_at"), "run"), run))
    return rows


def pull_feed(
    connection: sqlite3.Connection,
    source: Source,
    page_size: int = PAGE_SIZE,
    lock: threading.Lock | None = None,
) -> dict[str, int]:
    """Fetch pages without holding the lock; take it only to read the cursor and to store a page with its cursor."""
    guard = lock or threading.Lock()
    counts = {resource: 0 for resource in RESOURCES}
    for _ in range(MAX_PAGES_PER_RUN):
        with guard:
            cursor = feed_cursor(connection)
        page = source.changes(cursor, page_size)
        rows = feed_rows(page)
        now = utc_now()
        with guard, connection:
            connection.executemany(
                """
                INSERT INTO workbench_records (resource, id, updated_at, body, synced_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (resource, id) DO UPDATE SET
                    updated_at = excluded.updated_at, body = excluded.body, synced_at = excluded.synced_at
                WHERE excluded.updated_at >= workbench_records.updated_at
                """,
                [(resource, record_id, at, json.dumps(item, sort_keys=True), now)
                 for resource, record_id, at, item in rows],
            )
            if page["cursor"] != cursor:
                connection.execute(
                    """
                    INSERT INTO sync_feed (id, cursor, advanced_at) VALUES (1, ?, ?)
                    ON CONFLICT (id) DO UPDATE SET cursor = excluded.cursor, advanced_at = excluded.advanced_at
                    """,
                    (page["cursor"], now),
                )
        for resource, *_ in rows:
            counts[resource] += 1
        if not page.get("more") or page["cursor"] == cursor:
            break
    return counts


def flush_outbox(connection: sqlite3.Connection, source: Source, lock: threading.Lock | None = None) -> int:
    guard = lock or threading.Lock()
    sent = 0
    with guard:
        rows = connection.execute(
            "SELECT id, kind, payload FROM workbench_outbox WHERE sent_at IS NULL AND failed_at IS NULL ORDER BY id"
        ).fetchall()
    for row_id, kind, payload in rows:
        if kind != ASK_RESOLVED:
            continue
        event = json.loads(payload)
        # Events queued before BOARDROOM-14 carry "resolution" and no version; Workbench's first version is 1.
        outcome = event.get("outcome") or event.get("resolution")
        try:
            source.resolve_ask(event["ask_id"], event.get("version") or 1, outcome, event.get("telegram_user_id"))
        except WorkbenchError as error:
            refused = is_refusal(error)
            with guard, connection:
                connection.execute(
                    "UPDATE workbench_outbox SET attempts = attempts + 1, last_error = ?, failed_at = ? WHERE id = ?",
                    (str(error), utc_now() if refused else None, row_id),
                )
            if refused:
                print(f"workbench refused ask {event['ask_id']!r}: HTTP {error.status}; not retrying", file=sys.stderr)
            continue
        with guard, connection:
            connection.execute(
                "UPDATE workbench_outbox SET attempts = attempts + 1, sent_at = ?, last_error = NULL WHERE id = ?",
                (utc_now(), row_id),
            )
        sent += 1
    return sent


def sync_once(connection: sqlite3.Connection, source: Source, lock: threading.Lock | None = None) -> dict[str, Any]:
    """One run. The lock guards the shared connection; Workbench requests run without it."""
    guard = lock or threading.Lock()
    with guard, connection:
        run_id = connection.execute(
            "INSERT INTO sync_runs (started_at, status) VALUES (?, 'running')", (utc_now(),)
        ).lastrowid
    counts = {resource: 0 for resource in RESOURCES}
    errors: list[str] = []
    try:
        counts = pull_feed(connection, source, lock=guard)
    except WorkbenchError as error:
        errors.append(f"sync: {error}")
    sent = flush_outbox(connection, source, guard)
    status = "error" if errors else "ok"
    with guard, connection:
        connection.execute(
            "UPDATE sync_runs SET finished_at = ?, status = ?, records = ?, error = ? WHERE id = ?",
            (utc_now(), status, sum(counts.values()), "; ".join(errors) or None, run_id),
        )
    return {"status": status, "records": counts, "asks_sent": sent, "errors": errors}


def sync_status(connection: sqlite3.Connection) -> dict[str, Any]:
    row = connection.execute("SELECT cursor, advanced_at FROM sync_feed WHERE id = 1").fetchone()
    feed = None if row is None else {"cursor": row[0], "advanced_at": row[1]}
    last = connection.execute(
        "SELECT started_at, finished_at, status, records FROM sync_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    pending = connection.execute("SELECT COUNT(*) FROM workbench_outbox WHERE sent_at IS NULL AND failed_at IS NULL").fetchone()[0]
    failed = connection.execute("SELECT COUNT(*) FROM workbench_outbox WHERE failed_at IS NOT NULL").fetchone()[0]
    last_run = None
    if last is not None:
        last_run = {"started_at": last[0], "finished_at": last[1], "status": last[2], "records": last[3]}
    return {"feed": feed, "last_run": last_run, "outbox_pending": pending, "outbox_failed": failed}


class SyncScheduler:
    """Runs sync_once now and then at a fixed rate of one run per interval, on a daemon thread."""

    def __init__(
        self,
        connection: sqlite3.Connection,
        source: Source,
        interval: float,
        lock: threading.Lock,
        on_error: Callable[[Exception], None] | None = None,
    ) -> None:
        if not interval > 0:
            raise ValueError(f"{INTERVAL_ENV} must be a positive number of seconds")
        self.connection = connection
        self.source = source
        self.interval = interval
        self.lock = lock
        self.on_error = on_error
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="workbench-sync", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float | None = None) -> None:
        self._stop.set()
        if self._thread.ident is not None:
            self._thread.join(timeout)

    def _run(self) -> None:
        next_run = time.monotonic()
        while not self._stop.is_set():
            next_run += self.interval
            try:
                sync_once(self.connection, self.source, self.lock)
            except Exception as error:  # keep the schedule alive; the next run retries
                if self.on_error is not None:
                    self.on_error(error)
            now = time.monotonic()
            if next_run < now:
                next_run = now
            self._stop.wait(next_run - now)
