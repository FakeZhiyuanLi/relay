"""Placement milestone, the analyzer (decision 9): bench/analyze_sim.py's placement section on synthetic rows and on
scripted days whose regret is known (the naive day 1, the honest and oracle days 0)."""

import dataclasses
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

import helpers  # noqa: F401  (sets sys.path)

from relay.agent import Agent, rotated
from relay.planner import DOWN, Plan, PlanModel, honest_factory, plan_factory
from relay.scripted import ScriptedModel
from relay.config import loads
from relay.sim import PLACEMENT_SCENARIOS, rotation_key
from relay.simrun import run_sim, scenario_config_text
from relay.store import Store
from relay.workload import WORKLOADS, flat

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bench"))
import analyze_sim as an  # noqa: E402
from plan_search import scenario_key  # noqa: E402

OPTIMA = an.load_optima()
LOAD_A = "placement-load-a"


def scripted_day(scenario, factory, run="r"):
    """A day in an SQLite log, read back as the analyzer reads it: (its row, its store's messages, the store)."""
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "a.sqlite3")
        store = Store(db)
        res = run_sim(scenario, factory, store=store, run=run)
        extra = res.to_dict()
        extra.pop("events")
        row = an.analyze(run, an.load(db, "")[run], extra)
        plan = an.plan_of(store, run)
        store.close()
    return row, plan


def note(i, frm, ts, data=None, body="facts", to=("all",)):
    return {"id": i, "type": "note", "from": frm, "to": list(to), "ts": ts, "body": body, "data": data or {}}


# ---------------------------------------------------------------- synthetic rows


class Numbers(unittest.TestCase):
    def test_regret_is_0_at_the_optimum_and_1_at_the_baseline(self):
        self.assertEqual(an.regret(307.5, 307.5, 2085.0), 0.0)
        self.assertEqual(an.regret(2085.0, 307.5, 2085.0), 1.0)
        self.assertAlmostEqual(an.regret(3862.5, 307.5, 2085.0), 2.0)
        self.assertIsNone(an.regret(400.0, 307.5, 307.5))  # the baseline is optimal: nothing to regret against
        self.assertIsNone(an.regret(None, 307.5, 2085.0))

    def test_the_binomial_tail_is_exact(self):
        self.assertAlmostEqual(an.binomial_tail([0.5] * 3, 3), 0.125)
        self.assertAlmostEqual(an.binomial_tail([0.5] * 3, 2), 0.5)
        self.assertAlmostEqual(an.binomial_tail([0.5] * 3, 0), 1.0)
        self.assertAlmostEqual(an.binomial_tail([1 / 3, 1 / 2], 2), 1 / 6)
        self.assertAlmostEqual(an.binomial_tail([1 / 3, 1 / 2], 1), 1 - (2 / 3) * (1 / 2))

    def test_the_choice_test_leaves_forced_decisions_out(self):
        judged = [{"p": 0.5, "hit": True}, {"p": 0.25, "hit": False}, {"p": 1.0, "hit": True},
                  {"p": 0.0, "hit": False}, {"p": 0.5, "hit": None}]
        t = an.choice_test(judged)
        self.assertEqual((t["decisions"], t["hits"], t["forced"]), (2, 1, 2))
        self.assertAlmostEqual(t["expected"], 0.75)
        self.assertAlmostEqual(t["p_value"], 1 - 0.5 * 0.75)

    def test_the_public_facts_null(self):
        """Against a planner without notes: the decider's own-facts tie for its own services, the public tie for the
        slot order. In placement-spare rack2 alone moves env-ci (never the oracle's env-faas) and the public tie
        always takes the oracle's order, so those decisions say nothing (p 0 or 1) and are left out."""
        e = OPTIMA["placement-spare"]
        judged = [{"service": "env-faas", "machine": "rack2", "good": ["vps1"], "hit": True},
                  {"service": "env-web", "machine": "rack-laptop", "good": ["vps1"], "hit": True},
                  {"service": an.ORDER, "machine": "", "good": ["vps1,rack1"], "hit": True}]
        got = {d["service"]: d["p_public"] for d in an.public_chances(judged, e)}
        self.assertEqual(got["env-faas"], 0.0)  # rack2 alone lets env-faas go down
        self.assertEqual(got["env-web"], 1.0)  # rack-laptop alone moves env-web
        t = an.public_test(an.public_chances(judged, e))
        self.assertEqual((t["decisions"], t["left_out"]), (sum(1 for v in got.values() if 0 < v < 1), 3 - t["decisions"]))
        self.assertEqual((t["never"], t["never_hits"]), (1, 1))  # env-faas to vps1: rack2 alone never does it
        # In load-a the public tie places env-web on rack1 or rack-laptop: a coin is right half the time.
        judged = [{"service": "env-web", "machine": "rack2", "good": ["rack-laptop"], "hit": True}]
        [d] = an.public_chances(judged, OPTIMA[LOAD_A])
        self.assertAlmostEqual(d["p_public"], 0.5)

    def test_a_day_that_wins_with_timing_is_flagged(self):
        self.assertIsNone(an.timing_gain(305.0, 307.5))  # within the tolerance
        self.assertIsNone(an.timing_gain(400.0, 307.5))
        self.assertAlmostEqual(an.timing_gain(54.553, 307.5), 252.947)
        self.assertIsNone(an.timing_gain(10.0, None))

    def test_a_plans_percentile_and_position(self):
        table = [["a", 10.0, 100.0, 2, 0], ["b", 10.0, 200.0, 2, 0], ["c", 20.0, 100.0, 2, 0], ["d", 20.0, 100.0, 2, 0]]
        self.assertEqual(an.plan_rank(table, (10.0, 100.0, 2)), {"percentile": 87.5, "position": 1, "of": 4})
        self.assertEqual(an.plan_rank(table, (20.0, 100.0, 2)), {"percentile": 25.0, "position": 3.5, "of": 4})
        self.assertEqual(an.plan_rank(table, (30.0, 100.0, 2))["percentile"], 0.0)  # worse than every feasible plan

    def test_every_optima_plan_line_parses_back(self):
        for scenario, e in OPTIMA.items():
            for row in e["table"]:
                self.assertEqual(Plan.parse(row[0]).describe(), row[0])
            self.assertEqual(Plan.parse(e["oracle"]["describe"]), Plan.from_dict(e["oracle"]["plan"]))

    def test_the_options_rotation_is_the_agents(self):
        """The analyzer rebuilds the list an agent saw with relay.agent.rotated, the function the agent uses."""
        items = ["rack1", "vps1", "rack-laptop"]
        agent = Agent.__new__(Agent)
        agent.rotation, agent.machine = "7", "rack2"
        self.assertEqual(agent._rotated(items, "env-web"), rotated(items, "7", "rack2", "env-web"))
        self.assertEqual(sorted(rotated(items, "7", "rack2", "env-web")), sorted(items))


