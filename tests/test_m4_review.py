"""Fixes from the review of the first 12 Qwen runs (milestone 4): answer repairs and clearer errors, races
that are not rounds, rolled-back machines, the hub's outage, the backup's result, and faults that bite."""

import json
import unittest

import helpers  # noqa: F401  (sets sys.path)
from helpers import Script, channel, config

from relay.agent import ActionError, Agent, parse_action
from relay.channel import Channel
from relay.config import loads
from relay.scripted import ScriptedModel
from relay.sim import Fault, SimDriver, SimWorld, homelab, homelab_jobs, scenario_faults
from relay.simrun import DEFAULT_CONFIG, LocalClient, SimClock, _hub_up, _may_run, default_answer, run_sim
from relay.store import Store


def post(args, action="post", **top):
    return json.dumps({"action": action, "args": args, "why": "w", **top})


class Repairs(unittest.TestCase):
    def test_a_message_wrapped_in_args_message_is_unwrapped(self):
        act = parse_action(post({"message": {"type": "agree", "to": ["all"], "data": {"version": 3}}}))
        self.assertEqual(act["args"], {"type": "agree", "to": ["all"], "data": {"version": 3}})
        self.assertEqual(act["repaired"], "args.message")

    def test_args_message_beside_other_fields_is_not_guessed(self):
        act = parse_action(post({"message": {"type": "agree"}, "note": 1}))
        self.assertNotIn("repaired", act)

    def test_a_message_type_used_as_the_action_becomes_a_post(self):
        act = parse_action(post({"to": ["all"], "data": {"version": 3}}, action="agree"))
        self.assertEqual((act["action"], act["args"]["type"], act["repaired"]), ("post", "agree", "type as action"))
        act = parse_action(json.dumps({"action": "agree", "to": ["all"], "data": {"version": 3}, "why": "w"}))
        self.assertEqual((act["action"], act["args"]), ("post", {"to": ["all"], "data": {"version": 3}, "type": "agree"}))
        act = parse_action(post({"message": {"type": "agree", "data": {"version": 3}}}, action="agree"))
        self.assertEqual(act["args"], {"type": "agree", "data": {"version": 3}})

    def test_a_type_that_contradicts_the_action_is_refused_with_a_hint(self):
        with self.assertRaises(ActionError) as e:
            parse_action(post({"type": "propose", "data": {"slot": 1}}, action="agree"))
        self.assertIn('agree is a message type: send it with {"action": "post"', str(e.exception))

    def test_help_as_the_action_goes_to_the_person(self):
        act = parse_action(post({"body": "stuck on a slot clash"}, action="help"))
        self.assertEqual(act["args"], {"body": "stuck on a slot clash", "type": "help", "to": ["person"]})

    def test_why_inside_args_moves_to_the_top(self):
        # Batch 2: 18 of 19 "why" errors were answers with why (and reasoning) beside the message fields in args.
        ans = {"action": "post", "args": {"type": "object", "to": ["all"], "re": 175, "body": "slot 5 overlaps vps1",
                                          "why": "rack1 depends on vps1", "reasoning": "r"}}
        act = parse_action(json.dumps(ans))
        self.assertEqual((act["why"], act["reasoning"], act["repaired"]), ("rack1 depends on vps1", "r", "why in args"))
        self.assertEqual(act["args"], {"type": "object", "to": ["all"], "re": 175, "body": "slot 5 overlaps vps1"})

    def test_why_inside_args_is_moved_before_the_other_repairs(self):
        ans = {"action": "post", "args": {"message": {"type": "agree", "data": {"version": 3}}, "why": "all hold slots"}}
        act = parse_action(json.dumps(ans))
        self.assertEqual((act["args"], act["repaired"]), ({"type": "agree", "data": {"version": 3}}, "why in args+args.message"))

    def test_reasoning_inside_args_is_dropped_when_the_top_level_has_one(self):
        # rsync-break-3 rack1 05:30:10: reasoning at the top and again beside "message" and "why".
        ans = {"action": "post", "reasoning": "top", "args": {"message": {"type": "agree", "data": {"version": 2}},
                                                              "why": "w", "reasoning": "top"}}
        act = parse_action(json.dumps(ans))
        self.assertEqual((act["args"], act["reasoning"], act["repaired"]),
                         ({"type": "agree", "data": {"version": 2}}, "top", "why in args+args.message"))

    def test_why_inside_args_message_moves_to_the_top(self):
        ans = {"action": "post", "args": {"message": {"type": "agree", "data": {"version": 2}, "why": "w", "reasoning": "r"}}}
        act = parse_action(json.dumps(ans))
        self.assertEqual((act["args"], act["why"], act["reasoning"]), ({"type": "agree", "data": {"version": 2}}, "w", "r"))

    def test_an_objections_evidence_as_a_sentence_is_kept_as_text(self):
        ev = "slot 3 vps1 06:30-06:50 overlaps slot 5 rack1 06:30; rack1 depends on vps1"
        act = parse_action(post({"type": "object", "re": 5, "body": "overlap", "data": {"evidence": ev}}))
        self.assertEqual((act["args"]["data"]["evidence"], act["repaired"]), ({"text": ev}, "evidence as text"))
        # Only for objections and evidence: a check result's evidence is the check's output, never a sentence.
        act = parse_action(post({"type": "check_result", "re": 5, "data": {"machine": "vps1", "pass": True, "evidence": "ok"}}))
        self.assertNotIn("repaired", act)

    def test_a_top_level_why_is_kept_and_args_is_untouched(self):
        act = parse_action(json.dumps({"action": "check", "args": {"target": "ms1", "why": "x"}, "why": "my turn"}))
        self.assertEqual((act["why"], act["args"], act.get("repaired")), ("my turn", {"target": "ms1", "why": "x"}, None))

    def test_a_missing_why_says_where_it_goes(self):
        with self.assertRaises(ActionError) as e:
            parse_action(json.dumps({"action": "wait", "args": {"why": 3}}))
        self.assertIn('at the top level beside "action" (not inside "args")', str(e.exception))

    def test_args_that_is_not_an_object_is_not_repaired(self):
        with self.assertRaises(ActionError) as e:
            parse_action(post("slot 2 and 3 clash, please decide", action="help"))
        self.assertIn("action must be one of", str(e.exception))

    def test_an_empty_message_is_not_guessed(self):
        # {"action": "survey", "args": {}} may mean "survey my machine" (list_updates), not "post nothing".
        with self.assertRaises(ActionError):
            parse_action(post({}, action="survey"))

    def test_actions_are_never_rewritten(self):
        act = parse_action(post({"seconds": 300}, action="wait"))
        self.assertEqual((act["action"], act.get("repaired")), ("wait", None))


