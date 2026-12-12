import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from a2a.registry import Registry

A, B, C, D = "agy:a", "codex:b", "agy:c", "codex:d"


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "state.json"
        self.r = Registry(self.path)
        self.r.set_name("x", A)
        self.r.set_name("y", B)
        self.r.set_group("team", ["x", "y", "x"])
        self.r.bind(A, B)

    def test_restart_atomic_snapshot(self):
        self.r.save()
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(Registry(self.path).dump(), self.r.dump())
        draft = self.r.draft()
        draft.forget(A)
        with patch("a2a.registry.os.replace", side_effect=OSError("磁盘异常")), self.assertRaises(OSError):
            draft.save()
        self.assertEqual(Registry(self.path).dump(), self.r.dump())
        self.assertEqual(self.r.groups["team"], ("x", "y"))
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    def test_claim_rename_merge_groups(self):
        self.r.set_group("role", ["y"])
        self.r.set_name("z", A)
        self.r.set_name("z", A)
        self.assertEqual(self.r.groups["team"], ("z", "y"))
        with self.assertRaises(ValueError):
            self.r.set_name("y", A)
        self.assertEqual(self.r.set_name("y", A, True)["displaced"], B)
        self.assertEqual(self.r.groups, {"team": ("y",), "role": ("y",)})
        self.assertIsNone(self.r.name_of(B))
        self.assertEqual(self.r.twins[B], A)
        self.r.remove_name(A)
        self.assertFalse(self.r.groups)

    def test_twin_replace(self):
        self.r.bind(B, A)
        self.r.bind(C, D)
        with self.assertRaises(ValueError):
            self.r.bind(A, C)
        self.assertEqual(len(self.r.bind(A, C, True)["removed"]), 2)
        self.assertEqual(self.r.twins, {A: C, C: A})
        self.r.forget(A)
        self.assertFalse(self.r.twins)
        self.assertEqual(self.r.resolve("@team"), [B])

    def test_selectors(self):
        self.assertEqual(self.r.expand(["twin", "@team", "self", D], A), [B, A, D])
        self.assertEqual(self.r.one("x", None), A)
        for key in ("self", "twin", "unknown", "@team"):
            with self.assertRaises(ValueError):
                self.r.one(key, None)
        for members in ([], ["unknown"], ["@team"], "x"):
            with self.assertRaises(ValueError):
                self.r.set_group("new", members)

    def test_strict_load(self):
        for changes in ({"version": True}, {"names": {"x": A, "y": A}}, {"extra": 1},
                        {"groups": {"a": []}}, {"groups": {"a": ["x", "x"]}},
                        {"groups": {"a": ["z"]}}, {"twins": [[A, B], [B, A]]},
                        {"twins": [[A, A]]}, {"twins": [[A, B], [C, B]]}, {"twins": [[A]]}):
            self.path.write_text(json.dumps({**self.r.dump(), **changes}))
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                Registry(self.path)
        self.path.write_text('{"version":1,"version":1,"names":{},"groups":{},"twins":[]}')
        with self.assertRaisesRegex(ValueError, "重复"):
            Registry(self.path)
