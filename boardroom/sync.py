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
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol

from boardroom.workbench import RESOURCES, WorkbenchError

INTERVAL_ENV = "BOARDROOM_SYNC_INTERVAL"
DEFAULT_INTERVAL = 300.0
PAGE_SIZE = 200
MAX_PAGES_PER_RUN = 500
ASK_RESOLVED = "ask_resolved"
ID_COLLATION = "workbench_id"
UNSHOWN_ERROR = "not sent: decided before Boardroom showed the Workbench question"
CONTRADICTED_ERROR = "not sent: the approver answered the other way"
CLIENT_ERROR_STATUSES = range(400, 500)
RETRYABLE_CLIENT_STATUSES = (401, 408, 429)
RESENDABLE_STATUSES = (404, 409)
SEND_LEASE = timedelta(minutes=5)
LONG_UNSENT = timedelta(minutes=30)
OUTBOX_ADDED_COLUMNS = ("failed_at", "first_refused_at", "resent_at", "contradicted_at", "sending_at")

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
    failed_at TEXT,
    first_refused_at TEXT,
    resent_at TEXT,
    contradicted_at TEXT,
    sending_at TEXT
);
"""


class Source(Protocol):
    def changes(self, cursor: str | None, limit: int) -> dict[str, Any]: ...

    def resolve_ask(self, ask_id: str, version: int, outcome: str, approver: str | None) -> None: ...

    def open_asks(self) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class QueuedResolution:
    row_id: int
    ask_id: str
    version: int
    outcome: str
    telegram_user_id: str | None
    first_refused_at: str | None
    resent_at: str | None


def utc_text(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def utc_now() -> str:
    return utc_text(datetime.now(timezone.utc))


def ensure_sync_schema(connection: sqlite3.Connection) -> None:
    """Create the sync tables and register the id collation; the collation lives on the connection, not in the file."""
    connection.create_collation(ID_COLLATION, compare_ids)
    connection.executescript(SYNC_SCHEMA)
    add_outbox_columns(connection)
    refuse_unshown_resolutions(connection)
    connection.commit()


def refuse_unshown_resolutions(connection: sqlite3.Connection) -> None:
    """A decision queued without the Workbench question having been shown is never sent."""
    connection.execute(
        "UPDATE workbench_outbox SET failed_at = ?, last_error = ? WHERE kind = ? AND sent_at IS NULL "
        "AND failed_at IS NULL AND json_extract(payload, '$.question_shown') IS NOT 1",
        (utc_now(), UNSHOWN_ERROR, ASK_RESOLVED),
    )


def add_outbox_columns(connection: sqlite3.Connection) -> None:
    columns = [row[1] for row in connection.execute("PRAGMA table_info(workbench_outbox)")]
    for column in OUTBOX_ADDED_COLUMNS:
        if column not in columns:
            connection.execute(f"ALTER TABLE workbench_outbox ADD COLUMN {column} TEXT")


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
               "resolved_by": resolved_by, "resolved_at": utc_now(), "boardroom_ask_id": boardroom_ask_id,
               "question_shown": True}
    cursor = connection.execute(
        "INSERT INTO workbench_outbox (kind, payload, created_at) VALUES (?, ?, ?)",
        (ASK_RESOLVED, json.dumps(payload), payload["resolved_at"]),
    )
    return int(cursor.lastrowid)


def forbid_send_against(connection: sqlite3.Connection, workbench_ask_id: str, outcome: str) -> None:
    """The approver answered the other way, so an unsent answer to the same Workbench ask is never sent."""
    connection.execute(
        "UPDATE workbench_outbox SET contradicted_at = ? WHERE kind = ? AND sent_at IS NULL "
        "AND json_extract(payload, '$.ask_id') = ? AND json_extract(payload, '$.outcome') != ?",
        (utc_now(), ASK_RESOLVED, workbench_ask_id, outcome),
    )


def refused_resolution(connection: sqlite3.Connection, boardroom_ask_id: int) -> dict[str, str] | None:
    row = connection.execute(
        "SELECT last_error, failed_at, first_refused_at FROM workbench_outbox WHERE kind = ? AND sent_at IS NULL "
        "AND (failed_at IS NOT NULL OR first_refused_at IS NOT NULL) "
        "AND json_extract(payload, '$.boardroom_ask_id') = ?",
        (ASK_RESOLVED, boardroom_ask_id),
    ).fetchone()
    if row is None:
        return None
    error, failed_at, first_refused_at = row
    state = "refused" if failed_at else "resend_pending"
    return {"state": state, "error": error, "refused_at": first_refused_at or failed_at}


def pending_resolution(connection: sqlite3.Connection, boardroom_ask_id: int) -> dict[str, Any] | None:
    """An answer still being retried: a send failed without a refusal, or it has waited past LONG_UNSENT."""
    row = connection.execute(
        "SELECT last_error, attempts, created_at FROM workbench_outbox WHERE kind = ? AND sent_at IS NULL "
        "AND failed_at IS NULL AND first_refused_at IS NULL AND (last_error IS NOT NULL OR created_at <= ?) "
        "AND json_extract(payload, '$.boardroom_ask_id') = ?",
        (ASK_RESOLVED, utc_text(datetime.now(timezone.utc) - LONG_UNSENT), boardroom_ask_id),
    ).fetchone()
    if row is None:
        return None
    error, attempts, queued_at = row
    return {"state": "pending", "error": error, "attempts": attempts, "queued_at": queued_at}


def delivered_at(connection: sqlite3.Connection, boardroom_ask_id: int) -> str | None:
    row = connection.execute(
        "SELECT sent_at FROM workbench_outbox WHERE kind = ? AND sent_at IS NOT NULL "
        "AND json_extract(payload, '$.boardroom_ask_id') = ?",
        (ASK_RESOLVED, boardroom_ask_id),
    ).fetchone()
    return None if row is None else row[0]


def undelivered_resolutions(connection: sqlite3.Connection, now: datetime) -> list[dict[str, Any]]:
    """Answers that will never be sent, or are unsent past LONG_UNSENT, unless a later answer to that ask got through."""
    rows = connection.execute(
        "SELECT id, json_extract(payload, '$.ask_id') AS ask_id, json_extract(payload, '$.outcome') AS outcome, "
        "failed_at IS NOT NULL AS refused, last_error AS error, created_at AS queued_at FROM workbench_outbox AS unsent "
        "WHERE kind = ? AND sent_at IS NULL AND (failed_at IS NOT NULL OR created_at <= ?) AND NOT EXISTS ("
        "SELECT 1 FROM workbench_outbox AS later WHERE later.kind = unsent.kind AND later.id > unsent.id "
        "AND later.sent_at IS NOT NULL "
        "AND json_extract(later.payload, '$.ask_id') = json_extract(unsent.payload, '$.ask_id') "
        "AND json_extract(later.payload, '$.version') IS json_extract(unsent.payload, '$.version')) ORDER BY id",
        (ASK_RESOLVED, utc_text(now - LONG_UNSENT)),
    ).fetchall()
    return [dict(row) for row in rows]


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


def queued_resolutions(connection: sqlite3.Connection) -> list[QueuedResolution]:
    rows = connection.execute(
        "SELECT id, payload, first_refused_at, resent_at FROM workbench_outbox "
        "WHERE kind = ? AND sent_at IS NULL AND failed_at IS NULL ORDER BY id",
        (ASK_RESOLVED,),
    ).fetchall()
    queued = []
    for row_id, payload, first_refused_at, resent_at in rows:
        event = json.loads(payload)
        queued.append(QueuedResolution(
            row_id, event["ask_id"], event.get("version") or 1, event.get("outcome") or event.get("resolution"),
            event.get("telegram_user_id"), first_refused_at, resent_at,
        ))
    return queued


def post_resolution(source: Source, item: QueuedResolution) -> None:
    source.resolve_ask(item.ask_id, item.version, item.outcome, item.telegram_user_id)


def mark_sent(connection: sqlite3.Connection, item: QueuedResolution) -> None:
    connection.execute(
        "UPDATE workbench_outbox SET attempts = attempts + 1, sent_at = ?, failed_at = NULL, last_error = NULL, sending_at = NULL "
        "WHERE id = ?",
        (utc_now(), item.row_id),
    )


def mark_refused(connection: sqlite3.Connection, item: QueuedResolution) -> None:
    connection.execute(
        "UPDATE workbench_outbox SET failed_at = ? WHERE id = ? AND sent_at IS NULL", (utc_now(), item.row_id)
    )


def record_failed_post(connection: sqlite3.Connection, item: QueuedResolution, error: WorkbenchError) -> None:
    connection.execute(
        "UPDATE workbench_outbox SET attempts = attempts + 1, last_error = ?, sending_at = NULL WHERE id = ?",
        (str(error), item.row_id),
    )


def log_refusal(item: QueuedResolution, detail: str) -> None:
    print(f"workbench refused ask {item.ask_id!r}: {detail}", file=sys.stderr)


def send_first_time(
    connection: sqlite3.Connection, source: Source, item: QueuedResolution, guard: threading.Lock
) -> bool:
    with guard, connection:
        if not claim_the_first_send(connection, item):
            return False
        contradicted = answered_differently(connection, item)
        if contradicted:
            hold_back(connection, item)
    if contradicted:
        print(f"not sending the answer to ask {item.ask_id!r}: answered the other way", file=sys.stderr)
        return False
    try:
        post_resolution(source, item)
    except WorkbenchError as error:
        with guard, connection:
            record_failed_post(connection, item, error)
            if error.status in RESENDABLE_STATUSES:
                connection.execute(
                    "UPDATE workbench_outbox SET first_refused_at = ? WHERE id = ?", (utc_now(), item.row_id)
                )
            elif is_refusal(error):
                mark_refused(connection, item)
        if error.status in RESENDABLE_STATUSES:
            log_refusal(item, f"HTTP {error.status}; may resend once")
        elif is_refusal(error):
            log_refusal(item, f"HTTP {error.status}; not retrying")
        return False
    with guard, connection:
        mark_sent(connection, item)
    return True


def answered_differently(connection: sqlite3.Connection, item: QueuedResolution) -> bool:
    row = connection.execute(
        "SELECT 1 FROM workbench_outbox WHERE kind = ? AND ("
        "(id = ? AND contradicted_at IS NOT NULL) OR "
        "(id > ? AND json_extract(payload, '$.ask_id') = ? AND json_extract(payload, '$.outcome') != ?))",
        (ASK_RESOLVED, item.row_id, item.row_id, item.ask_id, item.outcome),
    ).fetchone()
    return row is not None


def hold_back(connection: sqlite3.Connection, item: QueuedResolution) -> None:
    connection.execute(
        "UPDATE workbench_outbox SET failed_at = ?, last_error = ? WHERE id = ? AND sent_at IS NULL",
        (utc_now(), CONTRADICTED_ERROR, item.row_id),
    )


def claim_the_first_send(connection: sqlite3.Connection, item: QueuedResolution) -> bool:
    now = datetime.now(timezone.utc)
    cursor = connection.execute(
        "UPDATE workbench_outbox SET sending_at = ? WHERE id = ? AND sent_at IS NULL AND failed_at IS NULL "
        "AND first_refused_at IS NULL AND (sending_at IS NULL OR sending_at < ?)",
        (utc_text(now), item.row_id, utc_text(now - SEND_LEASE)),
    )
    return cursor.rowcount == 1


def is_still_open(source: Source, item: QueuedResolution) -> bool:
    return any(ask["id"] == item.ask_id and ask["body"]["version"] == item.version for ask in source.open_asks())


def claim_the_one_resend(connection: sqlite3.Connection, item: QueuedResolution) -> bool:
    cursor = connection.execute(
        "UPDATE workbench_outbox SET resent_at = ? "
        "WHERE id = ? AND resent_at IS NULL AND sent_at IS NULL AND failed_at IS NULL",
        (utc_now(), item.row_id),
    )
    return cursor.rowcount == 1


def resend_once(
    connection: sqlite3.Connection, source: Source, item: QueuedResolution, guard: threading.Lock
) -> bool:
    try:
        allowed = item.resent_at is None and is_still_open(source, item)
    except WorkbenchError as error:
        if not is_refusal(error):
            return False
        allowed = False
    with guard, connection:
        if allowed:
            if not claim_the_one_resend(connection, item):
                return False
            allowed = not answered_differently(connection, item)
        if not allowed:
            mark_refused(connection, item)
    if not allowed:
        log_refusal(item, "not resending")
        return False
    try:
        post_resolution(source, item)
    except WorkbenchError as error:
        with guard, connection:
            record_failed_post(connection, item, error)
            mark_refused(connection, item)
        log_refusal(item, "the one resend failed; not retrying")
        return False
    with guard, connection:
        mark_sent(connection, item)
    return True


def flush_outbox(connection: sqlite3.Connection, source: Source, lock: threading.Lock | None = None) -> int:
    guard = lock or threading.Lock()
    with guard:
        queued = queued_resolutions(connection)
    sent = 0
    for item in queued:
        send = send_first_time if item.first_refused_at is None else resend_once
        sent += send(connection, source, item, guard)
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
