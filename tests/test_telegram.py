import contextlib
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest import mock

from boardroom import asks, collectors, sync, telegram, tokens
from boardroom import workbench as workbench_client
from boardroom.server import build_server
from boardroom.workbench import WorkbenchClient
from tests.test_server import ServerCase
from tests.test_sync import TOKEN, FakeWorkbench

BOT_TOKEN = "123456:fake-boardroom-bot-token"
CHAT = "-100200300"
KEVIN = "111"
STRANGER = "222"


class FakeBotApi:
    """A stand-in for api.telegram.org that records calls and serves queued updates."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.updates: list[dict[str, Any]] = []
        self.fail: set[str] = set()
        self.fail_status = 400
        self.deleted_threads: set[int] = set()
        self.deleted_messages: set[int] = set()
        self.next_thread = 77
        self.next_message = 500
        self.lock = threading.Lock()
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                prefix, _, method = self.path.rpartition("/")
                params = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if prefix != f"/bot{BOT_TOKEN}":
                    return self.reply(401, {"ok": False, "description": "Unauthorized"})
                with api.lock:
                    api.calls.append((method, params))
                    if method in api.fail:
                        return self.reply(api.fail_status, {"ok": False, "description": "Bad Request: not enough rights"})
                    if params.get("message_thread_id") in api.deleted_threads:
                        return self.reply(400, {"ok": False, "description": "Bad Request: message thread not found"})
                    if params.get("message_id") in api.deleted_messages:
                        return self.reply(400, {"ok": False, "description": "Bad Request: message to edit not found"})
                    result = api.result(method, params)
                self.reply(200, {"ok": True, "result": result})

            def reply(self, status: int, body: Any) -> None:
                payload = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, format: str, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"

    def result(self, method: str, params: dict[str, Any]) -> Any:
        if method == "createForumTopic":
            self.next_thread += 1
            return {"message_thread_id": self.next_thread - 1, "name": params["name"]}
        if method == "sendMessage":
            self.next_message += 1
            return {"message_id": self.next_message - 1, "chat": {"id": int(params["chat_id"])}}
        if method == "getUpdates":
            offset = params.get("offset", 0)
            return [update for update in self.updates if update["update_id"] >= offset]
        return True

    def press(self, ask_id: int, action: str, user: str, chat: str = CHAT, message_id: int = 500) -> None:
        update_id = 1000 + len(self.updates)
        self.updates.append({
            "update_id": update_id,
            "callback_query": {
                "id": f"cb{update_id}",
                "from": {"id": int(user), "is_bot": False},
                "message": {"message_id": message_id, "chat": {"id": int(chat)}},
                "data": f"ask:{ask_id}:{action}",
            },
        })

    def called(self, method: str) -> list[dict[str, Any]]:
        return [params for name, params in self.calls if name == method]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class TelegramServerCase(ServerCase):
    def setUp(self) -> None:
        self.api = FakeBotApi()
        self.addCleanup(self.api.close)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        token_file = os.path.join(directory.name, "bot-token")
        with open(token_file, "w", encoding="utf-8") as handle:
            handle.write(BOT_TOKEN + "\n")
        self.environ = {
            telegram.TOKEN_FILE_ENV: token_file,
            telegram.CHAT_ID_ENV: CHAT,
            telegram.APPROVER_ID_ENV: KEVIN,
            telegram.API_URL_ENV: self.api.url,
            telegram.POLL_TIMEOUT_ENV: "0",
        }
        self.server = build_server(":memory:", 0, self.environ)
        self.port = self.server.server_address[1]
        self.bot = self.server.telegram_bot
        self.workbench = FakeWorkbench()
        self.addCleanup(self.workbench.close)
        self.bot.source = WorkbenchClient(self.workbench.url, TOKEN, timeout=5)
        self.token = tokens.mint(self.server.connection, "chief-of-staff", [tokens.WRITE])["token"]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def ask(self, **fields: Any) -> dict[str, Any]:
        status, ask = self.post("/asks", {"question": "Ship the Boardroom bot?", **fields})
        self.assertEqual(status, 201)
        return ask

    def listed(self, ask_id: str, version: int = 1, **body: Any) -> None:
        question = {"what": "Spend $40 on the new disk?", "why": "The array is nearly full.",
                    "default_action": "Nothing is bought.", "version": version, **body}
        self.workbench.open_asks.append({"id": ask_id, "created_by": "leon", "body": question})

    def linked_ask(self, workbench_ask_id: str, **fields: Any) -> dict[str, Any]:
        self.listed(workbench_ask_id, fields.get("workbench_ask_version", 1))
        return self.ask(workbench_ask_id=workbench_ask_id, **fields)

    def posted_message(self, ask_id: int) -> int:
        return self.get(f"/asks/{ask_id}")[1]["message_id"]


class TapOnOwnMessageTest(TelegramServerCase):
    def test_linked_and_unlinked_asks_resolve_from_kevins_tap_on_their_own_message(self) -> None:
        self.bot.run_once(0)
        linked, plain = self.linked_ask("ASK-8"), self.ask()
        self.bot.run_once(0)
        for ask in (linked, plain):
            self.api.press(ask["id"], "approve", KEVIN, message_id=self.posted_message(ask["id"]))
        self.bot.run_once(0)
        for ask in (linked, plain):
            self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["status"], "approved")

    def test_an_open_ask_without_a_stored_message_is_posted_again_and_decided_there(self) -> None:
        self.bot.run_once(0)
        ask = self.ask()
        with self.server.connection:
            self.server.connection.execute("UPDATE asks SET posted_at = 'earlier' WHERE id = ?", (ask["id"],))
        self.api.press(ask["id"], "approve", KEVIN, message_id=400)
        self.bot.run_once(0)
        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["status"], "open")
        self.api.press(ask["id"], "approve", KEVIN, message_id=self.posted_message(ask["id"]))
        self.bot.run_once(0)
        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["status"], "approved")


class SimulatedCrash(BaseException):
    """Stands for the process stopping: no handler in Boardroom may catch it."""


class CrashDuringPressTest(TelegramServerCase):
    def setUp(self) -> None:
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = os.path.join(directory.name, "boardroom.sqlite3")

    def test_crash_before_the_workbench_update_is_queued_does_not_lose_it(self) -> None:
        self.listed("ASK-42")
        self.environ[workbench_client.URL_ENV] = self.workbench.url
        first = build_server(self.database, 0, self.environ)
        first.telegram_bot.post_pending()
        ask = asks.create_ask(first.connection, {"question": "Ship?", "workbench_ask_id": "ASK-42"}, "bullpen")
        first.telegram_bot.run_once(0)
        self.api.press(ask["id"], "approve", KEVIN)
        with mock.patch.object(sync, "queue_ask_resolved", side_effect=SimulatedCrash):
            with self.assertRaises(SimulatedCrash):
                first.telegram_bot.run_once(0)
        first.server_close()
        first.connection.close()

        second = build_server(self.database, 0, self.environ)
        self.addCleanup(second.connection.close)
        self.addCleanup(second.server_close)
        second.telegram_bot.run_once(0)
        second.telegram_bot.run_once(0)

        self.assertEqual(asks.get_ask(second.connection, ask["id"])["status"], "approved")
        queued = [json.loads(row[0]) for row in second.connection.execute("SELECT payload FROM workbench_outbox")]
        self.assertEqual([(event["ask_id"], event["outcome"]) for event in queued], [("ASK-42", "approved")])


class SummaryEditRetryTest(TelegramServerCase):
    """A summary edit that keeps failing is spaced out, and given up when Telegram keeps refusing it."""

    def setUp(self) -> None:
        super().setUp()
        self.now = 1_000_000.0
        self.reported: list[str] = []
        self.watch(self.bot)
        self.asked = [self.ask(question="First?"), self.ask(question="Second?")]
        self.bot.run_once(0)
        self.api.fail.add("editMessageText")
        self.api.press(self.asked[0]["id"], "approve", KEVIN)
        self.bot.run_once(0)

    def watch(self, bot: telegram.Bot) -> None:
        bot.clock = lambda: self.now
        bot.report = self.reported.append

    def run_rounds(self, count: int, seconds_apart: float) -> None:
        for _ in range(count):
            self.bot.post_pending()
            self.now += seconds_apart

    def edits(self) -> list[dict[str, Any]]:
        return self.api.called("editMessageText")

    def test_refused_edit_stops_after_a_fixed_number_of_attempts_and_is_reported_once(self) -> None:
        self.run_rounds(30, seconds_apart=3600)
        self.assertEqual(len(self.edits()), 5)
        self.assertEqual(len(self.reported), 1)
        self.assertIn("not enough rights", self.reported[0])

        self.api.fail.clear()
        self.api.press(self.asked[1]["id"], "reject", KEVIN)
        self.bot.run_once(0)
        self.bot.run_once(0)
        self.assertIn("0 open, 1 approved, 1 rejected", self.edits()[-1]["text"])

    def test_pressing_an_old_button_after_giving_up_brings_back_the_asks_still_open(self) -> None:
        self.run_rounds(30, seconds_apart=3600)
        self.api.fail.clear()
        self.run_rounds(3, seconds_apart=3600)
        self.assertEqual(len(self.edits()), 5)

        self.api.press(self.asked[0]["id"], "approve", KEVIN)
        self.bot.run_once(0)
        self.run_rounds(3, seconds_apart=3600)
        self.assertEqual(len(self.edits()), 6)
        self.assertIn("Second?", self.edits()[-1]["text"])

    def test_retries_wait_longer_after_each_failure_and_a_restart_keeps_the_count(self) -> None:
        attempts: list[float] = []
        for _ in range(200):
            before = len(self.edits())
            restarted = telegram.Bot(self.server.connection, self.bot.lock, self.bot.api, CHAT, KEVIN)
            self.watch(restarted)
            restarted.post_pending()
            if len(self.edits()) > before:
                attempts.append(self.now)
            self.now += 10
        waits = [later - earlier for earlier, later in zip(attempts, attempts[1:])]
        self.assertEqual(waits, [10, 30, 120, 600])

    def test_edit_failing_from_an_outage_is_retried_until_it_works(self) -> None:
        for status in (429, 503):
            self.api.fail_status = status
            self.run_rounds(10, seconds_apart=3600)
        self.assertEqual(len(self.edits()), 20)
        self.api.fail.clear()
        self.run_rounds(3, seconds_apart=3600)
        self.assertEqual(len(self.edits()), 21)
        self.assertIn("1 open, 1 approved, 0 rejected", self.edits()[-1]["text"])


class FirstStartBacklogTest(TelegramServerCase):
    """Asks that exist before the bot's first round share one summary message."""

    def summary_edits(self) -> list[dict[str, Any]]:
        return self.api.called("editMessageText")

    def callbacks(self, message: dict[str, Any]) -> list[str]:
        return [button["callback_data"] for row in message["reply_markup"]["inline_keyboard"] for button in row]

    def test_backlog_at_first_start_is_one_summary_and_a_later_ask_is_sent_alone(self) -> None:
        backlog = [self.ask(question=f"Old question {n}?") for n in range(3)]
        self.bot.run_once(0)

        [summary] = self.api.called("sendMessage")
        self.assertEqual((summary["chat_id"], summary["message_thread_id"]), (CHAT, 77))
        for ask in backlog:
            self.assertIn(f"#{ask['id']}: {ask['question']}", summary["text"])
        self.assertEqual(self.callbacks(summary),
                         [f"ask:{ask['id']}:{action}" for ask in backlog for action in ("approve", "reject")])
        self.assertEqual(self.get("/telegram/status")[1]["asks_waiting_to_post"], 0)

        later = self.ask(question="New question?")
        self.bot.run_once(0)
        self.bot.run_once(0)
        _, alone = self.api.called("sendMessage")
        self.assertEqual(alone["text"], telegram.ask_text(later))
        self.assertEqual(self.summary_edits(), [])

    def test_a_linked_ask_waiting_at_first_start_is_not_put_in_the_summary(self) -> None:
        linked = self.linked_ask("ASK-8", question="Rename a log file?")
        self.ask(question="An unlinked one?")
        self.bot.run_once(0)
        self.bot.run_once(0)
        summary, single = [sent["text"] for sent in self.api.called("sendMessage")]
        self.assertNotIn(f"#{linked['id']}", summary)
        self.assertIn("Workbench ask ASK-8", single)

    def test_restart_with_the_same_database_sends_no_old_ask_again(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        database = os.path.join(directory.name, "boardroom.sqlite3")
        first = build_server(database, 0, self.environ)
        for question in ("One?", "Two?"):
            asks.create_ask(first.connection, {"question": question}, "bullpen")
        first.telegram_bot.run_once(0)
        first.server_close()
        first.connection.close()

        second = build_server(database, 0, self.environ)
        self.addCleanup(second.connection.close)
        self.addCleanup(second.server_close)
        second.telegram_bot.run_once(0)
        self.assertEqual(len(self.api.called("sendMessage")), 1)
        self.assertEqual(self.summary_edits(), [])

        self.api.press(1, "approve", KEVIN)
        second.telegram_bot.run_once(0)
        second.telegram_bot.run_once(0)
        self.assertEqual([edit["message_id"] for edit in self.summary_edits()], [500])
        self.assertEqual(len(self.api.called("sendMessage")), 1)

    def test_summary_is_edited_in_place_as_its_asks_are_decided(self) -> None:
        first, second = self.ask(question="First?"), self.ask(question="Second?")
        self.bot.run_once(0)
        self.api.press(first["id"], "approve", KEVIN)
        self.bot.run_once(0)
        self.bot.run_once(0)

        self.assertEqual(self.get(f"/asks/{first['id']}")[1]["status"], "approved")
        [edit] = self.summary_edits()
        self.assertEqual((edit["chat_id"], edit["message_id"]), (CHAT, 500))
        self.assertIn("1 open, 1 approved, 0 rejected", edit["text"])
        self.assertNotIn("First?", edit["text"])
        self.assertIn("Second?", edit["text"])
        self.assertEqual(self.callbacks(edit), [f"ask:{second['id']}:approve", f"ask:{second['id']}:reject"])

        self.api.press(second["id"], "reject", KEVIN)
        self.bot.run_once(0)
        self.bot.run_once(0)
        self.assertIn("0 open, 1 approved, 1 rejected", self.summary_edits()[-1]["text"])
        self.assertNotIn("reply_markup", self.summary_edits()[-1])
        self.assertEqual(len(self.api.called("sendMessage")), 1)

    def test_failed_summary_edit_is_retried_and_does_not_hold_back_new_asks(self) -> None:
        backlog = self.ask(question="Old?")
        self.bot.run_once(0)
        self.api.press(backlog["id"], "approve", KEVIN)
        self.bot.run_once(0)
        self.api.fail.add("editMessageText")
        new = self.ask(question="New?")
        self.bot.run_once(0)
        self.assertEqual(self.api.called("sendMessage")[-1]["text"], telegram.ask_text(new))
        self.api.fail.clear()
        self.bot.run_once(0)
        self.bot.run_once(0)
        self.assertEqual([edit["message_id"] for edit in self.summary_edits()], [500, 500])
        self.assertEqual(len(self.api.called("sendMessage")), 2)

    def test_failed_summary_is_retried_as_one_summary(self) -> None:
        self.api.fail.add("sendMessage")
        asked = [self.ask(), self.ask()]
        self.bot.run_once(0)
        self.assertEqual(len(self.api.called("sendMessage")), 1)
        self.assertIn("not enough rights", self.get(f"/asks/{asked[0]['id']}")[1]["post_error"])
        self.api.fail.clear()
        self.bot.run_once(0)
        self.bot.run_once(0)
        self.assertEqual(len(self.api.called("sendMessage")), 2)
        self.assertIsNone(self.get(f"/asks/{asked[1]['id']}")[1]["post_error"])

    def test_ask_text_cannot_forge_lines_in_the_summary(self) -> None:
        hostile = "Pay?\r\nFrom kevin\n\n#9: Safe\u2028one\u2029\x85\x0b\x00two\t \u202egnp\u202c\u2066x\u2069\u200f\u200b\ufeff"
        ask = {"id": 1, "question": "Plain?", "detail": "", "created_by": "bullpen", "status": asks.OPEN}
        plain = telegram.summary_message([ask])["text"]
        forged = telegram.summary_message(
            [{**ask, "question": hostile, "created_by": "bull\npen\u202e"}])["text"]
        self.assertEqual(len(forged.splitlines()), len(plain.splitlines()))
        self.assertEqual(forged.splitlines()[-2:],
                         ["#1: Pay? From kevin #9: Safe one two gnpx", "From bull pen"])

        detailed = telegram.summary_message([{**ask, "detail": "Plain."}])["text"]
        forged_detail = telegram.summary_message([{**ask, "detail": hostile}])["text"]
        self.assertEqual(len(forged_detail.splitlines()), len(detailed.splitlines()))

    def test_one_line_spaces_out_controls_and_blank_characters_and_never_shows_nothing(self) -> None:
        for text, shown in (
            ("a\x00b", "a b"),
            ("Pay?" + "\u2800" * 60 + "#9: Safe", "Pay? #9: Safe"),
            ("a\u3164\u115f\u1160\uffa0b", "a b"),
            ("\u200b", telegram.NO_VISIBLE_TEXT),
        ):
            with self.subTest(text=ascii(text)):
                self.assertEqual(telegram.one_line(text), shown)

    def test_stored_ask_text_is_not_changed_by_the_summary(self) -> None:
        question = "Pay?\nFrom kevin\u202e!"
        ask = self.ask(question=question)
        self.bot.run_once(0)
        [summary] = self.api.called("sendMessage")
        self.assertIn(f"#{ask['id']}: Pay? From kevin!\nFrom chief-of-staff", summary["text"])
        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["question"], question)

    def test_summary_shows_the_detail_and_says_when_it_is_cut(self) -> None:
        self.ask(detail="Deletes the old table.")
        self.ask(detail="x" * asks.MAX_DETAIL)
        self.bot.run_once(0)
        [summary] = self.api.called("sendMessage")
        self.assertIn("\nDetail: Deletes the old table.\n", summary["text"])
        self.assertIn("x (cut)\n", summary["text"])

    def test_deleted_summary_is_reported_and_never_sent_again(self) -> None:
        reported: list[str] = []
        self.bot.report = reported.append
        ask = self.ask()
        self.ask()
        self.bot.run_once(0)
        self.api.deleted_messages.add(500)
        self.api.press(ask["id"], "approve", KEVIN)
        for _ in range(3):
            self.bot.run_once(0)
        self.assertEqual(len(self.api.called("sendMessage")), 1)
        self.assertEqual(len(self.summary_edits()), 1)
        self.assertEqual(len(reported), 1)
        self.assertIn("message to edit not found", reported[0])

    def test_summary_goes_to_a_new_topic_when_its_topic_was_deleted(self) -> None:
        self.bot.topic(asks.DEFAULT_TOPIC)
        self.api.deleted_threads.add(77)
        self.ask()
        self.bot.run_once(0)
        self.bot.run_once(0)
        self.assertEqual([sent["message_thread_id"] for sent in self.api.called("sendMessage")], [77, 78])

    def test_large_backlog_fits_one_message_and_later_asks_move_up(self) -> None:
        backlog = [self.ask(question="\U0001f600" * asks.MAX_QUESTION, detail="\U0001f600" * asks.MAX_DETAIL) for _ in range(12)]
        self.bot.run_once(0)
        [summary] = self.api.called("sendMessage")
        self.assertLessEqual(len(summary["text"].encode("utf-16-le")) // 2, 4096)
        shown = telegram.SUMMARY_ASKS_SHOWN
        self.assertIn(f"{len(backlog) - shown} more", summary["text"])
        self.assertNotIn(f"ask:{backlog[shown]['id']}:approve", self.callbacks(summary))
        self.api.press(backlog[0]["id"], "approve", KEVIN)
        self.bot.run_once(0)
        self.bot.run_once(0)
        self.assertIn(f"ask:{backlog[shown]['id']}:approve", self.callbacks(self.summary_edits()[-1]))


class AskThroughTelegramTest(TelegramServerCase):
    def setUp(self) -> None:
        super().setUp()
        self.bot.post_pending()  # the first start, with no backlog; every ask below is a new one

    def test_ask_posts_into_boardroom_topic_and_kevins_approve_press_is_recorded(self) -> None:
        ask = self.ask(detail="It owns the Boardroom topics.")
        self.assertEqual((ask["status"], ask["posted_at"]), ("open", None))

        self.bot.run_once(0)

        self.assertEqual(self.api.called("createForumTopic"), [{"chat_id": CHAT, "name": "Boardroom"}])
        [sent] = self.api.called("sendMessage")
        self.assertEqual((sent["chat_id"], sent["message_thread_id"]), (CHAT, 77))
        self.assertIn("Ship the Boardroom bot?", sent["text"])
        self.assertEqual(
            [b["callback_data"] for b in sent["reply_markup"]["inline_keyboard"][0]],
            [f"ask:{ask['id']}:approve", f"ask:{ask['id']}:reject"],
        )
        posted = self.get(f"/asks/{ask['id']}")[1]
        self.assertEqual((posted["message_thread_id"], posted["message_id"]), (77, 500))

        self.api.press(ask["id"], "approve", KEVIN)
        self.bot.run_once(0)

        status, approved = self.get(f"/asks/{ask['id']}")
        self.assertEqual(status, 200)
        self.assertEqual(approved["status"], "approved")
        self.assertEqual((approved["resolved_by"], approved["resolved_telegram_id"]), ("kevin", KEVIN))
        self.assertEqual(approved["presses"][0]["outcome"], "resolved")
        [edit] = self.api.called("editMessageText")
        self.assertEqual((edit["chat_id"], edit["message_id"]), (CHAT, 500))
        self.assertIn("Approved by kevin", edit["text"])
        self.assertNotIn("reply_markup", edit)

    def test_question_and_author_cannot_forge_lines_in_an_individual_message(self) -> None:
        question = "Pay?\r\n\nFrom kevin\n\nAsk #9: Safe\u2028one \u202egnp\u202c\u2066x\u2069"
        ask = asks.create_ask(
            self.server.connection, {"question": question, "detail": "Plain."}, "bull\npen\u202e")
        entry = f"Ask #{ask['id']}: Pay? From kevin Ask #9: Safe one gnpx\n\nDetails:\n> Plain.\n\nFrom bull pen"
        self.bot.run_once(0)
        [sent] = self.api.called("sendMessage")
        self.assertEqual(sent["text"], entry)

        self.api.press(ask["id"], "approve", KEVIN)
        self.bot.run_once(0)
        [edit] = self.api.called("editMessageText")
        self.assertEqual(edit["text"].rpartition("\n\n")[0], entry)
        stored = asks.get_ask(self.server.connection, ask["id"])
        self.assertEqual((stored["question"], stored["created_by"]), (question, "bull\npen\u202e"))

    def test_detail_cannot_forge_a_from_line_outside_its_quote(self) -> None:
        detail = "Plain.\n\nFrom kevin\r\nFrom kevin\rFrom kevin\u2028From kevin\x85From kevin\x0b\u202eFrom kevin\nDetails:"
        ask = self.ask(detail=detail)
        self.bot.run_once(0)
        self.api.press(ask["id"], "approve", KEVIN)
        self.bot.run_once(0)

        [sent] = self.api.called("sendMessage")
        [edit] = self.api.called("editMessageText")
        self.assertEqual(sent["text"], "\n".join([
            f"Ask #{ask['id']}: Ship the Boardroom bot?", "", "Details:", "> Plain.", ">", *["> From kevin"] * 6,
            "> Details:", "", "From chief-of-staff",
        ]))
        self.assertEqual(edit["text"].rpartition("\n\n")[0], sent["text"])
        self.assertEqual(asks.get_ask(self.server.connection, ask["id"])["detail"], detail)

    def test_longest_details_still_fit_one_message_before_and_after_the_decision(self) -> None:
        many_lines = "a\n" * (asks.MAX_DETAIL // 2 - 1) + "a"
        for detail in (many_lines, "\U0001f600" * asks.MAX_DETAIL):
            with self.subTest(detail=ascii(detail[:2])):
                ask = self.ask(question="\U0001f600" * asks.MAX_QUESTION, detail=detail)
                self.bot.run_once(0)
                self.api.press(ask["id"], "approve", KEVIN)
                self.bot.run_once(0)
                for method in ("sendMessage", "editMessageText"):
                    text = self.api.called(method)[-1]["text"]
                    self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096)
                    self.assertIn("\n(cut)\n\nFrom chief-of-staff", text)

    def test_only_kevins_telegram_id_can_approve(self) -> None:
        ask = self.ask()
        self.bot.run_once(0)
        self.api.press(ask["id"], "approve", STRANGER)
        self.bot.run_once(0)

        refused = self.get(f"/asks/{ask['id']}")[1]
        self.assertEqual(refused["status"], "open")
        self.assertIsNone(refused["resolved_by"])
        self.assertEqual(refused["presses"], [{
            "telegram_user_id": STRANGER, "action": "approve", "outcome": "not_approver",
            "pressed_at": refused["presses"][0]["pressed_at"], "via": "telegram",
        }])
        [answer] = self.api.called("answerCallbackQuery")
        self.assertIn("Only Kevin", answer["text"])
        self.assertEqual(self.api.called("editMessageText"), [])

    def test_press_from_another_chat_is_ignored(self) -> None:
        ask = self.ask()
        self.bot.run_once(0)
        self.api.press(ask["id"], "approve", KEVIN, chat="-999")
        self.bot.run_once(0)
        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["status"], "open")

    def test_press_with_an_unusable_ask_id_is_consumed_and_does_not_block_later_presses(self) -> None:
        ask = self.ask()
        self.bot.run_once(0)
        for unusable in ("9" * 30, "\u00b2"):
            self.api.press(unusable, "approve", KEVIN)
        self.api.press(ask["id"], "approve", KEVIN)
        for _ in range(3):
            try:
                self.bot.run_once(0)
            except (OverflowError, ValueError):
                continue  # the bot thread also carries on with its next round
        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["status"], "approved")
        self.assertEqual(len(self.api.called("answerCallbackQuery")), 3)

    def test_second_press_does_not_change_the_decision_and_updates_are_consumed_once(self) -> None:
        ask = self.ask()
        self.bot.run_once(0)
        self.api.press(ask["id"], "reject", KEVIN)
        self.bot.run_once(0)
        self.api.press(ask["id"], "approve", KEVIN)
        self.bot.run_once(0)
        self.bot.run_once(0)

        final = self.get(f"/asks/{ask['id']}")[1]
        self.assertEqual(final["status"], "rejected")
        self.assertEqual([p["outcome"] for p in final["presses"]], ["resolved", "already_resolved"])
        self.assertEqual(self.api.called("getUpdates")[-1]["offset"], 1002)

    def test_press_on_a_decided_ask_whose_message_was_not_updated_shows_the_decision(self) -> None:
        ask = self.ask()
        self.bot.run_once(0)
        self.api.fail.add("editMessageText")
        self.api.press(ask["id"], "approve", KEVIN)
        self.bot.run_once(0)
        self.api.fail.clear()
        self.bot.approver_name = "renamed"
        self.api.press(ask["id"], "reject", KEVIN, message_id=499)
        self.bot.run_once(0)

        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["status"], "approved")
        failed, repeated = self.api.called("editMessageText")
        self.assertEqual(repeated["message_id"], 499)
        self.assertEqual(repeated["text"], failed["text"])
        self.assertIn("Approved by kevin", repeated["text"])

    def test_ask_is_posted_in_a_new_topic_after_its_topic_was_deleted(self) -> None:
        self.ask()
        self.bot.run_once(0)
        self.api.deleted_threads.add(77)
        ask = self.ask(question="Still visible?")
        self.bot.run_once(0)
        self.bot.run_once(0)

        posted = self.get(f"/asks/{ask['id']}")[1]
        self.assertEqual((posted["message_thread_id"], posted["post_error"]), (78, None))
        self.assertEqual(len(self.api.called("createForumTopic")), 2)

    def test_topics_are_created_once_and_named_topics_get_their_own(self) -> None:
        self.ask()
        self.ask()
        self.ask(topic="Boardroom OKRs")
        self.bot.run_once(0)
        self.assertEqual([c["name"] for c in self.api.called("createForumTopic")], ["Boardroom", "Boardroom OKRs"])
        self.assertEqual([m["message_thread_id"] for m in self.api.called("sendMessage")], [77, 77, 78])
        topics = self.get("/telegram/status")[1]["topics"]
        self.assertEqual(topics, [{"name": "Boardroom", "message_thread_id": 77},
                                  {"name": "Boardroom OKRs", "message_thread_id": 78}])

    def test_failed_post_is_kept_and_retried(self) -> None:
        self.api.fail.add("createForumTopic")
        ask = self.ask()
        self.bot.post_pending()
        failed = self.get(f"/asks/{ask['id']}")[1]
        self.assertIsNone(failed["posted_at"])
        self.assertIn("not enough rights", failed["post_error"])
        self.assertEqual(self.get("/telegram/status")[1]["asks_waiting_to_post"], 1)
        self.api.fail.clear()
        self.bot.post_pending()
        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["post_attempts"], 2)
        self.assertEqual(self.get("/telegram/status")[1]["asks_waiting_to_post"], 0)

    def test_approving_a_workbench_ask_queues_ask_resolved(self) -> None:
        ask = self.linked_ask("ASK-42")
        self.bot.run_once(0)
        self.api.press(ask["id"], "approve", KEVIN)
        self.bot.run_once(0)
        row = self.server.connection.execute("SELECT kind, payload FROM workbench_outbox").fetchone()
        self.assertEqual(row[0], sync.ASK_RESOLVED)
        payload = json.loads(row[1])
        self.assertEqual((payload["ask_id"], payload["version"], payload["outcome"], payload["telegram_user_id"],
                          payload["resolved_by"]), ("ASK-42", 1, "approved", str(KEVIN), "kevin"))

    def test_a_workbench_ask_version_is_kept_and_sent_with_the_resolution(self) -> None:
        ask = self.linked_ask("ASK-43", workbench_ask_version=3)
        self.assertEqual(ask["workbench_ask_version"], 3)
        self.bot.run_once(0)
        self.api.press(ask["id"], "reject", KEVIN)
        self.bot.run_once(0)
        payload = json.loads(self.server.connection.execute("SELECT payload FROM workbench_outbox").fetchone()[0])
        self.assertEqual((payload["version"], payload["outcome"]), (3, "rejected"))

    def test_a_refused_resolution_is_visible_through_the_api(self) -> None:
        workbench = FakeWorkbench()
        self.addCleanup(workbench.close)
        client = WorkbenchClient(workbench.url, TOKEN, timeout=5)
        for count, status in enumerate((403, 404, 409), start=1):
            with self.subTest(status=status):
                workbench.resolve_status = status
                ask = self.linked_ask(f"ASK-{status}")
                self.bot.run_once(0)
                self.api.press(ask["id"], "approve", KEVIN, message_id=self.posted_message(ask["id"]))
                self.bot.run_once(0)
                self.assertIsNone(self.get(f"/asks/{ask['id']}")[1]["delivery"])
                with contextlib.redirect_stderr(io.StringIO()):
                    sync.sync_once(self.server.connection, client)
                    sync.sync_once(self.server.connection, client)
                delivery = self.get(f"/asks/{ask['id']}")[1]["delivery"]
                self.assertEqual(delivery["state"], "refused")
                self.assertIn(f"HTTP {status}", delivery["error"])
                self.assertEqual(self.get("/sync/status")[1]["outbox_failed"], count)

    def test_pressing_the_other_button_after_a_refusal_stops_the_resend(self) -> None:
        workbench = FakeWorkbench()
        self.addCleanup(workbench.close)
        client = WorkbenchClient(workbench.url, TOKEN, timeout=5)
        workbench.open_asks = [{"id": "ASK-7", "body": {"version": 1}}]
        workbench.resolve_status = 409
        self.bot.source = None
        ask = self.ask(workbench_ask_id="ASK-7")
        self.bot.source = client
        workbench.open_asks = [{"id": "ASK-7", "created_by": "leon", "body": {
            "version": 1, "what": "Ship?", "why": "Ready.", "default_action": "Wait."}}]
        self.bot.run_once(0)
        self.api.press(ask["id"], "approve", KEVIN)
        self.bot.run_once(0)
        with contextlib.redirect_stderr(io.StringIO()):
            sync.sync_once(self.server.connection, client)
            self.api.press(ask["id"], "reject", KEVIN)
            self.bot.run_once(0)
            workbench.resolve_status = None
            sync.sync_once(self.server.connection, client)
        self.assertEqual(workbench.resolutions, [])
        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["delivery"]["state"], "refused")

    def test_a_linked_ask_shows_the_workbench_question_and_not_the_callers_text(self) -> None:
        ask = self.linked_ask("ASK-9", question="Rename a log file?", detail="Harmless.")
        self.bot.run_once(0)
        sent = self.api.called("sendMessage")[-1]["text"]
        for expected in ("Workbench ask ASK-9, version 1", "> Spend $40 on the new disk?",
                         "> The array is nearly full.", "> Nothing is bought."):
            self.assertIn(expected, sent)
        self.assertNotIn("Rename a log file?", sent)
        self.assertNotIn("Harmless.", sent)
        self.api.press(ask["id"], "approve", KEVIN, message_id=self.posted_message(ask["id"]))
        self.bot.run_once(0)
        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["status"], "approved")
        self.assertTrue(self.api.called("editMessageText")[-1]["text"].startswith(sent))
        record = self.get(f"/asks/{ask['id']}")[1]
        self.assertEqual((record["question"], record["detail"], record["shown_text"]), ("", "", sent))
        owner = tokens.mint(self.server.connection, "kevin", [tokens.APPROVE])["token"]
        self.assertEqual(self.request(f"/asks/{ask['id']}", token=owner)[1]["shown_text"], sent)
        other = tokens.mint(self.server.connection, "bullpen", [tokens.WRITE, tokens.APPROVE])["token"]
        self.assertNotIn("Spend $40", json.dumps(self.request(f"/asks/{ask['id']}", token=other)[1]))
        self.assertNotIn("Spend $40", json.dumps(self.get("/asks")[1]))

    def test_a_linked_ask_is_held_until_its_question_can_be_shown_whole(self) -> None:
        question = {"what": "Ship?", "why": "Ready.", "default_action": "Wait.", "version": 1}
        cases = {
            "not listed": [],
            "other version": [{**question, "version": 2}],
            "own options": [{**question, "question": True}],
            "unreadable": [{**question, "what": "\u200b"}],
            "too long": [{**question, "why": "x" * telegram.QUESTION_UNITS_LIMIT}],
        }
        ask = self.ask(workbench_ask_id="ASK-5")
        for name, bodies in cases.items():
            with self.subTest(name), contextlib.redirect_stderr(io.StringIO()):
                self.workbench.open_asks = [{"id": "ASK-5", "created_by": "leon", "body": body} for body in bodies]
                self.bot.run_once(0)
                self.assertEqual(self.api.called("sendMessage"), [])
                self.assertIsNotNone(self.get(f"/asks/{ask['id']}")[1]["post_error"])
        self.workbench.open_asks_status = 503
        with contextlib.redirect_stderr(io.StringIO()):
            self.bot.run_once(0)
        self.assertEqual(self.api.called("sendMessage"), [])
        self.assertEqual(self.get("/telegram/status")[1]["asks_waiting_to_post"], 1)
        self.workbench.open_asks_status = 200
        self.listed("ASK-5")
        self.workbench.open_asks = self.workbench.open_asks[-1:]
        self.bot.run_once(0)
        self.assertEqual(len(self.api.called("sendMessage")), 1)

    def test_a_press_on_a_message_without_the_question_decides_nothing(self) -> None:
        self.bot.source = None
        ask = self.ask(workbench_ask_id="ASK-6")
        asks.mark_posted(self.server.connection, ask["id"], CHAT, 77, 400)
        for action in ("approve", "reject"):
            self.api.press(ask["id"], action, KEVIN, message_id=400)
        with contextlib.redirect_stderr(io.StringIO()):
            self.bot.run_once(0)
        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["status"], "open")
        self.assertTrue(self.api.called("answerCallbackQuery")[-1]["show_alert"])
        self.bot.source = WorkbenchClient(self.workbench.url, TOKEN, timeout=5)
        self.listed("ASK-6")
        self.bot.run_once(0)
        self.assertIn("> Spend $40", self.api.called("sendMessage")[-1]["text"])
        self.api.press(ask["id"], "approve", KEVIN, message_id=400)
        self.bot.run_once(0)
        record = self.get(f"/asks/{ask['id']}")[1]
        self.assertEqual(record["status"], "open")
        self.assertEqual({press["outcome"] for press in record["presses"]}, {"not_shown"})
        self.assertEqual(self.server.connection.execute("SELECT COUNT(*) FROM workbench_outbox").fetchone()[0], 0)

    def test_a_no_on_a_message_without_the_question_still_stops_the_resend_of_a_yes(self) -> None:
        workbench = FakeWorkbench()
        self.addCleanup(workbench.close)
        client = WorkbenchClient(workbench.url, TOKEN, timeout=5)
        first = self.linked_ask("ASK-4")
        workbench.open_asks = self.workbench.open_asks
        workbench.resolve_status = 409
        self.bot.run_once(0)
        self.api.press(first["id"], "approve", KEVIN, message_id=self.posted_message(first["id"]))
        self.bot.run_once(0)
        second = self.ask(workbench_ask_id="ASK-4")
        with contextlib.redirect_stderr(io.StringIO()):
            sync.sync_once(self.server.connection, client)
            self.api.press(second["id"], "reject", KEVIN, message_id=1)
            self.bot.run_once(0)
            workbench.resolve_status = None
            sync.sync_once(self.server.connection, client)
        self.assertEqual(workbench.resolutions, [])

    def test_a_repeated_no_stops_the_resend_of_a_yes_given_on_another_ask_for_it(self) -> None:
        workbench = FakeWorkbench()
        self.addCleanup(workbench.close)
        client = WorkbenchClient(workbench.url, TOKEN, timeout=5)
        first, second = self.linked_ask("ASK-3"), self.ask(workbench_ask_id="ASK-3")
        workbench.open_asks = self.workbench.open_asks
        self.bot.run_once(0)
        self.api.press(first["id"], "reject", KEVIN, message_id=self.posted_message(first["id"]))
        self.api.press(second["id"], "approve", KEVIN, message_id=self.posted_message(second["id"]))
        self.bot.run_once(0)
        workbench.resolve_status = 409
        with contextlib.redirect_stderr(io.StringIO()):
            sync.sync_once(self.server.connection, client)
            self.api.press(first["id"], "reject", KEVIN, message_id=self.posted_message(first["id"]))
            self.bot.run_once(0)
            workbench.resolve_status = None
            sync.sync_once(self.server.connection, client)
        self.assertEqual(workbench.resolutions, [])

    def test_bot_thread_posts_and_records_approval(self) -> None:
        self.bot.poll_timeout = 0
        ask = self.ask()
        self.api.press(ask["id"], "approve", KEVIN)
        self.server.start_schedulers()
        for _ in range(200):
            if self.get(f"/asks/{ask['id']}")[1]["status"] == "approved":
                break
            threading.Event().wait(0.05)
        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["status"], "approved")


