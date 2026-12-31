"""The Boardroom Telegram bot: owns the Boardroom forum topics and posts Ask records into them.

Boardroom has its own bot (separate from the Leon and Bullpen bots). It creates the topics it needs
in the configured forum group, posts each new ask with Approve and Reject buttons, and long-polls
for button presses. A press resolves an ask only from the configured approver's Telegram id. After a decision
on the web route, the next round brings the ask's message up to date.

An ask linked to a Workbench ask is posted with the question Boardroom reads from Workbench, never the
caller's own text, and is held back while that question cannot be read and shown whole.

Asks that already exist when the bot first starts share one summary message, which is edited in place as
they are decided. Only asks created after that are posted one by one.

Telegram calls never run under the database lock. The bot token is only ever read from a file and
never appears in a log line, an error message or a repr.
"""

from __future__ import annotations

import json
import sqlite3
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Protocol

from boardroom import asks, collectors
from boardroom.store import MAX_INTEGER, InvalidInput
from boardroom.workbench import WorkbenchError

TOKEN_FILE_ENV = "BOARDROOM_TELEGRAM_TOKEN_FILE"
TOKEN_ENV = "TELEGRAM_BOT_TOKEN"
CHAT_ID_ENV = "BOARDROOM_TELEGRAM_CHAT_ID"
APPROVER_ID_ENV = "BOARDROOM_TELEGRAM_APPROVER_ID"
APPROVER_NAME_ENV = "BOARDROOM_TELEGRAM_APPROVER_NAME"
API_URL_ENV = "BOARDROOM_TELEGRAM_API_URL"
POLL_TIMEOUT_ENV = "BOARDROOM_TELEGRAM_POLL_TIMEOUT"
DEFAULT_API_URL = "https://api.telegram.org"
DEFAULT_APPROVER_NAME = "kevin"
DEFAULT_POLL_TIMEOUT = 25
CALLBACK_PREFIX = "ask"
TOPIC_GONE = "message thread not found"
NOT_MODIFIED = "message is not modified"
MESSAGE_GONE = "message to edit not found"
BACKLOG_KEY = "backlog_summary"
NO_BACKLOG = "none"
# Telegram refused this edit itself, so asking again rarely helps. A bad token (401, 404) breaks every call, not one edit.
REFUSED_STATUSES = (400, 403)
MAX_EDIT_REFUSALS = 5
ASK_POST_KEPT_REFUSED = "ask_post_kept_refused"
# Seconds to wait after the first, second, ... failed edit in a row; the last one repeats.
EDIT_RETRY_DELAYS = (0, 30, 120, 600)
# Three asks with the longest question and detail stay under Telegram's 4096-character limit.
SUMMARY_ASKS_SHOWN = 3
SUMMARY_DETAIL_SHOWN = 250
# With the longest question and author, a quoted detail this long stays under the same limit, decision line included.
QUOTE_UNITS_SHOWN = 3200
# A Workbench question is shown whole or not at all; this leaves room for the decision line.
QUESTION_UNITS_LIMIT = 3900
QUESTION_FIELDS = (("what", "Question"), ("why", "Why"), ("default_action", "If there is no answer"))
NO_VISIBLE_TEXT = "(no visible text)"
BLANK_CHARACTERS = "\u115f\u1160\u2800\u3164\uffa0"  # Python calls these printable, but they show as blanks
EMOJI_SELECTORS = "\ufe0e\ufe0f"
KEYCAP_BASES = "#*0123456789"
EMOJI_PRESENTATION = "\ufe0f"
KEYCAP = "\u20e3"
INVISIBLE_PRINTABLE = (
    (0x034F, 0x034F),
    (0x115F, 0x1160),
    (0x17B4, 0x17B5),
    (0x180B, 0x180F),
    (0x3164, 0x3164),
    (0xFE00, 0xFE0F),
    (0xFFA0, 0xFFA0),
    (0x16FE4, 0x16FE4),
    (0x1D159, 0x1D159),
    (0xE0000, 0xE0FFF),
)
# With the longest Workbench question and the decision line, each of these stays under Telegram's limit.
DELIVERY_LINES = {
    asks.QUEUED: "Not delivered to Workbench yet.",
    asks.RETRYING: "Not delivered to Workbench yet: the last try failed. Boardroom keeps trying.",
    asks.RESEND_PENDING: "Not delivered: Workbench refused this answer. Boardroom may send it once more.",
    asks.REFUSED: "Not delivered: Workbench refused this answer.",
    asks.HELD_BACK: "Not delivered: the other button was pressed later, so it was not sent.",
    asks.DELIVERED: "Delivered to Workbench.",
}
SETTLED_DELIVERIES = (asks.REFUSED, asks.HELD_BACK, asks.DELIVERED)
DELIVERY_SHOWN_ELSEWHERE = "Not known here if it reached Workbench: see the newer message for this ask."
LABELS = {asks.APPROVED: "Approved", asks.REJECTED: "Rejected"}

