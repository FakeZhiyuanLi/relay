"""Milestone 4: concurrent agents in the simulation, waits that skip the model, agreed start times, the
backup job and blocked applies."""

import json
import threading
import time
import unittest

import helpers  # noqa: F401  (sets sys.path)
from helpers import ORDER, Clock, Script, channel, config

from relay.agent import WAIT_MIN_S, Agent
from relay.scripted import ScriptedModel
from relay.sim import SCENARIOS, Job, SimDriver, SimWorld, homelab, homelab_jobs
from relay.simrun import LocalClient, SimClock, log_signature, run_sim
from relay.store import Store


def scripted(scenario):
    return lambda machine: ScriptedModel(scenario)


class StartTimes(unittest.TestCase):
    """An agreed start ("HH:MM" UTC) is a promise: going_down before it is refused."""

    def setUp(self):
        self.clock = Clock()  # 2027-01-15 08:00 UTC
        self.ch = channel(config(slot_within_s=600), clock=self.clock)
        self.s = Script(self.ch)

    def schedule_with_start(self, start):
        self.s.ok("rack2", "propose", data={"slot": 1, "start": start})
        for i, m in enumerate(ORDER[1:], start=2):
            self.s.ok(m, "propose", data={"slot": i})
        v = self.ch.state()["version"]
        for m in ORDER:
            self.s.ok(m, "agree", data={"version": v})
        self.s.approve(v)

    def test_going_down_before_the_start_is_refused(self):
        self.schedule_with_start("09:00")
        out = self.s.refused("rack2", "going_down", "too_early")
        self.assertIn("09:00", out["message"]["data"]["reason"])
        self.clock.advance(3600 - 30)  # inside the one-minute grace
        self.s.ok("rack2", "going_down")

    def test_a_too_early_refusal_is_not_a_round(self):
        self.schedule_with_start("09:00")
        for _ in range(5):
            self.s.refused("rack2", "going_down", "too_early")
        self.assertEqual(self.ch.state()["help_open"], [])

    def test_slot_timeout_counts_from_the_start(self):
        self.schedule_with_start("09:00")
        self.clock.advance(700)  # past approval + slot_within_s, before the start
        self.assertEqual([m for m in self.ch.tick() if m["type"] == "timeout"], [])
        self.clock.advance(3600 - 700 + 601)
        self.assertEqual([(m["data"]["kind"], m["data"]["missing"]) for m in self.ch.tick() if m["type"] == "timeout"],
                         [("slot", ["rack2"])])

    def test_no_start_means_no_time_rule(self):
        self.s.scheduled_and_approved()
        self.s.ok("rack2", "going_down")

    def test_replay_does_not_depend_on_the_clock(self):
        from relay.channel import replay_state
        from relay.rules import Referee, snapshot

        self.schedule_with_start("09:00")
        self.s.refused("rack2", "going_down", "too_early")
        self.clock.advance(3600)
        self.s.ok("rack2", "going_down")
        msgs = self.ch.store.messages("test")
        live = self.ch.state()
        live.pop("run")
        self.clock.advance(86400 * 3)  # replaying days later changes nothing
        live.pop("tool", None)
        self.assertEqual(replay_state(self.ch.cfg, msgs), live)
        fresh = Referee(self.ch.cfg)
        for m in msgs:
            fresh.apply(m)
        self.assertEqual(snapshot(fresh), snapshot(self.ch.referee))

    def test_the_state_tells_when_each_slot_starts(self):
        self.schedule_with_start("09:00")
        st = self.ch.state()
        self.assertEqual(st["starts_at"], {"rack2": self.clock() + 3600})


