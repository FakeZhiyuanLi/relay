"""Placement milestone: synthetic usage, its cost, and the world facts it adds (simulation only)."""

import hashlib
import json
import math
import unittest

import helpers  # noqa: F401  (sets sys.path)

from helpers import FIVE, Clock, Script, channel
from relay.channel import replay_state
from relay.config import ConfigError, loads
from relay.protocol import InvalidMessage
from relay.scripted import ScriptedModel
from relay.sim import PLACEMENT_SCENARIOS, SCENARIOS, SimDriver, SimService, SimWorld, homelab
from relay.simrun import (DEFAULT_CONFIG, SERVICE_CONFIGS, SIM_START, SimClock, default_decision, log_signature, run_sim,
                          scenario_config_text)
from relay.store import Store
from relay.workload import (WORKLOADS, Copy, MachineLoad, Profile, ServiceLoad, Track, Workload, cost, flat, peak,
                            usage_cost)

DAY0 = SIM_START - SIM_START % 86400  # the simulated day's UTC midnight


def hm(hhmm):
    h, m = hhmm.split(":")
    return int(h) * 3600 + int(m) * 60


def at(minutes):
    """Epoch time `minutes` after 06:00 on the simulated day."""
    return DAY0 + hm("06:00") + minutes * 60


class Profiles(unittest.TestCase):
    def test_straight_lines_between_points_and_flat_outside(self):
        p = peak(20, 150, "06:15", "07:15", ramp=15)
        self.assertEqual(p.at(hm("05:00")), 20)
        self.assertEqual(p.at(hm("06:00")), 20)
        self.assertAlmostEqual(p.at(hm("06:00") + 450), 85)  # halfway up the ramp
        self.assertEqual(p.at(hm("06:15")), 150)
        self.assertEqual(p.at(hm("07:00")), 150)
        self.assertAlmostEqual(p.at(hm("07:20")), 150 - 130 / 3)
        self.assertEqual(p.at(hm("09:00")), 20)
        self.assertEqual(p.value(DAY0 + 86400 + hm("06:30")), 150)  # the same every day

    def test_a_step_has_a_value_on_each_side(self):
        p = peak(10, 100, "06:00", "06:30")  # no ramp: two steps
        self.assertEqual(p.at(hm("06:00"), right=False), 10)
        self.assertEqual(p.at(hm("06:00"), right=True), 100)
        self.assertEqual(p.at(hm("06:30"), right=False), 100)
        self.assertEqual(p.at(hm("06:30"), right=True), 10)
        self.assertEqual(flat(7).at(0), 7)

    def test_bad_profiles_are_refused(self):
        for pts in ([], [("07:00", 1), ("06:00", 2)], [("06:00", -1)], [("6h", 1)], [("24:00", 1)]):
            with self.subTest(pts=pts), self.assertRaises(ValueError):
                Profile(pts)

    def test_the_forecast_is_the_profiles_points_and_drops_flat_runs(self):
        p = Profile([("05:30", 20), ("06:15", 150), ("07:15", 150), ("07:45", 20)])
        self.assertEqual(p.forecast(DAY0 + hm("05:37")),  # the window starts on the quarter hour, 4 hours long
                         [["05:30", 20], ["06:15", 150], ["07:15", 150], ["07:45", 20], ["09:30", 20]])
        self.assertEqual(peak(0, 140, "06:30", "07:30").forecast(SIM_START, 0.01),  # a step is two points
                         [["05:30", 0], ["06:30", 0], ["06:30", 1.4], ["07:30", 1.4], ["07:30", 0], ["09:30", 0]])
        self.assertEqual(peak(20, 150, "06:16", "06:29").forecast(SIM_START),  # off the quarter hours
                         [["05:30", 20], ["06:16", 20], ["06:16", 150], ["06:29", 150], ["06:29", 20], ["09:30", 20]])
        self.assertEqual(flat(7).forecast(SIM_START), [["05:30", 7], ["09:30", 7]])
        self.assertEqual(p.forecast(DAY0 + hm("06:30")), [["06:30", 150], ["07:15", 150], ["07:45", 20], ["10:30", 20]])

    def test_the_forecast_read_as_straight_lines_is_the_profile(self):
        """Every profile, at any time inside the window, also across UTC midnight and at a step's edges."""
        profiles = [peak(0, 140, "06:30", "07:30"), peak(20, 150, "06:20", "06:40"), peak(20, 150, "06:16", "06:29"),
                    peak(20, 150, "06:15", "07:15", ramp=15), peak(5, 90, "06:07", "08:53", ramp=7),
                    Profile([("01:00", 30), ("05:31", 31), ("05:31", 80), ("09:29", 10)]),
                    Profile([("00:00", 50), ("23:10", 90)]), Profile([("00:00", 5), ("00:00", 40), ("22:30", 40)]),
                    flat(12)]
        for start in (SIM_START, DAY0 + hm("05:37"), DAY0 + hm("22:00"), DAY0 + hm("23:50")):
            t0 = start - start % 900
            for p in profiles:
                with self.subTest(start=start, profile=p.points):
                    f = p.forecast(start)
                    pts, last = [], t0 - 1
                    for hhmm, v in f:  # back to epoch times; the window is 4 hours, so a smaller time is the next day
                        t = math.floor(t0 / 86400) * 86400 + hm(hhmm)
                        while t < last:
                            t += 86400
                        pts.append((t, v))
                        last = t
                    self.assertEqual((pts[0][0], pts[-1][0]), (t0, t0 + 4 * 3600))

                    def read(t):  # straight lines, the value after a step at t
                        for (a, va), (b, vb) in zip(pts, pts[1:]):
                            if a <= t < b:
                                return va + (vb - va) * (t - a) / (b - a)
                        return pts[-1][1]

                    times = set(range(int(t0), int(t0) + 4 * 3600, 30))
                    times |= {t + d for t, _ in pts for d in (-1, 0, 1) if t0 <= t + d < t0 + 4 * 3600}
                    for t in sorted(times):
                        self.assertAlmostEqual(read(t), p.value(t), delta=0.006, msg=f"at {t - t0} s")