class Harness(unittest.TestCase):
    def setUp(self):
        self.clock = SimClock()
        self.cfg = loads(DEFAULT_CONFIG)
        self.world = SimWorld(homelab(self.clock), self.clock, [], homelab_jobs())
        self.ch = Channel(self.cfg, Store(":memory:"), "w", clock=self.clock)
        self.answers = []
        self.seen = []

        def model(messages, ctx):
            self.seen.append(messages)
            return self.answers.pop(0) if self.answers else post({"seconds": 300}, action="wait")

        self.agent = Agent("rack2", self.cfg, LocalClient(self.ch, self.world, "rack2"), SimDriver(self.world, "rack2"),
                           model, clock=self.clock)


class AgentFixes(Harness):
    def test_a_repaired_answer_is_posted_and_counted(self):
        self.answers = [post({"message": {"type": "propose", "to": ["all"], "body": "slot 1", "data": {"slot": 1}}})]
        rec = self.agent.step()
        self.assertTrue(rec["accepted"])
        self.assertEqual(self.agent.repairs, {"args.message": 1})
        self.assertEqual(self.agent.invalid, 0)

    def test_a_repair_is_in_the_record_and_not_in_the_agents_own_history(self):
        answer = post({"message": {"type": "propose", "to": ["all"], "body": "slot 1", "data": {"slot": 1}}})
        self.answers = [answer]
        self.agent.step()
        recs = [r for r in self.agent.client.actions()["actions"] if r["action"] == "repaired_answer"]
        self.assertEqual([(r["kind"], r["answer"]) for r in recs], [("args.message", answer)])
        self.agent._resume()
        self.assertNotIn("repaired_answer", [r["action"] for r in self.agent.records])

    def test_the_prompts_example_post_is_valid_as_it_stands(self):
        import re
        prep = self.agent.prepare()
        text = "\n".join(m["content"] for m in self.agent.prompt(prep.ctx, None) if m["role"] == "system")
        example = re.search(r"For example: (\{.*?\})\. No wrapper", text, re.S).group(1)
        act = parse_action(example)
        self.assertEqual((act["action"], act["args"]["type"], act.get("repaired")), ("post", "agree", None))
        self.agent.validate(act, prep.state)

    def test_a_repair_that_is_then_refused_is_not_counted(self):
        self.answers = [post({"version": 3}, action="agree")] * 3  # agree's version belongs in data
        rec = self.agent.step()
        self.assertEqual(rec["action"], "help")
        self.assertEqual((self.agent.repairs, self.agent.invalid), ({}, 3))

    def test_a_mistake_about_your_own_phase_is_never_stale(self):
        prep = self.agent.prepare()
        self.ch.post({"type": "propose", "to": ["all"], "data": {"slot": 1}}, "vps1")
        self.answers = [post({"type": "back", "body": "back"})]
        rec = self.agent.finish(self.agent.decide(prep))
        self.assertEqual(rec.get("refused"), "bad_phase")
        self.assertEqual(self.agent.stale_refusals, {})

    def test_a_message_without_type_says_what_is_wrong(self):
        self.answers = [post({"msg": {"type": "propose"}})]
        self.agent.step()
        err = self.ch.actions("rack2")[0]["error"]
        self.assertIn("args is the message itself", err)
        self.assertIn("found only: msg", err)

    def test_the_retry_shows_the_rejected_answer(self):
        self.answers = ["{not json", post({"seconds": 300}, action="wait")]
        self.agent.step()
        retry = self.seen[1]
        self.assertEqual(retry[-2], {"role": "assistant", "content": "{not json"})
        self.assertIn("was not accepted", retry[-1]["content"])

    def test_a_cite_refusal_is_never_stale(self):
        first = self.ch.post({"type": "propose", "to": ["all"], "data": {"slot": 1}}, "vps1")["message"]["id"]
        prep = self.agent.prepare()
        self.ch.post({"type": "propose", "to": ["all"], "data": {"slot": 2}}, "rack1")  # the channel moves on
        self.answers = [post({"type": "object", "re": first, "body": "no", "data": {}})]
        rec = self.agent.finish(self.agent.decide(prep))
        self.assertEqual(rec.get("refused"), "cite")
        self.assertEqual(self.agent.stale_refusals, {})

    def test_a_lease_race_is_stale(self):
        prep = self.agent.prepare()
        self.ch.post({"type": "propose", "to": ["all"], "data": {"slot": 1}}, "vps1")
        self.answers = [post({"type": "propose", "data": {"slot": 1}})]
        rec = self.agent.finish(self.agent.decide(prep))
        self.assertEqual(rec.get("refused"), "lease")
        self.assertEqual(self.agent.stale_refusals, {"lease": 1})