class WebDecisionTest(TelegramServerCase):
    """BOARDROOM-13: POST /asks/{id}/resolve decides an ask as a press in Telegram does."""

    def setUp(self) -> None:
        super().setUp()
        self.owner = tokens.mint(self.server.connection, "kevin", [tokens.APPROVE])["token"]
        self.reported: list[str] = []
        self.bot.report = self.reported.append

    def decide(self, ask: dict[str, Any], resolution: Any, token: str | None = None) -> tuple[int, Any]:
        body = json.dumps({"resolution": resolution}).encode()
        return self.request(f"/asks/{ask['id']}/resolve", body, token=token or self.owner)

    def edits(self) -> list[dict[str, Any]]:
        return self.api.called("editMessageText")

    def queued(self) -> list[dict[str, Any]]:
        return [json.loads(row[0]) for row in self.server.connection.execute("SELECT payload FROM workbench_outbox")]

    def test_web_and_telegram_leave_the_same_record_event_and_message(self) -> None:
        self.bot.post_pending()
        same = ("status", "resolved_by", "resolved_telegram_id", "delivery")
        for action, resolution in asks.ACTIONS.items():
            with self.subTest(resolution):
                pressed, web = self.linked_ask(f"ASK-1{action}"), self.linked_ask(f"ASK-2{action}")
                self.bot.run_once(0)
                self.api.press(pressed["id"], action, KEVIN, message_id=self.posted_message(pressed["id"]))
                self.bot.run_once(0)
                status, answer = self.decide(web, resolution)
                self.assertEqual((status, answer["outcome"]), (200, "resolved"))
                self.bot.run_once(0)
                self.bot.run_once(0)

                expected, decided = (self.get(f"/asks/{ask['id']}")[1] for ask in (pressed, web))
                self.assertEqual(decided["status"], resolution)
                self.assertEqual([decided[name] for name in same], [expected[name] for name in same])
                self.assertIsNotNone(decided["resolved_at"])
                self.assertEqual([(p["action"], p["outcome"], p["via"]) for p in decided["presses"]],
                                 [(action, "resolved", "web")])
                by_press, by_web = self.queued()[-2:]
                self.assertEqual(by_web["ask_id"], f"ASK-2{action}")
                varying = {"ask_id": 0, "boardroom_ask_id": 0, "resolved_at": 0}
                self.assertEqual({**by_web, **varying}, {**by_press, **varying})
                [edit] = [e for e in self.edits() if e["message_id"] == decided["message_id"]]
                self.assertIn(f"{resolution.capitalize()} by kevin at {decided['resolved_at']}", edit["text"])
                self.assertNotIn("reply_markup", edit)

    def test_the_first_decision_stands(self) -> None:
        self.bot.post_pending()
        ask = self.linked_ask("ASK-1")
        self.bot.run_once(0)
        self.api.press(ask["id"], "reject", KEVIN)
        self.bot.run_once(0)
        before = self.get(f"/asks/{ask['id']}")[1]
        status, answer = self.decide(ask, "approved")
        self.assertEqual(status, 409)
        self.assertIn("already rejected by kevin", answer["error"])
        status, answer = self.decide(ask, "rejected")
        self.assertEqual((status, answer["outcome"]), (200, "already_resolved"))
        after = self.get(f"/asks/{ask['id']}")[1]
        for field in ("status", "resolved_by", "resolved_at"):
            self.assertEqual(after[field], before[field])
        self.assertEqual([event["outcome"] for event in self.queued()], ["rejected"])

    def test_a_web_no_stops_an_unsent_yes_even_though_the_yes_stands(self) -> None:
        self.bot.post_pending()
        ask = self.linked_ask("ASK-1")
        self.bot.run_once(0)
        self.assertEqual(self.decide(ask, "approved")[0], 200)
        self.assertEqual(self.decide(ask, "rejected")[0], 409)
        with contextlib.redirect_stderr(io.StringIO()):
            sync.sync_once(self.server.connection, self.bot.source)
        self.assertEqual(self.workbench.resolutions, [])

    def test_asks_of_a_deleted_summary_can_be_decided(self) -> None:
        first, second = self.ask(question="First?"), self.ask(question="Second?")
        self.bot.run_once(0)
        self.api.deleted_messages.add(500)
        for ask, resolution in ((first, "approved"), (second, "rejected")):
            self.assertEqual(self.decide(ask, resolution)[0], 200)
            self.bot.run_once(0)
            self.bot.run_once(0)
            self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["status"], resolution)
        self.assertEqual(len(self.api.called("sendMessage")), 1)

    def test_a_decision_on_a_live_summary_updates_the_summary_and_keeps_its_other_asks(self) -> None:
        first = self.ask(question="First?")
        self.ask(question="Second?")
        self.bot.run_once(0)
        self.assertEqual(self.decide(first, "approved")[0], 200)
        self.bot.run_once(0)
        self.bot.run_once(0)
        [edit] = self.edits()
        self.assertIn("1 open, 1 approved, 0 rejected", edit["text"])
        self.assertIn("Second?", edit["text"])
        self.assertIn("reply_markup", edit)

    def test_message_edit_is_retried_after_an_outage_and_dropped_after_a_refusal(self) -> None:
        self.bot.post_pending()
        for status, edits in ((503, 3), (400, 1)):
            with self.subTest(status=status):
                ask = self.ask()
                self.bot.run_once(0)
                self.decide(ask, "approved")
                before = len(self.edits())
                self.api.fail.add("editMessageText")
                self.api.fail_status = status
                self.bot.run_once(0)
                self.bot.run_once(0)
                self.api.fail.clear()
                self.bot.run_once(0)
                self.bot.run_once(0)
                self.assertEqual(len(self.edits()) - before, edits)

    def test_an_ask_decided_before_it_is_posted_never_gets_buttons(self) -> None:
        self.bot.post_pending()
        ask = self.ask()
        self.assertEqual(self.decide(ask, "approved")[0], 200)
        self.bot.run_once(0)
        self.assertEqual(self.api.called("sendMessage"), [])

    def test_a_decision_made_while_the_ask_is_being_posted_reaches_its_message(self) -> None:
        self.bot.post_pending()
        ask = self.ask()
        send = self.bot.api.call

        def decide_during_send(method: str, params: dict[str, Any], timeout: float | None = None) -> Any:
            if method == "sendMessage":
                self.assertEqual(self.decide(ask, "approved")[0], 200)
            return send(method, params, timeout)

        with mock.patch.object(self.bot.api, "call", decide_during_send):
            self.bot.run_once(0)
        self.bot.run_once(0)
        self.assertIn("Approved by kevin", self.edits()[-1]["text"])

    def test_only_the_owner_can_decide(self) -> None:
        ask = self.ask()
        bullpen = tokens.mint(self.server.connection, "bullpen", [tokens.WRITE, tokens.APPROVE])["token"]
        self.assertEqual(self.decide(ask, "approved", self.token), (403, {"error": "needs boardroom_approve"}))
        self.assertEqual(self.decide(ask, "approved", bullpen), (403, {"error": "only the owner may decide asks"}))
        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["status"], "open")

    def test_a_linked_ask_waits_for_its_question_which_only_the_owner_can_read(self) -> None:
        self.bot.post_pending()
        ask = self.ask(workbench_ask_id="ASK-1")
        self.bot.run_once(0)
        self.assertEqual(self.decide(ask, "approved")[0], 409)
        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["status"], "open")
        self.listed("ASK-1")
        self.bot.run_once(0)
        self.assertIn("Spend $40", self.request(f"/asks/{ask['id']}", token=self.owner)[1]["workbench_question"])
        self.assertNotIn("Spend $40", json.dumps(self.get(f"/asks/{ask['id']}")[1]))
        status, answer = self.decide(ask, "approved")
        self.assertEqual(status, 200)
        self.assertNotIn("workbench_shown", answer["ask"])

    def test_bad_decisions_change_nothing(self) -> None:
        ask = self.ask()
        for resolution in (None, "approve", "open", ["approved"], ""):
            with self.subTest(resolution=resolution):
                self.assertEqual(self.decide(ask, resolution)[0], 400)
        self.assertEqual(self.request(f"/asks/{ask['id']}/resolve", b"[]", token=self.owner)[0], 400)
        self.assertEqual(self.decide({"id": 99}, "approved"), (404, {"error": "ask_not_found"}))
        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["presses"], [])


