"""A real day's hub on j8 (relay/hub_j8.py, hubs/j8/): the Python hub's own tests over HTTP, whole days in which agents move a real
service, and what only this hub can do wrong."""

import importlib.util
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

import helpers  # noqa: F401  (sets sys.path)
import test_hub
import test_real_moves
from helpers import ORDER, config
from test_hub import AGENT_TOKENS, CONSOLE_TOKEN, DAY_0705, PERSON_TOKEN

from relay import hub_helper
from relay.channel import Channel, ConfigMismatch
from relay.client import HubClient, HubError
from relay.config import loads
from relay.console import CONSOLE_HTML, CONSOLE_JS
from relay.hub_j8 import J8Hub
from relay.practice_j8 import PROGRAM
from relay.store import Store

HERE = os.path.dirname(os.path.abspath(__file__))
BUILT = unittest.skipUnless(os.path.exists(PROGRAM), "the hub on j8 is not built (hubs/j8/README.md)")
APP_TOKEN = "token-for-the-app-012345"


class Bridge:
    """A helper whose answers come from this process: `answer(question)`."""

    def __init__(self, answer):
        self.answer = answer
        self.server = socket.create_server(("127.0.0.1", 0))
        self.command = [sys.executable, os.path.abspath(__file__), "--bridge", str(self.server.getsockname()[1])]
        self.lock = threading.Lock()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        with conn, conn.makefile("r", encoding="utf-8") as lines:
            for line in lines:
                threading.Thread(target=self._work, args=(conn, *line.split(" ", 1)), daemon=True).start()

    def _work(self, conn, number, text):
        out = f"{number} {json.dumps(self.answer(json.loads(text)))}\n".encode()
        with self.lock:
            try:
                conn.sendall(out)
            except OSError:
                pass  # the hub has ended


def claude_config(cfg):
    m = cfg.model
    m.provider, m.budget_usd, m.max_tokens, m.timeout_s = "anthropic", 5.0, 8000, 30
    return cfg


class Shim(J8Hub):
    """What the Python hub's tests read of the hub besides HTTP."""

    def priority(self, agent):
        st = HubClient(self.url, PERSON_TOKEN, timeout=5).state()
        return 0 if st["phases"][agent] in ("down", "awaiting_check", "failed") or any(r["checker"] == agent for r in st["check_requests"]) else 1


class OnJ8:
    """Mixed into the Python hub's test cases: the same tests, the hub on j8."""

    reasoning = "summary"

    def start(self):
        claude_config(self.cfg)
        self.cfg.console.reasoning = self.reasoning
        self.store = Store(self.db)
        self.channel = None
        bridge = Bridge(self.helper)
        self.addCleanup(bridge.server.close)
        self.hub = Shim(self.cfg, self.store, "http-test", {"agents": AGENT_TOKENS, "person": PERSON_TOKEN, "console": CONSOLE_TOKEN, "app": APP_TOKEN}, "",
                        helper=bridge.command)
        self.hub.start["clock_offset"] = DAY_0705 - self.t0
        host, port = self.hub.serve("127.0.0.1", 0)
        self.url = self.hub.url = f"http://{host}:{port}"
        self.agents = {m: HubClient(self.url, t, timeout=10) for m, t in AGENT_TOKENS.items()}
        self.person = HubClient(self.url, PERSON_TOKEN, timeout=10)
        self.console = HubClient(self.url, CONSOLE_TOKEN, timeout=10)

    def helper(self, q):
        if q.get("op") == "facts":
            self.facts_calls.append(q["machine"])
            return {"facts": {"available": True, "name": q["machine"]}}
        if q.get("op") == "report":
            return {"page": "<!doctype html><title>Ü</title>"}
        _, raw = self.model("", json.dumps({"messages": q["messages"], "model": "test-model"}), {}, 0)
        return {"data": json.loads(raw), "cost": 0.5, "record": {"cost_usd": 0.5, "model": "test-model"}}


def on_j8(case):
    return BUILT(type(case.__name__ + "OnJ8", (OnJ8, case), {"__module__": __name__, "__qualname__": case.__name__ + "OnJ8"}))


for _case in (test_hub.Auth, test_hub.Visibility, test_hub.LongPoll, test_hub.PatchDayOverHttp, test_hub.ModelQueueOverHttp, test_hub.ConcurrencyLimit,
              test_hub.Facts, test_hub.Events, test_hub.AllowReboot, test_hub.DownSpans):
    globals()[_case.__name__ + "OnJ8"] = on_j8(_case)