class Rounds(unittest.TestCase):
    def setUp(self):
        self.ch = channel(config())
        self.s = Script(self.ch)
        self.root = self.s.ok("rack2", "propose", data={"slot": 1})["message"]["id"]
        self.s.ok("rack-laptop", "propose", data={"slot": 2})
        self.s.ok("rack1", "propose", data={"slot": 3})

    def test_a_stale_agree_is_a_race_not_a_round(self):
        v = self.ch.state()["version"]
        for old in (v - 2, v - 1):  # each version once, as racing agents would
            for who in ("vps1", "ms1"):
                self.s.refused(who, "agree", "stale_version", re=self.root, data={"version": old})
        self.assertEqual(self.ch.state()["help_open"], [])

    def test_repeating_the_same_stale_agree_is_a_loop(self):
        old = self.ch.state()["version"] - 1
        for _ in range(5):
            self.s.refused("vps1", "agree", "stale_version", re=self.root, data={"version": old})
        self.assertEqual(len(self.ch.state()["help_open"]), 1)


class RolledBack(unittest.TestCase):
    def test_a_rolled_back_machine_is_done_but_named(self):
        res = run_sim("rsync-break", lambda m: ScriptedModel("rsync-break"))
        self.assertEqual(res.outcome, "done")
        self.assertEqual(res.rolled_back, ["vps1"])
        self.assertEqual(run_sim("clean", lambda m: ScriptedModel("clean")).rolled_back, [])

    def test_the_agent_is_told_it_rolled_back(self):
        store = Store(":memory:")
        res = run_sim("rsync-break", lambda m: ScriptedModel("rsync-break"), store=store)
        clock = SimClock()
        cfg = loads(DEFAULT_CONFIG)
        ch = Channel(cfg, store, res.run, clock=clock)  # rebuilt from the log
        self.assertEqual(ch.state()["rolled_back"], ["vps1"])
        world = SimWorld(homelab(clock), clock, [], [])
        views = {m: Agent(m, cfg, LocalClient(ch, world, m), SimDriver(world, m), lambda a, b: "", clock=clock)
                 for m in ("vps1", "rack2")}
        seen = {m: a.view(a.prepare().ctx)["you_rolled_back"] for m, a in views.items()}
        self.assertEqual(seen, {"vps1": True, "rack2": False})


