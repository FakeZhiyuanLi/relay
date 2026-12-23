"""The hub over HTTP: auth, long polls, a full patch day by scripted agents, the model queue, facts."""

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request

from helpers import ORDER, Clock, config

from relay.channel import Channel
from relay.client import HubClient, HubError
from relay.hub import Hub, LabMonFacts, Tokens, filter_labmon_node
from relay.store import Store

AGENT_TOKENS = {m: f"token-for-{m}-0123456789" for m in ORDER}
PERSON_TOKEN = "token-for-the-person-0123"
CONSOLE_TOKEN = "token-for-the-console-012"


class FakeModel:
    """A stand-in model server that records the order calls reach it."""

    def __init__(self, delay=0.0):
        self.delay = delay
        self.calls = []
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.gate = None

    def __call__(self, url, body, headers, timeout):
        req = json.loads(body)
        with self.lock:
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self.calls.append(req["messages"][0]["content"])
        if self.gate is not None:
            self.gate.wait(5)
        time.sleep(self.delay)
        with self.lock:
            self.active -= 1
        out = {
            "choices": [{"message": {"role": "assistant", "content": '{"action": "wait"}'}}],
            "usage": {"prompt_tokens": 10, "completion_tokens": 3},
            "model": req["model"],
        }
        return 200, json.dumps(out).encode()


DAY_0705 = 1796367900.0  # 2026-12-04 07:05 UTC, after the 07:00 start the test agrees


class HubCase(unittest.TestCase):
    concurrency = 2

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "relay.sqlite3")
        self.cfg = config()
        self.cfg.model.concurrency = self.concurrency
        self.cfg.model.name = "test-model"
        self.model = FakeModel()
        self.facts_calls = []
        self.t0 = time.time()  # kept across restarts, so the hub's clock never goes back
        self.start()

    def start(self):
        self.store = Store(self.db)
        # The hub runs on real time, but from 07:05 UTC on a fixed day: agreed start times ("07:00") resolve to the
        # nearest such time, so on the real clock this test failed before 07:00 and after 19:00 UTC.
        self.channel = Channel(self.cfg, self.store, "http-test", clock=lambda: DAY_0705 + time.time() - self.t0)
        self.hub = Hub(
            self.cfg,
            self.channel,
            Tokens(AGENT_TOKENS, PERSON_TOKEN, CONSOLE_TOKEN),
            facts=lambda m: self.facts_calls.append(m) or {"available": True, "name": m},
            transport=self.model,
        )
        host, port = self.hub.serve("127.0.0.1", 0)
        self.url = f"http://{host}:{port}"
        self.agents = {m: HubClient(self.url, t, timeout=10) for m, t in AGENT_TOKENS.items()}
        self.person = HubClient(self.url, PERSON_TOKEN, timeout=10)
        self.console = HubClient(self.url, CONSOLE_TOKEN, timeout=10)

    def stop(self):
        self.hub.shutdown()
        self.store.close()

    def tearDown(self):
        self.stop()


class Auth(HubCase):
    def test_health_needs_no_token(self):
        with urllib.request.urlopen(self.url + "/healthz", timeout=5) as r:
            self.assertEqual(r.read(), b"ok\n")

    def test_unknown_token_is_refused(self):
        bad = HubClient(self.url, "not-a-real-token-at-all")
        with self.assertRaises(HubError) as e:
            bad.state()
        self.assertEqual(e.exception.status, 401)

    def test_identity_comes_from_the_token(self):
        with self.assertRaises(HubError) as e:
            self.agents["rack2"].post({"type": "survey", "from": "vps1"})
        self.assertEqual(e.exception.status, 400)
        out = self.agents["rack2"].send("survey")
        self.assertEqual(out["message"]["from"], "rack2")

    def test_console_is_read_only(self):
        with self.assertRaises(HubError) as e:
            self.console.send("survey")
        self.assertEqual(e.exception.status, 403)
        self.assertEqual(self.console.messages()["messages"], [])

    def test_only_the_person_approves_and_only_agents_call_the_model(self):
        with self.assertRaises(HubError) as e:
            self.agents["rack2"].approve(1)
        self.assertEqual(e.exception.status, 403)
        with self.assertRaises(HubError) as e:
            self.person.model({"messages": [{"role": "user", "content": "hi"}]})
        self.assertEqual(e.exception.status, 403)

    def test_malformed_json_is_400(self):
        req = urllib.request.Request(self.url + "/messages", data=b"{not json", method="POST")
        req.add_header("Authorization", "Bearer " + AGENT_TOKENS["rack2"])
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(e.exception.code, 400)