class ResolveStart(unittest.TestCase):
    """An agreed "HH:MM" is the occurrence nearest the approval, 12 hours either way."""

    def at(self, day_hhmm):
        h, m = (int(x) for x in day_hhmm.split(":"))
        return 1_800_000_000 - 1_800_000_000 % 86400 + h * 3600 + m * 60

    def test_cases(self):
        from relay.rules import resolve_start

        day = 86400
        cases = [
            ("09:00", "08:00", 3600),             # later today
            ("23:55", "00:05", -600),             # ten minutes ago, yesterday's date
            ("00:30", "23:00", 5400),             # tonight, tomorrow's date
            ("01:00", "08:00", -7 * 3600),        # this morning (already past): due at once
            ("19:59", "08:00", 11 * 3600 + 59 * 60),
        ]
        for start, approved, delta in cases:
            with self.subTest(start=start, approved=approved):
                t = self.at(approved)
                self.assertEqual(resolve_start(start, t) - t, delta)
                self.assertLessEqual(abs(resolve_start(start, t) - t), day / 2)


class World(unittest.TestCase):
    def setUp(self):
        self.clock = SimClock()  # 05:30 UTC
        self.world = SimWorld(homelab(self.clock), self.clock, [], homelab_jobs())

    def run_to(self, hhmm):
        h, m = (int(x) for x in hhmm.split(":"))
        target = self.world.day_start + h * 3600 + m * 60
        while self.clock() < target:
            nxt = self.world.next_event_at()
            self.clock.advance_to(min(nxt, target) if nxt and nxt > self.clock() else target)
            self.world.tick()

    def test_backup_runs_when_both_machines_stay_up(self):
        self.run_to("06:30")
        self.assertEqual(self.world.jobs[0].result, "ok")

    def test_backup_is_missed_when_vps1_reboots_in_the_window(self):
        self.run_to("06:18")
        self.world.reboot("vps1")
        self.run_to("06:40")
        self.assertEqual(self.world.jobs[0].result, "missed")
        self.assertIn("vps1", self.world.jobs[0].reason)

    def test_backup_is_missed_when_vps1_is_still_booting_at_the_start(self):
        self.run_to("06:14")
        self.world.reboot("vps1")  # 90 s: still down at 06:15
        self.run_to("06:40")
        self.assertEqual(self.world.jobs[0].result, "missed")

    def test_a_reboot_before_the_window_does_not_matter(self):
        self.run_to("06:00")
        self.world.reboot("vps1")
        self.run_to("06:40")
        self.assertEqual(self.world.jobs[0].result, "ok")

    def test_the_idle_clock_stops_at_the_window(self):
        nxt = self.world.next_event_at()
        self.assertEqual(time.strftime("%H:%M", time.gmtime(nxt)), "06:15")

    def test_rack1_sees_its_job_and_others_do_not(self):
        self.assertEqual(self.world.status("rack1")["scheduled_jobs"][0]["daily_at_utc"], "06:15")
        self.assertNotIn("scheduled_jobs", self.world.status("vps1"))

    def test_applying_nothing_does_not_block(self):
        self.world.apply_updates("vps1")
        self.clock.advance(300)
        self.world.apply_updates("vps1")
        self.assertFalse(self.world.busy("vps1"))

    def test_applying_blocks_the_agent_for_the_apply_time(self):
        self.world.apply_updates("rack2")
        self.assertTrue(self.world.busy("rack2"))
        self.assertEqual(self.world.next_event_at(), self.clock() + 900)
        self.clock.advance(900)
        self.assertFalse(self.world.busy("rack2"))


class CountingModel:
    """Scripted answers, counting calls; optionally slow, to exercise arrival order."""

    def __init__(self, scenario, delay=0.0):
        self.inner = ScriptedModel(scenario)
        self.delay = delay
        self.calls = 0
        self.lock = threading.Lock()

    def __call__(self, messages, ctx):
        with self.lock:
            self.calls += 1
        if self.delay:
            time.sleep(self.delay)
        return self.inner(messages, ctx)


