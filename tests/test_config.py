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
        ):
            with self.assertRaises(ConfigError, msg=bad):
                loads(bad)


if __name__ == "__main__":
    unittest.main()
