"""Services that move to another machine during their home's slot, so they stay up (simulation only)."""

import unittest

import helpers  # noqa: F401  (puts the repository on the import path)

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


if __name__ == "__main__":
    unittest.main()
