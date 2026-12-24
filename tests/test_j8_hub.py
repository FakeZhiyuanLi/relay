"""The hub on j8 (hubs/j8/) against relay's own hub: the same simulated days, message for message."""

import contextlib
import http.client
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from functools import partial
from unittest import mock

from relay import practice_j8
from relay.channel import Channel
from relay.config import loads
from relay.hub import Tokens
from relay.practice import PracticeHub
from relay.practice_j8 import PROGRAM, J8Channel
from relay.scripted import ScriptedModel
from relay.simrun import SCENARIOS, run_sim, scenario_config_text
from relay.store import Store

ORIGIN = "http://acde.local"
TOKENS = {"agents": {}, "person": "p" * 24, "console": "c" * 24, "app": "a" * 24}
# Every kind of day: a clean one, faults, restarts of the hub's machine, moving services, the placement scenarios.
DAYS = tuple(sorted(SCENARIOS))
PART, PARTS = (int(x) for x in os.environ.get("RELAY_J8_PART", "0/1").split("/"))  # to run them side by side


@unittest.skipUnless(os.path.exists(PROGRAM), "the hub on j8 is not built (hubs/j8/README.md)")
class SameDayTest(unittest.TestCase):
    maxDiff = 2000

    def day(self, scenario, on_j8):
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(os.path.join(tmp, "log.sqlite3"))
            channels = []

            def make(cfg, store, run, clock, config_text):
                tokens = os.path.join(tmp, "tokens.json")
                with open(tokens, "w", encoding="utf-8") as f:
                    json.dump(TOKENS, f)
                channels.append(J8Channel(PROGRAM, ["127.0.0.1", 0], tokens, None, cfg, store, run, clock, config_text))
                return channels[0]

            try:
                kw = {"make_channel": make} if on_j8 else {}
                result = run_sim(scenario, partial(self.model, scenario), store=store, run="same", **kw).to_dict()
                result.pop("wall_seconds")
                logs = {t: [list(r) for r in store._db.execute(f"SELECT * FROM {t} ORDER BY id")]
                        for t in ("messages", "actions", "rejects")}
                return result, logs
            finally:
                for ch in channels:
                    ch.shutdown()
                store.close()

    @staticmethod
    def model(scenario, _machine):
        return ScriptedModel(scenario)

    def test_the_same_days(self):
        for scenario in DAYS[PART::PARTS]:
            with self.subTest(scenario):
                python, plogs = self.day(scenario, False)
                j8, jlogs = self.day(scenario, True)
                self.assertEqual(python, j8)
                for table, rows in plogs.items():
                    self.assertEqual([self.readable(r) for r in rows], [self.readable(r) for r in jlogs[table]], table)

    @staticmethod
    def readable(row):
        """A row with its JSON columns parsed: Python writes 5.0 where JavaScript writes 5."""
        out = []
        for v in row:
            with contextlib.suppress(ValueError, TypeError):
                v = json.loads(v) if isinstance(v, str) and v[:1] in "[{" else v
            out.append(v)
        return out


def deep(n):
    return "[" * n + "]" * n


def note(data="{}", **more):
    return ("POST", "/messages", "rack1", '{"type": "note", "to": ["all"], "data": %s, "body": %s}' % (data, more.get("body", '"x"')))


