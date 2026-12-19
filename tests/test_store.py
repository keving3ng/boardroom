import sqlite3
import tempfile
import unittest
from pathlib import Path

from boardroom import store


class DecisionLogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = store.open_store(":memory:")

    def test_created_decisions_are_listed_newest_first(self) -> None:
        store.create_decision(self.db, {"title": "Old", "decision": "Do A", "decided_on": "2026-11-01"})
        new = store.create_decision(
            self.db, {"title": "New", "decision": "Do B", "rationale": "Cheaper", "decided_on": "2026-12-01"}
        )
        self.assertEqual(new["rationale"], "Cheaper")
        self.assertEqual([d["title"] for d in store.list_decisions(self.db)], ["New", "Old"])

    def test_decision_date_defaults_to_today(self) -> None:
        decision = store.create_decision(self.db, {"title": "T", "decision": "D"})
        self.assertRegex(decision["decided_on"], r"^\d{4}-\d{2}-\d{2}$")

    def test_decision_needs_a_title_and_a_valid_date(self) -> None:
        with self.assertRaises(store.InvalidInput):
            store.create_decision(self.db, {"title": " ", "decision": "D"})
        with self.assertRaises(store.InvalidInput):
            store.create_decision(self.db, {"title": "T", "decision": "D", "decided_on": "yesterday"})
        with self.assertRaises(store.InvalidInput):
            store.create_decision(self.db, ["not", "an", "object"])
        self.assertEqual(store.list_decisions(self.db), [])


class OkrTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = store.open_store(":memory:")
        self.okr = store.create_okr(
            self.db,
            {
                "objective": "Ship faster",
                "key_result": "Tickets done per week",
                "unit": "tickets",
                "baseline": 10,
                "target": 25,
                "target_date": "2027-03-31",
            },
        )

    def test_created_okrs_are_listed_with_their_targets(self) -> None:
        listed = store.list_okrs(self.db)
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["target"], 25.0)
        self.assertEqual(listed[0]["baseline"], 10.0)
        self.assertEqual(listed[0]["target_date"], "2027-03-31")

    def test_okr_needs_a_numeric_target(self) -> None:
        for target in (None, "25", True, float("nan")):
            with self.assertRaises(store.InvalidInput):
                store.create_okr(
                    self.db, {"objective": "O", "key_result": "K", "target": target, "target_date": "2027-01-01"}
                )

    def test_time_series_keeps_one_value_per_day(self) -> None:
        okr_id = self.okr["id"]
        store.record_okr_value(self.db, okr_id, {"day": "2026-12-02", "value": 12})
        store.record_okr_value(self.db, okr_id, {"day": "2026-12-01", "value": 11})
        store.record_okr_value(self.db, okr_id, {"day": "2026-12-02", "value": 13.5})
        self.assertEqual(
            store.list_okr_values(self.db, okr_id),
            [{"day": "2026-12-01", "value": 11.0}, {"day": "2026-12-02", "value": 13.5}],
        )

    def test_time_series_rejects_unknown_okr_and_bad_days(self) -> None:
        with self.assertRaises(store.UnknownOkr):
            store.record_okr_value(self.db, 999, {"day": "2026-12-01", "value": 1})
        with self.assertRaises(store.UnknownOkr):
            store.list_okr_values(self.db, 999)
        with self.assertRaises(store.InvalidInput):
            store.record_okr_value(self.db, self.okr["id"], {"day": "2026-12-01T10:00:00", "value": 1})
        with self.assertRaises(store.InvalidInput):
            store.record_okr_value(self.db, self.okr["id"], {"day": "2026-12-01", "value": "1"})


class SchemaUpgradeTest(unittest.TestCase):
    def test_a_version_one_database_is_upgraded_and_ready(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "boardroom.db")
            old = sqlite3.connect(path)
            old.executescript(
                "CREATE TABLE schema_info (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
                "INSERT INTO schema_info VALUES ('version', '1');"
            )
            old.close()
            upgraded = store.open_store(path)
            self.assertTrue(store.database_is_ready(upgraded))
            store.create_decision(upgraded, {"title": "T", "decision": "D"})
            upgraded.close()


if __name__ == "__main__":
    unittest.main()
