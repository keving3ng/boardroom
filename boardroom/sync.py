"""Scheduled pull of changed Workbench records into Boardroom, keyed by updated_at.

Each resource has a cursor (updated_at, id) of the last record stored. A sync asks
Workbench for records after that cursor, page by page, upserts them and advances the
cursor in the same transaction, so a crash never skips records. Resolved asks wait in
an outbox and are posted back to Workbench as ask_resolved events on each run.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any, Callable, Protocol

from boardroom.store import InvalidInput
from boardroom.workbench import RESOURCES, WorkbenchError

INTERVAL_ENV = "BOARDROOM_SYNC_INTERVAL"
DEFAULT_INTERVAL = 300.0
PAGE_SIZE = 200
MAX_PAGES_PER_RUN = 500
ASK_RESOLVED = "ask_resolved"
ID_COLLATION = "workbench_id"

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
CREATE TABLE IF NOT EXISTS sync_cursors (
    resource TEXT PRIMARY KEY,
    updated_at TEXT NOT NULL,
    last_id TEXT NOT NULL,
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
    last_error TEXT
);
"""


class Source(Protocol):
    def changed(self, resource: str, updated_after: str | None, after_id: str | None, limit: int) -> list[dict[str, Any]]: ...

    def post_ask_resolved(self, payload: dict[str, Any]) -> None: ...


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def ensure_sync_schema(connection: sqlite3.Connection) -> None:
    """Create the sync tables and register the id collation; the collation lives on the connection, not in the file."""
    connection.create_collation(ID_COLLATION, compare_ids)
    connection.executescript(SYNC_SCHEMA)
    connection.commit()


def cursor_for(connection: sqlite3.Connection, resource: str) -> tuple[str, str] | None:
    row = connection.execute(
        "SELECT updated_at, last_id FROM sync_cursors WHERE resource = ?", (resource,)
    ).fetchone()
    return None if row is None else (row[0], row[1])


def record(connection: sqlite3.Connection, resource: str, record_id: str) -> dict[str, Any] | None:
    row = connection.execute(
        "SELECT body FROM workbench_records WHERE resource = ? AND id = ?", (resource, record_id)
    ).fetchone()
    return None if row is None else json.loads(row[0])


def queue_ask_resolved(connection: sqlite3.Connection, ask_id: str, resolution: str, resolved_by: str | None = None) -> int:
    payload = {"ask_id": ask_id, "resolution": resolution, "resolved_by": resolved_by, "resolved_at": utc_now()}
    cursor = connection.execute(
        "INSERT INTO workbench_outbox (kind, payload, created_at) VALUES (?, ?, ?)",
        (ASK_RESOLVED, json.dumps(payload), payload["resolved_at"]),
    )
    connection.commit()
    return int(cursor.lastrowid)


def resolve_ask(connection: sqlite3.Connection, ask_id: str, fields: Any, participant: str) -> dict[str, Any]:
    """Record an ask resolved in Boardroom; the next sync run posts it to Workbench as ask_resolved."""
    if not isinstance(fields, dict):
        raise InvalidInput("body must be a JSON object")
    resolution = fields.get("resolution")
    if not isinstance(resolution, str) or not resolution.strip():
        raise InvalidInput("resolution must be a non-empty string")
    outbox_id = queue_ask_resolved(connection, ask_id, resolution.strip(), participant)
    return {"ask_id": ask_id, "resolution": resolution.strip(), "resolved_by": participant, "outbox_id": outbox_id}


def list_records(connection: sqlite3.Connection, resource: str, limit: int) -> list[dict[str, Any]]:
    """Newest first: by updated_at, then by id in Workbench order (the workbench_id collation)."""
    rows = connection.execute(
        f"SELECT body FROM workbench_records WHERE resource = ? "
        f"ORDER BY updated_at DESC, id COLLATE {ID_COLLATION} DESC LIMIT ?",
        (resource, limit),
    ).fetchall()
    return [json.loads(row[0]) for row in rows]


