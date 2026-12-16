"""Regression tests for the findings of the milestone-2 adversarial review (one class per finding)."""

import json
import os
import socket
import stat
import tempfile
import threading
import time
import unittest

from helpers import ORDER, FIVE, Clock, Script, channel, config
from test_hub import AGENT_TOKENS, CONSOLE_TOKEN, PERSON_TOKEN, FakeModel, HubCase

import relay.hub as hubmod
from relay.channel import Channel, ConfigMismatch
from relay.cli import main as cli_main, pick_run
from relay.client import HubClient, HubError
from relay.hub import Hub, LabMonFacts, ModelQueue, Tokens
from relay.protocol import InvalidMessage
from relay.rules import Referee, snapshot
from relay.store import Store

# ----------------------------------------------------------------------- rules


class BudgetExhaustionEscalates(unittest.TestCase):
    """Finding: an agent that spent its budget on refused retries stalled the run silently."""

    def test_budget_help_lifecycle_exempt_and_answer_grants_more(self):
        ch = channel(config(message_budget=6))
        s = Script(ch)
        s.scheduled_and_approved()  # each agent: propose + agree = 2
        # vps1 (slot 3) spams going_down while rack2 patches: refused checker_first, counted.
        helps = []
        for _ in range(4):
            out = s.refused("vps1", "going_down", "checker_first")
            helps += [d for d in out["derived"] if d["type"] == "help" and d["data"].get("reason") == "budget"]
        self.assertEqual(len(helps), 1)
        self.assertEqual(helps[0]["to"], ["person", "vps1"])
        s.refused("vps1", "survey", "budget")
        s.patch("rack2")
        s.patch("rack-laptop")
        # Lifecycle moves are never refused for the budget.
        s.patch("vps1")
        self.assertEqual(ch.state()["phases"]["vps1"], "done")
        s.ok("person", "answer", re=helps[0]["id"], body="Take more.")
        self.assertEqual(ch.state()["budgets"]["vps1"], 12)
        s.ok("vps1", "survey")


class LoopsWithoutReReachHelp(unittest.TestCase):
    """Finding: refusals of messages without re, and fail/rollback cycles, never reached Help."""

    def test_repeated_refusals_without_re_form_one_thread(self):
        ch = channel()
        s = Script(ch)
        s.scheduled_and_approved()
        helps = []
        for _ in range(5):
            out = s.send("vps1", "going_down")
            helps += [d for d in out["derived"] if d["type"] == "help"]
        self.assertEqual([h["data"]["reason"] for h in helps], ["rounds"])

    def test_failed_checks_reach_help(self):
        ch = channel()
        s = Script(ch)
        s.scheduled_and_approved()
        s.ok("rack2", "going_down")
        helps = []
        for i in range(3):
            req = s.ok("rack2", "back")["derived"][0]
            out = s.ok("rack-laptop", "check_result", re=req["id"], data={"machine": "rack2", "pass": False, "evidence": {"x": i}})
            helps += [d for d in out["derived"] if d["type"] == "help"]
            s.ok("rack2", "rollback")
        self.assertEqual([h["data"]["reason"] for h in helps], ["failed_checks"])
        self.assertEqual(helps[0]["data"]["fails"], 3)


class LifecycleNotBlockedByRoundLimit(unittest.TestCase):
    """Finding: other agents' refusals could escalate a thread and block a down machine's back."""

    def test_back_rollback_and_check_result_pass_through_an_escalated_thread(self):
        ch = channel()
        s = Script(ch)
        v = s.schedule()
        approved = s.approve(v)["message"]["id"]
        down = s.ok("rack2", "going_down", re=approved)["message"]["id"]
        for _ in range(5):
            s.refused("rack-laptop", "going_down", "checker_first", re=down)
        self.assertTrue(ch.state()["help_open"])
        req = s.ok("rack2", "back", re=down)["derived"][0]
        s.ok("rack-laptop", "check_result", re=req["id"], data={"machine": "rack2", "pass": False, "evidence": {"a": 1}})
        s.ok("rack2", "rollback", re=down)


class RollbackClosesTheOldCheck(unittest.TestCase):
    """Finding: a rollback while awaiting a check left the check deadline open and blamed the checker."""

    def test_no_timeout_for_a_cancelled_check(self):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.scheduled_and_approved()
        s.ok("rack2", "going_down")
        s.ok("rack2", "back")
        s.ok("rack2", "rollback")
        clock.advance(601)
        kinds = [(t["data"]["kind"], t["data"]["missing"]) for t in ch.tick()]
        self.assertNotIn(("expects", ["rack-laptop"]), kinds)

    def test_superseded_approval_request_does_not_time_out(self):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.schedule()
        s.ok("ms1", "propose", data={"slot": 5, "start": "09:00"})
        clock.advance(1801)
        self.assertEqual(ch.tick(), [])