class Waiting(unittest.TestCase):
    """After the model chose to wait, it is not asked the same question again."""

    def setUp(self):
        from relay.channel import Channel
        from relay.config import loads
        from relay.simrun import DEFAULT_CONFIG

        self.clock = SimClock()
        self.cfg = loads(DEFAULT_CONFIG)
        self.world = SimWorld(homelab(self.clock), self.clock, [], homelab_jobs())
        self.ch = Channel(self.cfg, Store(":memory:"), "w", clock=self.clock)
        self.answers = []
        self.calls = 0

        def model(messages, ctx):
            self.calls += 1
            return self.answers.pop(0) if self.answers else json.dumps({"action": "wait", "args": {"seconds": 60}, "why": "w"})

        self.agent = Agent("rack2", self.cfg, LocalClient(self.ch, self.world, "rack2"), SimDriver(self.world, "rack2"),
                           model, clock=self.clock)

    def test_same_inputs_skip_the_model(self):
        self.agent.step()
        rec = self.agent.step()
        self.assertTrue(rec.get("skipped"))
        self.assertEqual(self.calls, 1)
        self.assertEqual(self.agent.skipped, 1)

    def test_a_new_message_wakes_the_agent(self):
        self.agent.step()
        self.ch.post({"type": "propose", "to": ["all"], "data": {"slot": 1}}, "vps1")
        self.assertFalse(self.agent.step().get("skipped"))
        self.assertEqual(self.calls, 2)

    def test_the_wait_runs_out(self):
        self.agent.step()
        self.clock.advance(WAIT_MIN_S - 1)
        self.assertTrue(self.agent.step().get("skipped"))
        self.clock.advance(2)
        self.assertFalse(self.agent.step().get("skipped"))

    def test_a_non_wait_action_clears_the_wait(self):
        self.agent.step()  # waits
        self.assertIsNotNone(self.agent.wake_at)
        self.clock.advance(WAIT_MIN_S + 1)
        self.answers = [json.dumps({"action": "list_updates", "args": {}, "why": "look"})]
        self.assertEqual(self.agent.step()["action"], "list_updates")
        self.assertIsNone(self.agent.wake_at)

    def test_the_agreed_start_wakes_a_waiting_agent(self):
        s = Script(self.ch)
        s.ok("rack2", "propose", data={"slot": 1, "start": "05:33"})  # before the 5-minute wait ends
        for i, m in enumerate(["rack-laptop", "vps1", "rack1", "ms1"], start=2):
            s.ok(m, "propose", data={"slot": i})
        v = self.ch.state()["version"]
        for m in ["rack2", "rack-laptop", "vps1", "rack1", "ms1"]:
            s.ok(m, "agree", data={"version": v})
        s.approve(v)
        prep = self.agent.prepare()
        self.assertFalse(self.agent.view(prep.ctx)["your_slot_is_open"])
        self.agent.step()  # the model waits 60 s (raised to WAIT_MIN_S)
        self.assertEqual(self.agent.wake_at, self.ch.referee.start_at("rack2") - 60)
        self.clock.advance_to(self.agent.wake_at)
        prep = self.agent.prepare()
        self.assertFalse(prep.skip)
        self.assertTrue(self.agent.view(prep.ctx)["your_slot_is_open"])

    def test_a_post_the_hub_rejects_is_shown_to_the_model(self):
        self.answers = [json.dumps({"action": "post", "args": {"type": "object", "re": 999999, "body": "x",
                                                                "data": {"rule": "lease"}}, "why": "w"})]
        rec = self.agent.step()
        self.assertFalse(rec["accepted"])
        self.assertIn("re names no message", rec["rejected"])
        self.assertIn("re names no message", self.agent.records[-1]["result"]["error"])
        self.assertIn("re names no message", self.agent.prompt(self.agent.prepare().ctx, None)[1]["content"])


class InvalidAnswers(unittest.TestCase):
    def test_a_flattened_post_is_repaired(self):
        from relay.agent import parse_action

        act = parse_action(json.dumps({"action": "post", "type": "agree", "to": ["all"], "data": {"version": 3}, "why": "w"}))
        self.assertEqual(act["args"], {"type": "agree", "to": ["all"], "data": {"version": 3}})

    def test_other_extra_fields_are_still_refused_with_a_hint(self):
        from relay.agent import ActionError, parse_action

        with self.assertRaises(ActionError) as e:
            parse_action(json.dumps({"action": "check", "target": "vps1", "why": "w"}))
        self.assertIn('inside "args"', str(e.exception))

    def test_invalid_answers_are_recorded_but_not_shown_as_actions(self):
        w = Waiting()
        w.setUp()
        w.answers = ["not json", json.dumps({"action": "wait", "args": {"seconds": 60}, "why": "w"})]
        w.agent.step()
        recs = w.ch.actions("rack2")
        # The wait is recorded too (when and how long the agent chose to wait), and neither is shown as an action.
        self.assertEqual([r["action"] for r in recs], ["invalid_answer", "wait_answer"])
        self.assertIn("no JSON object", recs[0]["error"])
        fresh = Agent("rack2", w.cfg, LocalClient(w.ch, w.world, "rack2"), SimDriver(w.world, "rack2"), lambda m, c: "", clock=w.clock)
        self.assertEqual(fresh.records, [])