def _key(item: dict[str, Any]) -> tuple[str, str]:
    record_id = item.get("id")
    updated_at = item.get("updated_at")
    if record_id is None or not isinstance(updated_at, str) or not updated_at:
        raise WorkbenchError("record without id or updated_at")
    return updated_at, str(record_id)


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


def _order(key: tuple[str, str]) -> tuple[str, tuple[int, int, str]]:
    updated_at, record_id = key
    return updated_at, id_order(record_id)


def pull_resource(
    connection: sqlite3.Connection,
    source: Source,
    resource: str,
    page_size: int = PAGE_SIZE,
    lock: threading.Lock | None = None,
) -> int:
    """Fetch pages without holding the lock; take it only to read the cursor and to store a page."""
    guard = lock or threading.Lock()
    stored = 0
    for _ in range(MAX_PAGES_PER_RUN):
        with guard:
            cursor = cursor_for(connection, resource)
        updated_after, after_id = cursor if cursor else (None, None)
        items = source.changed(resource, updated_after, after_id, page_size)
        if not items:
            break
        keys = [_key(item) for item in items]
        newest = max(keys, key=_order)
        if cursor is not None and _order(newest) <= _order(cursor):
            break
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
                [(resource, key[1], key[0], json.dumps(item, sort_keys=True), now) for key, item in zip(keys, items)],
            )
            connection.execute(
                """
                INSERT INTO sync_cursors (resource, updated_at, last_id, advanced_at) VALUES (?, ?, ?, ?)
                ON CONFLICT (resource) DO UPDATE SET
                    updated_at = excluded.updated_at, last_id = excluded.last_id, advanced_at = excluded.advanced_at
                """,
                (resource, newest[0], newest[1], now),
            )
        stored += len(items)
        if len(items) < page_size:
            break
    return stored


def flush_outbox(connection: sqlite3.Connection, source: Source, lock: threading.Lock | None = None) -> int:
    guard = lock or threading.Lock()
    sent = 0
    with guard:
        rows = connection.execute(
            "SELECT id, kind, payload FROM workbench_outbox WHERE sent_at IS NULL ORDER BY id"
        ).fetchall()
    for row_id, kind, payload in rows:
        if kind != ASK_RESOLVED:
            continue
        try:
            source.post_ask_resolved(json.loads(payload))
        except WorkbenchError as error:
            with guard, connection:
                connection.execute(
                    "UPDATE workbench_outbox SET attempts = attempts + 1, last_error = ? WHERE id = ?",
                    (str(error), row_id),
                )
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
    counts: dict[str, int] = {}
    errors: list[str] = []
    for resource in RESOURCES:
        try:
            counts[resource] = pull_resource(connection, source, resource, lock=guard)
        except WorkbenchError as error:
            errors.append(f"{resource}: {error}")
    sent = flush_outbox(connection, source, guard)
    status = "error" if errors else "ok"
    with guard, connection:
        connection.execute(
            "UPDATE sync_runs SET finished_at = ?, status = ?, records = ?, error = ? WHERE id = ?",
            (utc_now(), status, sum(counts.values()), "; ".join(errors) or None, run_id),
        )
    return {"status": status, "records": counts, "asks_sent": sent, "errors": errors}


def sync_status(connection: sqlite3.Connection) -> dict[str, Any]:
    cursors = {
        resource: {"updated_at": updated_at, "last_id": last_id, "advanced_at": advanced_at}
        for resource, updated_at, last_id, advanced_at in connection.execute(
            "SELECT resource, updated_at, last_id, advanced_at FROM sync_cursors ORDER BY resource"
        )
    }
    last = connection.execute(
        "SELECT started_at, finished_at, status, records FROM sync_runs ORDER BY id DESC LIMIT 1"
    ).fetchone()
    pending = connection.execute("SELECT COUNT(*) FROM workbench_outbox WHERE sent_at IS NULL").fetchone()[0]
    last_run = None
    if last is not None:
        last_run = {"started_at": last[0], "finished_at": last[1], "status": last[2], "records": last[3]}
    return {"cursors": cursors, "last_run": last_run, "outbox_pending": pending}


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
