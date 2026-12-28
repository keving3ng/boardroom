import contextlib
import io
import unittest

from boardroom import sync, telegram
from boardroom.server import build_server
from tests.test_sync import TOKEN, FakeWorkbench
from tests.test_telegram import BOT_TOKEN, CHAT, KEVIN

SUPPLIED = {"TELEGRAM_BOT_TOKEN": BOT_TOKEN, "WORKBENCH_SYNC_TOKEN": TOKEN}


class SuppliedVariablesTest(unittest.TestCase):
    """The live config supplies both tokens as variables, not as files."""

    def build(self, environ):
        server = build_server(":memory:", 0, environ)
        self.addCleanup(server.server_close)
        return server

    def test_the_tokens_turn_the_bot_and_sync_on(self):
        workbench = FakeWorkbench()
        self.addCleanup(workbench.close)
        server = self.build({
            **SUPPLIED,
            telegram.CHAT_ID_ENV: CHAT,
            telegram.APPROVER_ID_ENV: KEVIN,
            "WORKBENCH_URL": workbench.url,
        })
        status = telegram.telegram_status(server.connection, server.telegram_bot)
        self.assertEqual((status["enabled"], status["approver_set"]), (True, True))
        scheduler = server.sync_scheduler
        sync.sync_once(scheduler.connection, scheduler.source, scheduler.lock)
        self.assertEqual(sync.sync_status(server.connection)["last_run"]["status"], "ok")
        self.assertEqual({auth for _, _, auth in workbench.requests}, {f"Bearer {TOKEN}"})

    def test_tokens_without_address_and_ids_start_with_both_off(self):
        for ids in ({}, {telegram.CHAT_ID_ENV: CHAT}, {telegram.APPROVER_ID_ENV: KEVIN}):
            with self.subTest(ids=sorted(ids)), contextlib.redirect_stderr(io.StringIO()) as stderr:
                server = self.build({**SUPPLIED, **ids})
                self.assertIsNone(server.telegram_bot)
                self.assertIsNone(server.sync_scheduler)
                self.assertIn(telegram.APPROVER_ID_ENV, stderr.getvalue())
                self.assertNotIn(BOT_TOKEN, stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