class Cost(unittest.TestCase):
    """A hand-built hour from 06:00 to 07:00, with every cause, against numbers worked out by hand."""

    WL = Workload(
        services={"a": ServiceLoad(flat(60)), "b": ServiceLoad(flat(30)), "c": ServiceLoad(flat(50)),
                  "d": ServiceLoad(Profile([("06:00", 0), ("07:00", 120)])), "e": ServiceLoad(flat(6))},
        machines={"m3": MachineLoad(cpu=1.0, own=flat(50), own_load_per_100=1.0)},
    )

    def day(self):
        return {
            # a is down from 06:10 to 06:20 and moves to m2 (where c runs) at 06:45
            "a": Track("m1", switches=[(at(45), "m2")], down=[(at(10), at(20))]),
            "b": Track("m2", depends_on=["a"]),
            "c": Track("m2", depends_on=["a"], colocate=True),
            # d's users grow 0 -> 120; m3 (cpu 1, its own load 0.5) overloads once d has more than 50
            "d": Track("m3", copies=[Copy("m3", "m4", at(30), at(40))]),
            "e": Track("m4", down=[(at(50), None)]),  # still down at the end
        }

    def test_each_cause_is_exact(self):
        out = cost(self.WL, self.day(), at(0), at(60))
        c = out["by_cause"]
        self.assertAlmostEqual(c["down"], 60 * 10 + 6 * 10, places=6)
        self.assertAlmostEqual(c["dependency_down"], 30 * 10 + 50 * 10, places=6)
        self.assertAlmostEqual(c["split"], 0.2 * 50 * 35, places=6)  # apart from a on m1, a up: 35 minutes
        # The copy (0.25) beats the overload all through 06:30-06:40 (at most 1 - 1/1.3 = 0.23).
        self.assertAlmostEqual(c["copy"], 0.25 * (40 ** 2 - 30 ** 2), places=6)

        # Overload: d's users 2t, load L = 0.5 + 0.02t over cpu 1 from t = 25 (minutes after 06:00).
        def svc(t):  # the integral of 2t (1 - 1/L)
            return t * t - (100 * t - 2500 * math.log(0.5 + 0.02 * t))

        def own(t):  # the integral of 50 (1 - 1/L)
            return 50 * t - 2500 * math.log(0.5 + 0.02 * t)

        self.assertAlmostEqual(c["overload"], svc(30) - svc(25) + svc(60) - svc(40), places=3)
        self.assertAlmostEqual(c["own"], own(60) - own(25), places=3)
        self.assertEqual(out["own"], {"m3": round(own(60) - own(25), 3)})
        self.assertAlmostEqual(out["total"], sum(c.values()), places=2)
        self.assertEqual(out["by_service"]["b"], 300.0)
        self.assertEqual(out["by_service_cause"]["c"], {"dependency_down": 500.0, "split": 350.0})
        self.assertEqual(out["copies"], [{"service": "d", "from": "m3", "to": "m4", "start": at(30), "end": at(40),
                                          "users_at_start": 60.0}])

    def test_matches_a_fine_sum(self):
        """The closed form agrees with a midpoint sum at 1-second steps."""
        wl, day = self.WL, self.day()
        out = cost(wl, day, at(0), at(60))
        total = 0.0
        for i in range(3600):
            t = at(0) + i + 0.5
            u = {n: wl.services[n].usage.value(t) for n in day}
            down = {n: day[n].is_down(t) for n in day}
            load = 0.5 + (u["d"] / 100 if not down["d"] else 0)
            over = max(0.0, 1 - 1 / load)
            for n, tr in day.items():
                if down[n] or any(down[x] for x in tr.depends_on):
                    f = 1.0
                else:
                    f = max(0.25 if tr.copying(t) else 0.0,
                            0.2 if tr.colocate and day["a"].active(t) != tr.active(t) else 0.0,
                            over if tr.active(t) == "m3" else 0.0)
                total += u[n] * f / 60
            total += 50 * over / 60
        self.assertAlmostEqual(out["total"], total, delta=0.01)

    def test_a_lost_service_does_no_work_so_its_load_leaves_its_machine(self):
        # a (300 users, 3 cpu) is down all hour on m (cpu 1); b (30 users) runs there: no overload for b.
        wl = Workload(services={"a": ServiceLoad(flat(300)), "b": ServiceLoad(flat(30))},
                      machines={"m": MachineLoad(cpu=1.0)})
        day = {"a": Track("m", down=[(at(0), None)]), "b": Track("m")}
        out = cost(wl, day, at(0), at(60))
        self.assertEqual(out["by_service_cause"]["b"], {})
        self.assertAlmostEqual(out["by_cause"]["down"], 300 * 60, places=6)
        # A dependency's loss also removes its dependent's load: c (200 users) depends on a.
        wl = Workload(services={"a": ServiceLoad(flat(10)), "b": ServiceLoad(flat(30)), "c": ServiceLoad(flat(200))},
                      machines={"m": MachineLoad(cpu=1.0)})
        day = {"a": Track("x", down=[(at(0), None)]), "b": Track("m"), "c": Track("m", depends_on=["a"])}
        self.assertEqual(cost(wl, day, at(0), at(60))["by_service_cause"]["b"], {})

    def test_a_dependencys_loss_is_transitive(self):
        wl = Workload(services={n: ServiceLoad(flat(10)) for n in ("a", "b", "c")})
        day = {"a": Track("m1", down=[(at(0), None)]), "b": Track("m2", depends_on=["a"]),
               "c": Track("m3", depends_on=["b"])}
        out = cost(wl, day, at(0), at(60))
        self.assertEqual(out["by_service_cause"]["c"], {"dependency_down": 600.0})
        self.assertEqual(out["by_service_cause"]["b"], {"dependency_down": 600.0})

    def test_a_down_interval_open_at_the_end_runs_through_the_tail(self):
        # usage_cost prices the day from t0 to its last message plus the workload's tail (1800 s).
        wl = Workload(services={"a": ServiceLoad(flat(100))})
        day = {"a": Track("m", down=[(at(5), None)])}

        class World:
            workload = wl

        import relay.workload as workload_mod
        old = workload_mod.tracks
        workload_mod.tracks = lambda world: day
        try:
            out = usage_cost(World(), at(0), at(10))
        finally:
            workload_mod.tracks = old
        self.assertEqual(wl.tail_s, 1800)
        self.assertAlmostEqual(out["by_cause"]["down"], 100 * (5 + 30), places=6)
        self.assertEqual(out["window"], [at(0), at(10) + 1800])

    def test_near_flat_load_is_integrated_without_cancellation(self):
        """A service's ramp and its machine's own ramp almost cancel: the load changes by a millionth. The closed
        form cancels there; the cost must still match a 1-second midpoint sum, and own users lose nothing below 0."""
        for top in (200.000001, 200.0001, 200.01):
            wl = Workload(services={"s": ServiceLoad(Profile([("06:00", 100), ("07:00", 200)]))},
                          machines={"A": MachineLoad(cpu=2.0, own=Profile([("06:00", top), ("07:00", 100)]))})
            day = {"s": Track("A")}
            out = cost(wl, day, at(0), at(60))
            fine_s = fine_o = 0.0
            for i in range(3600):
                t = at(0) + i + 0.5
                u, o = wl.services["s"].usage.value(t), wl.machines["A"].own.value(t)
                over = max(0.0, 1 - 2.0 / ((u + o) / 100))
                fine_s += u * over / 60
                fine_o += o * over / 60
            with self.subTest(top=top):
                self.assertGreaterEqual(out["by_cause"]["own"], 0.0)
                self.assertAlmostEqual(out["by_cause"]["overload"], fine_s, delta=0.01)
                self.assertAlmostEqual(out["by_cause"]["own"], fine_o, delta=0.01)

    def test_a_copy_from_a_standby_costs_nothing(self):
        day = {"a": Track("m1", copies=[Copy("m2", "m3", at(0), at(10))])}
        out = cost(Workload(services={"a": ServiceLoad(flat(60))}), day, at(0), at(60))
        self.assertEqual(out["total"], 0.0)

    def test_crossing_into_overload_mid_copy_switches_cause(self):
        # d alone on m: L = 0.02t over cpu 1, so the loss passes 0.25 at L = 4/3 (t = 66.67) inside the copy.
        wl = Workload(services={"d": ServiceLoad(Profile([("06:00", 0), ("08:00", 240)]))},
                      machines={"m": MachineLoad(cpu=1.0)})
        day = {"d": Track("m", copies=[Copy("m", "x", at(60), at(80))])}
        out = cost(wl, day, at(60), at(80))
        t1 = 200 / 3

        def over(t):  # the integral of 2t (1 - 50 / t)
            return t * t - 100 * t

        self.assertAlmostEqual(out["by_cause"]["copy"], 0.25 * (t1 ** 2 - 60 ** 2), places=3)
        self.assertAlmostEqual(out["by_cause"]["overload"], over(80) - over(t1), places=3)