# (method, target, who, body): odd ones on purpose; each must get the same answer from both hubs, and none may end the hub.
REQUESTS = [
    note(), note('{"x": 1e999}'), note('{"x": [NaN, Infinity, -Infinity]}'), note('{"x": 0.00001}'), note('{"x": nan}'), note('{"x": -NaN}'),
    note('{"x": 1Infinity}'), note('{"x": "NaN Infinity \\" NaN"}'), note('{"x": "C:\\\\u007f \\u007f \x7f"}'), note(body='"\\ud800"'),
    note('{"x": "\\ud83d\\ude00"}'), note(body='"\\\\ud800"'), note('{NaN: 1}'), note(deep(900)), note('{"x": %s}' % deep(7)), note('{"x": %s}' % deep(8)),
    ("POST", "/messages", "rack1", deep(300)), ("POST", "/messages", "rack1", deep(500)), ("POST", "/messages", "rack1", ""),
    ("POST", "/messages", "rack1", None), ("POST", "/messages", "rack1", "{"), ("POST", "/messages", "rack1", b'"\xff"'),
    ("POST", "/messages", "rack1", '"%s"' % ("x" * 70_000)), ("POST", "/messages", None, '"%s"' % ("x" * 70_000)), ("POST", "/messages", None, b"\xff"),
    ("POST", "/messages", "console", "{}"), ("POST", "/messages", "app", "{}"), ("POST", "/nothing", "rack1", "{}"), ("POST", "/nothing", "app", "{}"),
    ("POST", "/messages", "rack1", '{"type": "help", "to": ["person"], "body": "?", "data": {"reason": "other", "guests": [0.00001, 1.5, {"a": true}]}}'),
    ("POST", "/messages", "rack1", '{"type": "note", "__proto__": 1}'),
    ("POST", "/actions", "rack1", '{"action": "x", "v": [NaN, 1e999]}'), ("POST", "/actions", "rack1", '{"action": "x", "v": %s}' % deep(400)),
    ("POST", "/actions", "rack1", "[]"), ("POST", "/actions", "rack1", '{"action": 1}'), ("POST", "/actions", "person", '{"action": "x"}'),
    ("POST", "/answer", "app", '{"run": "same", "help": 1, "body": "\\u001c\\u0085"}'), ("POST", "/answer", "app", '{"run": "same", "help": 1, "body": "\\ufeff"}'),
    ("POST", "/answer", "app", '{"run": "same", "help": 1, "body": "ok", "extra": 1}'), ("POST", "/answer", "app", '{"run": "other", "help": 1, "body": "ok"}'),
    ("POST", "/answer", "rack1", '{"run": "same", "help": 1, "body": "ok"}'), ("POST", "/approve", "app", '{"run": "same", "version": 7}'),
    ("POST", "/approve", "app", "{}"), ("POST", "/approve", "console", "{}"), ("POST", "/approve", "person", '{"version": "1"}'),
    *[("GET", f"/messages?{q}", "person", None) for q in (
        "", "after=2", "after=%32", "after=%2B2", "after=+2", "%61fter=2", "after=2&after=3", "after=&after=2", "after=1=2", "after=2?x", "after=2#f", "after=x",
        "after=-1", "after=1_0", "after=%zz", "after=%ff", "after=%D9%A2", "wait=x", "after=2;wait=1", "after")],
    ("GET", "/messages?after=999&wait=0_0.1e0", "rack1", None), ("GET", "/messages?after=999&wait=0x1", "rack1", None), ("GET", "/state", "person", None),
    ("GET", "/state", "app", None), ("GET", "/state#x", "rack1", None), ("GET", "/actions", "person", None), ("GET", "/actions", "rack1", None),
    ("GET", "/actions", "app", None), ("GET", "/state", None, None), ("GET", "/nothing", "person", None), ("GET", "/healthz", None, None),
    ("OPTIONS", "/answer", None, None),
]


