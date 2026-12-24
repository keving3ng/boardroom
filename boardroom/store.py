"""SQLite storage for Boardroom. The database path comes from configuration, never from code."""

import re
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

DATABASE_ENV = "BOARDROOM_DATABASE"
SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_info (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    decision TEXT NOT NULL,
    rationale TEXT NOT NULL DEFAULT '',
    decided_on TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS okrs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    objective TEXT NOT NULL,
    key_result TEXT NOT NULL,
    unit TEXT NOT NULL DEFAULT '',
    baseline REAL,
    target REAL NOT NULL,
    target_date TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS okr_values (
    okr_id INTEGER NOT NULL REFERENCES okrs (id) ON DELETE CASCADE,
    day TEXT NOT NULL,
    value REAL NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (okr_id, day)
);
CREATE TABLE IF NOT EXISTS participants (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    participant_id INTEGER NOT NULL REFERENCES participants (id),
    token_hash TEXT NOT NULL UNIQUE,
    capabilities TEXT NOT NULL,
    created_at TEXT NOT NULL,
    revoked_at TEXT
);
"""
SCHEMA_VERSION = "4"
METRIC_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
ATTRIBUTION_COLUMNS = {"decisions": "created_by", "okrs": "created_by", "okr_values": "recorded_by"}


MAX_INTEGER = 2**63 - 1  # the largest whole number SQLite can store


class InvalidInput(ValueError):
    pass


class UnknownOkr(LookupError):
    pass


def open_store(path: str) -> sqlite3.Connection:
    connection = sqlite3.connect(path, check_same_thread=False)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(SCHEMA)
    _add_attribution_columns(connection)
    _add_metric_column(connection)
    connection.execute(
        "INSERT INTO schema_info (key, value) VALUES ('version', ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (SCHEMA_VERSION,),
    )
    connection.commit()
    return connection


def _add_attribution_columns(connection: sqlite3.Connection) -> None:
    for table, column in ATTRIBUTION_COLUMNS.items():
        columns = {row["name"] for row in connection.execute(f"PRAGMA table_info({table})")}
        if column not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")


def _add_metric_column(connection: sqlite3.Connection) -> None:
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(okrs)")}
    if "metric" not in columns:
        connection.execute("ALTER TABLE okrs ADD COLUMN metric TEXT")


def database_is_ready(connection: sqlite3.Connection) -> bool:
    row = connection.execute("SELECT value FROM schema_info WHERE key = 'version'").fetchone()
    return row is not None and row[0] == SCHEMA_VERSION


def ensure_parent(path: str) -> None:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _text(fields: dict[str, Any], name: str, required: bool = True) -> str:
    value = fields.get(name, None if required else "")
    if not isinstance(value, str) or (required and not value.strip()):
        raise InvalidInput(f"{name} must be a non-empty string" if required else f"{name} must be a string")
    return value.strip()


def _day(fields: dict[str, Any], name: str, default: str | None = None) -> str:
    value = fields.get(name, default)
    if not isinstance(value, str):
        raise InvalidInput(f"{name} must be a date like 2026-12-19")
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise InvalidInput(f"{name} must be a date like 2026-12-19") from None


def _number(fields: dict[str, Any], name: str, required: bool = True) -> float | None:
    value = fields.get(name)
    if value is None and not required:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")):
        raise InvalidInput(f"{name} must be a number")
    try:
        return float(value)
    except OverflowError:
        raise InvalidInput(f"{name} is too large") from None


def _fields(fields: Any) -> dict[str, Any]:
    if not isinstance(fields, dict):
        raise InvalidInput("body must be a JSON object")
    return fields


def _metric(fields: dict[str, Any]) -> str | None:
    value = fields.get("metric")
    if value is None:
        return None
    if not isinstance(value, str) or not METRIC_NAME.fullmatch(value):
        raise InvalidInput("metric must be a series name like runner_success_pct")
    return value


def create_decision(connection: sqlite3.Connection, fields: Any, participant: str = "") -> dict[str, Any]:
    fields = _fields(fields)
    row = (
        _text(fields, "title"),
        _text(fields, "decision"),
        _text(fields, "rationale", required=False),
        _day(fields, "decided_on", date.today().isoformat()),
        _now(),
        participant,
    )
    with connection:
        cursor = connection.execute(
            "INSERT INTO decisions (title, decision, rationale, decided_on, created_at, created_by) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            row,
        )
    return get_decision(connection, cursor.lastrowid)


def get_decision(connection: sqlite3.Connection, decision_id: int) -> dict[str, Any]:
    row = connection.execute("SELECT * FROM decisions WHERE id = ?", (decision_id,)).fetchone()
    return dict(row)


def list_decisions(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute("SELECT * FROM decisions ORDER BY decided_on DESC, id DESC").fetchall()
    return [dict(row) for row in rows]


def create_okr(connection: sqlite3.Connection, fields: Any, participant: str = "") -> dict[str, Any]:
    fields = _fields(fields)
    row = (
        _text(fields, "objective"),
        _text(fields, "key_result"),
        _text(fields, "unit", required=False),
        _number(fields, "baseline", required=False),
        _number(fields, "target"),
        _day(fields, "target_date"),
        _now(),
        participant,
        _metric(fields),
    )
    with connection:
        cursor = connection.execute(
            "INSERT INTO okrs (objective, key_result, unit, baseline, target, target_date, created_at, created_by, "
            "metric) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            row,
        )
    return get_okr(connection, cursor.lastrowid)


def get_okr(connection: sqlite3.Connection, okr_id: int) -> dict[str, Any]:
    row = connection.execute("SELECT * FROM okrs WHERE id = ?", (okr_id,)).fetchone()
    if row is None:
        raise UnknownOkr(okr_id)
    return dict(row)


def list_okrs(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute("SELECT * FROM okrs ORDER BY id").fetchall()
    return [dict(row) for row in rows]


def record_okr_value(
    connection: sqlite3.Connection, okr_id: int, fields: Any, participant: str = ""
) -> dict[str, Any]:
    fields = _fields(fields)
    get_okr(connection, okr_id)
    day = _day(fields, "day")
    value = _number(fields, "value")
    with connection:
        connection.execute(
            "INSERT INTO okr_values (okr_id, day, value, recorded_at, recorded_by) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT (okr_id, day) DO UPDATE SET value = excluded.value, "
            "recorded_at = excluded.recorded_at, recorded_by = excluded.recorded_by",
            (okr_id, day, value, _now(), participant),
        )
    return {"okr_id": okr_id, "day": day, "value": value}


def list_okr_values(connection: sqlite3.Connection, okr_id: int) -> list[dict[str, Any]]:
    get_okr(connection, okr_id)
    rows = connection.execute(
        "SELECT day, value FROM okr_values WHERE okr_id = ? ORDER BY day", (okr_id,)
    ).fetchall()
    return [dict(row) for row in rows]