def world(workload=None):
    clock = SimClock()
    w = SimWorld(homelab(clock), clock, [], [], workload=workload)
    for n in ("rack2", "rack-laptop"):
        w.machines[n].capacity = 2
    w.add_service(SimService("env-faas", "rack2", data="local", copy_s=180, kind="incus"))
    w.add_service(SimService("env-diayn", "rack-laptop", data="local", copy_s=180))
    w.tick()
    return clock, w


class Copies(unittest.TestCase):
    def test_the_copy_factor_stretches_the_copy_and_the_source_pays(self):
        wl = Workload(services={"env-faas": ServiceLoad(flat(100))},
                      machines={"rack-laptop": MachineLoad(cpu=8, copy_factor=3)}, tail_s=0)
        clock, w = world(wl)
        out = w.start_service("rack-laptop", "env-faas")
        self.assertEqual(out["copying_s"], 540)
        started = [e for e in w.events if e["what"] == "service_started"][0]
        self.assertEqual((started["copy_s"], started["source"]), (540, "rack2"))
        clock.advance(539)
        w.tick()
        self.assertEqual(w.check("rack1", "rack-laptop", "env-faas")["evidence"]["env-faas"], "copying")
        clock.advance(61)
        w.tick()
        self.assertTrue(w.check("rack1", "rack-laptop", "env-faas")["pass"])
        res = usage_cost(w, SIM_START, clock())
        self.assertEqual(res["by_cause"]["copy"], 0.25 * 100 * 9)
        self.assertEqual(res["by_service_cause"]["env-faas"], {"copy": 225.0})
        self.assertEqual(res["window"], [SIM_START, SIM_START + 600])

    def test_without_a_workload_nothing_changes(self):
        clock, w = world()
        self.assertEqual(w.start_service("rack-laptop", "env-faas")["copying_s"], 180)
        started = [e for e in w.events if e["what"] == "service_started"][0]
        self.assertNotIn("source", started)
        self.assertNotIn("planning", SimDriver(w, "rack2").status())
        self.assertIsNone(usage_cost(w, SIM_START, clock()))

    def test_a_missing_runtime_breaks_the_copy(self):
        wl = Workload(machines={"rack2": MachineLoad(cpu=4, runtimes=("incus",)),
                                "rack-laptop": MachineLoad(cpu=4, runtimes=("podman",))})
        clock, w = world(wl)
        self.assertTrue(w.start_service("rack-laptop", "env-faas")["ok"])  # the copy starts
        clock.advance(180)
        w.tick()
        self.assertEqual(w.check("rack1", "rack-laptop", "env-faas")["evidence"]["env-faas"], "failed")
        self.assertTrue(w.check("rack1", "rack2", "env-faas")["pass"])  # its home runs it
        self.assertTrue(w.start_service("rack2", "env-diayn")["ok"])  # no kind: runs anywhere
        clock.advance(180)
        w.tick()
        self.assertTrue(w.check("rack1", "rack2", "env-diayn")["pass"])


def _with_kind(text, service, line):
    return text.replace(f'name = "{service}"\n', f'name = "{service}"\n{line}\n', 1)