class Visibility(HubCase):
    def test_agents_see_their_own_and_addressed_messages(self):
        self.agents["rack2"].send("survey", ["rack-laptop"], body="for rack-laptop")
        self.agents["vps1"].send("survey", ["all"], body="for all")
        seen = {m: [x["body"] for x in c.messages()["messages"]] for m, c in self.agents.items()}
        self.assertEqual(seen["rack2"], ["for rack-laptop", "for all"])
        self.assertEqual(seen["rack-laptop"], ["for rack-laptop", "for all"])
        self.assertEqual(seen["ms1"], ["for all"])
        self.assertEqual(len(self.person.messages()["messages"]), 2)

    def test_reasoning_is_never_shown_to_agents(self):
        self.agents["rack2"].send("survey", body="b", why="w", reasoning="private chain of thought")
        for c in self.agents.values():
            for m in c.messages()["messages"]:
                self.assertNotIn("reasoning", m)
        self.cfg.console.reasoning = "full"
        self.assertEqual(self.console.messages()["messages"][0]["reasoning"], "private chain of thought")


class LongPoll(HubCase):
    def test_wait_returns_when_a_message_arrives(self):
        got = {}

        def poll():
            t0 = time.monotonic()
            got["out"] = self.agents["ms1"].messages(after=0, wait=10)
            got["s"] = time.monotonic() - t0

        th = threading.Thread(target=poll)
        th.start()
        time.sleep(0.3)
        self.agents["rack2"].send("survey", body="hello")
        th.join(10)
        self.assertEqual([m["body"] for m in got["out"]["messages"]], ["hello"])
        self.assertLess(got["s"], 5)

    def test_wait_skips_messages_the_caller_cannot_see(self):
        got = {}

        def poll():
            got["out"] = self.agents["ms1"].messages(after=0, wait=10)

        th = threading.Thread(target=poll)
        th.start()
        time.sleep(0.2)
        self.agents["rack2"].send("survey", ["rack-laptop"], body="not for ms1")
        time.sleep(0.2)
        self.assertTrue(th.is_alive())
        self.agents["rack2"].send("survey", ["ms1"], body="for ms1")
        th.join(10)
        self.assertEqual([m["body"] for m in got["out"]["messages"]], ["for ms1"])

    def test_wait_times_out_empty(self):
        t0 = time.monotonic()
        out = self.agents["ms1"].messages(after=0, wait=0.5)
        self.assertEqual(out["messages"], [])
        self.assertGreaterEqual(time.monotonic() - t0, 0.45)


class PatchDayOverHttp(HubCase):
    """Five scripted agents (no model) run a whole patch day through the HTTP API."""

    def test_full_day_with_a_clash_a_failed_check_and_a_rollback(self):
        a = self.agents
        for m in ORDER:
            a[m].send("survey", data={"updates": 100, "reboot": m in ("rack1", "vps1", "ms1")})
        # rack2 and rack-laptop clash over slot 1.
        self.assertTrue(a["rack2"].send("propose", data={"slot": 1})["accepted"])
        clash = a["rack-laptop"].send("propose", data={"slot": 1})
        self.assertFalse(clash["accepted"])
        self.assertEqual(clash["message"]["data"]["rule"], "lease")
        # vps1 proposes 06:10; rack1 objects with evidence; vps1 moves.
        p = a["vps1"].send("propose", data={"slot": 3, "start": "06:10"})["message"]["id"]
        a["rack1"].send("object", ["vps1"], re=p, data={"evidence": {"backup_pull_utc": "06:15"}}, why="backup window")
        a["vps1"].send("propose", re=p, data={"slot": 3, "start": "07:00"})
        for slot, m in ((2, "rack-laptop"), (4, "rack1"), (5, "ms1")):
            self.assertTrue(a[m].send("propose", data={"slot": slot})["accepted"])
        v = self.person.state()["version"]
        derived = []
        for m in ORDER:
            derived += a[m].send("agree", data={"version": v})["derived"]
        self.assertEqual([d["type"] for d in derived], ["approve_request"])
        # The person sees the request and approves once.
        req = [m for m in self.person.messages()["messages"] if m["type"] == "approve_request"][0]
        self.assertEqual([r["machine"] for r in req["data"]["schedule"]], ORDER)
        self.person.approve(v)

        def slot(machine, passes=True):
            self.assertTrue(a[machine].send("going_down")["accepted"])
            back = a[machine].send("back")
            creq = back["derived"][0]
            checker = self.cfg.machine(machine).checked_by
            inbox = [m for m in a[checker].messages()["messages"] if m["type"] == "check_request"]
            self.assertEqual(inbox[-1]["id"], creq["id"])
            res = a[checker].send(
                "check_result", re=creq["id"], data={"machine": machine, "pass": passes, "evidence": {"http": 200 if passes else 502}}
            )
            self.assertTrue(res["accepted"])

        slot("rack2")
        slot("rack-laptop")
        slot("vps1", passes=False)
        # rack1 may not start while vps1 failed.
        self.assertEqual(a["rack1"].send("going_down")["message"]["data"]["rule"], "checker_first")
        self.assertTrue(a["vps1"].send("rollback")["accepted"])
        creq = a["vps1"].send("back")["derived"][0]
        a["rack1"].send("check_result", re=creq["id"], data={"machine": "vps1", "pass": True, "evidence": {"http": 200}})
        slot("rack1")
        slot("ms1")
        st = self.person.state()
        self.assertEqual(set(st["phases"].values()), {"done"})
        self.assertEqual(st["rollbacks"]["vps1"], 1)
        self.assertEqual(st["expecting"], [])

        # A restarted hub rebuilds the same state from the log.
        self.stop()
        self.start()
        again = self.person.state()
        again.pop("model_waiting")
        st.pop("model_waiting")
        self.assertEqual(again, st)