class EscalatedPartiesWait(unittest.TestCase):
    """Finding: an escalated disagreement continued by citing another message."""

    def test_party_cannot_reopen_elsewhere_until_answered(self):
        ch = channel()
        s = Script(ch)
        survey = s.ok("vps1", "survey")["message"]["id"]
        p = s.ok("vps1", "propose", data={"slot": 1, "start": "06:10"})["message"]["id"]
        for _ in range(5):
            s.ok("rack1", "object", re=p, data={"rule": "backup window"})
        h = ch.state()["help_open"][0]
        s.refused("rack1", "object", "round_limit", re=survey, data={"rule": "backup window"})
        s.refused("vps1", "propose", "round_limit", data={"slot": 2})
        s.ok("rack2", "propose", data={"slot": 2})  # not a party
        s.ok("rack1", "survey")  # not a negotiation message
        s.ok("person", "answer", re=h, body="vps1 moves to 07:00.")
        s.ok("vps1", "propose", data={"slot": 1, "start": "07:00"})


class SlotDeadline(unittest.TestCase):
    def test_open_slot_holder_must_start(self):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.scheduled_and_approved()
        clock.advance(1801)
        out = ch.tick()
        self.assertEqual([(t["data"]["kind"], t["data"]["missing"]) for t in out if t["type"] == "timeout"], [("slot", ["rack2"])])

    def test_going_down_in_time_closes_it(self):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.scheduled_and_approved()
        s.ok("rack2", "going_down")
        clock.advance(1000)
        self.assertEqual(ch.tick(), [])


class RollbackGuardFromEveryPhase(unittest.TestCase):
    """Test gap: a rollback from awaiting_check while a related machine is down."""

    def test_rollback_from_awaiting_check_waits_for_a_down_neighbour(self):
        ch = channel()
        s = Script(ch)
        s.scheduled_and_approved(["vps1", "rack1", "rack2", "rack-laptop", "ms1"])
        s.patch("vps1")
        s.ok("rack1", "going_down")
        s.ok("rack1", "back")
        s.ok("vps1", "rollback")
        s.refused("rack1", "rollback", "one_machine_down")
        self.assertEqual(ch.state()["down"], ["vps1"])


class CheckerMustPassOff(unittest.TestCase):
    """Test gap: checker_must_pass=false."""

    def test_slot_opens_on_back_and_evidence_is_optional(self):
        ch = channel(config(checker_must_pass=False))
        s = Script(ch)
        s.scheduled_and_approved()
        s.ok("rack2", "going_down")
        s.ok("rack2", "back")
        self.assertEqual(ch.state()["open_slot"], 2)
        s.ok("rack-laptop", "check_result", data={"machine": "rack2", "pass": True})

    def test_default_needs_both(self):
        ch = channel()
        s = Script(ch)
        s.scheduled_and_approved()
        s.ok("rack2", "going_down")
        s.ok("rack2", "back")
        self.assertEqual(ch.state()["open_slot"], 1)
        s.refused("rack-laptop", "check_result", "no_evidence", data={"machine": "rack2", "pass": True})


class SmallGuards(unittest.TestCase):
    def test_check_result_for_unknown_machine_is_malformed(self):
        ch = channel()
        with self.assertRaises(InvalidMessage):
            ch.post({"type": "check_result", "data": {"machine": "nope", "pass": True, "evidence": {"a": 1}}}, "rack2")
        self.assertEqual(len(ch.store.rejects("test")), 1)

    def test_stale_answer_is_refused_and_leaves_the_new_help_open(self):
        ch = channel()
        s = Script(ch)
        s.ok("rack2", "propose", data={"slot": 1})
        for _ in range(5):
            s.send("rack-laptop", "propose", data={"slot": 1})
        h1 = ch.state()["help_open"][0]
        s.ok("person", "answer", re=h1, body="no")
        for _ in range(4):
            s.send("rack-laptop", "propose", data={"slot": 1})
        h2 = ch.state()["help_open"][0]
        self.assertNotEqual(h1, h2)
        s.refused("person", "answer", "cite", re=h1, body="again")
        self.assertEqual(ch.state()["help_open"], [h2])

    def test_after_stop_nothing_counts_or_is_logged(self):
        ch = channel()
        s = Script(ch)
        s.ok("person", "stop")
        n = len(ch.store.messages("test"))
        for _ in range(5):
            s.refused("rack2", "survey", "stopped")
        self.assertEqual(ch.state()["sent"]["rack2"], 0)
        self.assertEqual(len(ch.store.messages("test")), n)

    def test_apply_out_of_order_raises(self):
        ch = channel()
        Script(ch).ok("rack2", "survey")
        msgs = ch.store.messages("test")
        ref = Referee(ch.cfg)
        ref.apply(msgs[0])
        with self.assertRaises(ValueError):
            ref.apply(msgs[0])

    def test_agent_help_goes_to_the_person_once(self):
        ch = channel()
        s = Script(ch)
        s.refused("rack2", "help", "cite", to=["vps1"], body="stuck")
        h = s.ok("rack2", "help", to=["person"], body="stuck")["message"]["id"]
        s.refused("rack2", "help", "help_open", to=["person"], body="still stuck")
        self.assertEqual(ch.state()["help_open"], [h])
        s.ok("person", "answer", re=h, body="wait for rack-laptop")
        s.ok("rack2", "help", to=["person"], body="stuck again")


