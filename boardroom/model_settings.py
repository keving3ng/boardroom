import json
import sqlite3
from typing import Any

from boardroom import store

OWNER = "kevin"
CLAUDE_MODELS = ("opus", "sonnet", "haiku")
CODEX_MODELS = ("gpt-6.3-astra", "gpt-6.2-sol", "gpt-6-luna")
ROLES: dict[str, tuple[str, tuple[str, ...]]] = {
    "ticket_default": ("opus", CLAUDE_MODELS),
    "ticket_small": ("sonnet", CLAUDE_MODELS),
    "ticket_visual": ("opus", CLAUDE_MODELS),
    "release_reviewer": ("opus", CLAUDE_MODELS),
    "close_judge": ("opus", CLAUDE_MODELS),
    "leon": ("opus", CLAUDE_MODELS),
    "triage": ("haiku", CLAUDE_MODELS),
    "router": ("haiku", CLAUDE_MODELS),
    "reports": ("sonnet", CLAUDE_MODELS),
    "blog": ("sonnet", CLAUDE_MODELS),
    "chatgpt_advisor": ("gpt-6.3-astra", CODEX_MODELS),
    "chatgpt_implementer": ("gpt-6.3-astra", CODEX_MODELS),
}
SCHEMA = """
CREATE TABLE IF NOT EXISTS model_setting_revisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    models TEXT NOT NULL,
    role TEXT NOT NULL,
    changed_by TEXT NOT NULL,
    changed_at TEXT NOT NULL
);
"""
HISTORY_LIMIT = 50
UNDO = "undo"


class StaleRevision(RuntimeError):
    pass


class NothingToUndo(RuntimeError):
    pass


def ensure_model_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(SCHEMA)


def _models_at(connection: sqlite3.Connection, revision: int) -> dict[str, str]:
    row = connection.execute("SELECT models FROM model_setting_revisions WHERE id = ?", (revision,)).fetchone()
    return _with_defaults({} if row is None else json.loads(row["models"]))


def _with_defaults(stored: dict[str, str]) -> dict[str, str]:
    return {
        role: stored[role] if stored.get(role) in allowed else default
        for role, (default, allowed) in ROLES.items()
    }


def _latest_revision(connection: sqlite3.Connection) -> int:
    row = connection.execute("SELECT MAX(id) AS latest FROM model_setting_revisions").fetchone()
    return row["latest"] or 0


def _changes(before: dict[str, str], after: dict[str, str]) -> list[dict[str, str]]:
    return [{"role": role, "from": before[role], "to": after[role]} for role in ROLES if before[role] != after[role]]


def _full_history(connection: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT id AS revision, models, role, changed_by, changed_at FROM model_setting_revisions ORDER BY id"
    ).fetchall()
    history = []
    before = _with_defaults({})
    for row in rows:
        after = _with_defaults(json.loads(row["models"]))
        history.append({
            "revision": row["revision"],
            "role": row["role"],
            "changed_by": row["changed_by"],
            "changed_at": row["changed_at"],
            "changes": _changes(before, after),
        })
        before = after
    return history


def _last_changes(history: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        change["role"]: {"revision": entry["revision"], "changed_at": entry["changed_at"]}
        for entry in history
        for change in entry["changes"]
    }


def current_settings(connection: sqlite3.Connection) -> dict[str, Any]:
    revision = _latest_revision(connection)
    history = _full_history(connection)
    return {
        "revision": revision,
        "models": _models_at(connection, revision),
        "choices": {role: list(allowed) for role, (_, allowed) in ROLES.items()},
        "history": history[::-1][:HISTORY_LIMIT],
        "last_changes": _last_changes(history),
    }


def _require_base(connection: sqlite3.Connection, body: Any) -> int:
    base = body.get("base_revision") if isinstance(body, dict) else None
    if type(base) is not int:
        raise store.InvalidInput("base_revision is required")
    latest = _latest_revision(connection)
    if base != latest:
        raise StaleRevision(f"settings changed; current revision is {latest}")
    return latest


def _append(connection: sqlite3.Connection, models: dict[str, str], role: str, who: str) -> dict[str, Any]:
    with connection:
        connection.execute(
            "INSERT INTO model_setting_revisions (models, role, changed_by, changed_at) VALUES (?, ?, ?, ?)",
            (json.dumps(models, sort_keys=True), role, who, store._now()),
        )
    return current_settings(connection)


def change_model(connection: sqlite3.Connection, body: Any, who: str) -> dict[str, Any]:
    latest = _require_base(connection, body)
    role = body.get("role")
    model = body.get("model")
    if not isinstance(role, str) or role not in ROLES:
        raise store.InvalidInput("unknown role")
    if model not in ROLES[role][1]:
        raise store.InvalidInput(f"model for {role} must be one of {', '.join(ROLES[role][1])}")
    models = _models_at(connection, latest)
    if models[role] == model:
        return current_settings(connection)
    models[role] = model
    return _append(connection, models, role, who)


def undo_change(connection: sqlite3.Connection, body: Any, who: str) -> dict[str, Any]:
    latest = _require_base(connection, body)
    if latest == 0:
        raise NothingToUndo("no change to undo")
    previous = connection.execute(
        "SELECT MAX(id) AS previous FROM model_setting_revisions WHERE id < ?", (latest,)
    ).fetchone()["previous"]
    return _append(connection, _models_at(connection, previous or 0), UNDO, who)
