import json
from pathlib import Path
import tempfile
import unittest

from a2a import Endpoint, IdentityError, current_endpoint
from a2a.config import PairingConfig
from a2a.identity import check_handle, format_envelope


class IdentityConfigTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "config.toml"

    def test_identity(self):
        self.assertIsNone(current_endpoint({}))
        env = {"CODEX_THREAD_ID": "a"}
        self.assertEqual(current_endpoint(env), Endpoint.parse("codex:a"))
        env["ANTIGRAVITY_CONVERSATION_ID"] = "b"
        with self.assertRaises(IdentityError):
            current_endpoint(env)
        del env["CODEX_THREAD_ID"]
        self.assertEqual(str(current_endpoint(env)), "agy:b")

    def test_invalid_endpoint(self):
        for value in ("x:a", "agy:", "codex:a:b", "agy:..", "agy:.", "codex:a/b", "agy:a b", "x"):
            with self.subTest(value=value), self.assertRaises(IdentityError):
                Endpoint.parse(value)

    def test_names(self):
        for name in ("codex", "gemini", "agy", "项目-1"):
            self.assertEqual(check_handle(name), name)
        for name in ("self", "twin", "a:b", "@x", "a/b", "", "a b"):
            with self.assertRaises(IdentityError):
                check_handle(name)

    def test_message(self):
        text = format_envelope("内容", sender=None, name=None, twin=None, recipient="agy:a", to=["agy:a"], cc=[])
        tag, head, body = text.split("\n", 2)
        self.assertEqual((tag, body), ("[a2a]", "\n内容"))
        self.assertEqual(json.loads(head), {"from": None, "to": ["agy:a"]})

    def test_inference(self):
        rules = PairingConfig.load(self.path)
        for agy, codex in rules.models.items():
            self.assertEqual(rules.infer("agy", agy, "medium"), (codex, "medium"))
            self.assertEqual(rules.infer("codex", codex, "persistent"), (agy, "high"))
            self.assertEqual(rules.infer("agy", agy, None), (codex, None))
        with self.assertRaisesRegex(ValueError, "flash.*--model"):
            rules.infer("agy", "flash", None)
        with self.assertRaisesRegex(ValueError, "--effort"):
            rules.infer("agy", "gemini-4-carbon", "unknown")

    def test_config_reload(self):
        self.path.write_text('[models]\n"a.1"="b.1"\n[agy_to_codex]\nhigh="xhigh"')
        self.assertEqual(PairingConfig.load(self.path).infer("agy", "a.1", "high"), ("b.1", "xhigh"))
        self.path.write_text('[models]\na="b"\nc="b"')
        with self.assertRaises(ValueError):
            PairingConfig.load(self.path)
        for bad in ('[models]\na.1="b"', 'foo=4', '[models]\nb=3', '[invalid'):
            self.path.write_text(bad)
            with self.assertRaises(ValueError):
                PairingConfig.load(self.path)
