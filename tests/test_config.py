"""The TOML reader and the config checks."""

import os
import unittest

import helpers  # noqa: F401  (sets sys.path)

from relay import tomlite
from relay.config import ConfigError, loads

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class TomlLite(unittest.TestCase):
    def test_values(self):
        d = tomlite.loads(
            """
# comment
title = "a \\"quoted\\" \\u00e9 string"   # trailing comment
lit = 'C:\\path'
n = -42
big = 1_000
f = 3.5
e = 1e3
yes = true
no = false
arr = [1, 2,
  3, # inside
]
strs = ["a", 'b']
inline = { x = 1, y = "z" }

[a.b]
c = 1

[[m]]
name = "x"
[[m]]
name = "y"
deps = []
"""
        )
        self.assertEqual(d["title"], 'a "quoted" \u00e9 string')
        self.assertEqual(d["lit"], "C:\\path")
        self.assertEqual((d["n"], d["big"], d["f"], d["e"]), (-42, 1000, 3.5, 1000.0))
        self.assertEqual((d["yes"], d["no"]), (True, False))
        self.assertEqual(d["arr"], [1, 2, 3])
        self.assertEqual(d["strs"], ["a", "b"])
        self.assertEqual(d["inline"], {"x": 1, "y": "z"})
        self.assertEqual(d["a"], {"b": {"c": 1}})
        self.assertEqual(d["m"], [{"name": "x"}, {"name": "y", "deps": []}])

    def test_errors(self):
        for bad in ('x = "open', "x = 1\nx = 2", "x = nope", "x = 1 2", "[t]\n[[t]]", 'x = """a"""'):
            with self.assertRaises(tomlite.TomlError, msg=bad):
                tomlite.loads(bad)

    def test_example_config_reads_the_same_as_tomllib(self):
        path = os.path.join(ROOT, "relay.example.toml")
        with open(path, encoding="utf-8") as f:
            text = f.read()
        mine = tomlite.loads(text)
        try:
            import tomllib
        except ImportError:
            self.skipTest("tomllib needs Python 3.11")
        self.assertEqual(mine, tomllib.loads(text))


class ConfigChecks(unittest.TestCase):
    def test_example_config_loads(self):
        with open(os.path.join(ROOT, "relay.example.toml"), encoding="utf-8") as f:
            cfg = loads(f.read())
        self.assertEqual(cfg.names, ["rack1", "vps1", "rack2", "rack-laptop", "ms1"])
        self.assertEqual(cfg.related("vps1"), ["ms1", "rack1"])
        self.assertEqual(cfg.related("ms1"), ["rack-laptop", "rack1", "rack2", "vps1"])
        self.assertEqual(cfg.related("rack2"), ["ms1"])
        # Who depends on a machine (A2-11): the other direction of depends_on only.
        self.assertEqual(cfg.dependents("ms1"), ["rack-laptop", "rack1", "rack2", "vps1"])
        self.assertEqual(cfg.dependents("vps1"), ["rack1"])
        self.assertEqual(cfg.dependents("rack2"), [])
        # The real day: ms1's slot waits for its approved projection, and the guard is 45 minutes.
        self.assertEqual(cfg.rules.pin_starts, ["ms1"])
        self.assertEqual(cfg.rules.job_guard_minutes, 45)

    def test_rules_defaults(self):
        cfg = loads('[[machine]]\nname = "a"\nchecked_by = "b"\n[[machine]]\nname = "b"\nchecked_by = "a"\n')
        self.assertEqual((cfg.rules.pin_starts, cfg.rules.job_guard_minutes), ([], 30))
        self.assertEqual(cfg.dependents("a"), [])

    def test_bad_configs(self):
        base = '[[machine]]\nname = "a"\nchecked_by = "b"\n[[machine]]\nname = "b"\nchecked_by = "a"\n'
        loads(base)
        for bad in (
            "",
            base + '[[machine]]\nname = "a"\nchecked_by = "b"\n',
            base.replace('checked_by = "b"', 'checked_by = "zz"'),
            base.replace('checked_by = "b"', 'checked_by = "a"'),
            base + "[rules]\nmax_rounds = 0\n",
            base + "[rules]\nsurprise = 1\n",
            base + '[console]\nreasoning = "loud"\n',
            base + "[other]\n",
            base.replace('name = "a"', 'name = "all"'),
            base.replace('checked_by = "a"\n', 'checked_by = "a"\ndepends_on = ["b"]\n'),
            base + '[rules]\npin_starts = ["zz"]\n',
            base + '[rules]\npin_starts = ["a", "a"]\n',
        ):
            with self.assertRaises(ConfigError, msg=bad):
                loads(bad)


class M6SweepKeys(unittest.TestCase):
    """m6 sweep: T5 [[machine]] hostname (safety#3) and T6 rules.check_retries / check_retry_s (realday#3)."""

    base = '[[machine]]\nname = "a"\nchecked_by = "b"\n[[machine]]\nname = "b"\nchecked_by = "a"\n'

    def test_defaults(self):
        cfg = loads(self.base)
        self.assertEqual((cfg.rules.check_retries, cfg.rules.check_retry_s), (2, 30))
        self.assertEqual([m.hostname for m in cfg.machines], [None, None])

    def test_values_and_bounds(self):
        ok = loads(self.base.replace('checked_by = "b"\n', 'checked_by = "b"\nhostname = "rack2"\n', 1)
                   + "[rules]\ncheck_retries = 0\ncheck_retry_s = 300\n")
        self.assertEqual((ok.machine("a").hostname, ok.rules.check_retries, ok.rules.check_retry_s), ("rack2", 0, 300))
        self.assertEqual(loads(self.base + "[rules]\ncheck_retries = 5\ncheck_retry_s = 5\n").rules.check_retries, 5)
        for bad in ("check_retries = 6", "check_retries = -1", "check_retries = true", "check_retries = 1.5",
                    "check_retry_s = 4", "check_retry_s = 301", 'check_retry_s = "30"'):
            with self.assertRaises(ConfigError, msg=bad):
                loads(self.base + "[rules]\n" + bad + "\n")
        for bad in ('hostname = ""', 'hostname = "two words"', "hostname = 3"):
            with self.assertRaises(ConfigError, msg=bad):
                loads(self.base.replace('checked_by = "b"\n', f'checked_by = "b"\n{bad}\n', 1))

    def test_the_example_documents_them(self):
        with open(os.path.join(ROOT, "relay.example.toml"), encoding="utf-8") as f:
            text = f.read()
        cfg = loads(text)
        self.assertEqual((cfg.rules.check_retries, cfg.rules.check_retry_s), (2, 30))
        # hostname is left for the person to fill in, documented once per machine
        self.assertEqual([m.hostname for m in cfg.machines], [None] * 5)
        self.assertEqual(text.count('# hostname = "..."'), 5)
        self.assertIn("refuses with exit 4 on any other", text)


if __name__ == "__main__":
    unittest.main()