class ModelQueueOverHttp(HubCase):
    concurrency = 1

    def test_calls_are_logged_with_tokens(self):
        out = self.agents["rack2"].model({"messages": [{"role": "user", "content": "x"}], "max_tokens": 50})
        self.assertEqual(out["response"]["model"], "test-model")
        calls = self.store.model_calls("http-test")
        self.assertEqual((calls[0]["agent"], calls[0]["status"], calls[0]["completion_tokens"]), ("rack2", "ok", 3))

    def test_bad_payload(self):
        with self.assertRaises(HubError) as e:
            self.agents["rack2"].model({"messages": [], "tools": []})
        self.assertEqual(e.exception.status, 400)

    def test_agent_in_a_change_goes_first(self):
        # Put rack2 in its slot (down) so it has priority 0; the others are 1.
        a = self.agents
        for i, m in enumerate(ORDER, start=1):
            a[m].send("propose", data={"slot": i})
        v = self.person.state()["version"]
        for m in ORDER:
            a[m].send("agree", data={"version": v})
        self.person.approve(v)
        a["rack2"].send("going_down")
        self.assertEqual(self.hub.priority("rack2"), 0)
        self.assertEqual(self.hub.priority("vps1"), 1)

        self.model.gate = threading.Event()
        threads = []

        def call(m):
            a[m].model({"messages": [{"role": "user", "content": m}]})

        # The first call holds the only slot; then three wait, rack2 last to arrive.
        for m in ("ms1", "vps1", "rack1", "rack2"):
            t = threading.Thread(target=call, args=(m,))
            t.start()
            threads.append(t)
            time.sleep(0.15)
        self.model.gate.set()
        for t in threads:
            t.join(10)
        self.assertEqual(self.model.calls, ["ms1", "rack2", "vps1", "rack1"])
        self.assertEqual(self.model.max_active, 1)