TELEGRAM_SCHEMA = """
CREATE TABLE IF NOT EXISTS telegram_topics (
    chat_id TEXT NOT NULL,
    name TEXT NOT NULL,
    message_thread_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (chat_id, name)
);
CREATE TABLE IF NOT EXISTS telegram_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


class TelegramError(Exception):
    """A Bot API call failed. The message names the method and status, never the token or URL."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class Unshowable(Exception):
    """The Workbench question cannot be shown, so there is nothing to approve yet."""


class AskSource(Protocol):
    def open_asks(self) -> list[dict[str, Any]]: ...


class Api(Protocol):
    def call(self, method: str, params: dict[str, Any], timeout: float | None = None) -> Any: ...


class TelegramClient:
    def __init__(self, token: str, api_url: str = DEFAULT_API_URL, timeout: float = 30.0) -> None:
        self._token = token
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout

    def __repr__(self) -> str:
        return f"TelegramClient(api_url={self.api_url!r})"

    def call(self, method: str, params: dict[str, Any], timeout: float | None = None) -> Any:
        request = urllib.request.Request(
            f"{self.api_url}/bot{self._token}/{method}",
            data=json.dumps(params).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout or self.timeout) as response:
                body = json.loads(response.read())
        except urllib.error.HTTPError as error:
            description = _description(error)
            raise TelegramError(f"{method}: HTTP {error.code}{description}", error.code) from None
        except (urllib.error.URLError, OSError, ValueError) as error:
            raise TelegramError(f"{method}: {type(error).__name__}") from None
        if not isinstance(body, dict) or not body.get("ok"):
            raise TelegramError(f"{method}: not ok")
        return body.get("result")


def _description(error: urllib.error.HTTPError) -> str:
    try:
        text = json.loads(error.read()).get("description", "")
    except Exception:
        return ""
    return f" {str(text)[:200]}" if isinstance(text, str) and text else ""


def ensure_telegram_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(TELEGRAM_SCHEMA)
    connection.commit()


def get_state(connection: sqlite3.Connection, key: str) -> str | None:
    row = connection.execute("SELECT value FROM telegram_state WHERE key = ?", (key,)).fetchone()
    return None if row is None else row[0]