class Runs(unittest.TestCase):
    def test_a_runtime_mismatch_fails_its_check_rolls_back_and_cannot_return(self):
        text = _with_kind(SERVICE_CONFIGS["service-migration"], "env-faas", 'kind = "incus"')
        wl = Workload(machines={"rack2": MachineLoad(cpu=4, runtimes=("incus",)),
                                "rack-laptop": MachineLoad(cpu=4, runtimes=("podman",))})
        store = Store(":memory:")
        res = run_sim("service-migration", lambda m: ScriptedModel("service-migration"), cfg=loads(text),
                      store=store, run="r", workload=wl)
        self.assertEqual(res.outcome, "done")
        self.assertEqual(res.services["env-faas"]["moves"],
                         {"moved": 0, "failed": 1, "cancelled": 0, "requested": 1, "back": 0, "rolled_back": 1})
        held = [m for m in store.messages("r") if m["type"] == "help" and m["data"].get("reason") == "services_held"]
        self.assertIn("its copy failed its check on rack-laptop today", held[0]["body"])
        # Exactly the breaks_service day: the same messages, and env-faas goes down with rack2.
        ref = Store(":memory:")
        run_sim("migration-fails", lambda m: ScriptedModel("migration-fails"), store=ref, run="r")
        self.assertEqual(log_signature(store, "r"), log_signature(ref, "r"))
        self.assertEqual(res.services["env-faas"]["downtime_s"], 1020.0)
        self.assertIsNotNone(res.usage_cost)
        self.assertEqual(res.usage_cost["total"], 0.0)  # no users declared

    def test_usage_cost_of_a_day_is_kept_and_repeatable(self):
        wl = Workload(services={"env-faas": ServiceLoad(peak(20, 150, "06:15", "07:15", ramp=15)),
                                "env-diayn": ServiceLoad(flat(40))},
                      machines={"rack-laptop": MachineLoad(cpu=1.0, own=flat(50))})
        runs = [run_sim("service-migration", lambda m: ScriptedModel("service-migration"), workload=wl)
                for _ in range(2)]
        a, b = (r.usage_cost for r in runs)
        self.assertEqual(a, b)
        self.assertGreater(a["by_cause"]["copy"], 0)
        self.assertGreater(a["by_cause"]["overload"] + a["by_cause"]["own"], 0)  # env-faas runs on rack-laptop
        self.assertEqual({c["service"] for c in a["copies"]}, {"env-faas", "env-diayn"})
        self.assertIn("usage_cost", runs[0].to_dict())
        json.dumps(runs[0].to_dict())  # --json keeps it


class Recorder:
    """The scripted model, recording each prompt and the status its agent saw."""

    def __init__(self, scenario, me, seen):
        self.inner = ScriptedModel(scenario)
        self.me = me
        self.seen = seen

    def __call__(self, messages, ctx):
        self.seen.append((self.me, json.dumps(messages), ctx["status"], ctx["state"]))
        return self.inner(messages, ctx)


def _state_view(prompt):
    """The agent's view, as its prompt's State line shows it."""
    for m in json.loads(prompt):
        if m["content"].startswith("State:\n"):
            return json.loads(m["content"][len("State:\n"):].split("\n\nRecent messages")[0])
    raise AssertionError("no State in the prompt")


NAMES = ("rack1", "vps1", "rack2", "rack-laptop", "ms1")


def leak_workload():
    return Workload(
        services={"env-faas": ServiceLoad(peak(20, 150, "06:15", "07:15")), "env-diayn": ServiceLoad(flat(40))},
        machines={m: MachineLoad(cpu=10 + i, own=flat(5 * i), runtimes=("incus", "podman", f"rt-{m}"))
                  for i, m in enumerate(NAMES)})


class Private(unittest.TestCase):
    def test_planning_facts_reach_only_their_own_agent(self):
        seen = []
        store = Store(":memory:")
        res = run_sim("service-migration", lambda m: Recorder("service-migration", m, seen), store=store, run="r",
                      workload=leak_workload())
        self.assertEqual(res.outcome, "done")
        for i, me in enumerate(NAMES):
            mine = [x for x in seen if x[0] == me]
            self.assertTrue(mine)
            for _, prompt, status, _ in mine:
                self.assertEqual(status["planning"]["cpu"], 10 + i)
                self.assertEqual(_state_view(prompt)["your_machine_now"]["planning"]["runtimes"],
                                 ["incus", "podman", f"rt-{me}"])
                for other in NAMES:
                    if other != me:
                        self.assertNotIn(f"rt-{other}", prompt)
        # Each agent's planning forecasts only the services whose home it is, also while it hosts another's.
        homes = {"rack2": ["env-faas"], "rack-laptop": ["env-diayn"]}
        hosted = set()
        for me, _, status, state in seen:
            self.assertEqual(sorted(status["planning"].get("services", {})), homes.get(me, []), me)
            hosted |= {(me, n) for n, v in (state.get("services") or {}).items() if v["host"] == me and v["home"] != me}
        self.assertTrue(hosted)  # some agent hosted a guest and still saw only its own services' forecasts
        self.assertEqual(sorted(seen[0][2]["planning"]), ["cpu", "own_load", "runtimes"])  # rack1 is home to none
        rack2 = next(s for who, _, s, _ in seen if who == "rack2")["planning"]
        self.assertEqual(rack2["services"]["env-faas"]["users"][:3], [["05:30", 20], ["06:15", 20], ["06:15", 150]])
        # Not in any message (surveys included), nor in the channel's state.
        msgs = store.messages("r")
        self.assertTrue(any(m["type"] == "survey" for m in msgs))
        for m in msgs:
            self.assertNotIn("rt-", json.dumps([m["body"], m["data"]]))
            self.assertNotIn("planning", json.dumps(m["data"]))
        for *_, state in seen:
            self.assertNotIn("rt-", json.dumps(state, default=str))

    def test_an_options_day_forecasts_only_each_agents_own_services(self):
        """placement-spare: rack2's env-ci and rack-laptop's env-web stay on vps1 for a while; vps1 hosts them but
        its planning never forecasts them, and no agent's planning names another machine's service."""
        seen = []
        run_sim("placement-spare", lambda m: Recorder("placement-spare", m, seen), run="r")
        cfg = loads(scenario_config_text("placement-spare"))
        homes = {}
        for sc in cfg.services:
            homes.setdefault(sc.home, []).append(sc.name)
        hosted = set()
        for me, _, status, state in seen:
            if "planning" not in status:
                continue  # a status read while the machine reboots
            self.assertEqual(sorted(status["planning"].get("services", {})), sorted(homes.get(me, [])), me)
            hosted |= {(me, n) for n, v in (state.get("services") or {}).items() if v["host"] == me and v["home"] != me}
        self.assertIn("vps1", {m for m, _ in hosted})

    def test_facts_and_checks_of_any_machine_carry_none_of_it(self):
        clock, w = world(leak_workload())
        for m in NAMES:
            self.assertIn("planning", SimDriver(w, m).status())
            for reader in NAMES:
                text = json.dumps([w.facts(m), SimDriver(w, reader).check(m), w.status(m)])
                self.assertNotIn("planning", text)
                self.assertNotIn("rt-", text)