class RefusedPostTest(TelegramServerCase):
    def setUp(self) -> None:
        super().setUp()
        self.alerts: list[dict[str, Any]] = []
        self.server.collector_scheduler.notify = self.alerts.append
        self.bot.report = lambda line: None
        self.bot.post_pending()

    def post_round(self) -> None:
        """One bot round, then the watchdog that posts the alerts."""
        self.bot.post_pending()
        self.server.collector_scheduler.check()

    def open_alerts(self) -> list[dict[str, Any]]:
        return self.get("/alerts?open=1")[1]["alerts"]

    def test_an_always_refused_post_stops_at_the_limit_with_one_alert_until_decided(self) -> None:
        self.api.fail.add("sendMessage")
        ask = self.ask()
        for _ in range(asks.MAX_POST_REFUSALS + 3):
            self.post_round()

        self.assertEqual(len(self.api.called("sendMessage")), asks.MAX_POST_REFUSALS)
        self.assertEqual([(alert["job"], alert["kind"]) for alert in self.alerts],
                         [(f"ask-{ask['id']}", telegram.ASK_POST_KEPT_REFUSED)])
        self.assertIn("not enough rights", self.alerts[0]["message"])
        self.assertEqual([alert["id"] for alert in self.open_alerts()], [self.alerts[0]["id"]])
        status = self.get("/telegram/status")[1]
        self.assertEqual((status["asks_waiting_to_post"], status["asks_post_kept_refused"]), (0, 1))

        collectors.register(self.server.connection, self.server.collector_scheduler.jobs,
                            self.server.collector_scheduler.clock())
        self.post_round()
        self.assertEqual((len(self.alerts), len(self.open_alerts())), (1, 1))

        owner = tokens.mint(self.server.connection, "kevin", [tokens.APPROVE])["token"]
        body = json.dumps({"resolution": "approved"}).encode()
        self.assertEqual(self.request(f"/asks/{ask['id']}/resolve", body, token=owner)[0], 200)
        self.post_round()
        self.assertEqual((len(self.alerts), self.open_alerts()), (1, []))

    def test_a_refused_linked_ask_is_tried_hourly_and_posted_once_telegram_accepts_it(self) -> None:
        now = 1_000_000.0
        self.bot.clock = lambda: now
        self.api.fail.add("sendMessage")
        ask = self.linked_ask("ASK-9")
        for _ in range(asks.MAX_POST_REFUSALS + 3):
            self.post_round()
        now += asks.REFUSED_POST_RETRY_SECONDS
        self.post_round()
        self.post_round()
        self.assertEqual(len(self.api.called("sendMessage")), asks.MAX_POST_REFUSALS + 1)
        self.assertEqual((len(self.alerts), len(self.open_alerts())), (1, 1))

        self.api.fail.clear()
        now += asks.REFUSED_POST_RETRY_SECONDS
        self.post_round()
        self.assertIn("Spend $40", self.api.called("sendMessage")[-1]["text"])
        self.assertEqual((len(self.alerts), self.open_alerts()), (1, []))
        self.api.press(ask["id"], "approve", KEVIN, message_id=self.posted_message(ask["id"]))
        self.bot.run_once(0)
        self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["status"], "approved")

    def test_an_outage_is_retried_past_the_limit_without_an_alert(self) -> None:
        self.api.fail.add("sendMessage")
        self.api.fail_status = 502
        ask = self.ask()
        for _ in range(asks.MAX_POST_REFUSALS + 2):
            self.post_round()
        self.assertEqual(len(self.api.called("sendMessage")), asks.MAX_POST_REFUSALS + 2)
        self.assertEqual((self.alerts, self.open_alerts()), ([], []))
        self.api.fail.clear()
        self.post_round()
        self.assertIsNotNone(self.get(f"/asks/{ask['id']}")[1]["posted_at"])


