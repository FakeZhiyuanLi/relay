"""Services that move to another machine during their home's slot, so they stay up (simulation only)."""

import unittest

from helpers import FIVE, Clock, Script, channel

from relay.channel import replay_state
from relay.config import ConfigError, loads
from relay.sim import Fault, SimService, SimWorld, homelab
from relay.simrun import DEFAULT_CONFIG, SimClock


def world(faults=None):
    clock = SimClock()
    w = SimWorld(homelab(clock), clock, faults or [], [])
    for n in ("rack2", "rack-laptop"):
        w.machines[n].capacity = 2
    w.add_service(SimService("env-faas", "rack2", data="local", copy_s=180))
    w.add_service(SimService("env-diayn", "rack-laptop", data="local", copy_s=180))
    w.tick()
    return clock, w


class Config(unittest.TestCase):
    SVC = """
[[service]]
name = "env-faas"
home = "rack2"
data = "local"
copy_minutes = 3
"""

    def test_a_service_needs_room_at_home(self):
        with self.assertRaises(ConfigError):
            loads(DEFAULT_CONFIG + self.SVC)  # rack2 has capacity 0 there
        cfg = loads(DEFAULT_CONFIG.replace('name = "rack2"', 'name = "rack2"\ncapacity = 2') + self.SVC)
        self.assertEqual((cfg.services[0].home, cfg.services[0].copy_minutes), ("rack2", 3))

    def test_bad_values_are_refused(self):
        base = DEFAULT_CONFIG.replace('name = "rack2"', 'name = "rack2"\ncapacity = 2')
        for old, new in (('data = "local"', 'data = "remote"'), ('home = "rack2"', 'home = "nowhere"'),
                         ('copy_minutes = 3', 'copy_minutes = -1')):
            with self.assertRaises(ConfigError):
                loads(base + self.SVC.replace(old, new))


class World(unittest.TestCase):
    def test_a_copy_keeps_the_old_instance_serving_and_checks_say_copying(self):
        clock, w = world()
        self.assertTrue(w.start_service("rack-laptop", "env-faas")["ok"])
        self.assertTrue(w.blocked("rack-laptop"))
        self.assertFalse(w.installing("rack-laptop"))  # copying is not installing: its own services serve
        self.assertEqual(w.check("rack1", "rack-laptop", "env-faas")["evidence"]["env-faas"], "copying")
        self.assertTrue(w.check("rack1", "rack-laptop")["pass"])  # the machine check is unaffected
        clock.advance(180)
        w.tick()
        self.assertTrue(w.check("rack1", "rack-laptop", "env-faas")["pass"])
        self.assertEqual(w.services["env-faas"].active, "rack2")  # traffic moves only when confirmed

    def test_a_confirmed_move_switches_traffic_and_the_home_patches_with_no_downtime(self):
        clock, w = world()
        w.start_service("rack-laptop", "env-faas")
        clock.advance(180)
        w.tick()
        w.sync_services({"env-faas": {"host": "rack-laptop", "hosts": ["rack-laptop"]}})
        self.assertEqual((w.services["env-faas"].active, sorted(w.services["env-faas"].instances)),
                         ("rack-laptop", ["rack-laptop"]))
        w.apply_updates("rack2")
        clock.advance(900)
        w.tick()
        w.reboot("rack2")
        clock.advance(120)
        w.tick()
        self.assertEqual(w.services_summary()["env-faas"]["downtime_s"], 0)

    def test_without_a_standby_a_service_is_down_while_its_host_installs_and_reboots(self):
        clock, w = world()
        w.apply_updates("rack-laptop")
        clock.advance(900)
        w.tick()
        w.reboot("rack-laptop")
        clock.advance(500)  # the clock jumps past the boot: the interval still ends at the boot
        w.tick()
        s = w.services_summary()["env-diayn"]
        self.assertEqual(s["downtime_by_cause"], {"host_installing": 900.0, "host_rebooting": 120.0})

    def test_a_ready_standby_takes_over_when_the_active_host_installs(self):
        clock, w = world()
        w.start_service("rack-laptop", "env-faas")
        clock.advance(200)
        w.tick()
        w.apply_updates("rack2")  # not confirmed yet, but a ready standby exists: failover
        self.assertEqual(w.services["env-faas"].active, "rack-laptop")
        self.assertEqual(w.services_summary()["env-faas"]["downtime_s"], 0)

    def test_capacity_and_idempotence(self):
        clock, w = world()
        w.add_service(SimService("env-x", "rack-laptop", data="stateless"))
        w.services["env-x"].instances = {"rack-laptop": w.services["env-diayn"].instances["rack-laptop"].__class__(0.0)}
        out = w.start_service("rack-laptop", "env-faas")
        self.assertFalse(out["ok"])
        self.assertIn("no room", out["error"])
        self.assertTrue(w.start_service("rack-laptop", "env-diayn")["running"])  # already there: ok

    def test_a_broken_copy_fails_its_check_and_never_serves(self):
        clock, w = world([Fault("breaks_service", "rack-laptop", {"service": "env-faas"})])
        w.start_service("rack-laptop", "env-faas")
        clock.advance(180)
        w.tick()
        self.assertEqual(w.check("rack2", "rack-laptop", "env-faas")["evidence"]["env-faas"], "failed")
        w.sync_services({"env-faas": {"host": "rack2", "hosts": ["rack2"]}})  # rolled back: the copy stops
        self.assertEqual(sorted(w.services["env-faas"].instances), ["rack2"])
        self.assertEqual(w.services_summary()["env-faas"]["downtime_s"], 0)

    def test_facts_list_the_services_a_machine_runs(self):
        clock, w = world()
        names = [s["name"] for s in w.facts("rack2")["services"]]
        self.assertIn("env-faas", names)


# rack2 and rack-laptop run one environment each and have room for two; the order is rack2 first.
SVC = FIVE.replace('name = "rack2"', 'name = "rack2"\ncapacity = 2').replace(
    'name = "rack-laptop"', 'name = "rack-laptop"\ncapacity = 2') + """
[[service]]
name = "env-faas"
home = "rack2"
data = "local"
copy_minutes = 3

[[service]]
name = "env-diayn"
home = "rack-laptop"
data = "local"
copy_minutes = 3
"""
ORDER2 = ["rack2", "rack-laptop", "vps1", "rack1", "ms1"]


def of_type(out, mtype):
    return [m for m in out if m["type"] == mtype]


