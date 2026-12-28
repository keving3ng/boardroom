import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from boardroom import store, tokens
from tests.test_server import ServerCase


class ModelSettingsTest(ServerCase):
    def setUp(self) -> None:
        super().setUp()
        self.owner = tokens.mint(self.server.connection, "kevin", [tokens.MODELS])["token"]
        self.agent = tokens.mint(self.server.connection, "bullpen", [tokens.WRITE, tokens.APPROVE])["token"]

    def change(self, body: dict[str, object], token: str, path: str = "/model-settings") -> tuple[int, dict]:
        return self.request(path, json.dumps(body).encode("utf-8"), token)

    def test_anyone_reads_but_agent_tokens_cannot_change(self) -> None:
        body = {"role": "leon", "model": "haiku", "base_revision": 0}
        self.assertEqual(self.request("/model-settings")[1]["models"]["leon"], "opus")
        self.assertEqual(self.change(body, "")[0], 401)
        self.assertEqual(self.change(body, self.agent)[0], 403)
        self.assertEqual(self.change({"base_revision": 0}, self.agent, "/model-settings/undo")[0], 403)
        self.assertEqual(self.get("/model-settings")[1]["revision"], 0)

    def test_the_key_matching_the_shipped_fingerprint_is_the_owner(self) -> None:
        key = "br_made-up-owner-key"
        with tempfile.TemporaryDirectory() as directory:
            fingerprint = Path(directory) / "owner_key.sha256"
            fingerprint.write_text(hashlib.sha256(key.encode()).hexdigest() + "\n")
            with mock.patch.object(tokens, "OWNER_KEY_FILE", fingerprint):
                body = {"role": "leon", "model": "haiku", "base_revision": 0}
                self.assertEqual(self.change(body, key)[0], 200)
                self.assertEqual(self.change(body, "br_another-key")[0], 401)

    def test_only_the_owner_can_be_given_the_capability(self) -> None:
        with self.assertRaises(store.InvalidInput):
            tokens.mint(self.server.connection, "bullpen", [tokens.MODELS])

    def test_change_is_recorded_and_undone_as_a_new_revision(self) -> None:
        status, changed = self.change({"role": "leon", "model": "sonnet", "base_revision": 0}, self.owner)
        self.assertEqual((status, changed["models"]["leon"], changed["revision"]), (200, "sonnet", 1))
        status, undone = self.change({"base_revision": 1}, self.owner, "/model-settings/undo")
        self.assertEqual((status, undone["models"]["leon"], undone["revision"]), (200, "opus", 2))
        self.assertEqual([(row["role"], row["changed_by"]) for row in undone["history"]],
                         [("undo", "kevin"), ("leon", "kevin")])

    def test_refused_changes_alter_nothing(self) -> None:
        cases = [
            ({"role": "nobody", "model": "opus", "base_revision": 0}, 400),
            ({"role": "leon", "model": "fable", "base_revision": 0}, 400),
            ({"role": "chatgpt_implementer", "model": "opus", "base_revision": 0}, 400),
            ({"role": "leon", "model": "sonnet"}, 400),
            ({"role": "leon", "model": "sonnet", "base_revision": 7}, 409),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                self.assertEqual(self.change(body, self.owner)[0], expected)
        self.assertEqual(self.change({"base_revision": 0}, self.owner, "/model-settings/undo")[0], 409)
        self.assertEqual(self.get("/model-settings")[1]["revision"], 0)


if __name__ == "__main__":
    unittest.main()
