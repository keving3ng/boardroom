import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from boardroom import asks, sync, telegram, tokens
from boardroom.server import build_server
from tests.test_server import ServerCase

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
        self.deleted_threads: set[int] = set()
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
                        return self.reply(400, {"ok": False, "description": "Bad Request: not enough rights"})
                    if params.get("message_thread_id") in api.deleted_threads:
                        return self.reply(400, {"ok": False, "description": "Bad Request: message thread not found"})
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
        self.token = tokens.mint(self.server.connection, "chief-of-staff", [tokens.WRITE])["token"]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def ask(self, **fields: Any) -> dict[str, Any]:
        status, ask = self.post("/asks", {"question": "Ship the Boardroom bot?", **fields})
        self.assertEqual(status, 201)
        return ask


class AskThroughTelegramTest(TelegramServerCase):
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
            "pressed_at": refused["presses"][0]["pressed_at"],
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
        ask = self.ask(workbench_ask_id="ASK-42")
        self.bot.run_once(0)
        self.api.press(ask["id"], "approve", KEVIN)
        self.bot.run_once(0)
        row = self.server.connection.execute("SELECT kind, payload FROM workbench_outbox").fetchone()
        self.assertEqual(row[0], sync.ASK_RESOLVED)
        payload = json.loads(row[1])
        self.assertEqual((payload["ask_id"], payload["resolution"], payload["resolved_by"]),
                         ("ASK-42", "approved", "kevin"))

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
        self.assertEqual(asks.press(connection, ask["id"], "approve", KEVIN, KEVIN, "kevin")["outcome"], "resolved")

    def test_callback_data_parsing(self) -> None:
        self.assertEqual(telegram.parse_callback("ask:12:approve"), (12, "approve"))
        for data in (None, "ask:x:approve", "ask:1:delete", "other:1:approve", "ask:1"):
            self.assertIsNone(telegram.parse_callback(data))


if __name__ == "__main__":
    unittest.main()
