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
