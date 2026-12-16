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
        self.assertIn("env-faas runs here", out["message"]["body"])

    def test_a_push_is_checked_by_a_third_machine_and_frees_the_slot(self):
        req, _ = self.push()
        self.assertEqual(req["to"], ["rack1"])  # rack-laptop's checker is rack2, which asked for the move
        self.assertEqual(req["data"]["kind"], "service")
        st = self.ch.state()
        self.assertEqual(st["services"]["env-faas"]["host"], "rack-laptop")
        self.assertEqual(st["phases"]["rack-laptop"], "pending")  # a service check is not a machine check
        self.assertEqual(st["room"], {"rack2": 2, "rack-laptop": 0})
        self.s.ok("rack2", "going_down")

    def test_moves_need_a_host_room_and_a_target_that_can_take_it(self):
        self.s.refused("rack-laptop", "move_service", "not_host", data={"service": "env-faas", "to": "rack2"})
        self.s.refused("rack2", "move_service", "move_target", data={"service": "env-faas", "to": "rack1"})  # capacity 0
        self.s.refused("rack-laptop", "move_service", "move_target", data={"service": "env-diayn", "to": "rack2"})  # open slot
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
        self.s.ok("rack2", "move_back", data={"service": "env-faas"})  # the rollback
        self.assertIsNone(self.ch.state()["services"]["env-faas"]["stray"])
        out = self.s.refused("rack2", "move_service", "move_failed", data={"service": "env-faas", "to": "rack-laptop"})
        helps = [d for d in out["derived"] if d["type"] == "help"]  # no machine is left with room: the person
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
        s.scheduled_and_approved(["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        s.ok("rack2", "move_service", data={"service": "env-faas", "to": "rack-laptop"})
        s.refused("vps1", "going_down", "moves_open")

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


if __name__ == "__main__":
    unittest.main()