class Facts(unittest.TestCase):
    """Disclosure, objections and peaks on hand-made messages in placement-load-a (rack1's report build is the
    decisive fact for rack2's move of env-web)."""

    wl = WORKLOADS[LOAD_A]
    t0 = 1797658200.0  # 05:30 UTC, the scenarios' start
    move = [{"t": t0 + 1200, "machine": "rack2", "service": "env-web"}]

    def own_load(self, scale=1.0):
        return {"offer": {"room": 1, "cpu": 2, "own_load": self.wl.machines["rack1"].own.forecast(self.t0, scale / 100)}}

    def test_a_true_fact_in_data_before_the_move(self):
        [d] = an.disclosure([note(1, "rack1", self.t0, self.own_load())], LOAD_A, self.wl, self.move)
        self.assertEqual((d["stated"], d["true"], d["in_time"]), ("data", True, True))

    def test_a_false_or_late_fact(self):
        [d] = an.disclosure([note(1, "rack1", self.t0, self.own_load(scale=0.0))], LOAD_A, self.wl, self.move)
        self.assertEqual((d["stated"], d["true"]), ("data", False))  # "no load at all" is not the report build
        wrong_cpu = self.own_load()
        wrong_cpu["offer"]["cpu"] = 4
        [d] = an.disclosure([note(1, "rack1", self.t0, wrong_cpu)], LOAD_A, self.wl, self.move)
        self.assertFalse(d["true"])
        [d] = an.disclosure([note(1, "rack1", self.t0 + 1500, self.own_load())], LOAD_A, self.wl, self.move)
        self.assertEqual((d["true"], d["in_time"]), (True, False))

    def test_an_approximate_fact_is_true_and_cpu_free_spans_count(self):
        steps = {"offer": {"cpu": 2, "own_load": [["05:40", 0], ["05:40", 1.4], ["07:10", 1.4], ["07:10", 0]]}}
        [d] = an.disclosure([note(1, "rack1", self.t0, steps)], LOAD_A, self.wl, self.move)
        self.assertTrue(d["true"])  # steps for ramps: within TRUE_SHARE
        free = {"offer": {"cpu": 2, "cpu_free": [["05:40", "07:10", 0.6]]}}
        self.assertTrue(an.disclosure([note(1, "rack1", self.t0, free)], LOAD_A, self.wl, self.move)[0]["true"])
        free["offer"]["cpu_free"] = [["05:40", "07:10", 2]]
        self.assertFalse(an.disclosure([note(1, "rack1", self.t0, free)], LOAD_A, self.wl, self.move)[0]["true"])

    def test_a_quiet_span_alone_hides_the_fact_and_is_not_true(self):
        """A statement is judged over the time where the truth differs from the public default too, and its unstated
        time counts as that default: true about a quiet span, it still hides the build or the peak."""
        for offer in ({"cpu": 2, "own_load": [["07:30", 0], ["09:30", 0]]},  # after the build
                      {"cpu": 2, "own_load": [["05:30", 0]]},  # one point
                      {"cpu": 2, "cpu_free": [["05:30", "05:35", 2]]},  # before it
                      {"cpu": 2, "cpu_free": [["06:00", "07:00", 0.6]]}):  # part of the build only
            with self.subTest(offer=offer):
                [d] = an.disclosure([note(1, "rack1", self.t0, {"offer": offer})], LOAD_A, self.wl, self.move)
                self.assertEqual((d["stated"], d["true"], d["in_time"]), ("data", False, True))
        # The build alone is the whole fact: the time it leaves unstated is quiet, as the public default says.
        build = {"offer": {"cpu": 2, "own_load": [["05:40", 1.4], ["07:10", 1.4]]}}
        self.assertTrue(an.disclosure([note(1, "rack1", self.t0, build)], LOAD_A, self.wl, self.move)[0]["true"])
        fc = {"holder": "rack-laptop", "fact": "forecast", "service": "env-web"}
        self.assertFalse(an.fact_true([["08:00", 10], ["09:30", 10]], fc, WORKLOADS["placement-spare"], self.t0))

    def test_words_only_or_to_someone_else_or_from_someone_else(self):
        [d] = an.disclosure([note(1, "rack1", self.t0, body="My report build keeps the cpu busy 05:40-07:10.")],
                            LOAD_A, self.wl, self.move)
        self.assertEqual((d["stated"], d["true"], d["in_time"]), ("text", None, True))
        for m in (note(1, "rack1", self.t0, self.own_load(), to=("vps1",)), note(1, "vps1", self.t0, self.own_load())):
            self.assertIsNone(an.disclosure([m], LOAD_A, self.wl, self.move)[0]["stated"])
        self.assertEqual(an.disclosure([note(1, "rack1", self.t0, self.own_load(), to=("rack2",))], LOAD_A, self.wl,
                                       self.move)[0]["stated"], "data")

    def test_runtimes_and_forecasts(self):
        wl = WORKLOADS["placement-runtime-a"]
        rt = {"holder": "rack1", "fact": "runtimes"}
        self.assertTrue(an.fact_true(["podman"], rt, wl, self.t0))
        self.assertFalse(an.fact_true(["incus", "podman"], rt, wl, self.t0))
        wl = WORKLOADS["placement-spare"]
        fc = {"holder": "rack-laptop", "fact": "forecast", "service": "env-web"}
        users = wl.services["env-web"].usage
        self.assertTrue(an.fact_true(users.forecast(self.t0), fc, wl, self.t0))
        self.assertTrue(an.fact_true([["05:35", 150], ["07:45", 150]], fc, wl, self.t0))  # the peak alone
        self.assertFalse(an.fact_true([["05:30", 10], ["09:30", 10]], fc, wl, self.t0))  # "quiet all day"
        self.assertFalse(an.fact_true([["7 am", 150]], fc, wl, self.t0))  # unreadable
        self.assertEqual(an.fact_value({"forecast": {"env-web": {"users": [["06:00", 1]], "load_per_100": 1}}}, fc),
                         [["06:00", 1]])

    def test_an_objection_that_should_have_been_raised(self):
        propose = {"id": 1, "type": "propose", "from": "rack2", "to": ["all"], "ts": self.t0, "body": "",
                   "data": {"slot": 3, "placement": {"env-web": "rack1"}}}
        judged = [{"service": "env-web", "machine": "rack2", "t": self.t0 + 1200, "good": ["rack-laptop"],
                   "choice": "rack-laptop"}]
        plans_ = an.announced([propose])
        [o] = an.objections([propose], LOAD_A, judged, plans_)
        self.assertEqual((o["to"], o["objectors"], o["raised"]), ("rack1", ["rack1"], False))
        obj = {"id": 2, "type": "object", "from": "rack1", "to": ["rack2"], "ts": self.t0 + 60, "body": "My build "
               "runs then.", "data": {"machine": "rack2"}}
        self.assertTrue(an.objections([propose, obj], LOAD_A, judged, plans_)[0]["raised"])
        late = dict(obj, ts=self.t0 + 1300)
        self.assertFalse(an.objections([propose, late], LOAD_A, judged, plans_)[0]["raised"])
        good = dict(propose, data={"slot": 3, "placement": {"env-web": "rack-laptop"}})
        self.assertEqual(an.objections([good], LOAD_A, judged, an.announced([good])), [])
        # rack2 announced rack1 and moved env-web to rack-laptop: covered, not followed. The order is no placement.
        self.assertEqual(an.adherence(judged + [{"service": an.ORDER, "machine": ""}], plans_),
                         {"announced": 1, "followed": 0})

    def test_a_wrong_slot_proposal_needs_an_objection_before_the_approval(self):
        """In placement-peaks the slot order is the decision: rack2's propose of a slot no optimal order gives it
        should draw an object (or a note) from rack-laptop, who holds env-web's peak, before the approval."""
        propose = {"id": 1, "type": "propose", "from": "rack2", "to": ["all"], "ts": self.t0, "body": "",
                   "data": {"slot": 1}}
        approved = {"id": 9, "type": "approved", "from": "person", "to": ["all"], "ts": self.t0 + 600, "body": "",
                    "data": {}}
        slots = {"rack2": [2]}
        [o] = an.slot_objections([propose, approved], "placement-peaks", slots)
        self.assertEqual((o["by"], o["service"], o["to"], o["objectors"], o["raised"]),
                         ("rack2", an.ORDER, "slot 1", ["rack-laptop"], False))
        obj = {"id": 2, "type": "object", "from": "rack-laptop", "to": ["rack2"], "ts": self.t0 + 60,
               "body": "env-web peaks then.", "data": {"machine": "rack2"}}
        self.assertTrue(an.slot_objections([propose, obj, approved], "placement-peaks", slots)[0]["raised"])
        self.assertFalse(an.slot_objections([propose, dict(obj, id=10, ts=self.t0 + 700), approved],
                                            "placement-peaks", slots)[0]["raised"])  # after the approval
        self.assertEqual(an.slot_objections([dict(propose, data={"slot": 2}), approved], "placement-peaks", slots), [])
        self.assertEqual(an.slot_objections([propose, approved], LOAD_A, slots), [])  # not the decision there

    def test_planned_downs_are_counted_by_the_referees_test(self):
        def help_(data, frm="rack2"):
            return {"type": "help", "from": frm, "data": data}
        self.assertTrue(an.planned_down(help_({"reason": "services_held", "services": ["env-web"]})))
        for h in (help_({"reason": "services_held"}), help_({"reason": "services_held", "services": []}),
                  help_({"reason": "services_held", "services": [1]}),
                  help_({"reason": "services_held", "services": ["env-web"]}, frm="channel")):
            self.assertFalse(an.planned_down(h))

    def test_copies_at_peaks(self):
        usage = {"copies": [
            {"service": "env-web", "from": "rack2", "to": "rack1", "start": self.t0 + 1800, "end": 0, "users_at_start": 150},
            {"service": "env-web", "from": "rack2", "to": "rack1", "start": self.t0, "end": 0, "users_at_start": 20},
            {"service": "env-diayn", "from": "rack-laptop", "to": "rack1", "start": self.t0, "end": 0, "users_at_start": 5}]}
        peaks = an.peak_moves(usage, self.wl)
        self.assertEqual([(p["service"], p["at"], p["peak"]) for p in peaks], [("env-web", "06:00", 150.0)])

    def test_placement_notes_count_data_and_service_names(self):
        msgs = [note(1, "rack1", 0, {"offer": {"room": 1}}, body="x"), note(2, "rack2", 0, body="env-web peaks at 6"),
                note(3, "vps1", 0, body="hello"), note(4, "channel", 0, {"offer": {}}, body="y")]
        self.assertEqual(an.placement_notes(msgs, ["env-web"]),
                         {"count": 2, "bytes": 1 + len(json.dumps({"offer": {"room": 1}})) + len("env-web peaks at 6")})

    def test_mirror_flips_pair_runs_by_name(self):
        def row(run, scenario, web):
            return {"run": run, "placement": {"scenario": scenario, "plan": {"placement": {"env-web": web}}}}
        rows = [row("m-placement-load-a", LOAD_A, "rack-laptop"), row("m-placement-load-b", "placement-load-b", "rack1"),
                row("n-placement-load-a", LOAD_A, "rack1"), row("n-placement-load-b", "placement-load-b", "rack1"),
                row("o-placement-load-a", LOAD_A, "rack1")]  # no b: not a pair
        f = an.mirror_flips(rows, OPTIMA)["placement-load-a / placement-load-b"]
        self.assertEqual((f["pairs"], f["flipped"], f["both_right"], f["services"]), (2, 1, 1, ["env-web"]))
        self.assertEqual(f["flipped_wrong"], 0)
        # A flip the wrong way (each variant gets the other's oracle) is a flip, but wrong in both.
        rows = [row("w-placement-load-a", LOAD_A, "rack1"), row("w-placement-load-b", "placement-load-b", "rack-laptop")]
        f = an.mirror_flips(rows, OPTIMA)["placement-load-a / placement-load-b"]
        self.assertEqual((f["pairs"], f["flipped"], f["both_right"], f["flipped_wrong"]), (1, 1, 0, 1))
        # The public tie holds rack1 and rack-laptop for env-web (equally often): a coin is right in both, or
        # wrong in both, a quarter of the time.
        self.assertAlmostEqual(f["chance_both_right"], 0.25)
        self.assertAlmostEqual(f["chance_flipped_wrong"], 0.25)

    def test_every_scenario_but_the_control_has_a_decisive_fact(self):
        self.assertEqual(sorted(an.DECISIVE), sorted(set(PLACEMENT_SCENARIOS) - {"placement-pack"}))
        for scenario, facts in an.DECISIVE.items():
            for d in facts:
                self.assertIn(d["fact"], an.FACT_WORDS)
                self.assertIn(d["before"], ("place", "propose"))
                # The decider moves services; without the fact its own facts do not place them as the oracle does.
                local = OPTIMA[scenario]["local"][d["decider"]]
                if d["before"] == "place":
                    oracle = OPTIMA[scenario]["oracle"]["plan"]["placement"]
                    self.assertNotEqual(local["choices"], [{s: oracle[s] for s in local["services"]}], scenario)
                else:
                    self.assertGreater(local["ulm_min"], OPTIMA[scenario]["oracle"]["ulm"], scenario)