del _case
VisibilityOnJ8.reasoning = "full"  # noqa: F821  (that test turns it on in the running hub; here it is fixed at the start)


@BUILT
class WholeDayOnJ8(test_real_moves.WholeDay):
    """Real agent programs, a real router and real services; the hub on j8."""

    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, test_real_moves, "Hub", test_real_moves.Hub)
        test_real_moves.Hub = self.make

    def make(self, cfg, channel, _tokens, facts=None, transport=None):
        store = Store(os.path.join(self.tmp.name, "j8.sqlite3"))
        self.addCleanup(store.close)
        raw = {"agents": {n: f"test-token-of-{n}" for n in cfg.names}, **{w: f"test-token-of-{w}" for w in ("person", "console", "app")}}
        bridge = Bridge(lambda q: {"facts": {}})
        self.addCleanup(bridge.server.close)
        hub = J8Hub(claude_config(cfg), store, "day", raw, "", helper=bridge.command)
        hub.channel = type("C", (), {"store": store})
        return hub


@BUILT
class NeverDownWithUsersOnJ8(WholeDayOnJ8, test_real_moves.NeverDownWithUsers):
    test_the_service_leaves_before_its_home_goes_down_and_comes_back = \
        test_real_moves.NeverDownWithUsers.test_the_service_leaves_before_its_home_goes_down_and_comes_back


class Live(OnJ8, test_hub.HubCase):
    concurrency = 1

    def get(self, path, token=CONSOLE_TOKEN, method="GET", redirect=True):
        req = urllib.request.Request(self.url + path, method=method, headers={"Authorization": "Bearer " + token} if token else {})
        opener = urllib.request.build_opener(*([] if redirect else [type("N", (urllib.request.HTTPRedirectHandler,), {"redirect_request": lambda *a: None})]))
        try:
            r = opener.open(req, timeout=10)
        except urllib.error.HTTPError as e:
            r = e
        with r:
            return r.status, r.headers, r.read().decode()


