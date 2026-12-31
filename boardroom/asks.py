"""Ask records: a question for Kevin that the Boardroom Telegram bot posts into a Boardroom topic.

An ask is created open. The bot posts it with Approve and Reject buttons and stores where it landed.
Only a press from the configured approver's Telegram id, or the owner on the web route, resolves it; every
press and web decision, refused ones too, is kept in ask_presses with where it came from (via). A press counts only on
the message stored as showing that ask. An ask linked to a Workbench ask keeps no question or detail of the caller's: what
Kevin was shown is Workbench's own question (kept in workbench_shown). When an ask carries a workbench_ask_id, its resolution is also queued as an
resolution for the Workbench sync to post to POST /api/boardroom/asks/{id}/resolve, with the
Workbench ask's version (workbench_ask_version, default 1) and the approver's Telegram id.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from typing import Any, NamedTuple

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
QUEUED = "queued"
RETRYING = "retrying"
RESEND_PENDING = "resend_pending"
REFUSED = "refused"
HELD_BACK = "held_back"
DELIVERED = "delivered"
VIA_TELEGRAM = "telegram"
VIA_WEB = "web"
PRIVATE_COLUMNS = ("workbench_shown", "message_outdated", "telegram_shown", "telegram_shown_whole", "telegram_topic_shown",
                   "delivery_shown")
NOT_SHOWN_IN_FULL = (
    "Part of this ask was cut or is not known to have been shown to Kevin. The status covers only shown_text "
    "(null: nothing is known to have been shown) and is no approval of anything else."
)
STATUSES = (OPEN, APPROVED, REJECTED)
MAX_POST_REFUSALS = 5
REFUSED_POST_RETRY_SECONDS = 3600
WAITING_TO_POST = (
    "status = 'open' AND (message_id IS NULL OR (workbench_ask_id IS NOT NULL AND workbench_shown IS NULL))"
)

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
    post_refusals INTEGER NOT NULL DEFAULT 0,
    post_failed_at REAL,
    resolved_at TEXT,
    resolved_by TEXT,
    resolved_telegram_id TEXT,
    workbench_shown TEXT,
    message_outdated INTEGER NOT NULL DEFAULT 0,
    telegram_shown TEXT,
    telegram_shown_whole INTEGER NOT NULL DEFAULT 0,
    telegram_topic_shown INTEGER NOT NULL DEFAULT 0,
    delivery_shown TEXT
);
CREATE INDEX IF NOT EXISTS asks_unposted ON asks (posted_at, id);
CREATE TABLE IF NOT EXISTS ask_presses (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ask_id INTEGER NOT NULL REFERENCES asks (id),
    telegram_user_id TEXT NOT NULL,
    action TEXT NOT NULL,
    outcome TEXT NOT NULL,
    pressed_at TEXT NOT NULL,
    via TEXT NOT NULL DEFAULT 'telegram'
);
"""


class UnknownAsk(LookupError):
    pass


class Rendering(NamedTuple):
    text: str
    whole: bool
    topic_shown: bool = False


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def ensure_ask_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(ASK_SCHEMA)
    columns = {row[1] for row in connection.execute("PRAGMA table_info(asks)")}
    if "workbench_ask_version" not in columns:
        connection.execute("ALTER TABLE asks ADD COLUMN workbench_ask_version INTEGER")
    if "workbench_shown" not in columns:
        connection.execute("ALTER TABLE asks ADD COLUMN workbench_shown TEXT")
    if "message_outdated" not in columns:
        connection.execute("ALTER TABLE asks ADD COLUMN message_outdated INTEGER NOT NULL DEFAULT 0")
    if "post_refusals" not in columns:
        connection.execute("ALTER TABLE asks ADD COLUMN post_refusals INTEGER NOT NULL DEFAULT 0")
    if "post_failed_at" not in columns:
        connection.execute("ALTER TABLE asks ADD COLUMN post_failed_at REAL")
    if "telegram_shown" not in columns:
        connection.execute("ALTER TABLE asks ADD COLUMN telegram_shown TEXT")
    if "telegram_shown_whole" not in columns:
        connection.execute("ALTER TABLE asks ADD COLUMN telegram_shown_whole INTEGER NOT NULL DEFAULT 0")
    if "telegram_topic_shown" not in columns:
        connection.execute("ALTER TABLE asks ADD COLUMN telegram_topic_shown INTEGER NOT NULL DEFAULT 0")
    if "delivery_shown" not in columns:
        connection.execute("ALTER TABLE asks ADD COLUMN delivery_shown TEXT")
    if "via" not in {row[1] for row in connection.execute("PRAGMA table_info(ask_presses)")}:
        connection.execute("ALTER TABLE ask_presses ADD COLUMN via TEXT NOT NULL DEFAULT 'telegram'")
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
    workbench_ask_id = _text(fields, "workbench_ask_id", 128, required=False) or None
    question = _text(fields, "question", MAX_QUESTION, required=workbench_ask_id is None)
    detail = _text(fields, "detail", MAX_DETAIL, required=False)
    if workbench_ask_id:
        question, detail = "", ""
    topic = _text(fields, "topic", MAX_TOPIC, required=False) or DEFAULT_TOPIC
    if any(not c.isprintable() for c in topic):
        raise InvalidInput("topic must be printable text")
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
            "SELECT telegram_user_id, action, outcome, pressed_at, via FROM ask_presses WHERE ask_id = ? ORDER BY id",
            (ask_id,),
        )
    ]
    ask["delivery"] = sync.refused_resolution(connection, ask_id) or sync.pending_resolution(connection, ask_id)
    ask["answer_delivered_at"] = sync.delivered_at(connection, ask_id)
    return ask