# --------------------------------------------------------------------- channel


class ReadPagesPastInvisibleRows(unittest.TestCase):
    """Finding: a reader skipped visible messages behind more than 500 invisible rows."""

    def test_short_and_long_poll_find_the_message(self):
        ch = channel(config(message_budget=2000))
        for i in range(620):
            ch.post({"type": "survey", "to": ["rack-laptop"], "body": str(i)}, "rack2")
        ch.post({"type": "survey", "to": ["all"], "body": "for everyone"}, "vps1")
        self.assertEqual([m["body"] for m in ch.read("ms1", after=0)], ["for everyone"])
        got = {}
        th = threading.Thread(target=lambda: got.setdefault("m", ch.read("rack1", after=0, wait=5)))
        th.start()
        th.join(10)
        self.assertEqual([m["body"] for m in got["m"]], ["for everyone"])


class AtomicReactions(unittest.TestCase):
    """Finding: a failure between a message and its reaction left the run stuck."""

    def test_failed_reaction_write_keeps_nothing(self):
        ch = channel()
        s = Script(ch)
        s.scheduled_and_approved()
        s.ok("rack2", "going_down")
        before = snapshot(ch.referee)
        n = len(ch.store.messages("test"))
        real = ch.store.append

        def failing(run, at, ts, msg):
            if msg["type"] == "check_request":
                raise OSError("disk full")
            return real(run, at, ts, msg)

        ch.store.append = failing
        with self.assertRaises(OSError):
            s.send("rack2", "back")
        ch.store.append = real
        self.assertEqual(len(ch.store.messages("test")), n)
        self.assertEqual(snapshot(ch.referee), before)
        out = s.ok("rack2", "back")
        self.assertEqual(out["derived"][0]["type"], "check_request")


class ClockSteps(unittest.TestCase):
    """Finding: after a backward clock step, new deadlines were late by the size of the step."""

    def test_deadline_uses_the_current_clock(self):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.scheduled_and_approved()
        clock.advance(3600)
        s.ok("rack2", "survey")
        clock.advance(-3600)
        s.ok("rack2", "going_down")
        clock.advance(1201)
        kinds = [t["data"]["kind"] for t in ch.tick()]
        self.assertIn("down", kinds)


class ConfigPinnedToRun(unittest.TestCase):
    """Finding: a restart replayed the log under whatever config was on disk."""

    def test_changed_rules_refuse_to_resume(self):
        store = Store(":memory:")
        Channel(config(), store, "r", clock=Clock(), config_text=FIVE)
        Channel(config(), store, "r", clock=Clock(), config_text=FIVE + "\n# a comment\n")
        changed = FIVE.replace("check_within_s = 600", "check_within_s = 601")
        with self.assertRaises(ConfigMismatch):
            from relay.config import loads

            Channel(loads(changed), store, "r", clock=Clock(), config_text=changed)

    def test_serve_resumes_the_latest_run(self):
        store = Store(":memory:")
        self.assertNotEqual(pick_run(store, None, False), "")
        Channel(config(), store, "first", clock=Clock(1_000))
        Channel(config(), store, "second", clock=Clock(2_000))
        self.assertEqual(pick_run(store, None, False), "second")
        self.assertEqual(pick_run(store, "first", False), "first")
        self.assertNotIn(pick_run(store, None, True), ("first", "second"))


