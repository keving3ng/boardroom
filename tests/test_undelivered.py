"""BOARDROOM-29: an answer Workbench refused or has not received never looks delivered."""

import contextlib
import io
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest import mock

from boardroom import asks, collectors, sync, telegram, tokens
from boardroom.workbench import WorkbenchClient
from tests.test_sync import TOKEN
from tests.test_telegram import CHAT, KEVIN, TelegramServerCase


class UndeliveredAnswerTest(TelegramServerCase):
    def setUp(self) -> None:
        super().setUp()
        self.alerts: list[dict[str, Any]] = []
        self.now = datetime.now(timezone.utc)
        self.server.collector_scheduler.notify = self.alerts.append
        self.server.collector_scheduler.clock = lambda: self.now
        self.bot.report = lambda line: None
        poll_time = mock.patch.object(asks, "utc_now", lambda: sync.utc_text(self.now))
        poll_time.start()
        self.addCleanup(poll_time.stop)
        self.client = self.bot.source
        self.bot.run_once(0)

    def answered(self, name: str = "ASK-1", action: str = "approve") -> int:
        ask = self.linked_ask(name)
        self.bot.run_once(0)
        self.api.press(ask["id"], action, KEVIN, message_id=self.posted_message(ask["id"]))
        self.bot.run_once(0)
        return ask["id"]

    def sync(self, status: int | None = None) -> None:
        self.workbench.resolve_status = status
        with contextlib.redirect_stderr(io.StringIO()):
            sync.sync_once(self.server.connection, self.client)
        self.bot.run_once(0)
        self.server.collector_scheduler.check()

    def edits(self, ask_id: int) -> list[str]:
        message_id = self.posted_message(ask_id)
        return [edit["text"] for edit in self.api.called("editMessageText") if edit["message_id"] == message_id]

    def record(self, ask_id: int) -> dict[str, Any]:
        return self.get(f"/asks/{ask_id}")[1]

    def posts(self) -> int:
        return sum(method == "POST" for method, _, _ in self.workbench.requests)

    def open_alerts(self) -> list[str]:
        return [alert["kind"] for alert in self.get("/alerts?open=1")[1]["alerts"]]

    def test_a_refused_answer_says_so_on_the_message_and_the_ask_and_raises_one_alert(self) -> None:
        for count, (action, label) in enumerate((("approve", "Approved"), ("reject", "Rejected")), start=1):
            with self.subTest(action):
                ask_id = self.answered(f"ASK-{action}", action)
                self.sync(403)
                for _ in range(3):
                    self.sync()
                self.assertIn(f"{label} by kevin", self.edits(ask_id)[-1])
                self.assertIn("Not delivered: Workbench refused this answer", self.edits(ask_id)[-1])
                self.assertEqual(self.record(ask_id)["delivery"]["state"], "refused")
                self.assertIsNone(self.record(ask_id)["answer_delivered_at"])
                self.assertEqual(self.posts(), count)
                self.assertEqual([alert["kind"] for alert in self.alerts], ["ask_answer_refused"] * count)
                self.assertIn("HTTP 403", self.alerts[-1]["message"])

    def test_a_retrying_answer_is_pending_until_it_goes_through(self) -> None:
        unreachable = WorkbenchClient("http://127.0.0.1:1", TOKEN, timeout=1)
        for status in (503, 401, 429, None):
            with self.subTest(status=status):
                self.workbench.resolutions.clear()
                ask_id = self.answered(f"ASK-{status}")
                self.assertIn("Not delivered to Workbench yet", self.edits(ask_id)[-1])
                self.client = self.bot.source if status else unreachable
                for _ in range(3):
                    self.sync(status)
                self.assertIn("Approved by kevin", self.edits(ask_id)[-1])
                self.assertIn("Not delivered to Workbench yet: the last try failed", self.edits(ask_id)[-1])
                delivery = self.record(ask_id)["delivery"]
                self.assertEqual((delivery["state"], delivery["attempts"]), ("pending", 3))
                self.assertIn(f"HTTP {status}" if status else "ConnectionRefusedError", delivery["error"])
                self.assertIsNone(self.record(ask_id)["answer_delivered_at"])

                self.client = self.bot.source
                self.sync()
                self.sync()
                self.assertEqual(len(self.workbench.resolutions), 1)
                self.assertNotIn("Not delivered", self.edits(ask_id)[-1])
                self.assertIn("Delivered to Workbench", self.edits(ask_id)[-1])
                self.assertEqual(len(self.edits(ask_id)), 3)
                self.assertIsNone(self.record(ask_id)["delivery"])
                self.assertIsNotNone(self.record(ask_id)["answer_delivered_at"])
        self.assertEqual(self.alerts, [])

    def test_an_answer_unsent_for_long_raises_one_alert_that_closes_on_delivery(self) -> None:
        self.answered()
        self.sync(503)
        self.now += sync.LONG_UNSENT - timedelta(minutes=1)
        self.sync(503)
        self.assertEqual(self.alerts, [])
        self.now += timedelta(minutes=2)
        for _ in range(3):
            self.sync(503)
        self.assertEqual([alert["kind"] for alert in self.alerts], ["ask_answer_unsent"])
        self.assertIn("HTTP 503", self.alerts[0]["message"])
        self.assertEqual(self.open_alerts(), ["ask_answer_unsent"])
        self.sync()
        self.sync()
        self.assertEqual((len(self.alerts), self.open_alerts()), (1, []))

    def test_an_answer_never_tried_for_long_is_pending_and_raises_an_alert(self) -> None:
        ask_id = self.answered()
        self.assertIsNone(self.record(ask_id)["answer_delivered_at"])
        with self.server.connection:
            self.server.connection.execute("UPDATE workbench_outbox SET created_at = '2026-01-01T00:00:00Z'")
        self.bot.run_once(0)
        self.server.collector_scheduler.check()
        self.assertEqual(self.record(ask_id)["delivery"]["state"], "pending")
        self.assertIn("Not delivered to Workbench yet.", self.edits(ask_id)[-1])
        self.assertEqual(self.open_alerts(), ["ask_answer_unsent"])

    def test_a_long_unsent_answer_that_is_then_refused_swaps_its_alert(self) -> None:
        self.answered()
        self.now += sync.LONG_UNSENT + timedelta(minutes=1)
        self.sync(503)
        self.sync(403)
        self.sync(403)
        self.assertEqual([alert["kind"] for alert in self.alerts], ["ask_answer_unsent", "ask_answer_refused"])
        self.assertEqual(self.open_alerts(), ["ask_answer_refused"])

    def test_the_single_resend_is_shown_and_alerts_only_when_the_refusal_stands(self) -> None:
        for resend, line, kinds in ((None, "Delivered to Workbench.", []),
                                    (409, "Not delivered: Workbench refused this answer.", ["ask_answer_refused"])):
            with self.subTest(resend=resend):
                before = self.posts()
                ask_id = self.answered(f"ASK-{resend}")
                self.sync(409)
                self.assertIn("may send it once more", self.edits(ask_id)[-1])
                self.assertEqual(self.record(ask_id)["delivery"]["state"], "resend_pending")
                self.assertEqual(self.alerts, [])
                for _ in range(3):
                    self.sync(resend)
                self.assertTrue(self.edits(ask_id)[-1].endswith(line))
                self.assertEqual(self.posts() - before, 2)
                self.assertEqual([alert["kind"] for alert in self.alerts], kinds)

    def test_an_answer_held_back_by_the_other_button_says_it_was_not_sent(self) -> None:
        ask_id = self.answered()
        self.api.press(ask_id, "reject", KEVIN, message_id=self.posted_message(ask_id))
        self.bot.run_once(0)
        self.sync()
        self.sync()
        self.assertIn("Not delivered: the other button was pressed later", self.edits(ask_id)[-1])
        self.assertEqual(self.workbench.resolutions, [])
        self.assertEqual([alert["kind"] for alert in self.alerts], ["ask_answer_refused"])

    def test_a_later_answer_that_got_through_leaves_no_alert_for_the_earlier_one(self) -> None:
        first = self.answered()
        second = self.ask(workbench_ask_id="ASK-1")["id"]
        self.bot.run_once(0)
        self.api.press(second, "reject", KEVIN, message_id=self.posted_message(second))
        self.bot.run_once(0)
        self.sync()
        self.assertIn("Not delivered", self.edits(first)[-1])
        self.assertIn("Delivered to Workbench.", self.edits(second)[-1])
        self.assertEqual(self.alerts, [])

    def test_a_web_decision_shows_its_delivery_too(self) -> None:
        ask_id = self.linked_ask("ASK-1")["id"]
        self.bot.run_once(0)
        owner = tokens.mint(self.server.connection, "kevin", [tokens.APPROVE])["token"]
        answer = self.request(f"/asks/{ask_id}/resolve", b'{"resolution": "approved"}', token=owner)[1]["ask"]
        self.assertIsNone(answer["answer_delivered_at"])
        self.assertNotIn("delivery_shown", answer)
        self.sync(403)
        self.assertIn("Not delivered: Workbench refused", self.edits(ask_id)[-1])
        self.assertEqual(self.record(ask_id)["delivery"]["state"], "refused")

    def test_the_answer_to_the_press_says_it_is_not_delivered(self) -> None:
        ask_id = self.answered()
        self.assertEqual(self.api.called("answerCallbackQuery")[-1]["text"],
                         "Approved. Not delivered to Workbench yet.")
        self.sync(403)
        self.api.press(ask_id, "approve", KEVIN, message_id=self.posted_message(ask_id))
        self.bot.run_once(0)
        self.assertIn("Not delivered: Workbench refused", self.api.called("answerCallbackQuery")[-1]["text"])

    def test_a_delivery_change_during_a_telegram_outage_is_shown_afterwards(self) -> None:
        ask_id = self.answered()
        self.api.fail.add("editMessageText")
        self.api.fail_status = 503
        self.sync(403)
        restarted = telegram.Bot(self.server.connection, self.bot.lock, self.bot.api, CHAT, KEVIN)
        self.api.fail.clear()
        count = len(self.edits(ask_id))
        restarted.run_once(0)
        restarted.run_once(0)
        self.assertEqual(len(self.edits(ask_id)), count + 1)
        self.assertIn("Not delivered: Workbench refused", self.edits(ask_id)[-1])

    def test_an_edit_telegram_refuses_is_tried_once_per_delivery_change(self) -> None:
        ask_id = self.answered()
        count = len(self.edits(ask_id))
        self.api.fail.add("editMessageText")
        self.sync(403)
        self.sync()
        self.assertEqual(len(self.edits(ask_id)), count + 1)

    def test_an_older_message_of_the_ask_points_to_the_one_that_is_kept_up_to_date(self) -> None:
        ask_id = self.answered()
        self.api.press(ask_id, "approve", KEVIN, message_id=400)
        self.bot.run_once(0)
        older = self.api.called("editMessageText")[-1]
        self.assertEqual(older["message_id"], 400)
        self.assertTrue(older["text"].endswith(telegram.DELIVERY_SHOWN_ELSEWHERE))

    def test_an_unlinked_ask_says_nothing_about_delivery(self) -> None:
        ask_id = self.ask()["id"]
        self.bot.run_once(0)
        self.api.press(ask_id, "approve", KEVIN, message_id=self.posted_message(ask_id))
        self.bot.run_once(0)
        self.bot.run_once(0)
        self.assertEqual(len(self.edits(ask_id)), 1)
        self.assertNotIn("eliver", self.edits(ask_id)[0])

    def test_the_longest_question_leaves_room_for_every_delivery_line(self) -> None:
        for line in (*telegram.DELIVERY_LINES.values(), telegram.DELIVERY_SHOWN_ELSEWHERE):
            decision = f"\n\nApproved by {telegram.DEFAULT_APPROVER_NAME} at {asks.utc_now()}\n{line}"
            self.assertLessEqual(telegram.QUESTION_UNITS_LIMIT + telegram.utf16_units(decision), 4096)

    def test_a_database_from_before_this_change_shows_undelivered_answers_after_the_upgrade(self) -> None:
        ask_id = self.answered()
        self.workbench.resolve_status = 403
        with contextlib.redirect_stderr(io.StringIO()):
            sync.sync_once(self.server.connection, self.client)
        self.server.connection.execute("ALTER TABLE asks DROP COLUMN delivery_shown")
        asks.ensure_ask_schema(self.server.connection)
        self.bot.run_once(0)
        self.assertIn("Not delivered: Workbench refused", self.edits(ask_id)[-1])

    def test_one_failing_check_does_not_stop_the_answer_alerts(self) -> None:
        self.answered()
        self.sync(403)
        self.server.connection.execute("UPDATE alerts SET resolved_at = 'x'")
        self.alerts.clear()
        with mock.patch.object(collectors, "check_missed", side_effect=ValueError), \
                contextlib.redirect_stderr(io.StringIO()):
            self.server.collector_scheduler.check()
        self.assertEqual([alert["kind"] for alert in self.alerts], ["ask_answer_refused"])