class Concurrent(unittest.TestCase):
    def test_every_scenario_finishes_concurrently(self):
        for name in SCENARIOS:
            for seed in (0, 1, 2):
                with self.subTest(scenario=name, seed=seed):
                    res = run_sim(name, scripted(name), concurrency=5, seed=seed)
                    # A machine that never boots is skipped by the person; the others finish.
                    want = "partial" if name == "lost-machine" else "done"
                    self.assertEqual(res.outcome, want, f"{res.phases} refused {res.refused}")
                    self.assertEqual(res.invalid_answers, 0)
                    self.assertEqual(res.concurrency, 5)

    def test_a_seed_makes_a_concurrent_run_repeatable(self):
        sigs = []
        for _ in range(2):
            store = Store(":memory:")
            res = run_sim("slot-clash", scripted("slot-clash"), store=store, concurrency=5, seed=7)
            sigs.append(log_signature(store, res.run))
        self.assertEqual(sigs[0], sigs[1])

    def test_concurrent_claims_clash_and_the_channel_settles_them(self):
        """With one snapshot per round, rack2 and rack-laptop both claim slot 1; exactly one gets it, and the
        loser's refusal counts as stale (the channel moved on after its snapshot)."""
        winners = set()
        for seed in range(6):
            res = run_sim("slot-clash", scripted("slot-clash"), concurrency=5, seed=seed)
            self.assertEqual(res.refused.get("lease"), 1)
            self.assertEqual(res.stale_refusals.get("lease"), 1)
            winners.add(res.order[0])
        self.assertEqual(winners, {"rack2", "rack-laptop"})

    def test_a_sequential_clash_is_not_stale(self):
        res = run_sim("slot-clash", scripted("slot-clash"))
        self.assertEqual(res.refused.get("lease"), 1)
        self.assertEqual(res.stale_refusals, {})

    def test_answers_are_carried_out_in_arrival_order(self):
        """Without a seed, the fastest model acts first: here ms1 (fast) and rack2 (slow) both claim slot 1."""
        speed = {"ms1": 0.0, "rack2": 0.2}

        def factory(m):
            inner = ScriptedModel("clean")

            def model(messages, ctx):
                time.sleep(speed.get(m, 0.05))
                if m in speed and not ctx["state"]["schedule"] and ctx["surveyed"]:
                    return json.dumps({"action": "post", "args": {"type": "propose", "to": ["all"], "data": {"slot": 1}},
                                       "why": "claim slot 1"})
                return inner(messages, ctx)
            return model

        store = Store(":memory:")
        run_sim("clean", factory, store=store, concurrency=5, max_turns=40)
        claims = [m for m in store.messages("sim-clean") if m["type"] == "propose" and m["data"].get("slot") == 1]
        self.assertEqual(claims[0]["from"], "ms1")
        refused = [m for m in store.messages("sim-clean") if m["type"] == "refused" and m["to"] == ["rack2"]]
        self.assertEqual(refused[0]["data"]["rule"], "lease")

    def test_model_calls_add_up(self):
        models = {}

        def factory(m):
            models[m] = CountingModel("clean")
            return models[m]

        res = run_sim("clean", factory, concurrency=5)
        self.assertEqual(res.outcome, "done")
        self.assertEqual(sum(mm.calls for mm in models.values()), res.model_calls)
        self.assertEqual(res.model_calls, res.model_turns + res.lost_decisions)

    def test_waiting_saves_model_calls(self):
        res = run_sim("clean", scripted("clean"), concurrency=5, seed=0)
        self.assertGreater(res.skipped_turns, 50)

    def test_backup_window_scenario_keeps_the_backup(self):
        """vps1 agrees to start at 07:00 after rack1's objection and waits for it (the channel's refusal of an
        early going_down is tested in StartTimes)."""
        for c in (1, 5):
            res = run_sim("backup-window", scripted("backup-window"), concurrency=c, seed=0)
            self.assertEqual(res.jobs["backup-pull"], "ok")
            vps1_down = [e for e in res.events if e["machine"] == "vps1" and e["what"] == "reboot"][0]
            self.assertGreaterEqual(time.strftime("%H:%M", time.gmtime(vps1_down["t"])), "07:00")

    def test_a_malformed_post_does_not_crash_a_concurrent_run(self):
        def factory(m):
            inner = ScriptedModel("clean")
            sent = {"done": False}

            def model(messages, ctx):
                if m == "rack2" and not sent["done"]:
                    sent["done"] = True
                    return json.dumps({"action": "post", "args": {"type": "object", "re": 999999, "body": "x",
                                                                    "data": {"rule": "lease"}}, "why": "w"})
                return inner(messages, ctx)
            return model

        for c in (1, 5):
            res = run_sim("clean", factory, concurrency=c, seed=0)
            self.assertEqual(res.outcome, "done")
            self.assertEqual(res.model_errors, 0)

    def test_a_failing_model_costs_turns_not_the_run(self):
        for c in (1, 5):
            calls = {"n": 0}
            lock = threading.Lock()

            def factory(m):
                inner = ScriptedModel("clean")

                def model(messages, ctx):
                    with lock:
                        calls["n"] += 1
                        n = calls["n"]
                    if n % 7 == 0:
                        raise OSError("connection reset")
                    return inner(messages, ctx)
                return model

            res = run_sim("clean", factory, concurrency=c, seed=0)
            self.assertEqual(res.outcome, "done", res.stop_reason)
            self.assertGreater(res.model_errors, 0)
            self.assertEqual(res.timeouts, 0)  # a failed call costs real time, not a jump to the next deadline

    def test_one_agent_that_always_fails_ends_the_run(self):
        def factory(m):
            inner = ScriptedModel("clean")

            def model(messages, ctx):
                if m == "vps1":
                    raise OSError("connection refused")
                return inner(messages, ctx)
            return model

        res = run_sim("clean", factory, concurrency=5, seed=0, max_model_errors=10)
        self.assertEqual(res.outcome, "incomplete")
        self.assertIn("for vps1", res.stop_reason)

    def test_a_cut_off_response_is_a_model_error(self):
        import http.server
        import socket

        from relay.llm import DirectModel, ModelError

        class Cut(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Length", "1000")
                self.end_headers()
                self.wfile.write(b'{"choices": [')
                self.wfile.flush()
                self.connection.shutdown(socket.SHUT_RDWR)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), Cut)
        t = threading.Thread(target=srv.handle_request, daemon=True)
        t.start()
        try:
            model = DirectModel(f"http://127.0.0.1:{srv.server_address[1]}/v1", "m", "rack2", timeout_s=5)
            with self.assertRaises(ModelError):
                model([{"role": "user", "content": "hi"}], {})
        finally:
            t.join(5)
            srv.server_close()

    def test_too_many_model_errors_end_the_run(self):
        def factory(m):
            def model(messages, ctx):
                raise OSError("HTTP Error 404: Not Found")
            return model

        res = run_sim("clean", factory, concurrency=5, seed=0, max_model_errors=10)
        self.assertEqual(res.outcome, "incomplete")
        self.assertIn("404", res.stop_reason)

    def test_limits_end_a_run_early(self):
        res = run_sim("clean", scripted("clean"), concurrency=5, seed=0, max_turns=20)
        self.assertEqual(res.outcome, "incomplete")
        self.assertEqual(res.stop_reason, "max_turns 20")
        self.assertLessEqual(res.model_turns, 20)


if __name__ == "__main__":
    unittest.main()