class ConcurrencyLimit(HubCase):
    concurrency = 2

    def test_never_more_than_the_limit(self):
        self.model.delay = 0.2
        threads = [
            threading.Thread(target=lambda m=m: self.agents[m].model({"messages": [{"role": "user", "content": m}]}))
            for m in ORDER
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(len(self.model.calls), 5)
        self.assertEqual(self.model.max_active, 2)


class Facts(HubCase):
    def test_facts_for_known_machines_only(self):
        self.assertEqual(self.agents["rack2"].facts("vps1")["name"], "vps1")
        with self.assertRaises(HubError) as e:
            self.agents["rack2"].facts("elsewhere")
        self.assertEqual(e.exception.status, 404)

    def test_labmon_output_is_filtered_and_cached(self):
        raw = {
            "ok": True,
            "node": {
                "id": "vps1",
                "name": "vps1",
                "role": "web",
                "status": "online",
                "metrics": {"cpuPercent": 3.5, "load1": 0.2, "uptimeSeconds": 100, "memoryTotalBytes": 1},
                "services": [{"name": "nginx", "state": "active", "subState": "running", "stale": False}],
                "sessions": [{"user": "someone", "from": "1.2.3.4"}],
                "logins": [{"user": "someone"}],
                "source": {"url": "http://100.1.2.3:61208"},
            },
        }
        runs = []

        def runner(argv):
            runs.append(argv)
            return json.dumps(raw)

        facts = LabMonFacts(["labmon"], cache_s=60, runner=runner)
        out = facts("vps1")
        self.assertEqual(runs, [["labmon", "node", "vps1"]])
        self.assertTrue(out["available"])
        self.assertEqual(out["services"], [{"name": "nginx", "state": "active", "stale": False}])
        self.assertEqual(out["metrics"], {"cpuPercent": 3.5, "load1": 0.2, "uptimeSeconds": 100})
        text = json.dumps(out)
        for private in ("someone", "1.2.3.4", "61208", "logins", "sessions"):
            self.assertNotIn(private, text)
        facts("vps1")
        self.assertEqual(len(runs), 1)

    def test_labmon_failure_is_reported_not_raised(self):
        def runner(argv):
            raise OSError("ssh failed")

        out = LabMonFacts(["labmon"], runner=runner)("vps1")
        self.assertFalse(out["available"])
        self.assertEqual(filter_labmon_node({})["services"], [])


class Events(HubCase):
    def test_event_stream_sends_each_message(self):
        req = urllib.request.Request(self.url + "/events?after=0")
        req.add_header("Authorization", "Bearer " + CONSOLE_TOKEN)
        resp = urllib.request.urlopen(req, timeout=10)
        self.agents["rack2"].send("survey", body="one")
        lines = []
        while len([x for x in lines if x.startswith("data: ")]) < 1:
            lines.append(resp.readline().decode().strip())
        data = json.loads([x for x in lines if x.startswith("data: ")][0][6:])
        self.assertEqual(data["body"], "one")
        resp.close()


class AllowReboot(HubCase):
    """The person's allowance to reboot a machine with containers or VMs running: on the approval, or on the answer
    to that machine's help (approved/answer data.allow_reboot)."""

    def scheduled(self):
        for i, m in enumerate(ORDER, start=1):
            self.agents[m].send("propose", data={"slot": i})
        v = self.person.state()["version"]
        for m in ORDER:
            self.agents[m].send("agree", data={"version": v})
        return v

    def cli(self, *argv):
        from contextlib import redirect_stderr, redirect_stdout
        import io

        from relay import cli
        from helpers import FIVE

        path = os.path.join(self.tmp, "relay.toml")
        tokens = os.path.join(self.tmp, "tokens.json")
        with open(tokens, "w", encoding="utf-8") as f:
            json.dump({"agents": AGENT_TOKENS, "person": PERSON_TOKEN, "console": CONSOLE_TOKEN}, f)
        with open(path, "w", encoding="utf-8") as f:
            f.write(f'[hub]\ntokens = "{tokens}"\n' + FIVE)
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["--config", path, "--hub", self.url, *argv])
        return rc, out.getvalue(), err.getvalue()

    def test_the_approval_carries_the_allowed_machines(self):
        v = self.scheduled()
        out = self.person.approve(v, allow_reboot=["rack2", "rack-laptop"])
        self.assertTrue(out["accepted"])
        self.assertEqual(out["message"]["data"], {"version": v, "allow_reboot": ["rack2", "rack-laptop"]})
        self.assertEqual(self.person.state()["allow_reboot"], ["rack2", "rack-laptop"])

    def test_an_approval_without_the_option_sends_no_allowance(self):
        v = self.scheduled()
        out = self.person.approve(v)
        self.assertEqual(out["message"]["data"], {"version": v})
        self.assertEqual(self.person.state()["allow_reboot"], [])

    def test_a_bad_allowance_is_refused_by_the_hub(self):
        v = self.scheduled()
        for bad in (["nope"], "rack2", ["rack2", "rack2"], [1]):
            with self.assertRaises(HubError) as e:
                self.person._request("POST", "/approve", {"version": v, "allow_reboot": bad})
            self.assertEqual(e.exception.status, 400, bad)
        self.assertIsNone(self.person.state()["approved"])

    def test_relay_approve_allow_reboot(self):
        v = self.scheduled()
        rc, out, err = self.cli("approve", str(v), "--allow-reboot", "rack2, rack-laptop")
        self.assertEqual(rc, 0, err)
        self.assertIn("allowed to reboot with containers or VMs running: rack2, rack-laptop", out)
        approved = [m for m in self.person.messages()["messages"] if m["type"] == "approved"][-1]
        self.assertEqual(approved["data"]["allow_reboot"], ["rack2", "rack-laptop"])
        self.assertEqual(self.person.state()["allow_reboot"], ["rack2", "rack-laptop"])

    def test_relay_approve_checks_the_names_before_the_hub(self):
        v = self.scheduled()
        for bad, says in (("rack2,nope", "nope is not a machine"), ("rack2,rack2", "more than once"),
                          (",", "needs machine names")):
            rc, out, err = self.cli("approve", str(v), "--allow-reboot", bad)
            self.assertEqual(rc, 2, bad)
            self.assertIn(says, err)
        self.assertIsNone(self.person.state()["approved"])

    def test_relay_answer_allow_reboot(self):
        self.person.approve(self.scheduled())
        h = self.agents["rack2"].send("help", ["person"], body="podman containers: 3 run; allow the reboot?")
        self.assertTrue(h["accepted"])
        rc, out, err = self.cli("answer", str(h["message"]["id"]), "allowed; file touched", "--allow-reboot")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out)["data"], {"allow_reboot": True})
        self.assertEqual(self.person.state()["allow_reboot"], ["rack2"])

    def test_relay_answer_without_the_option_allows_nothing(self):
        self.person.approve(self.scheduled())
        h = self.agents["rack2"].send("help", ["person"], body="question")
        rc, out, err = self.cli("answer", str(h["message"]["id"]), "fine")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("allow_reboot", json.loads(out)["data"])
        self.assertEqual(self.person.state()["allow_reboot"], [])

    def test_relay_answer_allow_reboot_is_only_for_an_agents_help(self):
        from unittest import mock

        from relay import cli

        client = mock.Mock()
        client.state.return_value = {"helps": [{"id": 7, "reason": "overdue", "machine": "rack2", "kind": "back"}]}
        args = mock.Mock(help_id=7, text="t", decision=None, allow_reboot=True, run=None)
        from contextlib import redirect_stderr
        import io

        err = io.StringIO()
        with mock.patch.object(cli, "_client", return_value=client), redirect_stderr(err):
            self.assertEqual(cli.cmd_answer(args), 2)
        client.send.assert_not_called()
        self.assertIn("overdue help", err.getvalue())