def _write_state(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        "INSERT INTO telegram_state (key, value) VALUES (?, ?) "
        "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def set_state(connection: sqlite3.Connection, key: str, value: str) -> None:
    with connection:
        _write_state(connection, key, value)


def backlog_summary(connection: sqlite3.Connection) -> dict[str, Any] | None:
    """The stored first-start summary, or None when there is none.

    It holds chat_id, message_id and text; retry (see failed_edit_retry) while an edit is failing; and gave_up,
    which is true after an edit was dropped.
    """
    stored = get_state(connection, BACKLOG_KEY)
    return None if stored in (None, NO_BACKLOG) else json.loads(stored)


def store_backlog_summary(
    connection: sqlite3.Connection,
    ask_ids: list[int],
    thread_id: int,
    summary: dict[str, Any],
    renderings: dict[int, asks.Rendering],
) -> None:
    """Remember the summary and mark its asks posted in one transaction, so a restart sends neither again."""
    with connection:
        _write_state(connection, BACKLOG_KEY, json.dumps(summary))
        asks.write_posted(connection, ask_ids, summary["chat_id"], thread_id, summary["message_id"])
        asks.write_shown(connection, renderings)


def store_summary_edit(
    connection: sqlite3.Connection, summary: dict[str, Any], renderings: dict[int, asks.Rendering]
) -> None:
    with connection:
        _write_state(connection, BACKLOG_KEY, json.dumps(summary))
        asks.write_shown(connection, renderings)


def retry_dropped_edit(connection: sqlite3.Connection, summary: dict[str, Any]) -> None:
    """Forget the text of a dropped edit, so the next round tries it afresh. The caller owns the transaction."""
    fresh = {"chat_id": summary["chat_id"], "message_id": summary["message_id"], "text": ""}
    _write_state(connection, BACKLOG_KEY, json.dumps(fresh))


def failed_edit_retry(previous: dict[str, Any] | None, error: TelegramError, now: float) -> dict[str, Any]:
    """What to remember after a failed edit: failures and refusals in a row, and when to try again."""
    previous = previous or {"failures": 0, "refusals": 0}
    delay = EDIT_RETRY_DELAYS[min(previous["failures"], len(EDIT_RETRY_DELAYS) - 1)]
    return {
        "failures": previous["failures"] + 1,
        "refusals": previous["refusals"] + (error.status in REFUSED_STATUSES),
        "next_at": now + delay,
    }


def post_refused(error: Exception) -> bool:
    if not isinstance(error, TelegramError):
        return True
    return error.status in REFUSED_STATUSES and TOPIC_GONE not in str(error)


def topic_thread(connection: sqlite3.Connection, chat_id: str, name: str) -> int | None:
    row = connection.execute(
        "SELECT message_thread_id FROM telegram_topics WHERE chat_id = ? AND name = ?", (chat_id, name)
    ).fetchone()
    return None if row is None else int(row[0])


def forget_topic(connection: sqlite3.Connection, chat_id: str, name: str) -> None:
    with connection:
        connection.execute("DELETE FROM telegram_topics WHERE chat_id = ? AND name = ?", (chat_id, name))


def render_ask(ask: dict[str, Any]) -> asks.Rendering:
    if ask.get("workbench_shown"):
        return asks.Rendering(ask["workbench_shown"], True)
    parts = [f"Ask #{ask['id']}: {one_line(ask['question'])}"]
    whole = drops_nothing(ask["question"], ask["created_by"])
    if ask["detail"]:
        detail = quoted(ask["detail"])
        whole = whole and detail.whole and drops_nothing(ask["detail"])
        parts.append(f"Details:\n{detail.text}")
    parts.append(f"From {one_line(ask['created_by'])}")
    return asks.Rendering("\n\n".join(parts), whole, topic_shown=True)


def ask_text(ask: dict[str, Any]) -> str:
    return render_ask(ask).text


def decided_text(ask: dict[str, Any], on_its_own_message: bool = True) -> str:
    """Any other message is never edited again, so it must not promise an update on an answer still on its way."""
    text = f"{ask_text(ask)}\n\n{LABELS[ask['status']]} by {ask['resolved_by']} at {ask['resolved_at']}"
    state = asks.delivery_state(ask)
    if state is None:
        return text
    settled = on_its_own_message or state in SETTLED_DELIVERIES
    return f"{text}\n{DELIVERY_LINES[state] if settled else DELIVERY_SHOWN_ELSEWHERE}"


def button_row(ask_id: int, suffix: str = "") -> list[dict[str, str]]:
    return [
        {"text": f"Approve{suffix}", "callback_data": f"{CALLBACK_PREFIX}:{ask_id}:approve"},
        {"text": f"Reject{suffix}", "callback_data": f"{CALLBACK_PREFIX}:{ask_id}:reject"},
    ]


def buttons(ask_id: int) -> dict[str, Any]:
    return {"inline_keyboard": [button_row(ask_id)]}


def question_text(ask: dict[str, Any], listed: list[dict[str, Any]]) -> str:
    """Workbench's own question for a linked ask, whole, matched by ask id and version."""
    version = ask["workbench_ask_version"] or 1
    question = next(
        (item for item in listed
         if item["id"] == ask["workbench_ask_id"] and item["body"].get("version") == version),
        None,
    )
    if question is None:
        raise Unshowable("Workbench does not list this ask at this version as open")
    body = question["body"]
    if body.get("question") is True:
        raise Unshowable("this Workbench question has its own options, which Approve and Reject cannot answer")
    parts = [f"Ask #{ask['id']}: Workbench ask {one_line(ask['workbench_ask_id'])}, version {version}"]
    for field, heading in QUESTION_FIELDS:
        value = body.get(field)
        if not isinstance(value, str) or not visible_text(value):
            raise Unshowable(f"the Workbench ask has no readable {field}")
        parts.append(f"{heading}:\n{quote_lines(value)}")
    parts.append(f"Sent to Boardroom by {one_line(ask['created_by'])}")
    text = "\n\n".join(parts)
    if utf16_units(text) > QUESTION_UNITS_LIMIT:
        raise Unshowable("the Workbench question is too long to show whole in one message")
    return text


def utf16_units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2  # Telegram counts UTF-16 units, two bytes each


def quote_lines(text: str) -> str:
    return "\n".join(f"> {visible_text(line)}".rstrip() for line in text.splitlines())


def quoted(text: str) -> asks.Rendering:
    """Every line of the text behind "> ", so none can pass for the bot's own. A cut is marked outside the quote."""
    block = quote_lines(text)
    units = block.encode("utf-16-le")  # Telegram counts UTF-16 units, two bytes each
    if len(units) <= QUOTE_UNITS_SHOWN * 2:
        return asks.Rendering(block, True)
    kept = units[:QUOTE_UNITS_SHOWN * 2].decode("utf-16-le", errors="ignore").rstrip()
    return asks.Rendering(f"{kept}\n(cut)", False)


def one_line(text: str) -> str:
    return visible_text(text) or NO_VISIBLE_TEXT


def spaced_text(text: str) -> str:
    return "".join(
        " " if c.isspace() or c in BLANK_CHARACTERS or unicodedata.category(c) == "Cc" else c for c in text
    )


def printable_text(text: str) -> str:
    return "".join(c for i, c in enumerate(text) if c.isprintable() and not is_invisible(c, text[i - 1 : i], text[i + 1 : i + 2]))


def is_invisible(c: str, previous: str, following: str) -> bool:
    if c in EMOJI_SELECTORS and previous and previous in KEYCAP_BASES:
        return c != EMOJI_PRESENTATION or following != KEYCAP
    if c in EMOJI_SELECTORS:
        return not previous or unicodedata.category(previous) != "So"
    return any(first <= ord(c) <= last for first, last in INVISIBLE_PRINTABLE)


def visible_text(text: str) -> str:
    """Text on one line: breaks, control and blank characters become single spaces; other unprintables are dropped."""
    return " ".join(printable_text(spaced_text(text)).split())


def drops_nothing(*texts: str) -> bool:
    return all(visible_text(text) and printable_text(spaced_text(text)) == spaced_text(text) for text in texts)


def summary_entry(ask: dict[str, Any]) -> asks.Rendering:
    lines = [f"#{ask['id']}: {one_line(ask['question'])}"]
    whole = drops_nothing(ask["question"], ask["created_by"])
    if ask["detail"]:
        detail = one_line(ask["detail"])
        fits = len(detail) <= SUMMARY_DETAIL_SHOWN
        whole = whole and fits and drops_nothing(ask["detail"])
        cut = "" if fits else " (cut)"
        lines.append(f"Detail: {detail[:SUMMARY_DETAIL_SHOWN]}{cut}")
    lines.append(f"From {one_line(ask['created_by'])}")
    topic_shown = ask.get("topic") == asks.DEFAULT_TOPIC
    return asks.Rendering("\n".join(lines), whole, topic_shown)


def still_open_unlinked(backlog: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [ask for ask in backlog if ask["status"] == asks.OPEN and not ask.get("workbench_ask_id")]


def summary_renderings(backlog: list[dict[str, Any]]) -> dict[int, asks.Rendering]:
    return {ask["id"]: summary_entry(ask) for ask in still_open_unlinked(backlog)[:SUMMARY_ASKS_SHOWN]}


def summary_message(backlog: list[dict[str, Any]]) -> dict[str, Any]:
    """Text and buttons of the summary: the counts, then the oldest open asks. Later ones move up as these close."""
    still_open = still_open_unlinked(backlog)
    approved = sum(ask["status"] == asks.APPROVED for ask in backlog)
    rejected = sum(ask["status"] == asks.REJECTED for ask in backlog)
    shown = still_open[:SUMMARY_ASKS_SHOWN]
    parts = [f"Asks from before the bot started: {len(still_open)} open, {approved} approved, {rejected} rejected"]
    parts.extend(rendering.text for rendering in summary_renderings(backlog).values())
    if len(still_open) > len(shown):
        parts.append(f"{len(still_open) - len(shown)} more will show here as these are decided.")
    message: dict[str, Any] = {"text": "\n\n".join(parts)}
    if shown:
        message["reply_markup"] = {"inline_keyboard": [button_row(ask["id"], f" #{ask['id']}") for ask in shown]}
    return message


def parse_callback(data: Any) -> tuple[int, str] | None:
    if not isinstance(data, str):
        return None
    prefix, _, rest = data.partition(":")
    ask_id, _, action = rest.partition(":")
    if prefix != CALLBACK_PREFIX or not ask_id.isdecimal() or action not in asks.ACTIONS:
        return None
    return (int(ask_id), action) if int(ask_id) <= MAX_INTEGER else None


class Bot:
    def __init__(
        self,
        connection: sqlite3.Connection,
        lock: threading.Lock,
        api: Api,
        chat_id: str,
        approver_id: str | None,
        approver_name: str = DEFAULT_APPROVER_NAME,
        poll_timeout: int = DEFAULT_POLL_TIMEOUT,
        report: Callable[[str], None] | None = None,
        source: AskSource | None = None,
        notify: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self.connection = connection
        self.source = source
        self.lock = lock
        self.api = api
        self.chat_id = str(chat_id)
        self.approver_id = str(approver_id) if approver_id else None
        self.approver_name = approver_name
        self.poll_timeout = poll_timeout
        self.report = report or (lambda line: print(line, file=sys.stderr))
        self.notify = notify or (lambda alert: self.report(f"ALERT {alert['kind']}: {alert['message']}"))
        self.clock: Callable[[], float] = time.time
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="telegram-bot", daemon=True)

    def locked(self, action: Callable[..., Any], *args: Any) -> Any:
        with self.lock:
            return action(self.connection, *args)

    def topic(self, name: str) -> int:
        """The bot owns its topics: it creates each one the first time an ask needs it."""
        thread = self.locked(topic_thread, self.chat_id, name)
        if thread is not None:
            return thread
        created = self.api.call("createForumTopic", {"chat_id": self.chat_id, "name": name})
        thread = int(created["message_thread_id"])

        def store(db: sqlite3.Connection) -> None:
            with db:
                db.execute(
                    "INSERT OR IGNORE INTO telegram_topics (chat_id, name, message_thread_id, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (self.chat_id, name, thread, asks.utc_now()),
                )

        self.locked(store)
        return self.locked(topic_thread, self.chat_id, name)

    def post_pending(self) -> int:
        posted = self.post_backlog_or_new_asks()
        self.alert_posts_kept_refused()
        return posted

    def post_backlog_or_new_asks(self) -> int:
        if self.locked(get_state, BACKLOG_KEY) is None:
            return self.post_backlog_summary()
        self.refresh_backlog_summary()
        self.update_outdated_messages()
        return self.post_new_asks()

    def alert_posts_kept_refused(self) -> None:
        wanted = {
            f"ask-{ask['id']}": (
                f"ask {ask['id']} was refused by Telegram {asks.MAX_POST_REFUSALS} times and is now tried once every "
                f"{asks.REFUSED_POST_RETRY_SECONDS} s. Last error: {ask['post_error']}"
            )
            for ask in self.locked(asks.post_kept_refused)
        }
        now = datetime.fromtimestamp(self.clock(), timezone.utc)
        for alert in self.locked(collectors.reconcile_alerts, ASK_POST_KEPT_REFUSED, wanted, now):
            self.notify(alert)

    def post_backlog_summary(self) -> int:
        """First start: every ask already waiting goes into one message. A failed send is retried next round."""
        backlog = [ask for ask in self.locked(asks.unposted, self.clock()) if not ask["workbench_ask_id"]]
        if not backlog:
            self.locked(set_state, BACKLOG_KEY, NO_BACKLOG)
            return 0
        ask_ids = [ask["id"] for ask in backlog]
        content = summary_message(backlog)
        try:
            thread = self.topic(asks.DEFAULT_TOPIC)
            message = self.api.call(
                "sendMessage", {"chat_id": self.chat_id, "message_thread_id": thread, **content}
            )
            summary = {"chat_id": self.chat_id, "message_id": int(message["message_id"]), "text": content["text"]}
        except (TelegramError, KeyError, TypeError, ValueError) as error:
            if TOPIC_GONE in str(error):
                self.locked(forget_topic, self.chat_id, asks.DEFAULT_TOPIC)
            for ask_id in ask_ids:
                self.locked(asks.mark_post_failed, ask_id, str(error), post_refused(error), self.clock())
            self.report(f"telegram post of the backlog summary failed: {error}")
            return 0
        self.locked(store_backlog_summary, ask_ids, thread, summary, summary_renderings(backlog))
        return len(ask_ids)

    def refresh_backlog_summary(self) -> None:
        """Edit the summary in place when its asks changed. It is never sent again, even if it was deleted.

        A failed edit is retried after a growing delay. Refusals count per message, whatever its text; at the limit
        the edit is reported once and given up. Any later press on the summary starts afresh.
        """
        summary = self.locked(backlog_summary)
        if summary is None:
            return
        carried = self.locked(asks.posted_in, summary["chat_id"], summary["message_id"])
        content = summary_message(carried)
        retry = summary.pop("retry", None)
        gave_up = False
        if content["text"] == summary["text"] or (retry is not None and self.clock() < retry["next_at"]):
            return
        try:
            self.api.call(
                "editMessageText", {"chat_id": summary["chat_id"], "message_id": summary["message_id"], **content}
            )
        except TelegramError as error:
            if NOT_MODIFIED not in str(error):
                retry = failed_edit_retry(retry, error, self.clock())
                gave_up = MESSAGE_GONE in str(error) or retry["refusals"] >= MAX_EDIT_REFUSALS
                if gave_up or error.status not in REFUSED_STATUSES:
                    self.report(f"telegram edit of the backlog summary failed: {error}")
                if not gave_up:
                    self.locked(set_state, BACKLOG_KEY, json.dumps({**summary, "retry": retry}))
                    return
        edited = {**summary, "text": content["text"], "gave_up": gave_up}
        self.locked(store_summary_edit, edited, {} if gave_up else summary_renderings(carried))

    def update_outdated_messages(self) -> None:
        """Show a web decision, and how far an answer got to Workbench, on the ask's own message.

        An edit is retried next round after an outage, but not after a refusal.

        The summary carries many asks, so it is never edited here: refresh_backlog_summary does that.
        """
        summary = self.locked(backlog_summary)
        for ask in self.locked(asks.outdated_messages):
            in_summary = summary is not None and (ask["chat_id"], ask["message_id"]) == (
                summary["chat_id"], summary["message_id"])
            if not in_summary:
                try:
                    self.api.call("editMessageText", {
                        "chat_id": ask["chat_id"], "message_id": ask["message_id"], "text": decided_text(ask)})
                except TelegramError as error:
                    if NOT_MODIFIED not in str(error):
                        self.report(f"telegram edit of decided ask {ask['id']} failed: {error}")
                        if error.status not in REFUSED_STATUSES:
                            continue
            self.locked(asks.mark_message_current, ask)

    def post_new_asks(self) -> int:
        posted = 0
        pending = self.locked(asks.unposted, self.clock())
        listed: list[dict[str, Any]] = []
        unread = None
        if any(ask["workbench_ask_id"] for ask in pending):
            try:
                listed = self.open_questions()
            except WorkbenchError as error:
                unread = f"Workbench could not be read: {error}"
        for ask in pending:
            shown = None
            if ask["workbench_ask_id"]:
                try:
                    if unread:
                        raise Unshowable(unread)
                    shown = question_text(ask, listed)
                except Unshowable as reason:
                    self.hold(ask, str(reason))
                    continue
            rendering = render_ask({**ask, "workbench_shown": shown})
            try:
                thread = self.topic(ask["topic"])
                message = self.api.call("sendMessage", {
                    "chat_id": self.chat_id,
                    "message_thread_id": thread,
                    "text": rendering.text,
                    "reply_markup": buttons(ask["id"]),
                })
                self.locked(
                    asks.mark_posted, ask["id"], self.chat_id, thread, int(message["message_id"]), shown, rendering)
                posted += 1
            except (TelegramError, KeyError, TypeError, ValueError) as error:
                if TOPIC_GONE in str(error):
                    self.locked(forget_topic, self.chat_id, ask["topic"])
                self.locked(asks.mark_post_failed, ask["id"], str(error), post_refused(error), self.clock())
                self.report(f"telegram post of ask {ask['id']} failed: {error}")
        return posted

    def open_questions(self) -> list[dict[str, Any]]:
        if self.source is None:
            raise WorkbenchError("no Workbench address is set")
        return self.source.open_asks()

    def hold(self, ask: dict[str, Any], reason: str) -> None:
        if ask["post_error"] == reason:
            return
        self.locked(asks.mark_held, ask["id"], reason)
        self.report(f"telegram post of ask {ask['id']} held: {reason}")

    def poll(self, timeout: int | None = None) -> int:
        timeout = self.poll_timeout if timeout is None else timeout
        offset = self.locked(get_state, "update_offset")
        params: dict[str, Any] = {"timeout": timeout, "allowed_updates": ["callback_query"]}
        if offset is not None:
            params["offset"] = int(offset)
        updates = self.api.call("getUpdates", params, timeout=timeout + 10)
        handled = 0
        for update in updates or []:
            replies = self.locked(self.handle_update, update)
            for method, reply in replies:
                try:
                    self.api.call(method, reply)
                except TelegramError as error:
                    self.report(f"telegram {error}")
            handled += 1
        self.locked(set_state, "last_poll_at", asks.utc_now())
        if handled:
            self.update_outdated_messages()
        return handled

    def handle_update(self, connection: sqlite3.Connection, update: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        """Record the press and advance the offset in one transaction; returns the Telegram replies to send.

        If Boardroom stops before the commit, nothing is saved and Telegram delivers the press again.
        """
        with connection:
            _write_state(connection, "update_offset", str(int(update["update_id"]) + 1))
            return self.record_update(connection, update)

    def record_update(self, connection: sqlite3.Connection, update: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
        """Record the press. The caller owns the transaction."""
        query = update.get("callback_query")
        if not isinstance(query, dict):
            return []
        answer: dict[str, Any] = {"callback_query_id": query.get("id")}
        message = query.get("message") or {}
        parsed = parse_callback(query.get("data"))
        sender = str((query.get("from") or {}).get("id", ""))
        if parsed is None or str((message.get("chat") or {}).get("id")) != self.chat_id:
            return [("answerCallbackQuery", {**answer, "text": "This button is not for Boardroom."})]
        ask_id, action = parsed
        try:
            pressed = message.get("message_id")
            result = asks.press(connection, ask_id, action, sender, self.approver_id, self.approver_name,
                                None if pressed is None else (self.chat_id, pressed))
        except (asks.UnknownAsk, InvalidInput):
            return [("answerCallbackQuery", {**answer, "text": "Unknown ask."})]
        ask = result["ask"]
        if result["outcome"] == "not_approver":
            return [("answerCallbackQuery", {**answer, "text": "Only Kevin can approve asks.", "show_alert": True})]
        if result["outcome"] == "not_shown":
            text = "Not recorded: this is not the message that shows this ask. Use the one that does."
            return [("answerCallbackQuery", {**answer, "text": text, "show_alert": True})]
        label = LABELS[ask["status"]]
        text = f"Already {label.lower()}." if result["outcome"] == "already_resolved" else f"{label}."
        state = asks.delivery_state(ask)
        if state is not None:
            text = f"{text} {DELIVERY_LINES[state]}"
        answered = ("answerCallbackQuery", {**answer, "text": text})
        summary = backlog_summary(connection)
        if summary is not None and message.get("message_id") == summary["message_id"]:
            if summary.get("gave_up"):
                retry_dropped_edit(connection, summary)
            return [answered]  # the next round edits the summary; it must not become this one ask
        own = (ask["chat_id"], ask["message_id"])
        if state is not None and (self.chat_id, pressed or ask["message_id"]) == own:
            asks.mark_message_outdated(connection, ask_id)
            return [answered]  # poll edits it next, and records which delivery state it shows
        edit = {
            "chat_id": self.chat_id,
            "message_id": pressed or ask["message_id"],
            "text": decided_text(ask, on_its_own_message=False),
        }
        return [answered, ("editMessageText", edit)]

    def run_once(self, poll_timeout: int | None = None) -> None:
        self.post_pending()
        self.poll(poll_timeout)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float | None = None) -> None:
        self._stop.set()
        if self._thread.ident is not None:
            self._thread.join(timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception as error:  # keep polling; record why this round failed
                self.report(f"telegram bot round failed: {type(error).__name__}: {error}")
                try:
                    self.locked(set_state, "last_error", f"{asks.utc_now()} {type(error).__name__}: {error}")
                except Exception:
                    pass
                self._stop.wait(5)


def telegram_status(connection: sqlite3.Connection, bot: Bot | None) -> dict[str, Any]:
    topics = [
        {"name": name, "message_thread_id": thread}
        for name, thread in connection.execute("SELECT name, message_thread_id FROM telegram_topics ORDER BY name")
    ]
    kept_refused = len(asks.post_kept_refused(connection))
    pending = len(asks.unposted(connection, time.time()))
    return {
        "enabled": bot is not None,
        "approver_set": bool(bot and bot.approver_id),
        "topics": topics,
        "asks_waiting_to_post": pending,
        "asks_post_kept_refused": kept_refused,
        "last_poll_at": get_state(connection, "last_poll_at"),
        "last_error": get_state(connection, "last_error"),
    }


def bot_from_environment(
    environ: dict[str, str],
    connection: sqlite3.Connection,
    lock: threading.Lock,
    source: AskSource | None = None,
    notify: Callable[[dict[str, Any]], None] | None = None,
) -> Bot | None:
    token_file = environ.get(TOKEN_FILE_ENV)
    if token_file:
        token = Path(token_file).read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError(f"{TOKEN_FILE_ENV} points at an empty file")
    else:
        token = environ.get(TOKEN_ENV, "").strip()
        if not token:
            return None
    chat_id = environ.get(CHAT_ID_ENV, "").strip()
    approver_id = environ.get(APPROVER_ID_ENV, "").strip()
    if not chat_id or not approver_id:
        if token_file:
            raise ValueError(f"{TOKEN_FILE_ENV} needs {CHAT_ID_ENV} and {APPROVER_ID_ENV}")
        print(f"telegram bot off: {TOKEN_ENV} needs {CHAT_ID_ENV} and {APPROVER_ID_ENV}", file=sys.stderr)
        return None
    client = TelegramClient(token, environ.get(API_URL_ENV, DEFAULT_API_URL))
    return Bot(
        connection,
        lock,
        client,
        chat_id,
        approver_id,
        environ.get(APPROVER_NAME_ENV, "").strip() or DEFAULT_APPROVER_NAME,
        int(environ.get(POLL_TIMEOUT_ENV, DEFAULT_POLL_TIMEOUT)),
        source=source,
        notify=notify,
    )