def delivery_state(ask: dict[str, Any]) -> str | None:
    """How far the answer to a decided linked ask got on its way to Workbench; None when there is none to deliver."""
    if not ask["workbench_ask_id"] or ask["status"] == OPEN:
        return None
    if ask["answer_delivered_at"]:
        return DELIVERED
    problem = ask["delivery"]
    if problem is None or (problem["state"] == "pending" and problem["error"] is None):
        return QUEUED
    if problem["state"] == "pending":
        return RETRYING
    if problem["state"] == "resend_pending":
        return RESEND_PENDING
    return HELD_BACK if problem["error"] == sync.CONTRADICTED_ERROR else REFUSED


def public_view(ask: dict[str, Any]) -> dict[str, Any]:
    shown = {name: value for name, value in ask.items() if name not in PRIVATE_COLUMNS}
    if ask["workbench_ask_id"]:
        shown.update(question="", detail="")
    elif ask["status"] != OPEN:
        shown.update(_withheld(ask))
    return shown


def _withheld(ask: dict[str, Any]) -> dict[str, Any]:
    withheld: dict[str, Any] = {}
    if not ask["telegram_shown_whole"]:
        withheld.update(question="", detail="", shown_text=ask["telegram_shown"], not_shown_in_full=NOT_SHOWN_IN_FULL)
    if not ask["telegram_topic_shown"]:
        withheld["topic"] = ""
    return withheld


def read_back(ask: dict[str, Any], reader: str, is_owner: bool) -> dict[str, Any]:
    shown = public_view(ask)
    may_read_shown_text = is_owner or reader == ask["created_by"]
    if may_read_shown_text and ask["workbench_ask_id"] and ask["status"] != OPEN:
        shown["shown_text"] = ask["workbench_shown"]
    return shown


def list_asks(connection: sqlite3.Connection, status: str | None = None) -> list[dict[str, Any]]:
    if status is not None and status not in STATUSES:
        raise InvalidInput(f"status must be one of {', '.join(STATUSES)}")
    query = "SELECT * FROM asks" + (" WHERE status = ?" if status else "") + " ORDER BY id DESC"
    return [dict(row) for row in connection.execute(query, (status,) if status else ())]


def unposted(connection: sqlite3.Connection, now: float) -> list[dict[str, Any]]:
    rows = connection.execute(
        f"SELECT * FROM asks WHERE {WAITING_TO_POST} "
        "AND (post_refusals < ? OR post_failed_at IS NULL OR post_failed_at <= ?) ORDER BY id",
        (MAX_POST_REFUSALS, now - REFUSED_POST_RETRY_SECONDS),
    ).fetchall()
    return [dict(row) for row in rows]


def post_kept_refused(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        f"SELECT * FROM asks WHERE {WAITING_TO_POST} AND post_refusals >= ? ORDER BY id", (MAX_POST_REFUSALS,)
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
    rendering: Rendering | None = None,
) -> None:
    with connection:
        write_posted(connection, [ask_id], chat_id, thread_id, message_id)
        write_shown(connection, {ask_id: rendering} if rendering else {})
        connection.execute("UPDATE asks SET workbench_shown = ? WHERE id = ?", (workbench_shown, ask_id))


def write_shown(connection: sqlite3.Connection, renderings: dict[int, Rendering]) -> None:
    connection.executemany(
        "UPDATE asks SET telegram_shown = ?, telegram_shown_whole = ?, telegram_topic_shown = ? "
        "WHERE id = ? AND status = ?",
        [(shown.text, int(shown.whole), int(shown.topic_shown), ask_id, OPEN) for ask_id, shown in renderings.items()],
    )