class DownSpans(HubCase):
    def test_the_state_shows_the_hubs_down_spans(self):
        a = self.agents
        for i, m in enumerate(ORDER, start=1):
            a[m].send("propose", data={"slot": i})
        v = self.person.state()["version"]
        for m in ORDER:
            a[m].send("agree", data={"version": v})
        self.person.approve(v)
        self.assertEqual(self.person.state()["down_spans"], {m: [] for m in ORDER})
        down = a["rack2"].send("going_down")["message"]
        st = self.person.state()
        self.assertEqual(len(st["down_spans"]["rack2"]), 1)
        start, end = st["down_spans"]["rack2"][0]
        self.assertIsNone(end)
        self.assertEqual(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start)), down["at"])
        back = a["rack2"].send("back")["message"]
        start2, end2 = self.person.state()["down_spans"]["rack2"][0]
        self.assertEqual(start2, start)
        # The console matches a back to its span by the second of its time.
        self.assertEqual(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(end2)), back["at"])
        self.assertEqual(self.agents["vps1"].state()["down_spans"], self.person.state()["down_spans"])

    def test_the_console_shows_them_and_the_approval_brief(self):
        from relay.console import CONSOLE_JS

        for needle in ("state.down_spans", "Down \\u2192 back by the hub", "reboot_blocked", "--allow-reboot",
                       "Approval brief", "state.allow_reboot"):
            self.assertIn(needle, CONSOLE_JS)


class Ticker(unittest.TestCase):
    def test_hub_posts_timeouts_on_its_own(self):
        cfg = config()
        clock = Clock(time.time())
        store = Store(":memory:")
        ch = Channel(cfg, store, "tick", clock=clock)
        hub = Hub(cfg, ch, Tokens(AGENT_TOKENS, PERSON_TOKEN), facts=lambda m: {}, transport=FakeModel())
        hub.serve("127.0.0.1", 0)
        try:
            ch.post({"type": "survey", "expects": {"from": ["vps1"], "types": ["survey"], "within_s": 5}}, "rack2")
            clock.advance(6)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline and not any(m["type"] == "timeout" for m in store.messages("tick")):
                time.sleep(0.1)
            self.assertTrue(any(m["type"] == "timeout" for m in store.messages("tick")))
        finally:
            hub.shutdown()


if __name__ == "__main__":
    unittest.main()