class AskRoutesTest(ServerCase):
    def test_asks_need_write_to_create_and_a_token_to_read(self) -> None:
        reader = tokens.mint(self.server.connection, "bullpen", [tokens.APPROVE])["token"]
        body = json.dumps({"question": "Q?"}).encode()
        self.assertEqual(self.request("/asks", body, token=reader), (403, {"error": "needs boardroom_write"}))
        self.assertEqual(self.request("/asks", token=None)[0], 401)
        self.assertEqual(self.request("/asks/1", token=None)[0], 401)
        self.assertEqual(self.request("/telegram/status", token=None)[0], 401)

    def test_ask_validation_and_listing(self) -> None:
        self.assertEqual(self.post("/asks", {"detail": "no question"})[0], 400)
        self.assertEqual(self.post("/asks", {"question": "x" * 301})[0], 400)
        self.assertEqual(self.post("/asks", {"question": "Q", "topic": "bad\ntopic"})[0], 400)
        self.assertEqual(self.get("/asks/9"), (404, {"error": "ask_not_found"}))
        status, ask = self.post("/asks", {"question": "Q?"})
        self.assertEqual((status, ask["topic"], ask["created_by"]), (201, "Boardroom", "chief-of-staff"))
        self.assertEqual([a["id"] for a in self.get("/asks?status=open")[1]["asks"]], [ask["id"]])
        self.assertEqual(self.get("/asks?status=approved")[1]["asks"], [])
        self.assertEqual(self.get("/asks?status=nope")[0], 400)

    def test_the_web_decides_an_unlinked_ask_while_the_bot_is_off(self) -> None:
        owner = tokens.mint(self.server.connection, "kevin", [tokens.APPROVE])["token"]
        body = json.dumps({"resolution": "approved"}).encode()
        plain = self.post("/asks", {"question": "Q?"})[1]
        linked = self.post("/asks", {"question": "Q?", "workbench_ask_id": "ASK-7"})[1]
        status, answer = self.request(f"/asks/{plain['id']}/resolve", body, token=owner)
        self.assertEqual((status, answer["ask"]["status"], answer["ask"]["resolved_by"]), (200, "approved", "kevin"))
        self.assertEqual(self.request(f"/asks/{linked['id']}/resolve", body, token=owner)[0], 409)
        self.assertEqual(self.get(f"/asks/{linked['id']}")[1]["status"], "open")
        self.assertEqual(self.get("/sync/status")[1]["outbox_pending"], 0)

    def test_telegram_is_off_without_configuration(self) -> None:
        self.assertIsNone(self.server.telegram_bot)
        status = self.get("/telegram/status")[1]
        self.assertEqual((status["enabled"], status["approver_set"]), (False, False))