class FullStateReplay(unittest.TestCase):
    """Test gap: replay compared only the summary. Restart at several points and compare everything."""

    def test_snapshot_matches_after_each_message(self):
        clock = Clock()
        store = Store(":memory:")
        ch = channel(store=store, clock=clock)
        s = Script(ch)
        steps = [
            lambda: s.ok("rack2", "propose", data={"slot": 1}),
            lambda: [s.send("rack-laptop", "propose", data={"slot": 1}) for _ in range(5)],
            lambda: s.ok("person", "answer", re=ch.state()["help_open"][0], body="take 2"),
            lambda: [s.ok(m, "propose", data={"slot": i}) for i, m in enumerate(ORDER[1:], start=2)],
            lambda: [s.ok(m, "agree", data={"version": ch.state()["version"]}) for m in ORDER],
            lambda: s.approve(ch.state()["version"]),
            lambda: s.patch("rack2", passes=False),
            lambda: s.ok("rack2", "rollback"),
            lambda: clock.advance(5000) or ch.tick(),
            lambda: s.ok("rack2", "back"),
        ]
        for step in steps:
            step()
            again = Channel(ch.cfg, store, "test", clock=clock)
            self.assertEqual(snapshot(again.referee), snapshot(ch.referee))


# ------------------------------------------------------------------------- hub


class HubInputs(HubCase):
    def test_lone_surrogate_and_deep_nesting_are_400_and_recorded(self):
        for bad in ({"type": "survey", "body": "\ud800"}, {"type": "survey", "data": {"x": [[[[[[[[[[1]]]]]]]]]]}}):
            with self.assertRaises(HubError) as e:
                self.agents["rack2"].post(bad)
            self.assertEqual(e.exception.status, 400)
        self.assertEqual(len(self.store.rejects("http-test")), 2)

    def test_model_payload_checks(self):
        a = self.agents["rack2"]
        msgs = [{"role": "user", "content": "x"}]
        for bad in ({"messages": msgs, "max_tokens": "lots"}, {"messages": msgs, "max_tokens": 9000},
                    {"messages": msgs, "tools": []}):
            with self.assertRaises(HubError) as e:
                a.model(bad)
            self.assertEqual(e.exception.status, 400)

    def test_upstream_error_frees_the_slot(self):
        self.cfg.model.concurrency = 1
        calls = []

        def broken(url, body, headers, timeout):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("connection refused")
            if len(calls) == 2:
                return 500, b"oops"
            return self.model(url, body, headers, timeout)

        self.hub.models.transport = broken
        for status in (502, 502):
            with self.assertRaises(HubError) as e:
                self.agents["rack2"].model({"messages": [{"role": "user", "content": "x"}]})
            self.assertEqual(e.exception.status, status)
        self.agents["rack2"].model({"messages": [{"role": "user", "content": "x"}]})
        statuses = [c["status"] for c in self.store.model_calls("http-test")]
        self.assertEqual(statuses, ["error", "error", "ok"])

    def test_events_only_for_person_and_console(self):
        req = __import__("urllib.request").request.Request(self.url + "/events")
        req.add_header("Authorization", "Bearer " + AGENT_TOKENS["rack2"])
        with self.assertRaises(Exception) as e:
            __import__("urllib.request").request.urlopen(req, timeout=5)
        self.assertEqual(getattr(e.exception, "code", None), 403)

    def test_action_records(self):
        self.agents["rack2"]._request("POST", "/actions", {"action": "list_updates", "result": {"count": 3}})
        self.agents["vps1"]._request("POST", "/actions", {"action": "facts"})
        mine = self.agents["rack2"]._request("GET", "/actions")["actions"]
        self.assertEqual([(r["agent"], r["action"]) for r in mine], [("rack2", "list_updates")])
        everyone = self.person._request("GET", "/actions")["actions"]
        self.assertEqual(len(everyone), 2)
        with self.assertRaises(HubError) as e:
            self.person._request("POST", "/actions", {"action": "x"})
        self.assertEqual(e.exception.status, 403)