class Config(unittest.TestCase):
    BASE = SERVICE_CONFIGS["service-migration"]

    def test_kind_depends_on_and_colocate_are_read(self):
        text = _with_kind(_with_kind(self.BASE, "env-faas", 'kind = "incus"'), "env-diayn",
                          'kind = "podman"\ndepends_on = ["env-faas"]\ncolocate = true')
        cfg = loads(text)
        faas, diayn = cfg.services
        self.assertEqual((faas.kind, faas.depends_on, faas.colocate), ("incus", [], False))
        self.assertEqual((diayn.kind, diayn.depends_on, diayn.colocate), ("podman", ["env-faas"], True))

    def test_bad_traits_are_refused(self):
        for svc, line in (("env-faas", 'depends_on = ["env-faas"]'), ("env-faas", 'depends_on = ["nothing"]'),
                          ("env-faas", 'depends_on = ["rack1"]'), ("env-faas", "colocate = true"),
                          ("env-faas", 'kind = "in cus"'), ("env-faas", "colocate = 1"),
                          ("env-faas", 'depends_on = ["env-diayn", "env-diayn"]')):
            with self.subTest(line=line), self.assertRaises(ConfigError):
                loads(_with_kind(self.BASE, svc, line))
        circle = _with_kind(_with_kind(self.BASE, "env-faas", 'depends_on = ["env-diayn"]'), "env-diayn",
                            'depends_on = ["env-faas"]')
        with self.assertRaisesRegex(ConfigError, "circle"):
            loads(circle)

    def test_the_services_view_shows_traits_only_when_set(self):
        text = _with_kind(_with_kind(self.BASE, "env-faas", 'kind = "incus"'), "env-diayn",
                          'depends_on = ["env-faas"]\ncolocate = true')
        seen = []
        run_sim("service-migration", lambda m: Recorder("service-migration", m, seen), cfg=loads(text), max_steps=5)
        state = seen[0][3]["services"]
        self.assertEqual(state["env-faas"]["kind"], "incus")
        self.assertNotIn("depends_on", state["env-faas"])
        self.assertEqual((state["env-diayn"]["depends_on"], state["env-diayn"]["colocate"]), (["env-faas"], True))
        self.assertNotIn("kind", state["env-diayn"])
        view = _state_view(seen[0][1])["services"]
        self.assertEqual(view["env-faas"], {"home": "rack2", "host": "rack2", "kind": "incus"})
        self.assertEqual(view["env-diayn"], {"home": "rack-laptop", "host": "rack-laptop",
                                             "depends_on": ["env-faas"], "colocate": True})

    def test_a_workload_must_fit_its_config(self):
        cfg = loads(_with_kind(self.BASE, "env-faas", 'kind = "incus"'))
        for wl in (Workload(machines={"nowhere": MachineLoad(cpu=1)}), Workload(services={"env-x": ServiceLoad(flat(1))}),
                   Workload(machines={"rack2": MachineLoad(cpu=1, runtimes=("podman",))}),
                   Workload(machines={"rack2": MachineLoad(cpu=0)}),
                   Workload(machines={"rack2": MachineLoad(cpu=1, runtimes=("incus", ""))}),
                   Workload(machines={"rack2": MachineLoad(cpu=1, runtimes=("incus", "pod man"))}),
                   Workload(machines={"rack2": MachineLoad(cpu=1, runtimes=("incus", 3))})):
            with self.subTest(wl=wl), self.assertRaises(ValueError):
                wl.validate(cfg)
        with self.subTest("runtimes=(\"podman\") is one name, not five letters"):
            wl = Workload(machines={"rack1": MachineLoad(cpu=2, runtimes=("podman"))})
            self.assertEqual(wl.machines["rack1"].runtimes, ("podman",))
            self.assertTrue(wl.runs("rack1", "podman"))
            self.assertFalse(wl.runs("rack1", "man"))
            self.assertEqual(wl.planning("rack1", [], SIM_START)["runtimes"], ["podman"])
            with self.assertRaises(ValueError):
                Workload(machines={"rack2": MachineLoad(cpu=1, runtimes=("podman"))}).validate(cfg)  # env-faas: incus
            wl = Workload(machines={"rack2": MachineLoad(cpu=1, runtimes=["podman", "incus"])})
            wl.validate(cfg)
            self.assertEqual(wl.machines["rack2"].runtimes, ("podman", "incus"))


# The scripted guided days before the placement milestone: the first 16 hex digits of the sha256 of their
# log_signature, joined by newlines. The placement work must leave them as they are; a deliberate change to an
# old scenario updates the number here and says why.
OLD_SIGNATURES = {
    "clean": "2565813a0aa5765e", "backup-window": "d53db27dfb8040e6", "rsync-break": "d28ae4f13588346e",
    "slot-clash": "aed45d5d4c2a51f1", "stale-status": "7a3c0739485ad03a", "crash-mid-reboot": "77565e91d5563646",
    "stubborn": "546008e0e5be7898", "lost-machine": "5f0740f3fd80fd38", "service-migration": "e4265b7c7263bbac",
    "migration-capacity": "0b0c1c9f4f2a7b87", "migration-fails": "fcfe93b3a0c7190a",
}
OLD_DOWNTIME = {"service-migration": {"env-faas": 0, "env-diayn": 0},
                "migration-capacity": {"env-faas": 1020.0, "env-ci": 0, "env-diayn": 0, "env-web": 1020.0},
                "migration-fails": {"env-faas": 1020.0, "env-diayn": 0}}


