"""BOARDROOM-30: a Telegram bot or Workbench sync that stopped working raises one alert until it recovers."""

import time
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest import mock

from boardroom import asks, collectors, sync, telegram
from boardroom.server import build_server
from tests.test_server import ServerCase
from tests.test_sync import TOKEN, FakeWorkbench
from tests.test_telegram import TelegramServerCase

SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)


class LoopAlertCase(ServerCase):
    def watch(self, server: Any) -> None:
        self.server = server
        self.server.collector_scheduler.notify = self.notified.append
        self.server.collector_scheduler.clock = lambda: self.now

    def start_clock(self) -> None:
        self.notified: list[dict[str, Any]] = []
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        for module in (asks, sync):
            stamp = mock.patch.object(module, "utc_now", lambda: self.now.isoformat().replace("+00:00", "Z"))
            stamp.start()
            self.addCleanup(stamp.stop)

    def check(self, times: int = 1) -> None:
        for _ in range(times):
            self.server.collector_scheduler.check()

    def open_alerts(self) -> list[str]:
        return [alert["kind"] for alert in self.get("/alerts?open=1")[1]["alerts"]]

    def all_alerts(self) -> list[str]:
        return [alert["kind"] for alert in self.get("/alerts")[1]["alerts"]]


class TelegramDownTest(TelegramServerCase, LoopAlertCase):
    def setUp(self) -> None:
        super().setUp()
        self.start_clock()
        self.watch(self.server)
        self.bot.report = lambda line: None

    def revoke_token(self) -> None:
        self.api.fail_status = 401
        self.api.fail = {"getUpdates", "sendMessage", "createForumTopic", "editMessageText"}

    def fail_one_round_of_the_loop(self) -> None:
        self.bot.start()
        limit = time.monotonic() + 10
        while self.bot.locked(telegram.get_state, "last_error") is None:
            self.assertLess(time.monotonic(), limit, "the loop recorded no error")
            time.sleep(0.01)
        self.bot.stop(5)

    def test_a_dead_bot_raises_one_alert_that_resolves_when_it_polls_again(self) -> None:
        self.bot.run_once(0)
        self.revoke_token()
        self.now += SECOND
        self.fail_one_round_of_the_loop()
        self.now += 5 * MINUTE - 2 * SECOND
        self.check()
        self.assertEqual(self.open_alerts(), [])
        self.now += SECOND
        self.check(3)
        self.assertEqual(self.open_alerts(), ["telegram_down"])
        self.assertEqual([alert["kind"] for alert in self.notified], ["telegram_down"])
        self.assertIn("HTTP 401", self.notified[0]["message"])

        with self.server.collector_scheduler.lock:
            collectors.register(self.server.connection, self.server.collector_scheduler.jobs, self.now)
        self.assertEqual(self.open_alerts(), ["telegram_down"])
        self.check()
        self.assertEqual(len(self.notified), 1)

        self.api.fail = set()
        self.bot.run_once(0)
        self.check(2)
        self.assertEqual((self.open_alerts(), self.all_alerts()), ([], ["telegram_down"]))

    def test_a_bot_that_never_polled_keeps_its_one_alert_across_a_restart(self) -> None:
        self.check()
        self.now += 5 * MINUTE + SECOND
        self.check(2)
        self.assertEqual(self.open_alerts(), ["telegram_down"])
        self.assertIn(" ever", self.notified[0]["message"])

        connection = self.server.connection
        with mock.patch("boardroom.store.open_store", return_value=connection):
            restarted = build_server(":memory:", 0, self.environ)
        self.addCleanup(restarted.socket.close)
        restarted.collector_scheduler.clock = lambda: self.now
        restarted.collector_scheduler.notify = self.notified.append
        restarted.collector_scheduler.check()
        self.assertEqual((self.open_alerts(), self.all_alerts()), (["telegram_down"], ["telegram_down"]))
        self.assertEqual(len(self.notified), 1)

    def test_an_error_from_before_the_last_poll_is_not_given_as_the_cause(self) -> None:
        self.bot.locked(telegram.set_state, "last_error", f"{asks.utc_now()} TelegramError: old trouble")
        self.now += SECOND
        self.bot.run_once(0)
        self.now += 5 * MINUTE + SECOND
        self.check()
        self.assertEqual(self.open_alerts(), ["telegram_down"])
        self.assertNotIn("old trouble", self.notified[0]["message"])


class SyncDownTest(LoopAlertCase):
    interval = timedelta(seconds=sync.DEFAULT_INTERVAL)

    def setUp(self) -> None:
        self.workbench = FakeWorkbench()
        self.addCleanup(self.workbench.close)
        self.environ = {"WORKBENCH_URL": self.workbench.url, "WORKBENCH_SYNC_TOKEN": TOKEN}
        with mock.patch("tests.test_server.build_server", lambda path, port: build_server(path, port, self.environ)):
            super().setUp()
        self.start_clock()
        self.watch(self.server)

    def sync(self) -> str:
        scheduler = self.server.sync_scheduler
        return sync.sync_once(scheduler.connection, scheduler.source, scheduler.lock)["status"]

    def test_a_failing_sync_raises_one_alert_that_resolves_when_it_succeeds(self) -> None:
        self.assertEqual(self.sync(), "ok")
        self.workbench.feed_status = 401
        self.now += self.interval
        self.assertEqual(self.sync(), "error")
        self.check()
        self.now += self.interval
        self.check()  # the second run is due this second and may still succeed
        self.assertEqual(self.open_alerts(), [])
        self.assertEqual(self.sync(), "error")
        self.now += MINUTE
        self.check(2)
        self.now += self.interval
        self.assertEqual(self.sync(), "error")
        self.check()
        self.assertEqual(self.open_alerts(), ["sync_down"])
        self.assertEqual([alert["kind"] for alert in self.notified], ["sync_down"])
        self.assertIn("HTTP 401", self.notified[0]["message"])

        with self.server.collector_scheduler.lock:
            collectors.register(self.server.connection, self.server.collector_scheduler.jobs, self.now)
        self.assertEqual(self.open_alerts(), ["sync_down"])

        self.workbench.feed_status = 200
        self.assertEqual(self.sync(), "ok")
        self.check(2)
        self.assertEqual((self.open_alerts(), self.all_alerts()), ([], ["sync_down"]))

    def test_a_sync_that_never_succeeded_or_never_finishes_raises_an_alert(self) -> None:
        with mock.patch("boardroom.sync.pull_feed", side_effect=KeyError("tasks")):
            for _ in range(3):
                with self.assertRaises(KeyError):
                    self.sync()
                self.now += self.interval
        self.check(2)
        self.assertEqual(self.open_alerts(), ["sync_down"])
        self.assertIn(" ever", self.notified[0]["message"])
        self.assertIn("did not finish", self.notified[0]["message"])

    def test_the_alert_closes_when_the_sync_is_turned_off(self) -> None:
        self.workbench.feed_status = 401
        self.sync()
        self.now += 2 * self.interval + MINUTE
        self.check()
        self.assertEqual(self.open_alerts(), ["sync_down"])
        with mock.patch("boardroom.store.open_store", return_value=self.server.connection):
            without_workbench = build_server(":memory:", 0, {})
        self.addCleanup(without_workbench.socket.close)
        without_workbench.collector_scheduler.check()
        self.assertEqual(self.open_alerts(), [])
