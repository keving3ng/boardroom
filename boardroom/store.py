"""SQLite storage for Boardroom. The database path comes from configuration, never from code."""

import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS schema_info (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""
SCHEMA_VERSION = "1"


def open_store(path: str) -> sqlite3.Connection:
    connection = sqlite3.connect(path, check_same_thread=False)
    connection.execute("PRAGMA foreign_keys = ON")
    connection.executescript(SCHEMA)
    connection.execute(
        "INSERT OR IGNORE INTO schema_info (key, value) VALUES ('version', ?)",
        (SCHEMA_VERSION,),
    )
    connection.commit()
    return connection


def database_is_ready(connection: sqlite3.Connection) -> bool:
    row = connection.execute("SELECT value FROM schema_info WHERE key = 'version'").fetchone()
    return row is not None and row[0] == SCHEMA_VERSION


def ensure_parent(path: str) -> None:
    if path != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