@unittest.skipUnless(os.path.exists(PROGRAM), "the hub on j8 is not built (hubs/j8/README.md)")
class SameAnswersTest(unittest.TestCase):
    """The same requests over HTTP to both hubs."""

    maxDiff = 2000

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = loads(scenario_config_text("clean"))
        self.tokens = {**TOKENS, "agents": {n: n.ljust(24, "-") for n in self.cfg.names}}
        self.path = os.path.join(self.tmp.name, "tokens.json")
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.tokens, f)
        os.chmod(self.path, 0o600)

    def j8(self, name="j8", clock=lambda: 1_800_000_000.25):
        store = Store(os.path.join(self.tmp.name, f"{name}.sqlite3"))
        self.addCleanup(store.close)
        channel = J8Channel(PROGRAM, ["127.0.0.1", 0], self.path, ORIGIN, self.cfg, store, "same", clock, "text")
        self.addCleanup(channel.shutdown)
        return channel

    def ask(self, port, method, target, who, body, origin=ORIGIN):
        token = {**self.tokens["agents"], **self.tokens}.get(who)
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        try:
            connection.putrequest(method, target)
            if token:
                connection.putheader("Authorization", f"Bearer {token}")
            connection.putheader("Origin", origin)
            data = body.encode("utf-8") if isinstance(body, str) else body
            if data is not None:
                connection.putheader("Content-Length", str(len(data)))
            connection.endheaders(data)
            answer = connection.getresponse()
            text = answer.read().decode("utf-8")
            with contextlib.suppress(ValueError):
                text = json.dumps(json.loads(text), sort_keys=True)  # NaN is not equal to itself, but its text is
            return answer.status, answer.getheader("Access-Control-Allow-Origin"), text
        finally:
            connection.close()

    def test_odd_requests_get_the_same_answers(self):
        store = Store(os.path.join(self.tmp.name, "python.sqlite3"))
        self.addCleanup(store.close)
        python = PracticeHub(self.cfg, Channel(self.cfg, store, "same", clock=lambda: 1_800_000_000.25, config_text="text"),
                             Tokens.load(self.path), facts=lambda m: {})
        python.page_origin = ORIGIN
        self.addCleanup(python.shutdown)
        _, port = python.serve("127.0.0.1", 0)
        j8 = self.j8()
        for request in REQUESTS:
            for origin in (ORIGIN, "http://elsewhere"):
                with self.subTest(str(request)[:200], origin=origin):
                    self.assertEqual(self.ask(port, *request, origin=origin), self.ask(j8.hub.port, *request, origin=origin))
        tables = [[list(r) for r in s._db.execute("SELECT sender, error, excerpt FROM rejects ORDER BY id")] for s in (store, j8.store)]
        self.assertEqual(*tables)

    def test_a_pause_does_not_lose_the_hub(self):
        with mock.patch.object(practice_j8, "IDLE_S", 0.0):  # as after a long pause: the connection may be gone
            j8 = self.j8()
            first = j8.hub._http.sock
            self.assertEqual(j8.state()["run"], "same")
            self.assertIsNot(first, j8.hub._http.sock)
            self.assertEqual(j8.last_id, 0)

    def test_a_hub_that_ended_is_noticed(self):
        j8 = self.j8()
        j8.hub.check()
        j8.hub._process.kill()
        j8.hub._process.wait()
        with self.assertRaises(OSError):
            j8.hub.check()

    def test_a_program_that_cannot_start(self):
        one = self.j8("one")
        with self.assertRaisesRegex(OSError, "did not start"), contextlib.redirect_stderr(io.StringIO()):
            J8Channel(PROGRAM, ["127.0.0.1", one.hub.port], self.path, None, self.cfg, one.store, "same", lambda: 1.8e9, "text")

    def test_ctrl_c_ends_the_day_cleanly(self):
        directory = os.path.join(self.tmp.name, "day")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        day = subprocess.Popen([sys.executable, "-u", "-m", "relay", "practice", "--listen", "127.0.0.1:0", "--dir", directory, "--pace", "0", "--j8-hub"],
                               cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, start_new_session=True)
        with day:
            said = []
            for line in day.stdout:
                said.append(line)
                if "waiting for you to approve" in line:
                    time.sleep(0.2)
                    os.killpg(day.pid, 2)  # what the terminal does on Ctrl-C: SIGINT for the whole group
            self.assertEqual(day.wait(10), 0, "".join(said))


if __name__ == "__main__":
    unittest.main()
