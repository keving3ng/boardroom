"""Ask records: a question for Kevin that the Boardroom Telegram bot posts into a Boardroom topic.

An ask is created open. The bot posts it with Approve and Reject buttons and stores where it landed.
Only a press from the configured approver's Telegram id resolves it; every press, refused ones too,
is kept in ask_presses. An ask linked to a Workbench ask can be decided only on the message that showed
Workbench's own question (kept in workbench_shown). When an ask carries a workbench_ask_id, its resolution is also queued as an
resolution for the Workbench sync to post to POST /api/boardroom/asks/{id}/resolve, with the
Workbench ask's version (workbench_ask_version, default 1) and the approver's Telegram id.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any

from boardroom import sync
from boardroom.store import MAX_INTEGER, InvalidInput

DEFAULT_TOPIC = "Boardroom"
MAX_QUESTION = 300
MAX_DETAIL = 3000
MAX_TOPIC = 64
OPEN = "open"
APPROVED = "approved"
REJECTED = "rejected"
ACTIONS = {"approve": APPROVED, "reject": REJECTED}
STATUSES = (OPEN, APPROVED, REJECTED)

ASK_SCHEMA = """
CREATE TABLE IF NOT EXISTS asks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    question TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    topic TEXT NOT NULL,
    workbench_ask_id TEXT,
    workbench_ask_version INTEGER,
    status TEXT NOT NULL DEFAULT 'open',
    created_by TEXT NOT NULL,
    created_at TEXT NOT NULL,
    chat_id TEXT,
    message_thread_id INTEGER,
    message_id INTEGER,
    posted_at TEXT,
    post_attempts INTEGER NOT NULL DEFAULT 0,
    post_error TEXT,
    resolved_at TEXT,
    resolved_by TEXT,
    resolved_telegram_id TEXT,
    workbench_shown TEXT
);
CREATE INDEX IF NOT EXISTS asks_unposted ON asks (posted_at, id);
CREATE TABLE IF NOT EXISTS ask_presses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ask_id INTEGER NOT NULL REFERENCES asks (id),
    telegram_user_id TEXT NOT NULL,
    action TEXT NOT NULL,
    outcome TEXT NOT NULL,
    pressed_at TEXT NOT NULL
);
"""


class UnknownAsk(LookupError):
    pass


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def ensure_ask_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(ASK_SCHEMA)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(asks)")}
    if "workbench_ask_version" not in columns:
        connection.execute("ALTER TABLE asks ADD COLUMN workbench_ask_version INTEGER")
    if "workbench_shown" not in columns:
        connection.execute("ALTER TABLE asks ADD COLUMN workbench_shown TEXT")
    connection.commit()


def _version(fields: dict[str, Any], workbench_ask_id: str | None) -> int | None:
    value = fields.get("workbench_ask_version")
    if value is None:
        return 1 if workbench_ask_id else None
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_INTEGER:
        raise InvalidInput("workbench_ask_version must be a whole number of 1 or more")
    if not workbench_ask_id:
        raise InvalidInput("workbench_ask_version needs workbench_ask_id")
    return value


def _text(fields: dict[str, Any], name: str, limit: int, required: bool) -> str:
    value = fields.get(name, None if required else "")
    if value is None and not required:
        value = ""
    if not isinstance(value, str) or (required and not value.strip()):
        raise InvalidInput(f"{name} must be a non-empty string" if required else f"{name} must be a string")
    value = value.strip()
    if len(value) > limit:
        raise InvalidInput(f"{name} must be at most {limit} characters")
    return value


def create_ask(connection: sqlite3.Connection, fields: Any, participant: str) -> dict[str, Any]:
    if not isinstance(fields, dict):
        raise InvalidInput("body must be a JSON object")
    question = _text(fields, "question", MAX_QUESTION, required=True)
    detail = _text(fields, "detail", MAX_DETAIL, required=False)
    topic = _text(fields, "topic", MAX_TOPIC, required=False) or DEFAULT_TOPIC
    if any(not c.isprintable() for c in topic):
        raise InvalidInput("topic must be printable text")
    workbench_ask_id = _text(fields, "workbench_ask_id", 128, required=False) or None
    workbench_ask_version = _version(fields, workbench_ask_id)
    with connection:
        cursor = connection.execute(
            "INSERT INTO asks (question, detail, topic, workbench_ask_id, workbench_ask_version, created_by, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?)",
            (question, detail, topic, workbench_ask_id, workbench_ask_version, participant, utc_now()),
        )
    return get_ask(connection, int(cursor.lastrowid))


def get_ask(connection: sqlite3.Connection, ask_id: int) -> dict[str, Any]:
    row = connection.execute("SELECT * FROM asks WHERE id = ?", (ask_id,)).fetchone()
    if row is None:
        raise UnknownAsk(ask_id)
    ask = dict(row)
    ask["presses"] = [
        dict(press)
        for press in connection.execute(
            "SELECT telegram_user_id, action, outcome, pressed_at FROM ask_presses WHERE ask_id = ? ORDER BY id",
            (ask_id,),
        )
    ]
    ask["delivery"] = sync.refused_resolution(connection, ask_id)
    return ask


def public_view(ask: dict[str, Any]) -> dict[str, Any]:
    """An ask as the API returns it: Workbench's text stays with Workbench's readers and the approver."""
    return {name: value for name, value in ask.items() if name != "workbench_shown"}


def list_asks(connection: sqlite3.Connection, status: str | None = None) -> list[dict[str, Any]]:
    if status is not None and status not in STATUSES:
        raise InvalidInput(f"status must be one of {', '.join(STATUSES)}")
    query = "SELECT * FROM asks" + (" WHERE status = ?" if status else "") + " ORDER BY id DESC"
    return [dict(row) for row in connection.execute(query, (status,) if status else ())]


def unposted(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT * FROM asks WHERE posted_at IS NULL "
        "OR (status = ? AND workbench_ask_id IS NOT NULL AND workbench_shown IS NULL) ORDER BY id",
        (OPEN,),
    ).fetchall()
    return [dict(row) for row in rows]


def posted_in(connection: sqlite3.Connection, chat_id: str, message_id: int) -> list[dict[str, Any]]:
    """The asks one Telegram message carries, oldest first."""
    rows = connection.execute(
        "SELECT * FROM asks WHERE chat_id = ? AND message_id = ? ORDER BY id", (chat_id, message_id)
    ).fetchall()
    return [dict(row) for row in rows]


def write_posted(
    connection: sqlite3.Connection, ask_ids: list[int], chat_id: str, thread_id: int, message_id: int
) -> None:
    """Mark asks as posted in one message. The caller owns the transaction."""
    now = utc_now()
    connection.executemany(
        "UPDATE asks SET chat_id = ?, message_thread_id = ?, message_id = ?, posted_at = ?, "
        "post_attempts = post_attempts + 1, post_error = NULL WHERE id = ?",
        [(chat_id, thread_id, message_id, now, ask_id) for ask_id in ask_ids],
    )


def mark_posted(
    connection: sqlite3.Connection,
    ask_id: int,
    chat_id: str,
    thread_id: int,
    message_id: int,
    workbench_shown: str | None = None,
) -> None:
    with connection:
        write_posted(connection, [ask_id], chat_id, thread_id, message_id)
        connection.execute("UPDATE asks SET workbench_shown = ? WHERE id = ?", (workbench_shown, ask_id))


def mark_held(connection: sqlite3.Connection, ask_id: int, reason: str) -> None:
    with connection:
        connection.execute("UPDATE asks SET post_error = ? WHERE id = ?", (reason, ask_id))


def showed_the_question(ask: dict[str, Any], message: tuple[str, int] | None) -> bool:
    """Whether a press on this message was made with the real question in view."""
    if not ask["workbench_ask_id"]:
        return True
    return ask["workbench_shown"] is not None and message == (ask["chat_id"], ask["message_id"])


def mark_post_failed(connection: sqlite3.Connection, ask_id: int, error: str) -> None:
    with connection:
        connection.execute(
            "UPDATE asks SET post_attempts = post_attempts + 1, post_error = ? WHERE id = ?", (error, ask_id)
        )


def press(
    connection: sqlite3.Connection,
    ask_id: int,
    action: str,
    telegram_user_id: str,
    approver_id: str | None,
    approver_name: str,
    message: tuple[str, int] | None = None,
) -> dict[str, Any]:
    """Record one button press and queue its Workbench update. Returns the outcome and the ask.

    The caller owns the transaction, so the decision and the queued update are saved together.

    Outcomes: "resolved" (the approver pressed an open ask), "not_approver" (anyone else; nothing
    changes), "already_resolved" (the approver pressed an ask that was already decided), "not_shown" (the
    pressed message did not show the Workbench question; nothing changes).
    """
    if action not in ACTIONS:
        raise InvalidInput("action must be approve or reject")
    before = get_ask(connection, ask_id)
    now = utc_now()
    if not approver_id or telegram_user_id != approver_id:
        outcome = "not_approver"
    elif before["status"] == OPEN and not showed_the_question(before, message):
        outcome = "not_shown"
        sync.forbid_resend_against(connection, before["workbench_ask_id"], ACTIONS[action])
    else:
        cursor = connection.execute(
            "UPDATE asks SET status = ?, resolved_at = ?, resolved_by = ?, resolved_telegram_id = ? "
            "WHERE id = ? AND status = ?",
            (ACTIONS[action], now, approver_name, telegram_user_id, ask_id, OPEN),
        )
        outcome = "resolved" if cursor.rowcount == 1 else "already_resolved"
    connection.execute(
        "INSERT INTO ask_presses (ask_id, telegram_user_id, action, outcome, pressed_at) VALUES (?, ?, ?, ?, ?)",
        (ask_id, telegram_user_id, action, outcome, now),
    )
    ask = get_ask(connection, ask_id)
    if outcome == "already_resolved" and ask["workbench_ask_id"]:
        sync.forbid_resend_against(connection, ask["workbench_ask_id"], ACTIONS[action])
    if outcome == "resolved" and ask["workbench_ask_id"]:
        sync.queue_ask_resolved(connection, ask["workbench_ask_id"], ask["workbench_ask_version"] or 1,
                                ask["status"], telegram_user_id, approver_name, ask_id)
    return {"outcome": outcome, "ask": ask}