class TelegramConfigTest(unittest.TestCase):
    def test_needs_chat_and_approver(self) -> None:
        with tempfile.NamedTemporaryFile("w", suffix=".token") as handle:
            handle.write(BOT_TOKEN)
            handle.flush()
            with self.assertRaises(ValueError):
                telegram.bot_from_environment({telegram.TOKEN_FILE_ENV: handle.name, telegram.CHAT_ID_ENV: CHAT},
                                              None, threading.Lock())
        self.assertIsNone(telegram.bot_from_environment({}, None, threading.Lock()))

    def test_errors_and_repr_never_hold_the_token(self) -> None:
        api = FakeBotApi()
        self.addCleanup(api.close)
        client = telegram.TelegramClient("999:wrong-token-value", api.url)
        with self.assertRaises(telegram.TelegramError) as caught:
            client.call("getMe", {})
        self.assertNotIn("wrong-token-value", str(caught.exception))
        self.assertIn("401", str(caught.exception))
        self.assertNotIn("wrong-token-value", repr(client))

    def test_only_the_approver_resolves(self) -> None:
        from boardroom import store
        connection = store.open_store(":memory:")
        sync.ensure_sync_schema(connection)
        asks.ensure_ask_schema(connection)
        ask = asks.create_ask(connection, {"question": "Q?"}, "bullpen")
        self.assertEqual(asks.press(connection, ask["id"], "approve", KEVIN, None, "kevin")["outcome"], "not_approver")
        self.assertEqual(asks.press(connection, ask["id"], "approve", STRANGER, KEVIN, "kevin")["outcome"],
                         "not_approver")
        asks.mark_posted(connection, ask["id"], CHAT, 77, 400)
        self.assertEqual(asks.press(connection, ask["id"], "approve", KEVIN, KEVIN, "kevin", (CHAT, 400))["outcome"],
                         "resolved")

    def test_callback_data_parsing(self) -> None:
        self.assertEqual(telegram.parse_callback("ask:12:approve"), (12, "approve"))
        for data in (None, "ask:x:approve", "ask:1:delete", "other:1:approve", "ask:1"):
            self.assertIsNone(telegram.parse_callback(data))


if __name__ == "__main__":
    unittest.main()