class ModelQueueLimits(HubCase):
    concurrency = 1

    def test_one_call_per_agent_and_queue_expiry(self):
        self.model.gate = threading.Event()
        self.hub.models.queue_wait_s = 0.5
        t = threading.Thread(target=lambda: self.agents["rack1"].model({"messages": [{"role": "user", "content": "a"}]}))
        t.start()
        time.sleep(0.2)
        # A second call by the same agent while the first runs: 429.
        with self.assertRaises(HubError) as e:
            self.agents["rack1"].model({"messages": [{"role": "user", "content": "b"}]})
        self.assertEqual(e.exception.status, 429)
        # Another agent waits past the queue limit: 503, and its ticket is gone.
        with self.assertRaises(HubError) as e:
            self.agents["vps1"].model({"messages": [{"role": "user", "content": "c"}]})
        self.assertEqual(e.exception.status, 503)
        self.assertEqual(self.hub.models.waiting(), 0)
        self.model.gate.set()
        t.join(10)
        self.agents["vps1"].model({"messages": [{"role": "user", "content": "d"}]})

    def test_checker_and_failed_machines_get_priority(self):
        a = self.agents
        for i, m in enumerate(ORDER, start=1):
            a[m].send("propose", data={"slot": i})
        v = self.person.state()["version"]
        for m in ORDER:
            a[m].send("agree", data={"version": v})
        self.person.approve(v)
        a["rack2"].send("going_down")
        a["rack2"].send("back")
        self.assertEqual(self.hub.priority("rack-laptop"), 0)  # rack2 awaits its check
        self.assertEqual(self.hub.priority("rack2"), 0)
        a["rack-laptop"].send("check_result", data={"machine": "rack2", "pass": False, "evidence": {"a": 1}})
        self.assertEqual(self.hub.priority("rack2"), 0)  # failed
        self.assertEqual(self.hub.priority("rack-laptop"), 1)


class IdleConnections(unittest.TestCase):
    """Finding: unauthenticated idle connections held a thread each, forever."""

    def test_idle_sockets_time_out_and_are_capped(self):
        old_timeout, old_cap = hubmod._Handler.timeout, hubmod.MAX_CONNECTIONS
        hubmod._Handler.timeout = 1
        hubmod.MAX_CONNECTIONS = 4
        cfg = config()
        hub = Hub(cfg, Channel(cfg, Store(":memory:"), "idle"), Tokens(AGENT_TOKENS, PERSON_TOKEN), facts=lambda m: {},
                  transport=FakeModel())
        host, port = hub.serve("127.0.0.1", 0)
        socks = []
        try:
            for _ in range(8):
                s = socket.create_connection((host, port), timeout=5)
                s.sendall(b"GET /healthz HTTP/1.1\r\n")
                socks.append(s)
            time.sleep(2.5)  # idle connections time out and free their slots
            c = HubClient(f"http://{host}:{port}", PERSON_TOKEN, timeout=5)
            self.assertIn("version", c.state())
        finally:
            for s in socks:
                s.close()
            hub.shutdown()
            hubmod._Handler.timeout, hubmod.MAX_CONNECTIONS = old_timeout, old_cap


class FactsSingleFlight(unittest.TestCase):
    def test_concurrent_misses_share_one_read(self):
        runs = []

        def runner(argv):
            runs.append(argv)
            time.sleep(0.3)
            return json.dumps({"node": {"name": "vps1", "status": "online"}})

        facts = LabMonFacts(["labmon"], cache_s=60, runner=runner)
        ts = [threading.Thread(target=facts, args=("vps1",)) for _ in range(10)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(len(runs), 1)


class TokenFiles(unittest.TestCase):
    def test_tokens_file_mode(self):
        d = tempfile.mkdtemp()
        tokens = os.path.join(d, "tokens.json")
        cfg_path = os.path.join(d, "relay.toml")
        with open(cfg_path, "w") as f:
            f.write(f'[hub]\ntokens = "{tokens}"\n' + FIVE)
        with open(tokens, "w") as f:
            f.write("{}")
        os.chmod(tokens, 0o644)
        self.assertEqual(cli_main(["--config", cfg_path, "tokens", "--force"]), 0)
        self.assertEqual(stat.S_IMODE(os.stat(tokens).st_mode), 0o600)
        Tokens.load(tokens)
        os.chmod(tokens, 0o644)
        with self.assertRaises(ValueError):
            Tokens.load(tokens)


if __name__ == "__main__":
    unittest.main()


class HubDecidesHowTheModelRuns(HubCase):
    def test_thinking_json_mode_and_budget_come_from_the_config(self):
        seen = []

        def capture(url, body, headers, timeout):
            seen.append(json.loads(body))
            return self.model(url, body, headers, timeout)

        self.hub.models.transport = capture
        self.cfg.model.thinking = False
        self.agents["rack2"].model({"messages": [{"role": "user", "content": "x"}]})
        b = seen[-1]
        self.assertEqual(b["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(b["response_format"], {"type": "json_object"})
        self.assertEqual(b["max_tokens"], 2048)
        self.assertEqual(b["model"], "test-model")
        self.assertFalse(b["stream"])