def outdated_messages(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    """Decided asks whose Telegram message lacks the decision or how far its answer got. One never posted has none."""
    rows = connection.execute(
        "SELECT id FROM asks WHERE message_id IS NOT NULL AND status != ? AND (message_outdated = 1 "
        "OR (workbench_ask_id IS NOT NULL AND delivery_shown IS NOT ?)) ORDER BY id",
        (OPEN, DELIVERED),
    ).fetchall()
    decided = [get_ask(connection, row[0]) for row in rows]
    return [ask for ask in decided if ask["message_outdated"] or delivery_state(ask) != ask["delivery_shown"]]


def mark_message_outdated(connection: sqlite3.Connection, ask_id: int) -> None:
    """The caller owns the transaction."""
    connection.execute("UPDATE asks SET message_outdated = 1 WHERE id = ?", (ask_id,))


def mark_message_current(connection: sqlite3.Connection, ask: dict[str, Any]) -> None:
    """Its message now shows this reading of the ask; a delivery change since then is still to be shown."""
    with connection:
        connection.execute("UPDATE asks SET message_outdated = 0, delivery_shown = ? WHERE id = ?",
                           (delivery_state(ask), ask["id"]))


def mark_held(connection: sqlite3.Connection, ask_id: int, reason: str) -> None:
    with connection:
        connection.execute("UPDATE asks SET post_error = ? WHERE id = ?", (reason, ask_id))


def showed_the_question(ask: dict[str, Any], message: tuple[str, int] | None) -> bool:
    """Whether a press on this message was made with the ask's own question in view."""
    if message is None or message != (ask["chat_id"], ask["message_id"]):
        return False
    return not ask["workbench_ask_id"] or ask["workbench_shown"] is not None


def mark_post_failed(
    connection: sqlite3.Connection, ask_id: int, error: str, refused: bool, failed_at: float
) -> None:
    with connection:
        connection.execute(
            "UPDATE asks SET post_attempts = post_attempts + 1, post_refusals = post_refusals + ?, post_error = ?, "
            "post_failed_at = ? WHERE id = ?",
            (int(refused), error, failed_at, ask_id),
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
    pressed message is not the one that showed this ask; nothing changes).
    """
    if action not in ACTIONS:
        raise InvalidInput("action must be approve or reject")
    before = get_ask(connection, ask_id)
    if not approver_id or telegram_user_id != approver_id:
        record_press(connection, ask_id, telegram_user_id, action, "not_approver", VIA_TELEGRAM)
        return {"outcome": "not_approver", "ask": get_ask(connection, ask_id)}
    return decide(connection, before, action, telegram_user_id, approver_name,
                  showed_the_question(before, message), VIA_TELEGRAM)


def decide_from_web(
    connection: sqlite3.Connection, ask_id: int, fields: Any, approver_id: str | None, approver_name: str
) -> dict[str, Any]:
    """Decide an ask as the owner, with the result of a press on its own message. The caller checked who it is.

    approver_id is the owner's Telegram id, None while the bot is off. Workbench accepts no answer without it, so
    a linked ask then counts as "not_shown". The caller owns the transaction; outcomes are those of press.
    """
    resolution = fields.get("resolution") if isinstance(fields, dict) else None
    action = next((name for name, status in ACTIONS.items() if status == resolution), None)
    if action is None:
        raise InvalidInput(f"resolution must be {APPROVED} or {REJECTED}")
    ask = get_ask(connection, ask_id)
    shown = not ask["workbench_ask_id"] or (ask["workbench_shown"] is not None and approver_id is not None)
    result = decide(connection, ask, action, approver_id, approver_name, shown, VIA_WEB)
    if result["outcome"] != "not_shown":
        mark_message_outdated(connection, ask_id)
    return result


def decide(
    connection: sqlite3.Connection,
    ask: dict[str, Any],
    action: str,
    telegram_user_id: str | None,
    approver_name: str,
    shown: bool,
    via: str,
) -> dict[str, Any]:
    """The approver's answer, from Telegram or the web. The first one stands."""
    ask_id, workbench_ask_id = ask["id"], ask["workbench_ask_id"]
    if ask["status"] == OPEN and not shown:
        outcome = "not_shown"
    else:
        cursor = connection.execute(
            "UPDATE asks SET status = ?, resolved_at = ?, resolved_by = ?, resolved_telegram_id = ? "
            "WHERE id = ? AND status = ?",
            (ACTIONS[action], utc_now(), approver_name, telegram_user_id, ask_id, OPEN),
        )
        outcome = "resolved" if cursor.rowcount == 1 else "already_resolved"
    record_press(connection, ask_id, telegram_user_id or "", action, outcome, via)
    if workbench_ask_id and outcome == "resolved":
        sync.queue_ask_resolved(connection, workbench_ask_id, ask["workbench_ask_version"] or 1,
                                ACTIONS[action], telegram_user_id, approver_name, ask_id)
    elif workbench_ask_id:
        sync.forbid_send_against(connection, workbench_ask_id, ACTIONS[action])
    return {"outcome": outcome, "ask": get_ask(connection, ask_id)}


def record_press(
    connection: sqlite3.Connection, ask_id: int, telegram_user_id: str, action: str, outcome: str, via: str
) -> None:
    connection.execute(
        "INSERT INTO ask_presses (ask_id, telegram_user_id, action, outcome, pressed_at, via) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (ask_id, telegram_user_id, action, outcome, utc_now(), via),
    )