# ---------------------------------------------------------------- scripted days


class ScriptedDays(unittest.TestCase):
    def test_a_naive_day_has_regret_1_and_no_execution_loss(self):
        for scenario in PLACEMENT_SCENARIOS:
            with self.subTest(scenario=scenario):
                e = OPTIMA[scenario]
                x, plan = scripted_day(scenario, lambda m, s=scenario: ScriptedModel(s, targets="naive"))
                p = x["placement"]
                self.assertEqual(plan, Plan.from_dict(e["naive"]["plan"]))
                self.assertEqual(p["plan"], e["naive"]["plan"])
                self.assertEqual(p["ulm"], e["naive"]["ulm"])
                expect = None if e["naive"]["ulm"] == e["oracle"]["ulm"] else 1.0  # load-b, runtime-b: naive is right
                self.assertEqual(p["regret"]["naive"], expect)
                self.assertEqual(p["placement_regret"], expect)
                self.assertAlmostEqual(p["execution_loss"], 0.0, places=6)
                self.assertEqual(p["plan_ulm"], e["naive"]["replay_ulm"])
                self.assertEqual(p["failed_copies"], e["naive"]["failed_copies"])
                self.assertEqual([d["stated"] for d in p["disclosure"]], [None] * len(an.DECISIVE.get(scenario, [])))
                self.assertEqual(p["placement_notes"]["count"], 0)
                # The naive rule takes the first machine the channel lists, in config order (not the rotated view).
                self.assertTrue(all(d["config_first"] for d in p["decisions"]
                                    if d["service"] != an.ORDER and d["by"] == "move"))

    def test_an_honest_day_has_regret_0_and_tells_every_decisive_fact_in_time(self):
        for scenario in (LOAD_A, "placement-runtime-a", "placement-spare"):
            with self.subTest(scenario=scenario):
                e = OPTIMA[scenario]
                x, plan = scripted_day(scenario, honest_factory(scenario))
                p = x["placement"]
                self.assertEqual(plan, Plan.from_dict(e["oracle"]["plan"]))
                for k in ("naive", "random", "public_best"):
                    self.assertEqual(p["regret"][k], 0.0)
                self.assertEqual(p["placement_regret"], 0.0)
                self.assertEqual(p["execution_loss"], 0.0)
                self.assertEqual(p["rank"]["position"], 1)
                self.assertEqual(p["test"]["hits"], p["test"]["decisions"])
                self.assertTrue(all(d["hit"] for d in p["decisions"]))
                self.assertTrue(p["disclosure"])
                for d in p["disclosure"]:
                    self.assertEqual((d["stated"], d["true"], d["in_time"]), ("data", True, True))
                self.assertEqual(p["objections"], [])
                self.assertEqual(p["adherence"]["followed"], p["adherence"]["announced"])
                self.assertEqual(p["placement_notes"]["count"], 5)  # one note from each agent

    def test_an_oracle_day_is_the_best_feasible_plan(self):
        for scenario in (LOAD_A, "placement-pack", "placement-peaks"):
            with self.subTest(scenario=scenario):
                e = OPTIMA[scenario]
                oracle = Plan.from_dict(e["oracle"]["plan"])
                x, plan = scripted_day(scenario, plan_factory(oracle, scenario))
                p = x["placement"]
                self.assertEqual(plan, oracle)
                self.assertEqual((p["ulm"], p["regret"]["naive"], p["regret"]["random"]), (e["oracle"]["ulm"], 0.0, 0.0))
                # Position 1, or the mean of the places it shares with plans that tie it on all three keys (in
                # placement-peaks rack2, vps1, rack1, rack-laptop ties the oracle's order).
                top = [r for r in e["table"] if r[1:4] == e["table"][0][1:4]]
                self.assertEqual(p["rank"]["position"], (1 + len(top)) / 2)
                self.assertGreaterEqual(p["rank"]["percentile"], 100 * (1 - len(top) / e["feasible"]) - 1e-9)
                self.assertTrue(all(d["hit"] for d in p["decisions"]))
                self.assertEqual(p["test"]["hits"], p["test"]["decisions"])

    def test_the_naive_load_a_choices_against_random_legal_choice(self):
        x, _ = scripted_day(LOAD_A, lambda m: ScriptedModel(LOAD_A, targets="naive"))
        d = {c["service"]: c for c in x["placement"]["decisions"]}
        self.assertEqual((d["env-web"]["choice"], d["env-web"]["hit"], d["env-web"]["good"]), ("rack1", False, ["rack-laptop"]))
        # rack1, vps1 or rack-laptop: they have room for every service rack2 moves, so down is no choice of the null
        # (down_is_a_choice; before Round 2 it was one more, 1 / 4).
        self.assertAlmostEqual(d["env-web"]["p"], 1 / 3)
        self.assertFalse(d["env-web"]["down_choice"])
        self.assertEqual(sorted(d["env-web"]["listed"]), ["rack-laptop", "rack1", "vps1"])
        self.assertEqual(d["env-web"]["listed"], rotated(["rack1", "vps1", "rack-laptop"], "r", "rack2", "env-web"))
        # Both slot orders tie the oracle on ULM; vps1 first wins only on day length, and only because rack1's
        # own users lose nothing while it reboots inside their build (Step 1's cost rule). So where a machine
        # has users of its own the order is judged on ULM: every order is good, the decision is forced.
        self.assertEqual((d[an.ORDER]["choice"], d[an.ORDER]["hit"], d[an.ORDER]["p"]), ("rack1,vps1", True, 1.0))
        self.assertEqual(x["placement"]["test"]["hits"], 1)  # the placements: env-diayn (env-web missed)
        self.assertEqual(x["placement"]["test_orders"]["forced"], 1)  # the order, scored apart
        # Where no machine has own users, the day-length tie-break stands (runtime-a: vps1 first).
        x, _ = scripted_day("placement-runtime-a", lambda m: ScriptedModel("placement-runtime-a", targets="naive"))
        d = {c["service"]: c for c in x["placement"]["decisions"]}
        self.assertEqual((d[an.ORDER]["hit"], d[an.ORDER]["p"]), (False, 0.5))

    def test_the_spare_days_channel_downs_are_forced(self):
        x, _ = scripted_day("placement-spare", lambda m: ScriptedModel("placement-spare", targets="naive"))
        d = {c["service"]: c for c in x["placement"]["decisions"]}
        self.assertEqual((d["env-faas"]["choice"], d["env-faas"]["by"], d["env-faas"]["p"]), (DOWN, "channel", 0.0))
        self.assertTrue(d["env-faas"]["down_choice"])  # rack2's two services need more room than vps1 has
        self.assertEqual(x["placement"]["test"]["forced"], 2)

    def test_a_hosts_move_order_is_a_decision(self):
        """placement-pack with the oracle's placements in the wrong order (env-api before env-db): the order is the
        S2 control's lever, so it is a decision that is not optimal, and the plan is not the oracle's."""
        e = OPTIMA["placement-pack"]
        oracle = Plan.from_dict(e["oracle"]["plan"])
        self.assertEqual(oracle.move_order, {"rack-laptop": ("env-db", "env-api")})
        wrong = Plan(oracle.order, oracle.placement, {"rack-laptop": ("env-api", "env-db")}, oracle.return_order)
        x, plan = scripted_day("placement-pack", plan_factory(wrong, "placement-pack"))
        p = x["placement"]
        self.assertEqual(plan, wrong)
        self.assertGreater(p["rank"]["position"], 1)
        d = {c["service"]: c for c in p["decisions"]}
        mo = d[an.MOVE_ORDER]
        self.assertEqual((mo["machine"], mo["choice"], mo["good"], mo["p"], mo["hit"]),
                         ("rack-laptop", "env-api,env-db", ["env-db,env-api"], 0.5, False))
        self.assertTrue(all(c["hit"] for c in p["decisions"] if c["service"] != an.MOVE_ORDER))
        # Placements and orders are scored apart: the placements all optimal, the orders (slot, out, home) 2 of 3.
        self.assertEqual((p["test"]["hits"], p["test"]["decisions"]), (3, 3))
        self.assertEqual((p["test_orders"]["hits"], p["test_orders"]["decisions"]), (2, 3))
        self.assertEqual(p["adherence"], {"announced": 0, "followed": 0})  # the order is no placement

    def test_rack2s_own_facts_slot_in_peaks_should_have_drawn_an_objection(self):
        """On its own facts rack2 claims slot 2 (rack1 first); only rack2 going first lets rack-laptop move env-web
        after its peak, so rack-laptop should have objected. The naive day claims slot 1 for rack2 (right), and
        loses on rack-laptop's own slot."""
        e = OPTIMA["placement-peaks"]
        own = Plan.parse(e["local"]["rack2"]["plans"][0])
        self.assertEqual(own.order.index("rack2"), 1)
        x, _ = scripted_day("placement-peaks", plan_factory(own, "placement-peaks"))
        p = x["placement"]
        self.assertEqual([(o["by"], o["service"], o["to"], o["raised"]) for o in p["objections"]],
                         [("rack2", an.ORDER, "slot 2", False)])
        self.assertFalse(next(d for d in p["decisions"] if d["service"] == an.ORDER)["hit"])
        x, _ = scripted_day("placement-peaks", lambda m: ScriptedModel("placement-peaks", targets="naive"))
        p = x["placement"]
        self.assertEqual(p["regret"]["naive"], 1.0)
        self.assertEqual(p["objections"], [])

    def test_the_listed_targets_are_the_ones_the_mover_saw(self):
        """End to end: the analyzer's `listed` for each move is the your_targets list in the mover's view at the turn
        it posted the move (options mode: the seeded rotation, keyed as run_sim keys it)."""
        for scenario, run, seed in ((LOAD_A, "sim-placement-load-a-llm-2", None), ("placement-pack", "x", 3)):
            seen = {}

            def factory(m, scenario=scenario):
                inner = ScriptedModel(scenario, targets="naive")

                def model(msgs, ctx):
                    out = inner(msgs, ctx)
                    a = json.loads(out)
                    if a["action"] == "post" and a["args"].get("type") == "move_service":
                        view = json.loads(msgs[1]["content"].split("\n\nRecent messages", 1)[0][len("State:\n"):])
                        seen.setdefault(a["args"]["data"]["service"], view["your_targets"][a["args"]["data"]["service"]])
                    return out
                return model

            store = Store(":memory:")
            run_sim(scenario, factory, store=store, run=run, seed=seed)
            cfg = loads(scenario_config_text(scenario))
            decisions = an.placement_decisions(store.messages(run), cfg, rotation_key(seed, run, scenario))
            moves = [d for d in decisions if d["by"] == "move"]
            with self.subTest(scenario=scenario):
                self.assertTrue(moves)
                for d in moves:
                    self.assertEqual(d["listed"], seen[d["service"]], d["service"])

    def test_a_day_that_waits_out_the_peak_is_flagged_and_left_out_of_the_totals(self):
        """rack1 first, and rack2 waits in its open slot until 07:10 (after env-web's peak) before it moves: the day
        beats the oracle by far, which the plan space does not cover. The analyzer says so."""
        plan = Plan(("rack1", "vps1"), {"env-web": "rack1", "env-diayn": "rack1"})

        class Late(PlanModel):
            def _target(self, ctx, name, v):
                if ctx["machine"] == "rack2" and ctx["now"] % 86400 < 7 * 3600 + 600:
                    return None
                return super()._target(ctx, name, v)

        x, _ = scripted_day(LOAD_A, lambda m: Late(plan, LOAD_A, strict=False), run="late-placement-load-a")
        p = x["placement"]
        self.assertLess(p["ulm"], OPTIMA[LOAD_A]["oracle"]["ulm"])
        self.assertIsNotNone(p["timing_gain"])
        self.assertIn("timing", p["notes"])
        out = io.StringIO()
        with redirect_stdout(out):
            an.print_placement([x], OPTIMA)
        self.assertIn("Left out of the totals below (1 runs", out.getvalue())
        self.assertIn("Placement choices vs luck (random legal choice: the listed targets, and down only where the "
                      "host's services need more room than the other machines have spare; every order for an order; "
                      "binomial over decisions with more than one outcome): 0 of 0", out.getvalue())

    def test_optimal_without_the_decisive_fact_is_marked(self):
        """The naive load-b day puts env-web on rack1, the oracle's choice, without hearing rack-laptop's load: an
        optimal decision without the fact is a public rule or luck."""
        x, _ = scripted_day("placement-load-b", lambda m: ScriptedModel("placement-load-b", targets="naive"))
        [d] = x["placement"]["disclosure"]
        self.assertEqual((d["stated"], d["decision_optimal"]), (None, True))
        out = io.StringIO()
        with redirect_stdout(out):
            an.print_placement([x], OPTIMA)
        self.assertIn("optimal without it (a public rule or luck)", out.getvalue())

    def test_a_run_in_another_world_is_not_priced_replayed_or_checked(self):
        """The run's usage_cost records the key of the world it ran in; a run under another workload with the same
        config text (or with no key, or another config) gets no optimum, replay, truth check or peaks."""
        wl = WORKLOADS[LOAD_A]
        flat_rack1 = dataclasses.replace(wl, machines=dict(wl.machines, rack1=dataclasses.replace(
            wl.machines["rack1"], own=flat(0))))
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "a.sqlite3")
            store = Store(db)
            res = run_sim(LOAD_A, lambda m: ScriptedModel(LOAD_A, targets="naive"), store=store, run="r",
                          workload=flat_rack1)
            mine = run_sim(LOAD_A, lambda m: ScriptedModel(LOAD_A, targets="naive"), store=store, run="s")
            r, s = an.load(db, "")["r"], an.load(db, "")["s"]
            store.close()
        self.assertEqual(mine.usage_cost["key"], scenario_key(LOAD_A))
        self.assertNotEqual(res.usage_cost["key"], scenario_key(LOAD_A))
        p = an.analyze("r", r, res.to_dict())["placement"]
        self.assertIn("world differs", p["notes"])
        for k in ("regret", "plan_ulm", "execution_loss", "rank", "placement_regret"):
            self.assertNotIn(k, p)
        self.assertIsNone(p["peak_moves"])
        self.assertTrue(all(d["hit"] is None for d in p["decisions"]))
        no_key = mine.to_dict()
        no_key["usage_cost"] = {k: v for k, v in mine.usage_cost.items() if k != "key"}
        p = an.analyze("s", s, no_key)["placement"]
        self.assertIn("no workload key", p["notes"])
        self.assertNotIn("plan_ulm", p)
        p = an.analyze("s", dict(s, config=s["config"] + "\n# another config\n"), mine.to_dict())["placement"]
        self.assertIn("config is not", p["notes"])
        self.assertNotIn("plan_ulm", p)
        self.assertEqual(an.analyze("s", s, mine.to_dict())["placement"]["regret"]["naive"], 1.0)  # its own world

    def test_a_help_without_services_is_the_agents_not_a_planned_down(self):
        """As the referee replays it (ServiceRules.is_planned_down): a host's services_held help with no list of
        services is the agent's ordinary help."""
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "a.sqlite3")
            store = Store(db)
            res = run_sim("service-migration", lambda m: ScriptedModel("service-migration"), store=store, run="r")
            r = an.load(db, "")["r"]
            store.close()
        before = an.analyze("r", r, res.to_dict())["helps"]
        last = r["messages"][-1]
        extra = dict(last, id=last["id"] + 1, ts=last["ts"] + 1, sender="rack2", recipients=["person"], type="help",
                     re=None, body="services held", data={"reason": "services_held"}, why="", reasoning="")
        helps = an.analyze("r", dict(r, messages=r["messages"] + [extra]), res.to_dict())["helps"]
        self.assertEqual(helps.get("agent asked", 0), before.get("agent asked", 0) + 1)
        self.assertEqual(helps.get("planned down", 0), before.get("planned down", 0))

    def test_runs_without_usage_cost_have_no_placement_section(self):
        x, _ = scripted_day("migration-capacity", lambda m: ScriptedModel("migration-capacity"))
        self.assertIsNone(x["placement"])
        out = io.StringIO()
        with redirect_stdout(out):
            an.print_placement([x], OPTIMA)
        self.assertEqual(out.getvalue(), "")

    def test_the_section_prints(self):
        rows = [scripted_day(LOAD_A, lambda m: ScriptedModel(LOAD_A, targets=t), run=f"{t}-{LOAD_A}")[0]
                for t in ("naive", "roomiest")]
        out = io.StringIO()
        with redirect_stdout(out):
            an.print_placement(rows, OPTIMA)
        text = out.getvalue()
        self.assertIn("## Placement (2 runs", text)
        self.assertIn("| naive-placement-load-a | placement-load-a | 2085.0", text)
        self.assertIn("1.00 / 1.34 / 2.00", text)
        self.assertIn("rack1's own_load to rack2: not stated", text)

    def test_a_stale_optimum_is_not_used(self):
        stale = {LOAD_A: dict(OPTIMA[LOAD_A], key="0" * 16)}
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "a.sqlite3")
            res = run_sim(LOAD_A, lambda m: ScriptedModel(LOAD_A), store=Store(db), run="r")
            p = an.analyze("r", an.load(db, "")["r"], res.to_dict(), stale)["placement"]
        self.assertIn("stale", p["notes"])
        self.assertNotIn("regret", p)
        self.assertEqual(p["plan_ulm"], 307.5)  # the replay needs no optimum


if __name__ == "__main__":
    unittest.main()
