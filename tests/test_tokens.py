import contextlib
import io
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from boardroom import store, tokens


class TokenStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = store.open_store(":memory:")

    def test_minted_token_authenticates_its_participant_and_only_a_hash_is_stored(self) -> None:
        minted = tokens.mint(self.db, "chief-of-staff", [tokens.WRITE, tokens.WRITE])
        self.assertTrue(minted["token"].startswith(tokens.TOKEN_PREFIX))
        self.assertEqual(minted["capabilities"], [tokens.WRITE])
        caller = tokens.authenticate(self.db, minted["token"])
        self.assertEqual((caller["participant"], caller["capabilities"]), ("chief-of-staff", [tokens.WRITE]))
        stored = [row[0] for row in self.db.execute("SELECT token_hash FROM tokens")]
        self.assertNotIn(minted["token"], stored)

    def test_participant_is_shared_by_its_tokens(self) -> None:
        tokens.mint(self.db, "bullpen", [tokens.APPROVE])
        tokens.mint(self.db, "bullpen", [tokens.WRITE])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM participants").fetchone()[0], 1)
        self.assertEqual([row["participant"] for row in tokens.list_tokens(self.db)], ["bullpen", "bullpen"])

    def test_unknown_capability_or_bad_name_is_rejected(self) -> None:
        for name, caps in (("cos", ["workbench_write"]), ("cos", []), ("", [tokens.WRITE]), ("a b", [tokens.WRITE])):
            with self.subTest(name=name, caps=caps), self.assertRaises(store.InvalidInput):
                tokens.mint(self.db, name, caps)

    def test_revoke_is_final_and_unknown_ids_are_reported(self) -> None:
        minted = tokens.mint(self.db, "cos", [tokens.WRITE])
        tokens.revoke(self.db, minted["id"])
        tokens.revoke(self.db, minted["id"])
        self.assertIsNone(tokens.authenticate(self.db, minted["token"]))
        self.assertIsNotNone(tokens.list_tokens(self.db)[0]["revoked_at"])
        with self.assertRaises(tokens.UnknownToken):
            tokens.revoke(self.db, 999)


class SchemaUpgradeTest(unittest.TestCase):
    def test_a_version_2_database_gains_attribution_columns_and_keeps_its_rows(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "old.db")
            old = sqlite3.connect(path)
            old.executescript(
                "CREATE TABLE decisions (id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT NOT NULL, "
                "decision TEXT NOT NULL, rationale TEXT NOT NULL DEFAULT '', decided_on TEXT NOT NULL, "
                "created_at TEXT NOT NULL);"
                "INSERT INTO decisions (title, decision, decided_on, created_at) VALUES ('Old', 'D', '2026-12-01', 'x');"
            )
            old.commit()
            old.close()
            db = store.open_store(path)
            self.assertTrue(store.database_is_ready(db))
            self.assertEqual(store.list_decisions(db)[0]["created_by"], "")
            store.open_store(path).close()
            db.close()


class TokenCliTest(unittest.TestCase):
    def run_cli(self, path: str, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with mock.patch.dict(os.environ, {store.DATABASE_ENV: path}), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()):
            code = tokens.main(list(args))
        return code, out.getvalue()

    def test_mint_prints_the_token_once_list_never_shows_it_and_revoke_ends_it(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "b.db")
            code, printed = self.run_cli(path, "mint", "chief-of-staff", tokens.WRITE)
            token = printed.strip()
            self.assertEqual(code, 0)
            code, listing = self.run_cli(path, "list")
            self.assertNotIn(token, listing)
            self.assertIn("chief-of-staff", listing)
            self.assertEqual(self.run_cli(path, "revoke", "1")[0], 0)
            self.assertEqual(self.run_cli(path, "revoke", "2")[0], 1)
            db = store.open_store(path)
            self.assertIsNone(tokens.authenticate(db, token))
            db.close()


if __name__ == "__main__":
    unittest.main()