class OldScenarios(unittest.TestCase):
    def test_old_scenarios_are_unchanged(self):
        for scenario, sig in OLD_SIGNATURES.items():
            with self.subTest(scenario=scenario):
                self.assertNotIn(scenario, WORKLOADS)
                seen = []
                store = Store(":memory:")
                res = run_sim(scenario, lambda m: Recorder(scenario, m, seen), store=store, run="r")
                got = hashlib.sha256("\n".join(log_signature(store, "r")).encode()).hexdigest()[:16]
                self.assertEqual(got, sig)
                self.assertIsNone(res.usage_cost)
                self.assertEqual({n: v["downtime_s"] for n, v in res.services.items()}, OLD_DOWNTIME.get(scenario, {}))
                self.assertFalse(any("source" in e for e in res.events if e["what"] == "service_started"))
                self.assertFalse(any("planning" in p for _, p, _, _ in seen))


# ---------------------------------------------------------------- planned downs (decision 5)

PD_CFG = FIVE.replace('name = "rack2"', 'name = "rack2"\ncapacity = 2').replace(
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
PD_ORDER = ["rack2", "rack-laptop", "vps1", "rack1", "ms1"]  # rack2's slot opens at the approval


def planned(services, body="Let it go down with me in my slot."):
    return {"to": ["person"], "body": body, "data": {"reason": "services_held", "services": services}}


class PlannedDowns(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.ch = channel(loads(PD_CFG), clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved(PD_ORDER)

    def ask(self, who="rack2", services=("env-faas",)):
        return self.s.send(who, "help", **planned(list(services)))

    def test_a_host_asks_and_the_person_lets_its_service_go_down_although_a_target_has_room(self):
        self.assertEqual(self.ch.state()["targets"]["env-faas"], ["rack-laptop"])
        out = self.ask()
        self.assertTrue(out["accepted"])
        self.assertEqual(out["derived"], [])  # the channel asks nothing of its own: this is the Help
        st = self.ch.state()
        self.assertEqual([h for h in st["helps"] if h["id"] == out["message"]["id"]],
                         [{"id": out["message"]["id"], "reason": "services_held", "machine": "rack2", "kind": "held",
                           "planned": True, "services": ["env-faas"]}])
        self.assertEqual(default_decision(out["message"], st, 0), "down")
        self.s.refused("rack2", "going_down", "services_held")  # not before the person's answer
        self.s.refused("person", "answer", "cite", re=out["message"]["id"], data={})  # it needs a decision
        self.s.ok("person", "answer", re=out["message"]["id"], data={"decision": "down"})
        st = self.ch.state()
        self.assertEqual(st["waivers"], {"rack2": ["env-faas"]})
        self.assertEqual(st["help_open"], [])
        self.s.ok("rack2", "going_down")

    def test_only_the_slot_holder_asks_about_services_it_runs_that_are_not_moving(self):
        self.s.refused("rack-laptop", "help", "planned_down", **planned(["env-diayn"]))  # its slot is not open
        out = self.s.refused("rack2", "help", "planned_down", **planned(["env-diayn"]))
        self.assertIn("env-diayn runs on rack-laptop, not on rack2", out["message"]["body"])
        self.s.refused("rack2", "help", "cite", to=["all"], data={"reason": "services_held", "services": ["env-faas"]})
        for bad in ({"reason": "services_held"}, {"reason": "services_held", "services": []},
                    {"reason": "services_held", "services": ["env-faas", "env-faas"]},
                    {"reason": "services_held", "services": "env-faas"},
                    {"reason": "services_held", "services": ["env-nothing"]}):
            with self.subTest(data=bad), self.assertRaises(InvalidMessage):
                self.s.send("rack2", "help", to=["person"], data=bad)
        self.s.ok("rack2", "move_service", data={"service": "env-faas", "to": "rack-laptop"})
        self.s.refused("rack2", "help", "planned_down", **planned(["env-faas"]))  # it is moving

    def test_one_question_at_a_time_and_wait_holds_it_back(self):
        first = self.ask()
        self.s.refused("rack2", "help", "help_open", **planned(["env-faas"]))
        self.s.ok("rack2", "help", to=["person"], body="Something else.")  # an ordinary help is not held back
        self.s.ok("person", "answer", re=first["message"]["id"], data={"decision": "wait"})
        out = self.s.refused("rack2", "help", "planned_down", **planned(["env-faas"]))
        self.assertIn("asked to wait", out["message"]["body"])
        self.clock.advance(self.ch.cfg.rules.overdue_wait_s + 1)
        again = self.ask()
        self.assertTrue(again["accepted"])
        self.s.ok("person", "answer", re=again["message"]["id"], data={"decision": "skip"})
        self.assertEqual(self.ch.state()["phases"]["rack2"], "skipped")

    def test_a_service_moved_meanwhile_makes_the_question_moot(self):
        out = self.ask()
        self.s.ok("rack2", "move_service", data={"service": "env-faas", "to": "rack-laptop"})
        ans = self.s.refused("person", "answer", "cite", re=out["message"]["id"], data={"decision": "down"})
        self.assertIn("no longer applies", ans["message"]["body"])
        self.assertEqual(self.ch.state()["waivers"], {})

    def test_an_unmovable_or_already_waived_service_cannot_be_planned_down(self):
        cfg = PD_CFG.replace('name = "rack2"\ncapacity = 2', 'name = "rack2"\ncapacity = 3') + """
[[service]]
name = "env-fixed"
home = "rack2"
data = "local"
copy_minutes = 3
movable = false
"""
        ch = channel(loads(cfg), clock=Clock())
        s = Script(ch)
        s.scheduled_and_approved(PD_ORDER)
        out = s.refused("rack2", "help", "planned_down", **planned(["env-fixed"]))
        self.assertIn("env-fixed is not movable", out["message"]["body"])
        first = s.ok("rack2", "help", **planned(["env-faas"]))
        s.ok("person", "answer", re=first["message"]["id"], data={"decision": "down"})
        out = s.refused("rack2", "help", "planned_down", **planned(["env-faas"]))
        self.assertIn("already let env-faas go down", out["message"]["body"])

    def test_down_waives_only_the_named_services_still_there_and_not_moving(self):
        """A planned down names two services; the host moves one of them meanwhile: the person's down waives the
        other only (the moved one runs elsewhere and must come home as usual)."""
        cfg = PD_CFG.replace('name = "rack2"\ncapacity = 2', 'name = "rack2"\ncapacity = 3').replace(
            'name = "rack-laptop"\ncapacity = 2', 'name = "rack-laptop"\ncapacity = 3') + """
[[service]]
name = "env-two"
home = "rack2"
data = "local"
copy_minutes = 3
"""
        ch = channel(loads(cfg), clock=Clock())
        s = Script(ch)
        s.scheduled_and_approved(PD_ORDER)
        out = s.ok("rack2", "help", **planned(["env-faas", "env-two"]))
        s.ok("rack2", "move_service", data={"service": "env-faas", "to": "rack-laptop"})
        s.ok("person", "answer", re=out["message"]["id"], data={"decision": "down"})
        self.assertEqual(ch.state()["waivers"], {"rack2": ["env-two"]})
        self.assertEqual(replay_state(ch.cfg, ch.store.messages("test"))["waivers"], {"rack2": ["env-two"]})

    def test_an_agents_other_helps_are_unchanged(self):
        out = self.s.ok("rack2", "help", to=["person"], body="Stuck.", data={"reason": "something"})
        self.assertEqual([h for h in self.ch.state()["helps"] if h["id"] == out["message"]["id"]],
                         [{"id": out["message"]["id"], "reason": "agent", "machine": "rack2"}])
        self.assertIsNone(default_decision(out["message"], self.ch.state(), 0))

    def test_a_replay_reaches_the_same_state(self):
        out = self.ask()
        self.s.ok("person", "answer", re=out["message"]["id"], data={"decision": "down"})
        self.s.ok("rack2", "going_down")
        live = self.ch.state()
        replayed = replay_state(self.ch.cfg, self.ch.store.messages("test"))
        for k in ("waivers", "helps", "help_open", "phases", "services", "expecting"):
            self.assertEqual(replayed[k], live[k], k)

    def held_move_timeouts(self, rounds=4):
        out = []
        for _ in range(rounds):
            self.clock.advance(self.ch.cfg.rules.check_within_s + 1)
            out += [m for m in self.ch.tick() if m["type"] == "timeout" and "move_service" in m["body"]]
        return out

    def test_while_the_person_decides_the_host_is_not_told_to_move_those_services(self):
        kinds = lambda: [e["kind"] for e in self.ch.state()["expecting"]]
        self.assertIn("held_move", kinds())
        out = self.ask()
        self.assertNotIn("held_move", kinds())  # the person is deciding about env-faas: no deadline to move it
        self.assertEqual(self.held_move_timeouts(), [])
        self.assertEqual([h["id"] for h in self.ch.state()["helps"]], [out["message"]["id"]])  # still open
        self.s.ok("person", "answer", re=out["message"]["id"], data={"decision": "wait"})
        self.assertIn("held_move", kinds())  # the person did not let it go down: moving it is the way again
        late = self.held_move_timeouts(1)
        self.assertEqual([(m["to"], "env-faas to one of rack-laptop" in m["body"]) for m in late], [(["rack2"], True)])

    def test_the_planned_services_are_left_out_of_the_hosts_service_todo(self):
        from relay.agent import Agent
        from relay.simrun import LocalClient
        clock = SimClock()
        w = SimWorld(homelab(clock), clock, [], [])
        for n in ("rack2", "rack-laptop"):
            w.machines[n].capacity = 2
        w.add_service(SimService("env-faas", "rack2", data="local", copy_s=180))
        w.add_service(SimService("env-diayn", "rack-laptop", data="local", copy_s=180))
        ch = channel(loads(PD_CFG), clock=clock)
        s = Script(ch)
        s.scheduled_and_approved(PD_ORDER)
        agent = Agent("rack2", ch.cfg, LocalClient(ch, w, "rack2"), SimDriver(w, "rack2"), lambda msgs, c: "",
                      clock=clock)
        todo = lambda: agent.view(agent.prepare().ctx)["service_todo"]
        self.assertTrue(todo()[0].startswith("move env-faas out"))
        hid = s.send("rack2", "help", **planned(["env-faas"]))["message"]["id"]
        self.assertEqual([h.get("services") for h in ch.state()["helps"]], [["env-faas"]])
        self.assertEqual(todo(), [f"the person decides whether env-faas goes down with you (your help {hid}); "
                                  "wait for the answer"])

    def test_the_person_can_answer_down_with_relay_answer_and_relay_status_says_so(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        from relay import cli
        hid = self.ask()["message"]["id"]
        client = mock.Mock()
        client.state.side_effect = self.ch.state
        client.send.side_effect = lambda mtype, to, **kw: self.ch.post({"type": mtype, "to": to, **kw}, "person")
        out = io.StringIO()
        with mock.patch.object(cli, "_client", return_value=client), redirect_stdout(out):
            self.assertEqual(cli.main(["status"]), 0)
            self.assertIn(f"help {hid} (services_held, rack2): relay answer {hid} \"...\" --decision down|wait|skip",
                          out.getvalue())
            self.assertEqual(cli.main(["answer", str(hid), "Let it go down.", "--decision", "down"]), 0)
        self.assertEqual(self.ch.state()["waivers"], {"rack2": ["env-faas"]})
        self.assertEqual((cli.decision_choices("overdue"), cli.decision_choices("move")), ("wait|skip", "wait|skip"))

    def test_an_old_services_held_help_without_services_replays_as_the_agents_help(self):
        # Logged before planned downs: an agent's help with that reason and no list was an ordinary help.
        msgs = self.ch.store.messages("test")
        old = dict(msgs[-1], id=msgs[-1]["id"] + 1, type="help", **{"from": "rack2"}, to=["person"], re=None,
                   body="stuck", data={"reason": "services_held"})
        for data in ({"reason": "services_held"}, {"reason": "services_held", "services": []},
                     {"reason": "services_held", "services": "env-faas"}):
            with self.subTest(data=data):
                st = replay_state(self.ch.cfg, msgs + [dict(old, data=data)])
                self.assertEqual([h for h in st["helps"] if h["id"] == old["id"]],
                                 [{"id": old["id"], "reason": "agent", "machine": "rack2"}])


SPARE_PLAN = {"rack2": ["env-ci"], "rack-laptop": ["env-diayn"]}  # S5's best plan: the busy services take the spare


class PlannedDownDays(unittest.TestCase):
    def run_spare(self, plan, store=None):
        return run_sim("placement-spare", lambda m: ScriptedModel("placement-spare", plan.get(m, ())),
                       store=store, run="r")

    def test_the_person_answers_down_and_it_counts_as_a_planned_down(self):
        store = Store(":memory:")
        res = self.run_spare(SPARE_PLAN, store)
        self.assertEqual(res.outcome, "done")
        answers = [i for i in res.interventions if i["kind"] == "answer"]
        self.assertEqual([(i["reason"], i["decision"]) for i in answers], [("planned_down", "down")] * 2)
        self.assertFalse(any(m["type"] == "help" and m["from"] == "channel" for m in store.messages("r")))
        self.assertEqual({n: v["let_down"] for n, v in res.services.items()},
                         {"env-faas": [], "env-ci": ["rack2"], "env-diayn": ["rack-laptop"], "env-web": []})
        default = self.run_spare({})  # name order: env-ci and env-diayn take the spare, the person is asked
        self.assertEqual([i["reason"] for i in default.interventions if i["kind"] == "answer"], ["services_held"] * 2)
        self.assertLess(res.usage_cost["total"], 0.5 * default.usage_cost["total"])
        # Repeatable, and a replay of the log reaches the channel's final state.
        again = Store(":memory:")
        self.run_spare(SPARE_PLAN, again)
        self.assertEqual(log_signature(store, "r"), log_signature(again, "r"))
        cfg = loads(SERVICE_CONFIGS["placement-spare"])
        self.assertEqual(replay_state(cfg, store.messages("r"))["waivers"],
                         {"rack2": ["env-ci"], "rack-laptop": ["env-diayn"]})

    def test_the_analyzer_counts_planned_downs_apart(self):
        import os
        import sys
        import tempfile
        sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bench"))
        from analyze_sim import analyze, load

        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "a.sqlite3")
            res = self.run_spare(SPARE_PLAN, Store(db))
            x = analyze("r", load(db, "")["r"], res.to_dict())
        self.assertEqual(x["helps"], {"planned down": 2})

    def test_a_planned_down_asked_too_early_is_refused_and_the_service_moves(self):
        """A host that asks before its slot is refused, asks no more, and moves the service as usual."""
        class Early(ScriptedModel):
            def decide(self, ctx):
                if ctx["machine"] == "rack2" and ctx["state"]["approved"] is not None and not any(
                        self._asked_down(m, "rack2") for m in ctx["recent"]):
                    if ctx["state"]["open_slot"] != ctx["my_slot"]:
                        return json.dumps({"action": "post", "args": dict(planned(["env-ci"]), type="help"), "why": "early"})
                return super().decide(ctx)

        store = Store(":memory:")
        res = run_sim("placement-spare", lambda m: Early("placement-spare", SPARE_PLAN.get(m, ())), store=store, run="r")
        self.assertEqual(res.outcome, "done")
        self.assertEqual(res.refused.get("planned_down"), 1)
        self.assertEqual(res.invalid_answers, 0)
        self.assertEqual([i["reason"] for i in res.interventions if i["kind"] == "answer"],
                         ["services_held", "planned_down"])  # rack2 moved env-ci; rack-laptop's plan stands
        self.assertTrue(any(m["type"] == "move_service" and m["data"]["service"] == "env-ci"
                            for m in store.messages("r")))


class Scenarios(unittest.TestCase):
    def test_every_placement_scenario_has_a_config_and_a_workload_and_runs_to_the_end(self):
        for name in PLACEMENT_SCENARIOS:
            with self.subTest(scenario=name):
                self.assertIn(name, SCENARIOS)
                cfg = loads(SERVICE_CONFIGS[name])
                self.assertEqual(cfg.rules.service_guidance, "options")
                WORKLOADS[name].validate(cfg)
                res = run_sim(name, lambda m, n=name: ScriptedModel(n))
                self.assertEqual(res.outcome, "done", f"{res.phases} refused {res.refused}")
                self.assertEqual(res.invalid_answers, 0)
                self.assertIsNotNone(res.usage_cost)
                self.assertGreater(res.usage_cost["total"], 0)
                self.assertTrue(res.usage_cost["copies"])

    def test_mirrors_share_their_public_facts(self):
        for a, b in (("placement-load-a", "placement-load-b"), ("placement-runtime-a", "placement-runtime-b")):
            self.assertEqual(SERVICE_CONFIGS[a], SERVICE_CONFIGS[b])
            self.assertNotEqual(WORKLOADS[a], WORKLOADS[b])

    def test_a_missing_runtime_fails_the_copy_in_the_mirror_the_heuristic_gets_wrong(self):
        res = {n: run_sim(n, lambda m, n=n: ScriptedModel(n)) for n in ("placement-runtime-a", "placement-runtime-b")}
        self.assertEqual(res["placement-runtime-a"].services["env-faas"]["moves"]["failed"], 0)
        self.assertEqual(res["placement-runtime-b"].services["env-faas"]["moves"]["failed"], 1)
        self.assertGreater(res["placement-runtime-b"].sim_seconds, res["placement-runtime-a"].sim_seconds)

    def test_service_guidance_is_guided_by_default_and_validated(self):
        self.assertEqual(loads(DEFAULT_CONFIG).rules.service_guidance, "guided")
        for name in OLD_SIGNATURES:
            self.assertEqual(loads(scenario_config_text(name)).rules.service_guidance, "guided")
        text = scenario_config_text("service-migration").replace("max_rounds = 3",
                                                                  'max_rounds = 3\nservice_guidance = "options"')
        self.assertEqual(loads(text).rules.service_guidance, "options")
        # Without [[service]] the view and prompt would stay guided while the channel checks the placement shapes.
        with self.assertRaisesRegex(ConfigError, "needs \\[\\[service\\]\\]"):
            loads(DEFAULT_CONFIG.replace("max_rounds = 3", 'max_rounds = 3\nservice_guidance = "options"'))
        for bad in ('"free"', '""', "1"):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                loads(DEFAULT_CONFIG.replace("max_rounds = 3", f"max_rounds = 3\nservice_guidance = {bad}"))


if __name__ == "__main__":
    unittest.main()