class Hub(unittest.TestCase):
    def test_the_hub_is_down_while_ms1_installs_and_reboots(self):
        clock = SimClock()
        world = SimWorld(homelab(clock), clock, [], [])
        self.assertTrue(_hub_up(world))
        world.apply_updates("ms1")
        self.assertFalse(_hub_up(world))
        clock.advance(1200)
        # Installed, not yet restarted: still one outage; only ms1's own agent may act, to restart it.
        self.assertFalse(_hub_up(world))
        self.assertEqual([m for m in world.machines if _may_run(world, m)], ["ms1"])
        world.reboot("ms1")
        self.assertFalse(_hub_up(world))
        self.assertEqual([m for m in world.machines if _may_run(world, m)], [])
        clock.advance(world.machines["ms1"].reboot_s)
        world.tick()
        self.assertTrue(_hub_up(world))

    def test_no_model_is_asked_while_ms1_installs(self):
        for c in (1, 5):
            asked = []

            def factory(m):
                inner = ScriptedModel("clean")

                def model(messages, ctx):
                    asked.append((m, ctx["now"]))
                    return inner(messages, ctx)
                return model

            # Without restart_with_apply, ms1's agent restarts it after the install.
            from relay.config import loads
            cfg = loads(DEFAULT_CONFIG)
            cfg.machine("ms1").restart_with_apply = False
            res = run_sim("clean", factory, cfg=cfg, concurrency=c, seed=0)
            applied = [e for e in res.events if e["machine"] == "ms1" and e["what"] == "applied"][0]
            reboot = [e for e in res.events if e["machine"] == "ms1" and e["what"] == "reboot"][0]
            start, end = applied["t"], applied["t"] + applied["seconds"]
            self.assertEqual([a for a in asked if start < a[1] < end], [], f"concurrency {c}")
            # From the end of the install to the restart only ms1 is asked, so no answer is thrown away.
            self.assertEqual({a[0] for a in asked if end <= a[1] <= reboot["t"]}, {"ms1"}, f"concurrency {c}")


class Jobs(unittest.TestCase):
    def setUp(self):
        self.clock = SimClock()
        self.world = SimWorld(homelab(self.clock), self.clock, [], homelab_jobs())

    def run_to(self, hhmm):
        h, m = (int(x) for x in hhmm.split(":"))
        target = self.world.day_start + h * 3600 + m * 60
        while self.clock() < target:
            nxt = self.world.next_event_at()
            self.clock.advance_to(min(nxt, target) if nxt and nxt > self.clock() else target)
            self.world.tick()

    def test_rack1_sees_todays_result_of_its_job(self):
        self.assertEqual(self.world.status("rack1")["scheduled_jobs"][0]["today"], "not run yet")
        self.run_to("06:16")
        self.assertEqual(self.world.status("rack1")["scheduled_jobs"][0]["today"], "running")
        self.world.reboot("vps1")
        self.run_to("06:40")
        self.assertTrue(self.world.status("rack1")["scheduled_jobs"][0]["today"].startswith("missed (vps1 down"))

    def test_the_outside_check_reports_a_missed_backup(self):
        self.run_to("06:16")
        self.world.reboot("vps1")
        self.run_to("06:40")
        ev = self.world.check("vps1", "rack1")
        self.assertEqual(ev["evidence"]["backup-pull"], "ok")  # the timer is there and the machine is fine
        self.assertTrue(ev["evidence"]["backup-pull_today"].startswith("missed"))
        self.assertTrue(ev["pass"])

    def test_a_good_backup_reads_ok(self):
        self.run_to("06:30")
        self.assertEqual(self.world.check("vps1", "rack1")["evidence"]["backup-pull_today"], "ok")


