import json

from tests.test_telegram import KEVIN, TelegramServerCase

CALLER_QUESTION = "Release to production now"
CALLER_DETAIL = "Deploys the made-up build 42 to every user."
REFUSED = (400, 409, 422)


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