@BUILT
class LiveTests(Live):
    def test_the_pages_and_who_may_read_what(self):
        status, headers, body = self.get("/", None, redirect=False)
        self.assertEqual((status, headers["Location"]), (302, "/console"))
        self.assertEqual(self.get("/console", None)[2], CONSOLE_HTML)
        status, headers, body = self.get("/console.js", None)
        self.assertEqual(body, CONSOLE_JS)
        self.assertIn("default-src", headers["Content-Security-Policy"])
        self.assertEqual(self.get("/report")[2], "<!doctype html><title>Ü</title>")
        agent = AGENT_TOKENS["rack2"]
        for path, token, want in (("/report", agent, 403), ("/events", agent, 403), ("/report", None, 401), ("/facts/rack2", APP_TOKEN, 403), ("/events", APP_TOKEN, 403),
                                  ("/facts/rack2", CONSOLE_TOKEN, 200), ("/facts/x", agent, 404), ("/nothing", agent, 404), ("/state", APP_TOKEN, 200)):
            self.assertEqual(self.get(path, token)[0], want, (path, want))

    def test_only_the_program_that_started_it_closes_it(self):
        driver = self.hub.process._driver
        for path in ("/state", "/events", "/facts/rack2", "/report"):
            self.assertEqual(self.get(path, driver)[0], 403)
        with self.assertRaises(HubError) as e:
            HubClient(self.url, PERSON_TOKEN, timeout=5)._request("POST", "/practice", {"op": "close"})
        self.assertEqual(e.exception.status, 404)
        with self.assertRaises(HubError) as e:  # it cannot act for anybody
            HubClient(self.url, driver, timeout=5)._request("POST", "/practice", {"op": "post", "who": "person", "raw": {"type": "stop"}, "now": 0})
        self.assertEqual(e.exception.status, 500)
        self.assertEqual(self.store.messages("http-test"), [])
        HubClient(self.url, driver, timeout=5)._request("POST", "/practice", {"op": "close"})
        with self.assertRaises(HubError) as e:
            self.agents["rack2"].send("survey", body="late")
        self.assertEqual(e.exception.status, 503)

    def test_streams_get_what_their_reader_may_see_and_a_lost_reader_is_forgotten(self):
        def lines(n, stream):
            out = []
            while len(out) < n:
                line = stream.readline().decode()
                self.assertTrue(line, "the stream ended")
                if line.startswith("data: "):
                    out.append(json.loads(line[6:]))
            return out
        self.agents["rack2"].send("survey", body="before")
        streams = [urllib.request.urlopen(urllib.request.Request(self.url + "/events?after=0", headers={"Authorization": "Bearer " + CONSOLE_TOKEN}), timeout=10)
                   for _ in range(8)]
        self.assertEqual(self.get("/events")[0], 429)
        self.agents["rack1"].send("survey", body="Ü after", why="w" * 1000)
        for s in streams:
            self.assertEqual([m["body"] for m in lines(2, s)], ["before", "Ü after"])
            s.close()
        end = time.monotonic() + 8
        while time.monotonic() < end:
            self.agents["rack2"].send("survey", body="x")  # a write is what notices a lost reader
            try:
                with urllib.request.urlopen(urllib.request.Request(self.url + "/events?after=0", headers={"Authorization": "Bearer " + CONSOLE_TOKEN}), timeout=5) as s:
                    self.assertEqual(lines(1, s)[0]["body"], "before")
                return
            except urllib.error.HTTPError:
                time.sleep(0.2)
        self.fail("the lost readers still count")

    def test_a_deadline_passes_by_itself_and_wakes_who_waits(self):
        self.agents["rack2"].post({"type": "survey", "to": ["all"], "expects": {"from": ["vps1"], "types": ["survey"], "within_s": 5}})
        last = self.person.messages()["last_id"]
        began = time.monotonic()
        got = self.person.messages(after=last, wait=15)["messages"]
        self.assertEqual([m["type"] for m in got[:1]], ["timeout"])
        self.assertLess(time.monotonic() - began, 7.5)

    def test_the_state_shows_the_money_to_the_person_and_the_budget_holds(self):
        for _ in range(10):
            self.agents["rack2"].model({"messages": [{"role": "user", "content": "x"}]})
        with self.assertRaises(HubError) as e:
            self.agents["rack2"].model({"messages": [{"role": "user", "content": "x"}]})
        self.assertEqual((e.exception.status, len(self.model.calls)), (503, 10))
        self.assertEqual(self.person.state()["model_spend"], {"model": "test-model", "spent_usd": 5.0, "budget_usd": 5.0, "unpriced_calls": 0})
        self.assertNotIn("model_spend", self.agents["rack2"].state())
        self.stop()
        self.start()
        self.assertEqual(self.person.state()["model_spend"]["spent_usd"], 5.0)

    def test_it_ends_when_its_starter_is_killed_and_loses_nothing(self):
        self.agents["rack2"].send("survey", body="kept")
        self.hub.process._process.send_signal(signal.SIGKILL)
        self.hub.process._process.wait(5)
        with self.assertRaises(OSError):
            self.hub.check()
        self.stop()
        self.start()
        self.assertEqual([m["body"] for m in self.person.messages()["messages"]], ["kept"])
        self.assertIsNone(self.hub.resumed)  # not away for long
        self.assertEqual(self.hub.replayed, 1)

    def test_either_hub_goes_on_with_the_others_run_and_deadlines_move_by_the_gap(self):
        self.agents["rack2"].post({"type": "survey", "to": ["all"], "expects": {"from": ["vps1"], "types": ["survey"], "within_s": 300}})
        due = self.person.state()["expecting"][0]["deadline"]
        self.stop()
        self.t0 -= 1000  # the clock jumps: no hub ran for 1000 s
        self.start()
        self.assertEqual(self.hub.resumed["type"], "resumed")
        moved = [e for e in self.person.state()["expecting"] if e["for"] == 1][0]["deadline"] - due
        self.assertTrue(999 < moved < 1010, moved)
        ch = Channel(self.cfg, self.store, "http-test", clock=lambda: DAY_0705 + time.time() - self.t0)
        a, b = json.loads(json.dumps(ch.state())), self.person.state()
        self.assertEqual({k: v for k, v in b.items() if k in a}, a)  # the Python hub reads the same state from this log

    def test_other_rules_are_not_served(self):
        self.stop()
        base = "[model]\nprovider = \"anthropic\"\nname = \"claude-opus-5-6\"\nmax_tokens = 8000\nbudget_usd = %s\n[rules]\nmax_rounds = %d\n" + "".join(
            f'[[machine]]\nname = "{m}"\nchecked_by = "{c}"\n' for m, c in (("a", "b"), ("b", "a")))
        store = Store(self.db)
        self.addCleanup(store.close)
        first = base % ("1.0", 3)
        store.ensure_run("r", "x", first)
        J8Hub(loads(base % ("9.0", 3)), store, "r", {}, base % ("9.0", 3), helper=["x"])  # more money is not another rule
        with self.assertRaises(ConfigMismatch):
            J8Hub(loads(base % ("1.0", 2)), store, "r", {}, base % ("1.0", 2), helper=["x"])
        self.start()