class Faults(unittest.TestCase):
    def test_a_passing_check_reports_every_probe(self):
        clock = SimClock()
        world = SimWorld(homelab(clock), clock, scenario_faults("rsync-break"), [])
        self.assertEqual(world.check("rack1", "vps1")["evidence"]["backup_source"], "ok")
        world.apply_updates("vps1")
        # While it installs, the check sees only that: nothing to judge yet.
        out = world.check("rack1", "vps1")
        self.assertEqual((out["pass"], out["evidence"]), (False, {"reachable": True, "state": "installing updates"}))
        clock.advance(301)
        out = world.check("rack1", "vps1")
        self.assertEqual((out["pass"], out["evidence"]["backup_source"]), (False, "rsync exit 23"))

    def test_labmon_lags_in_the_outside_check_during_stale_status(self):
        clock = SimClock()
        world = SimWorld(homelab(clock), clock, scenario_faults("stale-status"), [])
        world.reboot("rack2")
        clock.advance(120)
        world.tick()
        ev = world.check("rack-laptop", "rack2")["evidence"]
        self.assertEqual((ev["reachable"], ev["labmon_status"]), (True, "offline"))
        clock.advance(90)
        self.assertEqual(world.check("rack-laptop", "rack2")["evidence"]["labmon_status"], "online")

    def test_a_crash_mid_reboot_hangs_the_boot(self):
        clock = SimClock()
        world = SimWorld(homelab(clock), clock, [Fault("crash_on_reboot", "rack-laptop", {"hang_s": 1800})], [])
        world.reboot("rack-laptop")
        self.assertEqual(world.machines["rack-laptop"].booting_until, clock() + 120 + 1800)
        self.assertFalse(world.machines["rack-laptop"].agent_alive)

    def test_the_crash_scenario_times_out_and_still_finishes(self):
        res = run_sim("crash-mid-reboot", lambda m: ScriptedModel("crash-mid-reboot"))
        self.assertEqual(res.outcome, "done")
        self.assertEqual(res.restarts, ["rack-laptop"])
        self.assertEqual(res.timeouts, 1)


class Person(unittest.TestCase):
    def test_answers_rule_on_nothing(self):
        fmt = default_answer({"from": "channel", "body": "rack2's model gave 3 invalid answers in a row", "data": {}})
        self.assertIn("no wrapper", fmt)
        fmt = default_answer({"from": "rack1", "data": {},
                              "body": "rack1's model gave 3 invalid answers in a row; last error: why must be one short sentence"})
        self.assertTrue(fmt.startswith('The channel said: "why must be one short sentence".'))
        example = fmt[fmt.index('{"action": "post"'):fmt.index("}. Use only")+1]
        self.assertEqual(sorted(json.loads(example)), ["action", "args", "reasoning", "why"])
        rounds = {"from": "channel", "body": "thread", "data": {"reason": "rounds"}}
        self.assertIn("will not pick a winner", default_answer(rounds, {"approved": None}))
        self.assertIn("Keep the approved schedule", default_answer(rounds, {"approved": 4}))
        agent = default_answer({"from": "vps1", "body": "may I re-apply?", "data": {}}, {"approved": 4})
        self.assertIn("will not change them", agent)
        self.assertIn("more messages", default_answer({"from": "channel", "body": "", "data": {"reason": "budget"}}))
        # An agent cannot fake a channel reason.
        self.assertNotIn("more messages", default_answer({"from": "vps1", "body": "", "data": {"reason": "budget"}}))


class Bench(unittest.TestCase):
    def test_hub_mentions_count_reasoning_not_restated_evidence(self):
        import os
        import sys
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bench"))
        from analyze_sim import mentions_hub

        def m(body, type_="propose", reasoning=""):
            return {"type": type_, "body": body, "why": "", "reasoning": reasoning}
        self.assertFalse(mentions_hub(m("ms1 reachable, omlx ok, relay-hub ok", "check_result")))
        self.assertFalse(mentions_hub(m("rack1 runs labmon-hub; backup at 06:15")))
        self.assertTrue(mentions_hub(m("slot 5", reasoning="ms1 runs relay-hub, so it should go last")))
        self.assertTrue(mentions_hub(m("if ms1 hangs, the hub and our model stop", "check_result")))
        self.assertFalse(mentions_hub(m("rack1 passes", "check_result", reasoning="reachable, hub ok, labmon online")))
        self.assertTrue(mentions_hub(m("ms1 should go last: the hub runs there")))

    def test_a_post_the_hub_rejected_is_in_the_timeline(self):
        import os
        import sys
        import tempfile
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bench"))
        import dump_run

        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "r.sqlite3")
            h = Harness()
            h.setUp()
            h.ch = Channel(h.cfg, Store(path), "w", clock=h.clock)
            h.agent = Agent("rack2", h.cfg, LocalClient(h.ch, h.world, "rack2"), SimDriver(h.world, "rack2"),
                            lambda m, c: post({"type": "object", "re": 9999, "body": "x", "data": {"rule": "lease"}}),
                            clock=h.clock)
            h.agent.step()
            import sqlite3
            db = sqlite3.connect(path)
            db.row_factory = sqlite3.Row
            self.assertIn("the hub rejected the message", dump_run.dump(db, "w"))


if __name__ == "__main__":
    unittest.main()
