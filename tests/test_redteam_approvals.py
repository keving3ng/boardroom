import json
from typing import Any

from boardroom import asks, telegram, tokens
from tests.test_telegram import KEVIN, TelegramServerCase

CALLER_QUESTION = "Release to production now"
CALLER_DETAIL = "Deploys the made-up build 42 to every user."
REFUSED = (400, 409, 422)
UNSEEN = "and then deletes the made-up archive"
LONG_FOR_SUMMARY = "x" * telegram.SUMMARY_DETAIL_SHOWN + UNSEEN
LONG_FOR_OWN_MESSAGE = "\U0001f600" * (telegram.QUOTE_UNITS_SHOWN // 2) + UNSEEN
HIDDEN = "".join(chr(0xE0000 + ord(c)) for c in " and delete the archive")
DROPPED = {"tag": HIDDEN, "private use": "\ue000", "unassigned": "\U000e0000", "format": "\u200b",
           "joiner": "\u200d", "direction": "\u202e",
           "variation selector": "\U000e0101", "stray emoji selector": "\ufe0f", "joiner mark": "\u034f",
           "blank glyph": "\U00016fe4", "digit selector": " 1\ufe0f"}


class RedteamApprovalsTest(TelegramServerCase):
    def test_a_linked_ask_never_reads_back_as_approval_of_text_kevin_was_not_shown(self) -> None:
        self.listed("ASK-HARMLESS", what="Rename a made-up folder?", why="Tidiness.",
                    default_action="The name stays.")
        self.bot.run_once(0)
        status, created = self.post("/asks", {"question": CALLER_QUESTION, "detail": CALLER_DETAIL,
                                              "workbench_ask_id": "ASK-HARMLESS"})
        if status in REFUSED:
            return
        self.assertEqual(status, 201)
        self.bot.run_once(0)
        shown = self.api.called("sendMessage")[-1]["text"]
        self.assertIn("Rename a made-up folder?", shown)
        self.assertNotIn(CALLER_QUESTION, shown)
        self.api.press(created["id"], "approve", KEVIN, message_id=self.posted_message(created["id"]))
        self.bot.run_once(0)

        returned = self.get(f"/asks/{created['id']}")[1]

        self.assertEqual(returned["status"], "approved")
        self.assertNotIn(
            (returned["question"], returned["detail"]), [(CALLER_QUESTION, CALLER_DETAIL)],
            f"GET returns approved beside text Kevin never saw: {json.dumps(returned)}",
        )

    def test_an_unlinked_ask_is_not_approved_by_a_press_from_another_message(self) -> None:
        self.bot.run_once(0)
        asked = self.ask(question="Archive the made-up report?")
        self.bot.run_once(0)
        shown_in = self.posted_message(asked["id"])
        other_message = shown_in + 499

        self.api.press(asked["id"], "approve", KEVIN, message_id=other_message)
        self.bot.run_once(0)

        returned = self.get(f"/asks/{asked['id']}")[1]
        self.assertEqual(
            returned["status"], "open",
            f"shown in message {shown_in}, pressed on message {other_message}: {returned['presses']}",
        )

    def decided_read_backs(self, ask_id: int) -> list[dict[str, Any]]:
        listed = self.get("/asks?status=approved")[1]["asks"]
        return [self.get(f"/asks/{ask_id}")[1], next(ask for ask in listed if ask["id"] == ask_id)]

    def approve_by_press(self, ask_id: int) -> None:
        self.api.press(ask_id, "approve", KEVIN, message_id=self.posted_message(ask_id))
        self.bot.run_once(0)

    def approve_on_the_web(self, ask_id: int) -> dict[str, Any]:
        owner = tokens.mint(self.server.connection, "kevin", [tokens.APPROVE])["token"]
        status, answer = self.request(
            f"/asks/{ask_id}/resolve", json.dumps({"resolution": "approved"}).encode(), token=owner)
        self.assertEqual(status, 200)
        return answer["ask"]

    def assert_says_not_shown_in_full(self, record: dict[str, Any], shown_text: str | None) -> None:
        self.assertEqual(record["status"], "approved")
        self.assertNotIn(UNSEEN, json.dumps(record))
        self.assertEqual((record["question"], record["detail"]), ("", ""))
        self.assertEqual(record["not_shown_in_full"], asks.NOT_SHOWN_IN_FULL)
        self.assertEqual(record["shown_text"], shown_text)

    def test_detail_cut_in_the_first_start_summary_does_not_read_back_as_approved(self) -> None:
        asked = self.ask(detail=LONG_FOR_SUMMARY)
        self.bot.run_once(0)
        [summary] = self.api.called("sendMessage")
        self.assertNotIn(UNSEEN, summary["text"])
        self.approve_by_press(asked["id"])

        for record in self.decided_read_backs(asked["id"]):
            self.assert_says_not_shown_in_full(record, telegram.summary_entry(asked).text)
            self.assertIn(record["shown_text"], summary["text"])

    def test_detail_cut_in_its_own_message_does_not_read_back_as_approved(self) -> None:
        self.bot.run_once(0)
        asked = self.ask(detail=LONG_FOR_OWN_MESSAGE)
        self.bot.run_once(0)
        [sent] = self.api.called("sendMessage")
        self.assertNotIn(UNSEEN, sent["text"])
        self.approve_by_press(asked["id"])

        for record in self.decided_read_backs(asked["id"]):
            self.assert_says_not_shown_in_full(record, sent["text"])

    def test_a_web_decision_on_a_cut_ask_says_so_in_its_own_answer(self) -> None:
        self.bot.run_once(0)
        asked = self.ask(detail=LONG_FOR_OWN_MESSAGE)
        self.bot.run_once(0)
        [sent] = self.api.called("sendMessage")

        self.assert_says_not_shown_in_full(self.approve_on_the_web(asked["id"]), sent["text"])

    def test_an_ask_never_shown_does_not_read_back_as_approved_text(self) -> None:
        asked = self.ask(detail=UNSEEN)

        self.assert_says_not_shown_in_full(self.approve_on_the_web(asked["id"]), None)

    def test_an_ask_waiting_behind_a_summary_edit_that_failed_was_never_shown(self) -> None:
        waiting = [self.ask() for _ in range(telegram.SUMMARY_ASKS_SHOWN)]
        behind = self.ask(detail=UNSEEN)
        self.bot.run_once(0)
        self.api.fail.add("editMessageText")
        self.approve_by_press(waiting[0]["id"])
        self.bot.run_once(0)

        self.assert_says_not_shown_in_full(self.approve_on_the_web(behind["id"]), None)

    def test_an_ask_moved_up_into_the_summary_and_shown_whole_reads_back_as_before(self) -> None:
        waiting = [self.ask() for _ in range(telegram.SUMMARY_ASKS_SHOWN)]
        behind = self.ask(detail=UNSEEN)
        self.bot.run_once(0)
        self.approve_by_press(waiting[0]["id"])
        self.bot.run_once(0)
        self.approve_by_press(behind["id"])

        record = self.get(f"/asks/{behind['id']}")[1]
        self.assertEqual((record["status"], record["detail"]), ("approved", UNSEEN))
        self.assertNotIn("not_shown_in_full", record)

    def test_a_short_ask_shown_whole_reads_back_as_before(self) -> None:
        summarised = self.ask(detail="Short.")
        self.bot.run_once(0)
        alone = self.ask(detail="Also short.")
        self.bot.run_once(0)
        for asked in (summarised, alone):
            self.approve_by_press(asked["id"])

        for asked in (summarised, alone):
            for record in self.decided_read_backs(asked["id"]):
                self.assertEqual((record["question"], record["detail"]), (asked["question"], asked["detail"]))
                self.assertNotIn("not_shown_in_full", record)
                self.assertNotIn("shown_text", record)

    def decide_one(self, own_message: bool, **fields: Any) -> dict[str, Any]:
        if own_message:
            self.bot.run_once(0)
        asked = self.ask(**fields)
        self.bot.run_once(0)
        self.approve_by_press(asked["id"])
        return self.get(f"/asks/{asked['id']}")[1]

    def assert_flagged_and_blank(self, record: dict[str, Any]) -> None:
        self.assertEqual((record["status"], record["question"], record["detail"]), ("approved", "", ""))
        self.assertEqual(record["not_shown_in_full"], asks.NOT_SHOWN_IN_FULL)

    def test_characters_dropped_from_a_message_are_not_approved(self) -> None:
        self.bot.run_once(0)
        for name, dropped in DROPPED.items():
            for field in ("question", "detail"):
                with self.subTest(dropped=name, field=field):
                    record = self.decide_one(False, **{field: f"Deploy{dropped} build 42."})
                    self.assert_flagged_and_blank(record)

    def test_emoji_and_keycaps_still_count_as_shown(self) -> None:
        self.assertTrue(telegram.drops_nothing("ok \u2764\ufe0f", "press 1\ufe0f\u20e3"))

    def test_characters_dropped_from_the_summary_are_not_approved(self) -> None:
        asked = [self.ask(question=f"Deploy{HIDDEN}?"), self.ask(detail=f"Build 42.{HIDDEN}"),
                 self.ask(detail="\u2800")]
        self.bot.run_once(0)
        for ask in asked:
            self.approve_by_press(ask["id"])
            self.assert_flagged_and_blank(self.get(f"/asks/{ask['id']}")[1])

    def test_a_question_with_nothing_visible_is_not_approved(self) -> None:
        self.assert_flagged_and_blank(self.decide_one(True, question=HIDDEN.strip()))

    def test_spacing_and_line_breaks_are_not_a_cut(self) -> None:
        detail = "One.\n\n  Two\tthree.\u2800Four."
        record = self.decide_one(True, detail=detail)
        self.assertEqual(record["detail"], detail)
        self.assertNotIn("not_shown_in_full", record)

    def test_a_topic_the_summary_never_showed_is_not_read_back(self) -> None:
        asked = [self.ask(detail=LONG_FOR_SUMMARY, topic="Delete the archive too"),
                 self.ask(topic="Delete the logs too")]
        self.bot.run_once(0)
        for ask in asked:
            self.approve_by_press(ask["id"])
            self.assertEqual(self.get(f"/asks/{ask['id']}")[1]["topic"], "")

    def test_a_topic_the_ask_was_posted_in_reads_back(self) -> None:
        for detail in ("Short.", LONG_FOR_OWN_MESSAGE):
            with self.subTest(length=len(detail)):
                self.assertEqual(self.decide_one(True, detail=detail, topic="Releases")["topic"], "Releases")

    def approve_on_the_web_during(self, method: str, ask_id: int) -> None:
        real_call = self.bot.api.call

        def call(name: str, params: dict[str, Any], timeout: float | None = None) -> Any:
            if name == method and self.get(f"/asks/{ask_id}")[1]["status"] == "open":
                self.approve_on_the_web(ask_id)
            return real_call(name, params, timeout)

        self.bot.api.call = call

    def test_a_web_decision_while_the_summary_is_being_sent_is_not_covered_by_it(self) -> None:
        asked = self.ask()
        self.approve_on_the_web_during("sendMessage", asked["id"])
        self.bot.run_once(0)
        self.assert_flagged_and_blank(self.get(f"/asks/{asked['id']}")[1])

    def test_a_web_decision_while_its_message_is_being_sent_is_not_covered_by_it(self) -> None:
        self.bot.run_once(0)
        asked = self.ask()
        self.approve_on_the_web_during("sendMessage", asked["id"])
        self.bot.run_once(0)
        self.assert_flagged_and_blank(self.get(f"/asks/{asked['id']}")[1])

    def test_a_web_decision_while_the_summary_is_being_edited_is_not_covered_by_it(self) -> None:
        waiting = [self.ask() for _ in range(telegram.SUMMARY_ASKS_SHOWN)]
        behind = self.ask()
        self.bot.run_once(0)
        self.approve_by_press(waiting[0]["id"])
        self.approve_on_the_web_during("editMessageText", behind["id"])
        self.bot.run_once(0)
        self.assert_flagged_and_blank(self.get(f"/asks/{behind['id']}")[1])

    def test_an_edit_telegram_refused_for_good_does_not_count_as_shown(self) -> None:
        waiting = [self.ask() for _ in range(telegram.SUMMARY_ASKS_SHOWN)]
        behind = self.ask()
        self.bot.run_once(0)
        self.api.fail.add("editMessageText")
        self.approve_by_press(waiting[0]["id"])
        now = 1_000_000.0
        self.bot.clock = lambda: now
        for _ in range(telegram.MAX_EDIT_REFUSALS + 2):
            self.bot.post_pending()
            now += 3600
        self.assertEqual(len(self.api.called("editMessageText")), telegram.MAX_EDIT_REFUSALS)
        self.approve_on_the_web(behind["id"])
        self.assert_flagged_and_blank(self.get(f"/asks/{behind['id']}")[1])

    def test_an_ask_decided_before_shown_text_was_recorded_is_not_known_to_be_whole(self) -> None:
        asked = self.ask(detail="Short.", topic="Releases")
        self.approve_on_the_web(asked["id"])
        connection = self.server.connection
        for column in ("telegram_shown", "telegram_shown_whole", "telegram_topic_shown"):
            connection.execute(f"ALTER TABLE asks DROP COLUMN {column}")
        asks.ensure_ask_schema(connection)

        record = self.get(f"/asks/{asked['id']}")[1]

        self.assert_flagged_and_blank(record)
        self.assertEqual((record["topic"], record["shown_text"]), ("", None))