class Rules(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.ch = channel(loads(SVC), clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved(ORDER2)

    def push(self, svc="env-faas", frm="rack2", to="rack-laptop", passes=True):
        self.s.ok(frm, "move_service", data={"service": svc, "to": to})
        out = self.s.ok(to, "service_moved", data={"service": svc})
        req = of_type(out["derived"], "check_request")[0]
        res = self.s.ok(req["to"][0], "check_result", re=req["id"],
                        data={"machine": to, "service": svc, "pass": passes, "evidence": {svc: "ok" if passes else "failed"}})
        return req, res

    def test_a_machine_that_runs_a_service_may_not_go_down(self):
        out = self.s.refused("rack2", "going_down", "services_held")
        self.assertIn("still holds env-faas (runs here)", out["message"]["body"])

    def test_a_push_is_checked_by_a_third_machine_and_frees_the_slot(self):
        req, _ = self.push()
        self.assertEqual(req["to"], ["rack1"])  # rack-laptop's checker is rack2, which asked for the move
        self.assertEqual(req["data"]["kind"], "service")
        st = self.ch.state()
        self.assertEqual(st["services"]["env-faas"]["host"], "rack-laptop")
        self.assertEqual(st["phases"]["rack-laptop"], "pending")  # a service check is not a machine check
        self.assertEqual(st["room"], {"rack2": 2, "rack-laptop": 0})  # room is kept for env-faas once rack2 is done
        self.s.ok("rack2", "going_down")

    def test_moves_need_a_host_room_and_a_target_that_can_take_it(self):
        self.s.refused("rack-laptop", "move_service", "not_host", data={"service": "env-faas", "to": "rack2"})
        self.s.refused("rack2", "move_service", "move_target", data={"service": "env-faas", "to": "rack1"})  # capacity 0
        self.s.refused("rack-laptop", "move_service", "move_early", data={"service": "env-diayn", "to": "rack2"})  # not its slot
        self.s.ok("rack2", "move_service", data={"service": "env-faas", "to": "rack-laptop"})
        self.s.refused("rack2", "move_service", "move_open", data={"service": "env-faas", "to": "rack-laptop"})
        self.s.refused("rack2", "going_down", "services_held")  # a move from it is open
        self.s.refused("vps1", "going_down", "checker_first")

    def test_capacity_counts_open_moves(self):
        cfg = loads(SVC.replace('name = "rack-laptop"\ncapacity = 2', 'name = "rack-laptop"\ncapacity = 1'))
        ch = channel(cfg, clock=self.clock)
        s = Script(ch)
        s.scheduled_and_approved(ORDER2)
        out = s.refused("rack2", "move_service", "capacity", data={"service": "env-faas", "to": "rack-laptop"})
        self.assertEqual(out["message"]["data"]["room"], 0)

    def test_a_failed_copy_is_rolled_back_before_anything_is_patched(self):
        self.push(passes=False)
        st = self.ch.state()["services"]["env-faas"]
        self.assertEqual((st["host"], st["stray"]), ("rack2", "rack-laptop"))
        self.s.refused("rack2", "going_down", "services_held")
        self.s.refused("rack2", "move_service", "move_open", data={"service": "env-faas", "to": "rack-laptop"})
        self.s.refused("rack-laptop", "move_back", "not_host", data={"service": "env-faas"})
        out = self.s.ok("rack2", "move_back", data={"service": "env-faas"})  # the rollback
        self.assertIsNone(self.ch.state()["services"]["env-faas"]["stray"])
        helps = [d for d in out["derived"] if d["type"] == "help"]  # no machine is left with room: the person
        self.s.refused("rack2", "move_service", "move_failed", data={"service": "env-faas", "to": "rack-laptop"})
        again = self.s.refused("rack2", "going_down", "services_held")
        self.assertEqual(of_type(again["derived"], "help"), [])  # asked once
        self.assertEqual([(h["data"]["reason"], h["data"]["services"]) for h in helps], [("services_held", ["env-faas"])])
        out = self.s.refused("person", "answer", "cite", re=helps[0]["id"], body="ok")  # it needs a decision
        self.assertIn('"down"', out["message"]["body"])
        self.s.ok("person", "answer", re=helps[0]["id"], data={"decision": "down"}, body="Let it go down.")
        self.s.ok("rack2", "going_down")

    def test_the_home_takes_its_service_back_after_its_own_check(self):
        self.push()
        self.s.refused("rack2", "move_back", "move_target", data={"service": "env-faas"})  # not done yet
        self.s.ok("rack2", "going_down")
        out = self.s.ok("rack2", "back")
        req = of_type(out["derived"], "check_request")[0]
        self.s.refused("rack2", "move_back", "move_target", data={"service": "env-faas"})  # awaiting its check
        out = self.s.ok("rack-laptop", "check_result", re=req["id"], data={"machine": "rack2", "pass": True, "evidence": {"a": 1}})
        self.assertIn("return", [e["kind"] for e in self.ch.state()["expecting"]])
        self.s.refused("rack-laptop", "going_down", "services_held")  # it holds rack2's service
        self.s.ok("rack2", "move_back", data={"service": "env-faas"})
        out = self.s.ok("rack2", "service_moved", data={"service": "env-faas"})
        req = of_type(out["derived"], "check_request")[0]
        self.assertNotIn(req["to"][0], ("rack2", "rack-laptop"))
        self.s.ok(req["to"][0], "check_result", re=req["id"],
                  data={"machine": "rack2", "service": "env-faas", "pass": True, "evidence": {"env-faas": "ok"}})
        self.assertEqual(self.ch.state()["services"]["env-faas"]["host"], "rack2")
        self.assertTrue(self.ch.referee.services_settled())
        self.s.refused("rack-laptop", "going_down", "services_held")  # now its own env-diayn holds it

    def test_a_guest_goes_home_before_its_host_moves_services_out(self):
        self.push()
        self.s.patch("rack2")
        self.s.refused("rack-laptop", "move_service", "guests_first", data={"service": "env-diayn", "to": "rack2"})

    def test_no_machine_goes_down_while_a_move_is_open(self):
        cfg = loads(SVC)
        ch = channel(cfg, clock=self.clock)
        s = Script(ch)
        s.scheduled_and_approved(["rack2", "vps1", "rack-laptop", "rack1", "ms1"])
        Rules.push(type("T", (), {"s": s})())  # rack2 moves env-faas to rack-laptop in its slot
        s.patch("rack2")
        # env-faas goes home to rack2 before anything else goes down.
        out = s.refused("vps1", "going_down", "moves_open")
        self.assertIn("env-faas goes home to rack2 first", out["message"]["body"])

    def test_a_service_check_leaves_the_host_machine_alone(self):
        self.push()
        self.s.patch("rack2")
        self.s.ok("rack2", "move_back", data={"service": "env-faas"})
        self.s.ok("rack2", "service_moved", data={"service": "env-faas"})
        st = self.ch.state()
        self.assertEqual((st["phases"]["rack2"], st["check_requests"]), ("done", []))
        self.assertEqual(len(st["service_checks"]), 1)

    def test_a_late_move_asks_the_person_and_skip_drops_it(self):
        self.s.ok("rack2", "move_service", data={"service": "env-faas", "to": "rack-laptop"})
        self.clock.advance(601)
        h = [m for m in of_type(self.ch.tick(), "help") if m["data"]["reason"] == "move"][0]
        self.s.ok("person", "answer", re=h["id"], data={"decision": "skip"}, body="Drop it.")
        st = self.ch.state()["services"]["env-faas"]
        self.assertEqual((st["host"], st["move"]), ("rack2", None))

    def test_an_unanswered_service_check_is_asked_of_another_machine(self):
        self.s.ok("rack2", "move_service", data={"service": "env-faas", "to": "rack-laptop"})
        first = of_type(self.s.ok("rack-laptop", "service_moved", data={"service": "env-faas"})["derived"], "check_request")[0]
        self.clock.advance(601)
        again = of_type(self.ch.tick(), "check_request")
        self.assertEqual(len(again), 1)
        self.assertNotIn(again[0]["to"][0], (first["to"][0], "rack2", "rack-laptop"))

    def test_service_messages_are_never_refused_for_the_budget(self):
        self.push()
        self.s.patch("rack2")
        self.ch.referee.state.sent["rack2"] = 10_000
        self.s.ok("rack2", "move_back", data={"service": "env-faas"})
        self.s.ok("rack2", "service_moved", data={"service": "env-faas"})
        self.s.refused("rack2", "propose", "budget", data={"slot": 1})

    def test_a_run_without_services_refuses_moves(self):
        ch = channel()
        Script(ch).refused("rack2", "move_service", "sender", data={"service": "x", "to": "rack1"})

    def test_a_replay_reaches_the_same_state(self):
        self.push(passes=False)
        self.s.ok("rack2", "move_back", data={"service": "env-faas"})
        live = self.ch.state()
        replayed = replay_state(self.ch.cfg, self.ch.store.messages("test"))
        self.assertEqual(replayed["services"], live["services"])


class Scenarios(unittest.TestCase):
    """The three scenarios with the scripted model: the same outcome at concurrency 1 and 5, any order."""

    EXPECT = {
        "service-migration": ({}, {"env-faas": 0.0, "env-diayn": 0.0}),
        "migration-capacity": ({"services_held": 2}, {"env-faas": 1020.0, "env-ci": 0.0, "env-diayn": 0.0, "env-web": 1020.0}),
        "migration-fails": ({"services_held": 1}, {"env-faas": 1020.0, "env-diayn": 0.0}),
    }

    def run_one(self, scenario, **kw):
        from relay.scripted import ScriptedModel
        from relay.simrun import run_sim
        from relay.store import Store
        store = Store(":memory:")
        res = run_sim(scenario, lambda m: ScriptedModel(scenario), store=store, run="r", max_steps=800, **kw)
        return res, store

    def test_each_scenario_ends_as_designed(self):
        from collections import Counter
        for scenario, (helps, downtime) in self.EXPECT.items():
            for kw in ({}, {"concurrency": 5, "seed": 0}, {"concurrency": 5, "seed": 1}, {"concurrency": 5}):
                res, _ = self.run_one(scenario, **kw)
                with self.subTest(scenario=scenario, **kw):
                    self.assertEqual(res.outcome, "done")
                    got = Counter(i["reason"] for i in res.interventions if i["kind"] == "answer")
                    self.assertEqual(dict(got), helps)
                    self.assertEqual({k: v["downtime_s"] for k, v in res.services.items()}, downtime)
                    self.assertTrue(all(not v["away_at_end"] for v in res.services.values()))
                    # Downtime only where the person let a service go down with its machine.
                    for name, v in res.services.items():
                        self.assertEqual(bool(v["downtime_s"]), bool(v["let_down"]), name)

    def test_the_moves_each_scenario_makes(self):
        res, _ = self.run_one("service-migration")
        self.assertEqual({k: v["moves"] for k, v in res.services.items()},
                         {n: {"moved": 2, "failed": 0, "cancelled": 0, "requested": 2, "back": 1, "rolled_back": 0}
                          for n in ("env-faas", "env-diayn")})
        res, _ = self.run_one("migration-fails")
        self.assertEqual(res.services["env-faas"]["moves"],
                         {"moved": 0, "failed": 1, "cancelled": 0, "requested": 1, "back": 0, "rolled_back": 1})
        res, _ = self.run_one("migration-capacity")
        self.assertEqual(res.refused.get("capacity"), 4)  # each slot tries the full machine first

    def test_concurrency_one_is_exactly_repeatable_and_replays(self):
        from relay.simrun import log_signature, scenario_config_text
        for scenario in self.EXPECT:
            a, sa = self.run_one(scenario)
            b, sb = self.run_one(scenario)
            self.assertEqual(log_signature(sa, "r"), log_signature(sb, "r"))
            cfg = loads(scenario_config_text(scenario))
            replayed = replay_state(cfg, sa.messages("r"))
            self.assertEqual({k: v["host"] for k, v in replayed["services"].items()},
                             {k: v["channel_host"] for k, v in a.services.items()})


class Agents(unittest.TestCase):
    def setUp(self):
        from relay.agent import Agent
        from relay.sim import SimDriver
        from relay.simrun import LocalClient, scenario_config_text
        self.clock = SimClock()
        self.cfg = loads(scenario_config_text("service-migration"))
        self.world = SimWorld(homelab(self.clock), self.clock, [], [])
        for mc in self.cfg.machines:
            self.world.machines[mc.name].capacity = mc.capacity
        for sc in self.cfg.services:
            self.world.add_service(SimService(sc.name, sc.home, data=sc.data, copy_s=sc.copy_minutes * 60))
        self.ch = channel(self.cfg, clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved(["rack1", "vps1", "rack2", "rack-laptop", "ms1"])
        self.s.patch("rack1")
        self.s.patch("vps1")
        self.answers = {}
        self.agents = {m: Agent(m, self.cfg, LocalClient(self.ch, self.world, m), SimDriver(self.world, m),
                                lambda msgs, c, m=m: self.answers[m].pop(0), clock=self.clock) for m in self.cfg.names}

    def say(self, m, **act):
        import json
        act.setdefault("why", "test")
        self.answers[m] = [json.dumps(act)] * 3
        self.agents[m]._help_until = 0.0  # each answer here is driven, as if any earlier Help had been answered
        return self.agents[m].step()

    def test_the_prompt_and_view_explain_services_only_when_there_are_some(self):
        from relay.agent import Agent
        p = self.agents["rack2"].prepare()
        system = self.agents["rack2"].prompt(p.ctx, None)[0]["content"]
        self.assertIn("move_service", system)
        self.assertIn("start_service", system)
        v = self.agents["rack2"].view(p.ctx)
        self.assertEqual(v["your_slot_waits_for_services"], ["env-faas"])
        self.assertFalse(v["your_slot_is_open"])
        self.assertTrue(any(t.startswith("move env-faas out") for t in v["service_todo"]))
        from relay.sim import SimDriver
        from relay.simrun import LocalClient
        plain_cfg = loads(DEFAULT_CONFIG)
        plain = Agent("rack2", plain_cfg, LocalClient(channel(plain_cfg), self.world, "rack2"),
                      SimDriver(self.world, "rack2"), lambda m, c: "", clock=self.clock)
        self.assertNotIn("start_service", plain.allowed)
        self.assertNotIn("move_service", plain.prompt(plain.prepare().ctx, None)[0]["content"])

    def test_start_service_needs_a_move_and_service_moved_needs_start_service(self):
        out = self.say("rack-laptop", action="start_service", args={"service": "env-faas"})
        self.assertIn("no move of env-faas to rack-laptop", out.get("error", "") + str(out))
        self.say("rack2", action="post", args={"type": "move_service", "to": ["all"],
                                               "data": {"service": "env-faas", "to": "rack-laptop"}, "body": "move"})
        out = self.say("rack-laptop", action="post", args={"type": "service_moved", "to": ["all"],
                                                           "data": {"service": "env-faas"}, "body": "moved"})
        self.assertIn("run start_service", str(out))
        self.say("rack-laptop", action="start_service", args={"service": "env-faas"})
        self.clock.advance(200)
        self.world.tick()
        self.say("rack-laptop", action="post", args={"type": "service_moved", "to": ["all"],
                                                     "data": {"service": "env-faas"}, "body": "moved"})
        req = self.ch.state()["service_checks"][0]
        checker = req["checker"]
        # A machine check of the host does not answer a service check.
        out = self.say(checker, action="post", args={"type": "check_result", "to": ["all"],
                                                     "data": {"machine": "rack-laptop", "pass": True}, "body": "ok"})
        self.assertIn('run check with args {"target": "rack-laptop", "service": "env-faas"} first', str(out))
        self.say(checker, action="check", args={"target": "rack-laptop", "service": "env-faas"})
        self.say(checker, action="post", args={"type": "check_result", "to": ["all"],
                                               "data": {"machine": "rack-laptop", "pass": False}, "body": "ok"})
        msg = [m for m in self.ch.store.messages("test") if m["type"] == "check_result"][-1]
        self.assertEqual((msg["data"]["service"], msg["data"]["pass"]), ("env-faas", True))  # the tool's verdict
        self.assertEqual(self.ch.state()["services"]["env-faas"]["host"], "rack-laptop")


if __name__ == "__main__":
    unittest.main()


class Liveness(unittest.TestCase):
    """Every unsettled service state has a deadline or a Help (the review of the first build), each pinned."""

    def setUp(self):
        self.clock = Clock()
        self.ch = channel(loads(SVC), clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved(ORDER2)

    def helps(self, out):
        return [(m["data"].get("reason"), m["data"].get("kind")) for m in out if m["type"] == "help"]

    def test_an_unanswered_service_check_is_asked_at_most_three_more_times(self):
        self.s.ok("rack2", "move_service", data={"service": "env-faas", "to": "rack-laptop"})
        self.s.ok("rack-laptop", "service_moved", data={"service": "env-faas"})
        seen = []
        for _ in range(6):
            self.clock.advance(601)
            seen += self.ch.tick()
        self.assertEqual(len(of_type(seen, "check_request")), 3)
        self.assertIn(("move", "move"), self.helps(seen))

    def test_a_failed_copy_has_a_rollback_deadline(self):
        Rules.push(self, passes=False)
        self.clock.advance(1201)
        self.assertIn(("move", "stray"), self.helps(self.ch.tick()))

    def test_a_home_that_cannot_take_its_service_back_asks_the_person(self):
        Rules.push(self)
        self.s.patch("rack2")
        self.s.ok("rack2", "move_back", data={"service": "env-faas"})
        out = self.s.ok("rack2", "service_moved", data={"service": "env-faas"})
        req = of_type(out["derived"], "check_request")[0]
        out = self.s.ok(req["to"][0], "check_result", re=req["id"],
                        data={"machine": "rack2", "service": "env-faas", "pass": False, "evidence": {"env-faas": "failed"}})
        out = self.s.ok("rack-laptop", "move_back", data={"service": "env-faas"})  # rolls the failed copy back
        h = [m for m in out["derived"] if m["type"] == "help" and m["data"]["reason"] == "services_away"]
        self.assertEqual([x["data"]["services"] for x in h], [["env-faas"]])
        # rack-laptop's slot is held by env-faas too, and no machine has room for it: a second decision.
        self.assertIn("services_held", [m["data"]["reason"] for m in out["derived"] if m["type"] == "help"])
        self.s.ok("person", "answer", re=h[0]["id"], data={"decision": "skip"}, body="Leave it.")
        self.assertTrue(self.ch.state()["services"]["env-faas"]["left"])

    def test_a_late_move_help_is_moot_once_the_copy_is_reported(self):
        self.s.ok("rack2", "move_service", data={"service": "env-faas", "to": "rack-laptop"})
        self.clock.advance(601)
        h = [m for m in of_type(self.ch.tick(), "help") if m["data"]["reason"] == "move"][0]
        self.s.ok("rack-laptop", "service_moved", data={"service": "env-faas"})
        self.assertNotIn(h["id"], self.ch.state()["help_open"])

    def test_the_slot_deadline_waits_while_a_service_moves(self):
        self.s.ok("rack2", "move_service", data={"service": "env-faas", "to": "rack-laptop"})
        self.s.ok("rack-laptop", "service_moved", data={"service": "env-faas"})
        self.clock.advance(1801)
        self.assertNotIn(("timeout", "slot"), self.helps(self.ch.tick()))

    def test_a_skipped_machine_holding_a_service_is_not_rebooted(self):
        from relay.rules import may_act
        h = [m for m in self.s.refused("rack2", "going_down", "services_held")["derived"] if m["type"] == "help"]
        self.assertEqual(h, [])  # rack-laptop has room: no Help yet
        self.clock.advance(1801)
        slot = [m for m in of_type(self.ch.tick(), "help") if m["data"].get("kind") == "slot"][0]
        self.s.ok("person", "answer", re=slot["id"], data={"decision": "skip"}, body="Skip it.")
        ok, why = may_act(self.ch.referee, "rack2", "reboot")
        self.assertFalse(ok)
        self.assertIn("env-faas", why)

    def test_a_guest_handed_back_to_its_pending_home_uses_the_room_kept_for_it(self):
        cfg = loads(SVC.replace('name = "rack-laptop"\ncapacity = 2', 'name = "rack-laptop"\ncapacity = 1'))
        ch = channel(cfg, clock=self.clock)
        s = Script(ch)
        s.scheduled_and_approved(["vps1", "rack1", "rack-laptop", "rack2", "ms1"])
        s.patch("vps1")
        s.patch("rack1")
        # rack-laptop's slot: env-diayn goes to rack2 (room 2), and comes back after rack-laptop is done.
        s.ok("rack-laptop", "move_service", data={"service": "env-diayn", "to": "rack2"})
        out = s.ok("rack2", "service_moved", data={"service": "env-diayn"})
        req = of_type(out["derived"], "check_request")[0]
        s.ok(req["to"][0], "check_result", re=req["id"],
             data={"machine": "rack2", "service": "env-diayn", "pass": True, "evidence": {"env-diayn": "ok"}})
        s.patch("rack-laptop")
        s.ok("rack-laptop", "move_back", data={"service": "env-diayn"})  # room 1 of 1, kept for it

    def test_a_start_record_counts_for_its_move_even_when_the_move_was_not_addressed_to_it(self):
        ag = Agents("test_start_service_needs_a_move_and_service_moved_needs_start_service")
        ag.setUp()
        ag.say("rack2", action="post", args={"type": "move_service", "to": ["person"],
                                             "data": {"service": "env-faas", "to": "rack-laptop"}, "body": "move"})
        ag.say("rack-laptop", action="start_service", args={"service": "env-faas"})
        ag.clock.advance(200)
        ag.world.tick()
        out = ag.say("rack-laptop", action="post", args={"type": "service_moved", "to": ["all"],
                                                         "data": {"service": "env-faas"}, "body": "moved"})
        self.assertNotIn("run start_service", str(out))
        self.assertEqual(len(ag.ch.state()["service_checks"]), 1)


class SecondReview(unittest.TestCase):
    """The second review: no loop the person cannot end, no duplicate Helps, no reboot that skips the rules."""

    def setUp(self):
        Liveness.setUp(self)

    helps = Liveness.helps

    def open_help(self, reason, ch=None):
        st = (ch or self.ch).referee.state
        return [hid for (r, _), hid in st.open_helps.items() if r == reason]

    def late_move(self, svc="env-faas", frm="rack2", to="rack-laptop", back=False):
        self.s.ok(frm, "move_back" if back else "move_service", data={"service": svc} if back else {"service": svc, "to": to})
        self.clock.advance(601)
        return [m for m in of_type(self.ch.tick(), "help") if m["data"]["reason"] == "move"][0]

    def test_a_move_the_person_dropped_is_not_tried_again(self):
        h = self.late_move()
        out = self.s.ok("person", "answer", re=h["id"], data={"decision": "skip"}, body="Drop it.")
        # Now no machine can take env-faas: the person decides about rack2's slot.
        self.assertIn(("services_held", "held"), self.helps(out["derived"]))
        out = self.s.refused("rack2", "move_service", "move_failed", data={"service": "env-faas", "to": "rack-laptop"})
        self.assertIn("dropped", out["message"]["body"])

    def test_a_dropped_move_home_asks_the_person_about_the_service_away(self):
        Rules.push(self)
        self.s.patch("rack2")
        h = self.late_move(back=True)
        out = self.s.ok("person", "answer", re=h["id"], data={"decision": "skip"}, body="Drop it.")
        self.assertIn(("services_away", "away"), self.helps(out["derived"]))
        self.s.refused("rack2", "move_back", "move_failed", data={"service": "env-faas"})

    def test_a_rollback_after_a_passed_check_obeys_the_service_rules(self):
        Rules.push(self)
        self.s.patch("rack2")
        # rack2 is done; once env-faas is home it may not roll back (go down) without the person's decision.
        ch, s = self.ch, self.s
        s.ok("rack2", "move_back", data={"service": "env-faas"})
        out = s.ok("rack2", "service_moved", data={"service": "env-faas"})
        req = of_type(out["derived"], "check_request")[0]
        s.ok(req["to"][0], "check_result", re=req["id"],
             data={"machine": "rack2", "service": "env-faas", "pass": True, "evidence": {"env-faas": "ok"}})
        self.assertEqual(ch.state()["services"]["env-faas"]["host"], "rack2")
        s.refused("rack2", "rollback", "services_held", body="a neighbour found a breakage")

    def test_a_services_wait_ends_with_one_new_help(self):
        cfg = loads(SVC.replace('name = "rack-laptop"\ncapacity = 2', 'name = "rack-laptop"\ncapacity = 1'))
        ch = channel(cfg, clock=self.clock)
        s = Script(ch)
        s.scheduled_and_approved(ORDER2)
        s.refused("rack2", "going_down", "services_held")
        s.ok("person", "answer", re=self.open_help("services_held", ch)[0], data={"decision": "wait"}, body="Wait.")
        self.clock.advance(901)
        new = [m for m in of_type(ch.tick(), "help") if m["data"]["reason"] == "services_held"]
        self.assertEqual(len(new), 1)
        s.ok("person", "answer", re=new[0]["id"], data={"decision": "down"}, body="Let it go down.")

    def test_a_services_away_help_is_moot_once_the_service_goes_home(self):
        Rules.push(self)
        self.s.patch("rack2")
        self.clock.advance(901)
        h = [m for m in of_type(self.ch.tick(), "help") if m["data"]["reason"] == "services_away"][0]
        self.s.ok("rack2", "move_back", data={"service": "env-faas"})
        self.assertNotIn(h["id"], self.ch.state()["help_open"])

    def test_the_slot_deadline_waits_for_services_only_a_few_times(self):
        self.s.ok("rack2", "move_service", data={"service": "env-faas", "to": "rack-laptop"})
        seen = []
        for _ in range(12):
            self.clock.advance(601)
            seen += self.ch.tick()
            for m in of_type(seen, "help"):
                if m["data"]["reason"] == "move" and m["id"] in self.ch.state()["help_open"]:
                    self.s.ok("person", "answer", re=m["id"], data={"decision": "wait"}, body="Wait.")
        self.assertIn(("timeout", "slot"), self.helps(seen))


class Analyzer(unittest.TestCase):
    """bench/analyze_sim.py on a scripted service day: the day's parts add up, returns home count by either kind."""

    def test_day_parts_add_up_and_every_return_home_counts(self):
        import os
        import sys
        import tempfile
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bench"))
        from analyze_sim import analyze, load
        from relay.scripted import ScriptedModel
        from relay.simrun import run_sim
        from relay.store import Store

        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "a.sqlite3")
            store = Store(db)
            res = run_sim("migration-capacity", lambda m: ScriptedModel("migration-capacity"), store=store, run="r")
            store.close() if hasattr(store, "close") else None
            x = analyze("r", load(db, "")["r"], res.to_dict())
        day = x["day"]
        parts = sum(day[k] for k in ("negotiation", "wait", "busy", "idle", "before_start", "moving", "held"))
        self.assertAlmostEqual(parts, day["day"], places=6)
        self.assertGreater(day["moving"], 0)
        # env-ci and env-diayn each go out and come home once.
        homes = {n: v["moves"]["home"] for n, v in x["services"].items()}
        self.assertEqual(homes, {"env-ci": 1, "env-diayn": 1, "env-faas": 0, "env-web": 0})
        self.assertEqual(x["stopped"], "")
        self.assertEqual(x["call_errors"], 0)


class CrossedServices(unittest.TestCase):
    """The Qwen batch (migration-capacity, run mig1b-r3): rack2's services ended on rack-laptop and rack-laptop's on
    rack2 and vps1. A home with two services away and one free seat took neither back, the day waited 90 minutes
    and only the person's 'leave them' ended it. Now one goes home, the other goes down with its host's slot, and
    everything else comes home on its own."""

    def setUp(self):
        import re
        from relay.simrun import scenario_config_text
        text = re.sub(r"\[\[job\]\].*?(?=\[\[service\]\])", "", scenario_config_text("migration-capacity"), flags=re.S)
        self.clock = Clock()
        self.ch = channel(loads(text), clock=self.clock)
        self.s = Script(self.ch)
        self.helps = []

    def ok(self, *a, **k):
        out = self.s.ok(*a, **k)
        self.helps += of_type(out["derived"], "help")
        return out

    def push(self, svc, frm, to, kind="move_service"):
        out = self.ok(frm, kind, data={"service": svc, "to": to} if kind == "move_service" else {"service": svc})
        o2 = self.ok(to, "service_moved", data={"service": svc})
        req = of_type(o2["derived"], "check_request")[0]
        self.ok(req["to"][0], "check_result", re=req["id"],
                data={"machine": to, "service": svc, "pass": True, "evidence": {svc: "ok"}})
        return out

    def patch(self, m, between=None):
        self.ok(m, "going_down")
        out = self.ok(m, "back")
        if between:
            between()
        req = of_type(out["derived"], "check_request")[0]
        self.ok(req["to"][0], "check_result", re=req["id"], data={"machine": m, "pass": True, "evidence": {"ok": 1}})

    def answer(self, reason, decision):
        h = [h for h in self.helps if h["data"].get("reason") == reason and h["id"] in self.ch.state()["help_open"]][-1]
        self.ok("person", "answer", re=h["id"], data={"decision": decision}, body=decision)

    def test_the_early_pushes_that_crossed_them_are_refused_now(self):
        self.s.scheduled_and_approved(["vps1", "rack1", "rack2", "rack-laptop", "ms1"])
        self.patch("vps1")
        for svc, frm, to in (("env-diayn", "rack-laptop", "vps1"), ("env-ci", "rack2", "rack-laptop")):
            self.s.refused(frm, "move_service", "move_early", data={"service": svc, "to": to})

    def test_crossed_services_all_come_home_with_one_down_decision_per_full_slot(self):
        self.s.scheduled_and_approved(["vps1", "rack1", "rack2", "rack-laptop", "ms1"])
        self.patch("vps1")
        self.patch("rack1")
        # The crossed state of mig1b-r3 (reached there by early pushes, which the rules now refuse), by hand.
        ref = self.ch.referee
        for n, host in (("env-diayn", "vps1"), ("env-ci", "rack-laptop"), ("env-web", "rack2"), ("env-faas", "rack-laptop")):
            ref.state.svc[n]["host"] = host
        self.ok("rack2", "note", body="crossed")  # any message: the channel reacts to the state
        self.answer("services_held", "down")  # env-web goes down with rack2
        self.patch("rack2")
        ref = self.ch.referee
        # rack2 has one free seat and two of its services away: one of them goes home now.
        self.assertEqual(ref.returning(), ["env-ci", "env-faas"])
        self.push("env-faas", "rack2", "rack2", kind="move_back")
        # env-ci waits for room; it does not block the other machines, and rack-laptop's slot asks the person.
        self.assertEqual(ref.waiting_for_room(), ["env-ci"])
        self.assertEqual(ref.service_blockers(), [])
        self.s.refused("rack-laptop", "going_down", "services_held")
        self.assertIn(("services_held", "rack-laptop:held"), ref.state.open_helps)
        self.answer("services_held", "down")
        self.patch("rack-laptop")
        # rack-laptop is done: env-web (on rack2) and env-diayn (on vps1) go home; that frees rack2 for env-ci.
        self.assertEqual(ref.returning(), ["env-diayn", "env-web"])
        self.push("env-web", "rack-laptop", "rack-laptop", kind="move_back")
        self.assertEqual(ref.returning(), ["env-ci"])  # rack2 has room again
        self.push("env-ci", "rack2", "rack2", kind="move_back")
        self.push("env-diayn", "rack-laptop", "rack-laptop", kind="move_back")
        self.assertTrue(ref.services_settled())
        self.assertEqual({n: v["host"] == v["home"] for n, v in ref.state.svc.items()},
                         {"env-ci": True, "env-diayn": True, "env-faas": True, "env-web": True})
        self.assertNotIn("services_away", [h["data"]["reason"] for h in self.helps])

    def test_a_full_home_with_no_way_to_free_it_asks_the_person_at_once(self):
        # Two homes each hold the other's service and are full: nothing can move, so the person decides now.
        cfg = loads(SVC + """
[[service]]
name = "env-a"
home = "rack2"
data = "local"

[[service]]
name = "env-b"
home = "rack-laptop"
data = "local"
""")
        ch = channel(cfg, clock=self.clock)
        s = Script(ch)
        s.scheduled_and_approved(ORDER2)
        ref = ch.referee
        for n, host in (("env-faas", "rack-laptop"), ("env-a", "rack-laptop"), ("env-diayn", "rack2"), ("env-b", "rack2")):
            ref.state.svc[n]["host"] = host  # crossed, by hand: both homes full of the other's services
        for m in ("rack2", "rack-laptop"):
            ref.state.phase[m] = "done"
        self.assertEqual(ref.returning(), [])
        self.assertEqual(ref.stuck_away(), ["env-a", "env-b", "env-diayn", "env-faas"])
        h = ref._stuck_help(1)
        self.assertEqual(h["data"]["reason"], "services_away")
        self.assertIn("is full", h["body"])

    def test_a_service_that_comes_home_is_no_longer_left(self):
        Liveness.setUp(self)
        Rules.push(self)
        ref = self.ch.referee
        ref.state.svc["env-faas"]["left"] = True  # the person said leave it...
        self.s.patch("rack2")
        out = self.s.ok("rack-laptop", "move_service", data={"service": "env-faas", "to": "rack2"})  # ...it goes home anyway
        o2 = self.s.ok("rack2", "service_moved", data={"service": "env-faas"})
        req = of_type(o2["derived"], "check_request")[0]
        self.s.ok(req["to"][0], "check_result", re=req["id"],
                  data={"machine": "rack2", "service": "env-faas", "pass": True, "evidence": {"env-faas": "ok"}})
        self.assertFalse(ref.state.svc["env-faas"]["left"])


class Iteration2(unittest.TestCase):
    """What the Qwen batch's agents misread (docs/SIM-FINDINGS.md, "Service migration under Qwen"): each change."""

    def setUp(self):
        Liveness.setUp(self)

    # ------------------------------------------------------------------ rules

    def test_a_machine_moves_its_services_only_in_its_own_slot(self):
        # ORDER2: rack2 slot 1, rack-laptop slot 2. rack-laptop may not push its own service before its slot.
        self.s.refused("rack-laptop", "move_service", "move_early", data={"service": "env-diayn", "to": "rack2"})
        # A guest of a pending machine does not go to its home early either while the home is pending: the home
        # would have to push it out again in its own slot.
        ch2 = channel(loads(SVC), clock=self.clock)
        s2 = Script(ch2)
        s2.scheduled_and_approved(["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        ch2.referee.state.svc["env-diayn"]["host"] = "rack2"  # a guest on rack2, whose slot (2) is not open yet
        s2.refused("rack2", "move_service", "move_early", data={"service": "env-diayn", "to": "rack-laptop"})

    def test_a_returning_guest_goes_only_home(self):
        Rules.push(self)  # env-faas on rack-laptop
        self.s.patch("rack2")
        ref = self.ch.referee
        self.assertEqual(ref.returning(), ["env-faas"])
        self.assertEqual(ref.move_targets("env-faas"), ["rack2"])
        out = self.s.refused("rack-laptop", "move_service", "move_target", data={"service": "env-faas", "to": "vps1"})
        self.assertIn("goes home to rack2 first", out["message"]["body"])

    def test_refusals_name_the_step_that_works(self):
        Rules.push(self)  # env-faas runs on rack-laptop for rack2
        out = self.s.refused("rack-laptop", "move_back", "not_host", data={"service": "env-faas"})
        self.assertIn("move_back is only for rack2", out["message"]["body"])
        self.assertIn("cannot go home now", out["message"]["body"])  # rack2 is pending
        out = self.s.refused("rack2", "move_service", "not_host", data={"service": "env-faas", "to": "rack2"})
        self.assertIn("rack-laptop sends it with move_service", out["message"]["body"])
        out = self.s.refused("rack2", "move_back", "move_target", data={"service": "env-faas"})
        self.assertIn("a passing check of env-faas does not count", out["message"]["body"])

    def test_the_summary_says_when_moves_are_closed_and_where_each_service_may_go(self):
        st = self.ch.state()
        self.assertIsNone(st["moves_closed"])
        self.assertEqual(st["targets"], {"env-faas": ["rack-laptop"], "env-diayn": []})  # rack-laptop: not its slot
        ch = channel(loads(SVC), clock=self.clock)
        self.assertEqual(ch.state()["moves_closed"], "not approved yet")

    def test_moves_closed_matches_the_referee_in_every_state_of_a_scripted_day(self):
        from relay.scripted import ScriptedModel
        from relay.simrun import run_sim
        from relay.store import Store
        store = Store(":memory:")
        res = run_sim("migration-capacity", lambda m: ScriptedModel("migration-capacity"), store=store, run="r")
        msgs = store.messages("r")
        from relay.rules import Referee
        from relay.simrun import scenario_config_text
        ref = Referee(loads(scenario_config_text("migration-capacity")))
        for m in msgs:
            ref.apply(m)
            closed = ref.moves_closed()
            for name, v in ref.state.svc.items():
                probe = {"from": v["host"], "type": "move_service", "re": None,
                         "data": {"service": name, "to": "vps1" if v["host"] != "vps1" else "rack2"}}
                r = ref._check_move_service(probe)
                if closed is not None:
                    self.assertIsNotNone(r)
                if r is not None and r.rule in ("not_approved", "moves_open"):
                    self.assertIsNotNone(closed, f"after #{m['id']}: {r.reason}")
        self.assertEqual(res.outcome, "done")

    def test_an_idle_slot_holder_gets_a_timeout_naming_its_step_never_a_help(self):
        seen = []
        self.clock.advance(901)
        seen += self.ch.tick()
        t = [m for m in seen if m["type"] == "timeout" and m["data"]["kind"] == "held_move"]
        self.assertEqual(len(t), 1)
        self.assertEqual(t[0]["to"], ["rack2"])
        self.assertIn("env-faas to one of rack-laptop", t[0]["body"])
        self.assertEqual(of_type(seen, "help"), [])
        # It comes again while rack2 stays idle (with the usual slot timeout and Help at 30 minutes, which offer
        # wait or skip), and stops once a move is open.
        self.clock.advance(901)
        out = self.ch.tick()
        self.assertEqual(len([m for m in out if m["type"] == "timeout" and m["data"]["kind"] == "held_move"]), 1)
        self.assertNotIn("services_held", [h["data"]["reason"] for h in of_type(out, "help")])  # no "down" offered
        self.s.ok("rack2", "move_service", data={"service": "env-faas", "to": "rack-laptop"})
        self.assertFalse(any(e["kind"] == "held_move" for e in self.ch.state()["expecting"]))

    def test_the_wake_counts_from_an_agreed_start_and_skips_a_holder_blocked_by_a_lost_machine(self):
        ref = self.ch.referee
        now = self.clock()
        self.assertEqual(ref._idle_holder(now), ("rack2", now))
        ref.start_at = lambda m: now + 3600  # an agreed start an hour away: the wake counts from it
        from relay.rules import START_GRACE_S
        self.assertEqual(ref._idle_holder(now), ("rack2", now + 3600 - START_GRACE_S))
        ref.blocked_by = lambda m: ["rack1"]
        self.assertEqual(ref._idle_holder(now)[0], None)

    def test_a_wake_with_an_agreed_start_comes_before_the_slot_help(self):
        ch = channel(loads(SVC), clock=self.clock)
        s = Script(ch)
        start = self.clock() + 3600
        ch.referee.start_at = lambda m: start if m == "rack2" else None  # rack2's agreed start, an hour away
        s.scheduled_and_approved(ORDER2)
        exp = [e for e in ch.state()["expecting"] if e["kind"] == "held_move"]
        from relay.rules import START_GRACE_S
        within = ch.referee.cfg.rules.check_within_s
        self.assertEqual(exp[0]["deadline"], start - START_GRACE_S + within)
        slot = [e for e in ch.state()["expecting"] if e["kind"] == "slot"][0]
        self.assertLess(exp[0]["deadline"], slot["deadline"])  # before the person's slot Help

    # ------------------------------------------------------------------ agents

    def agents(self):
        ag = Agents("test_start_service_needs_a_move_and_service_moved_needs_start_service")
        ag.setUp()
        return ag

    def test_the_view_lists_targets_and_who_acts_for_every_role(self):
        ag = self.agents()
        v = ag.agents["rack2"].view(ag.agents["rack2"].prepare().ctx)
        self.assertEqual(v["your_targets"], {"env-faas": ["rack-laptop"]})
        self.assertIs(v["moves_allowed_now"], True)
        self.assertNotIn("room", v)
        v = ag.agents["rack-laptop"].view(ag.agents["rack-laptop"].prepare().ctx)
        self.assertIsNone(v["your_slot_waits_for_services"])  # not its slot yet
        ag.say("rack2", action="post", args={"type": "move_service", "to": ["all"],
                                             "data": {"service": "env-faas", "to": "rack-laptop"}, "body": "move"})
        todo = {m: ag.agents[m].view(ag.agents[m].prepare().ctx)["service_todo"] for m in ("rack2", "rack-laptop")}
        self.assertTrue(todo["rack2"][0].startswith("env-faas is moving from you to rack-laptop"))
        self.assertTrue(todo["rack-laptop"][0].startswith("take env-faas"))
        self.assertIn("room already counts env-faas", todo["rack-laptop"][0])
        ag.say("rack-laptop", action="start_service", args={"service": "env-faas"})
        ag.clock.advance(200)
        ag.world.tick()
        ag.say("rack-laptop", action="post", args={"type": "service_moved", "to": ["all"],
                                                   "data": {"service": "env-faas"}, "body": "moved"})
        req = ag.ch.state()["service_checks"][0]
        v = ag.agents["ms1"].view(ag.agents["ms1"].prepare().ctx)
        self.assertEqual(v["checks_asked"]["env-faas on rack-laptop"], req["checker"])
        self.assertTrue(v["service_todo"] == [] or req["checker"] == "ms1")

    def test_a_wait_with_a_step_to_take_ends_early_with_a_reminder_at_most_twice(self):
        ag = self.agents()
        a = ag.agents["rack2"]
        for i in range(3):
            ag.say("rack2", action="wait", args={"seconds": 1800})
            until = a.wake_at - ag.clock()
            self.assertEqual(until, 300.0 if i < 2 else 1800.0)
            if i < 2:
                user = a.prompt(a.prepare().ctx, None)[1]["content"]
                self.assertIn("You chose to wait, but service_todo lists a step only you can take: move env-faas out",
                              user)
            ag.clock.advance(until + 1)
        recs = [r for r in ag.ch.actions("rack2") if r["action"] == "wait_answer"]
        self.assertEqual([r["forced"] for r in recs], [True, True, False])
        self.assertNotIn("wait_answer", [r["action"] for r in a.records])

    def test_service_messages_written_as_actions_are_repaired_only_when_their_meaning_is_clear(self):
        from relay.agent import parse_action
        import json
        def p(obj):
            return parse_action(json.dumps({**obj, "why": "w"}))
        a = p({"action": "move_service", "args": {"service": "env-faas", "to": ["rack-laptop"]}})
        self.assertEqual((a["action"], a["args"]["type"], a["args"]["data"], a["args"]["to"], a.get("repaired")),
                         ("post", "move_service", {"service": "env-faas", "to": "rack-laptop"}, ["all"], "service args"))
        a = p({"action": "move_back", "args": {"service": "env-faas"}})
        self.assertEqual((a["args"]["type"], a["args"]["data"]), ("move_back", {"service": "env-faas"}))
        a = p({"action": "move_service", "args": {"service": "env-faas", "to": ["rack2"],
                                                  "data": {"service": "env-faas", "to": "rack-laptop"}}})
        self.assertEqual((a["args"]["to"], a["args"]["data"]["to"]), (["rack2"], "rack-laptop"))
        from relay.agent import ActionError
        for bad in ({"action": "move_service", "args": {"service": "env-faas", "to": ["all"]}},
                    {"action": "move_back", "args": {"service": "env-faas", "to": "rack-laptop"}}):
            with self.assertRaises(ActionError):
                p(bad)

    def test_the_prompt_has_one_story_about_services(self):
        ag = self.agents()
        system = ag.agents["vps1"].prompt(ag.agents["vps1"].prepare().ctx, None)[0]["content"]
        self.assertIn("even a machine that hosts none", system)
        self.assertIn("only after its OWN machine is done", system)
        self.assertNotIn("A third agent checks it there", system)
        self.assertNotIn("the agent of the machine it still runs on", system)

    def test_the_homes_refusal_does_not_recommend_a_move_back_that_would_be_refused(self):
        Rules.push(self)
        self.s.patch("rack2")
        self.ch.referee.state.svc["env-faas"]["failed_on"].append("rack2")  # its copy failed on rack2 today
        out = self.s.refused("rack2", "move_service", "not_host", data={"service": "env-faas", "to": "rack2"})
        self.assertNotIn("now: post move_back", out["message"]["body"])
        self.assertIn("does not move to rack2 again today", out["message"]["body"])

    def test_only_the_home_is_told_to_act_for_a_returning_guest(self):
        ag = self.agents()
        ref = ag.ch.referee
        ref.state.svc["env-faas"]["host"] = "rack-laptop"  # rack2's service on rack-laptop
        ref.state.phase["rack2"] = "done"  # rack2 done: env-faas goes home; rack-laptop's slot is open
        steps = {m: ag.agents[m]._service_steps(ag.agents[m].prepare().ctx) for m in ("rack2", "rack-laptop")}
        self.assertEqual([act for _, act in steps["rack2"] if act], [True])
        self.assertTrue(steps["rack2"][0][0].startswith("take env-faas back"))
        self.assertEqual([line for line, act in steps["rack-laptop"] if act and "env-faas" in line], [])

    def test_more_repairs_and_one_that_stays_refused(self):
        from relay.agent import ActionError, parse_action
        import json
        def p(obj):
            return parse_action(json.dumps({**obj, "why": "w"}))
        a = p({"action": "move_back", "args": {"service": "env-faas", "to": ["all"]}})
        self.assertEqual(a["args"]["data"], {"service": "env-faas"})
        a = p({"action": "move_service", "args": {"service": "env-faas", "to": "rack-laptop", "data": {"service": "env-faas"}}})
        self.assertEqual(a["args"]["data"], {"service": "env-faas", "to": "rack-laptop"})
        with self.assertRaises(ActionError):
            p({"action": "move_service", "args": {"type": "move_back", "service": "env-faas", "to": "rack-laptop"}})

    def test_a_service_on_a_done_machine_moves_only_home(self):
        # Moves free a machine for its slot; a done machine has none left, so a service there waits to go home
        # (moves between done machines could go on all day without a deadline).
        cfg = loads(SVC.replace('name = "vps1"', 'name = "vps1"\ncapacity = 1'))
        ch = channel(cfg, clock=self.clock)
        s = Script(ch)
        s.scheduled_and_approved(["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        s.patch("vps1")
        ch.referee.state.svc["env-faas"]["host"] = "vps1"  # on vps1 (done) while its home rack2 is pending
        out = s.refused("vps1", "move_service", "move_target", data={"service": "env-faas", "to": "rack-laptop"})
        self.assertIn("stays on vps1", out["message"]["body"])
        self.assertEqual(ch.referee.move_targets("env-faas"), [])

    def test_the_services_held_help_says_why_no_machine_can_take_a_service(self):
        from relay.scripted import ScriptedModel
        from relay.simrun import run_sim
        from relay.store import Store
        store = Store(":memory:")
        run_sim("migration-fails", lambda m: ScriptedModel("migration-fails"), store=store, run="r")
        h = [m for m in store.messages("r") if m["type"] == "help" and m["data"].get("reason") == "services_held"]
        self.assertIn("env-faas (its copy failed its check on rack-laptop today; no other machine has room)", h[0]["body"])