class Command(unittest.TestCase):
    """`relay serve --j8` as the person runs it, with the real helper (no model is called)."""

    @BUILT
    @unittest.skipUnless(importlib.util.find_spec("anthropic"), "needs the anthropic package")
    def test_serve_facts_report_and_a_clean_end(self):
        root = os.path.dirname(HERE)
        with tempfile.TemporaryDirectory() as tmp:
            labmon = os.path.join(tmp, "labmon")
            with open(labmon, "w", encoding="utf-8") as f:
                f.write('#!/bin/sh\necho \'{"node": {"name": "\'$2\'", "status": "online", "logins": ["SECRET"]}}\'\n')
            os.chmod(labmon, 0o700)
            path = os.path.join(tmp, "relay.toml")
            with open(path, "w", encoding="utf-8") as f:
                f.write(f'[hub]\nlisten = "127.0.0.1:0"\ndb = "{tmp}/d.sqlite3"\ntokens = "{tmp}/t.json"\n[labmon]\ncommand = ["{labmon}"]\n'
                        '[model]\nprovider = "anthropic"\nname = "claude-opus-5-6"\nmax_tokens = 8000\nbudget_usd = 1.0\n'
                        + "".join(f'[[machine]]\nname = "{m}"\nchecked_by = "{c}"\n' for m, c in (("a", "b"), ("b", "a"))))
            relay = [sys.executable, "-u", "-m", "relay", "--config", path]
            subprocess.run([*relay, "tokens"], cwd=root, check=True, stdout=subprocess.DEVNULL)
            with open(f"{tmp}/t.json", encoding="utf-8") as f:
                tokens = json.load(f)
            env = {**os.environ, "ANTHROPIC_API_KEY": "not-a-key"}
            hub = subprocess.Popen([*relay, "serve", "--j8"], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, env=env)
            with hub:
                try:
                    line = hub.stdout.readline()
                    self.assertIn("the hub on j8; 0 messages", line)
                    self.assertIn("$0.00 spent", hub.stdout.readline())
                    url = line.split(" on ")[1].split(" ")[0]
                    facts = HubClient(url, tokens["agents"]["a"], timeout=20).facts("b")
                    self.assertEqual((facts["available"], facts["name"]), (True, "b"), facts)
                    self.assertNotIn("SECRET", json.dumps(facts))
                    HubClient(url, tokens["agents"]["a"], timeout=5).send("survey", body="Ü hello")
                    req = urllib.request.Request(url + "/report", headers={"Authorization": "Bearer " + tokens["person"]})
                    with urllib.request.urlopen(req, timeout=20) as r:
                        self.assertIn("Ü hello", r.read().decode())
                finally:
                    hub.terminate()
                self.assertEqual(hub.wait(10), 0)
            store = Store(f"{tmp}/d.sqlite3")
            self.addCleanup(store.close)
            self.assertLess(time.time() - store.alive_at(store.latest_run()), 5)

    @unittest.skipIf(importlib.util.find_spec("anthropic"), "only without the anthropic package")
    def test_without_the_package_it_does_not_start(self):
        with self.assertRaisesRegex(ValueError, "anthropic package"):
            J8Hub(claude_config(config()), Store(":memory:"), "r", {}, "")

    def test_an_unknown_question_fails_alone(self):
        ops = hub_helper.operations(config(), ":memory:", "r")
        self.assertEqual(set(ops), {"facts", "report"})
        self.assertFalse(ops["facts"]({"machine": ORDER[0]})["facts"]["available"])  # no LabMon in this config


def bridge_main(port):
    try:
        conn = socket.create_connection(("127.0.0.1", port))
    except ConnectionRefusedError:
        return  # a short test: it is over already
    with conn, conn.makefile("r", encoding="utf-8") as answers:
        def back():
            for line in answers:
                sys.stdout.write(line)
                sys.stdout.flush()
            os._exit(0)
        threading.Thread(target=back, daemon=True).start()
        for line in sys.stdin:
            conn.sendall(line.encode())


if __name__ == "__main__":
    if sys.argv[1:2] == ["--bridge"]:
        bridge_main(int(sys.argv[2]))
    else:
        unittest.main()
