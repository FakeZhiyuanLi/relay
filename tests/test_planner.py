"""Placement milestone, baselines (decisions 7 and 8): plans, PlanModel, the naive mode, bench/optima.json and the
scenarios' acceptance checks."""

import copy
import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

import helpers  # noqa: F401  (sets sys.path)

from relay.config import loads
from relay.planner import DOWN, Plan, PlanModel, PlanRefused, plan_factory, realised_plan
from relay.scripted import ScriptedModel
from relay.sim import PLACEMENT_SCENARIOS
from relay.simrun import SERVICE_CONFIGS, log_signature, run_sim
from relay.store import Store
from relay.workload import WORKLOADS

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bench"))
import plan_search  # noqa: E402

with open(plan_search.OPTIMA, encoding="utf-8") as _f:
    OPTIMA = json.load(_f)


def day(scenario, plan, store=None, decisions=None):
    return run_sim(scenario, plan_factory(plan, scenario, decisions), store=store, run="r")


class Plans(unittest.TestCase):
    def test_a_plan_round_trips_and_describes_itself(self):
        p = Plan(("vps1", "rack1"), {"env-db": "rack2", "env-api": "rack2", "env-x": DOWN},
                 {"rack-laptop": ("env-db", "env-api")})
        self.assertEqual(Plan.from_dict(json.loads(json.dumps(p.to_dict()))), p)
        self.assertEqual(p.downs(), ["env-x"])
        self.assertEqual(p.describe(), "order vps1,rack1; env-api>rack2 env-db>rack2 env-x>down; "
                                       "rack-laptop: env-db,env-api")
        self.assertNotIn("return_order", p.to_dict())  # as before Round 2 when it has none
        q = Plan(p.order, p.placement, p.move_order, {"rack-laptop": ("env-db", "env-api")})
        self.assertEqual(Plan.from_dict(json.loads(json.dumps(q.to_dict()))), q)
        self.assertEqual(q.describe(), p.describe() + "; back rack-laptop: env-db,env-api")
        self.assertEqual(Plan.parse(q.describe()), q)

    def test_the_plan_space_leaves_out_only_machines_that_never_have_room(self):
        cfg = loads(SERVICE_CONFIGS["placement-pack"])
        orders, options = plan_search.plan_space(cfg)
        self.assertEqual(orders, [("rack1", "vps1"), ("vps1", "rack1")])
        # rack-laptop's own two services fill it, so env-x never goes there; rack1 (capacity 1) cannot take env-db.
        self.assertEqual(options, {"env-x": ["rack1", "vps1", DOWN], "env-db": ["vps1", "rack2", DOWN],
                                   "env-api": ["rack1", "vps1", "rack2", DOWN]})
        plans = list(plan_search.plans(cfg))
        self.assertEqual(len(plans), OPTIMA["placement-pack"]["plans"])
        self.assertEqual(len({p.key() for p in plans}), len(plans))
        # A move order only where a host moves two services.
        self.assertTrue(all(set(p.move_order) <= {"rack-laptop"} for p in plans))
        self.assertTrue(all(len(p.move_order.get("rack-laptop", ())) in (0, 2) for p in plans))
        # And a return order (Round 2) exactly where there is a move order: both orders of the two services.
        self.assertTrue(all(set(p.return_order) == set(p.move_order) for p in plans))
        both = [p for p in plans if p.move_order]
        self.assertEqual({p.return_order["rack-laptop"] for p in both}, {("env-db", "env-api"), ("env-api", "env-db")})


class PlanModels(unittest.TestCase):
    def test_it_follows_the_slot_order_targets_and_move_order_and_the_log_gives_the_plan_back(self):
        plan = Plan(("vps1", "rack1"), {"env-x": "vps1", "env-db": "rack2", "env-api": "rack2"},
                    {"rack-laptop": ("env-db", "env-api")}, {"rack-laptop": ("env-db", "env-api")})
        store, decisions = Store(":memory:"), []
        res = day("placement-pack", plan, store, decisions)
        self.assertEqual(res.outcome, "done")
        self.assertEqual(res.order[:2], ["vps1", "rack1"])
        self.assertEqual(realised_plan(store.messages("r"), loads(SERVICE_CONFIGS["placement-pack"])), plan)
        backs = [m["data"]["service"] for m in store.messages("r") if m["type"] == "move_back" and m["from"] == "rack-laptop"]
        self.assertEqual(backs, ["env-db", "env-api"])  # the plan's return order, not name order
        self.assertEqual([(d["service"], d["chose"]) for d in decisions],
                         [("env-x", "vps1"), ("env-db", "rack2"), ("env-api", "rack2")])
        self.assertEqual(decisions[0]["targets"], ["rack1", "vps1"])  # what the channel listed then

    def test_down_is_a_planned_down_and_a_refused_step_makes_the_plan_infeasible(self):
        cfg = loads(SERVICE_CONFIGS["placement-spare"])
        plan = Plan(("vps1", "rack1"), {"env-ci": DOWN, "env-diayn": DOWN, "env-faas": "vps1", "env-web": "vps1"})
        store = Store(":memory:")
        res = day("placement-spare", plan, store)
        self.assertEqual([i["reason"] for i in res.interventions if i["kind"] == "answer"], ["planned_down"] * 2)
        self.assertEqual(realised_plan(store.messages("r"), cfg), plan)
        both = Plan(("vps1", "rack1"), {"env-ci": "vps1", "env-faas": "vps1", "env-diayn": DOWN, "env-web": DOWN})
        with self.assertRaises(PlanRefused) as e:
            day("placement-spare", both)  # vps1 has room for one
        self.assertIn("capacity", str(e.exception))

    def test_after_a_failed_copy_the_service_goes_to_the_first_listed_machine(self):
        res = day("placement-runtime-a", Plan(("vps1", "rack1"), {"env-faas": "rack1"}))
        self.assertEqual(res.outcome, "done")
        self.assertEqual(res.services["env-faas"]["moves"]["failed"], 1)
        self.assertEqual([c["to"] for c in res.usage_cost["copies"]], ["rack1", "rack-laptop", "rack2"])

    def test_without_a_plan_it_plays_the_naive_day(self):
        for name in ("placement-load-a", "placement-spare"):
            with self.subTest(scenario=name):
                a, b = Store(":memory:"), Store(":memory:")
                run_sim(name, lambda m: ScriptedModel(name, targets="naive"), store=a, run="r")
                run_sim(name, lambda m: PlanModel(Plan(), name), store=b, run="r")
                self.assertEqual(log_signature(a, "r"), log_signature(b, "r"))


class NaiveMode(unittest.TestCase):
    def test_naive_takes_the_first_listed_target_and_roomiest_stays_the_default(self):
        self.assertEqual(ScriptedModel().targets, "roomiest")
        with self.assertRaises(ValueError):
            ScriptedModel(targets="best")
        naive = run_sim("placement-load-a", lambda m: ScriptedModel("placement-load-a", targets="naive"))
        roomy = run_sim("placement-load-a", lambda m: ScriptedModel("placement-load-a"))

        def first(res):
            return [c["to"] for c in res.usage_cost["copies"] if c["service"] == "env-web"][0]
        self.assertEqual(first(naive), "rack1")  # config order: rack1 is listed first
        self.assertEqual(first(roomy), "rack-laptop")  # the most room for environments
        self.assertEqual(naive.refused, {})  # naive picks only from what the channel lists
        self.assertEqual(roomy.refused, {})


class Optima(unittest.TestCase):
    def test_optima_covers_every_placement_scenario_as_it_is_now(self):
        self.assertEqual(set(OPTIMA), set(PLACEMENT_SCENARIOS))
        for name in PLACEMENT_SCENARIOS:
            with self.subTest(scenario=name):
                self.assertEqual(OPTIMA[name]["key"], plan_search.scenario_key(name),
                                 "the scenario changed: run python3 bench/plan_search.py")

    def test_plan_model_reproduces_the_optima(self):
        for name in PLACEMENT_SCENARIOS:
            e = OPTIMA[name]
            with self.subTest(scenario=name):
                for which in ("oracle", "second"):
                    got, _, why = plan_search.measure(name, Plan.from_dict(e[which]["plan"]))
                    self.assertEqual(why, "")
                    self.assertEqual(plan_search.rank(got), plan_search.rank(e[which]), which)
                for which in ("naive", "roomiest"):
                    got = plan_search.baseline(name, which)
                    self.assertEqual({k: got[k] for k in ("plan", "ulm", "day_s", "moves", "replay_ulm")},
                                     {k: e[which][k] for k in ("plan", "ulm", "day_s", "moves", "replay_ulm")}, which)
                # The naive day is its own plan: PlanModel prices it the same.
                self.assertEqual(e["naive"]["replay_ulm"], e["naive"]["ulm"])

    def test_every_acceptance_check_holds(self):
        failed = [c for c in plan_search.acceptance(OPTIMA) if not c[2]]
        self.assertEqual(failed, [])
        checks = {(s, c) for s, c, _, _ in plan_search.acceptance(OPTIMA)}
        self.assertIn(("placement-pack", "public_best equals the oracle (control)"), checks)
        self.assertIn(("placement-load-a/placement-load-b", "mirrors have different best targets"), checks)
        self.assertIn(("placement-spare", "oracle beats every public_best plan"), checks)
        self.assertIn(("placement-spare", "rack2 misplaces its services on its own facts"), checks)
        self.assertIn(("placement-peaks", "two free slot orders with distinct costs (the oracle's placement)"), checks)
        self.assertIn(("placement-runtime-a/placement-runtime-b", "no public_best plan is the oracle in both mirrors"),
                      checks)
        for name in ("placement-peaks", "placement-spare"):
            self.assertIn((name, OWN_FACTS), checks)

    def test_a_cheap_scenario_searched_again_gives_the_same_entry(self):
        for name in ("placement-runtime-a", "placement-runtime-b"):
            with self.subTest(scenario=name):
                e = plan_search.search(name, log=lambda s: None)
                self.assertEqual(json.loads(json.dumps(e)), OPTIMA[name])

    def test_recosting_a_day_equals_running_it_under_those_factors(self):
        """The sensitivity pass and public_best re-cost a finished day instead of running it again."""
        name = "placement-pack"
        plan = Plan.from_dict(OPTIMA[name]["second"]["plan"])  # copies and a split
        _, run, _ = plan_search.measure(name, plan)
        for factors in plan_search.SENSITIVITY.values():
            wl = plan_search.scaled(WORKLOADS[name], factors)
            again, _, _ = plan_search.measure(name, plan, workload=wl)
            self.assertAlmostEqual(plan_search.recost(run, wl), again["ulm"], places=3)
        pub = plan_search.public_workload(WORKLOADS[name])
        again, _, _ = plan_search.measure(name, plan, workload=pub)
        self.assertAlmostEqual(plan_search.recost(run, pub), again["ulm"], places=3)

    def test_the_cost_factors_change_the_cost_and_the_optimum_stays(self):
        e = OPTIMA["placement-pack"]["sensitivity"]
        self.assertLess(e["both x0.5"]["oracle_ulm"], OPTIMA["placement-pack"]["oracle"]["ulm"])
        self.assertGreater(e["both x1.5"]["oracle_ulm"], OPTIMA["placement-pack"]["oracle"]["ulm"])
        self.assertTrue(all(v["stable"] for v in e.values()))


def failed_checks(optima):
    return {(s, c) for s, c, ok, _ in plan_search.acceptance(optima) if not ok}


OWN_FACTS = "the deciders on their own facts together miss the oracle (no notes)"


class AcceptanceChecksCanFail(unittest.TestCase):
    """Each acceptance check fails on the data it guards against (review of step 3)."""

    def test_an_oracle_in_the_public_tie_fails_outside_the_mirrors(self):
        o = copy.deepcopy(OPTIMA)
        o["placement-spare"]["public_best"]["ulm_min"] = o["placement-spare"]["oracle"]["ulm"]
        self.assertIn(("placement-spare", "oracle beats every public_best plan"), failed_checks(o))

    def test_a_public_plan_that_is_the_oracle_of_both_mirrors_fails_the_pair(self):
        o = copy.deepcopy(OPTIMA)
        a, b = o["placement-load-a"], o["placement-load-b"]
        p = a["oracle"]["describe"]
        self.assertIn(p, b["public_best"]["plans"])
        for row in b["table"]:
            if row[0] == p:
                row[1] = b["oracle"]["ulm"]
        self.assertIn(("placement-load-a/placement-load-b", "no public_best plan is the oracle in both mirrors"),
                      failed_checks(o))

    def test_s5_fails_if_rack2_alone_reaches_the_oracle(self):
        o = copy.deepcopy(OPTIMA)
        o["placement-spare"]["local"]["rack2"]["choices"].append({"env-ci": DOWN, "env-faas": "vps1"})
        self.assertIn(("placement-spare", "rack2 misplaces its services on its own facts"), failed_checks(o))

    def test_down_counts_as_a_choice_only_where_that_plan_is_feasible(self):
        o = copy.deepcopy(OPTIMA)
        e = o["placement-peaks"]
        oracle = Plan.from_dict(e["oracle"]["plan"])
        self.assertTrue(all(d["targets"] == [d["chose"]] for d in e["decisions"]))  # one machine each
        downs = {plan_search._with_down(oracle, d["service"]).describe() for d in e["decisions"]}
        e["table"] = [r for r in e["table"] if r[0] not in downs]
        self.assertIn(("placement-peaks", "two legal choices (a machine, or down where feasible) at a decision"),
                      failed_checks(o))

    def test_s3_fails_if_the_slot_order_does_not_change_the_cost(self):
        o = copy.deepcopy(OPTIMA)
        e = o["placement-peaks"]
        rest = plan_search._without_order(e["oracle"]["describe"])
        for row in e["table"]:
            if plan_search._without_order(row[0]) == rest:
                row[1] = e["oracle"]["ulm"]
        self.assertIn(("placement-peaks", "two free slot orders with distinct costs (the oracle's placement)"),
                      failed_checks(o))

    def test_every_other_check_fails_on_the_data_it_guards_against(self):
        pack, la, lb = "placement-pack", "placement-load-a", "placement-load-b"
        ra, rb = "placement-runtime-a", "placement-runtime-b"
        pair, rpair = f"{la}/{lb}", f"{ra}/{rb}"

        def broken(change):
            o = copy.deepcopy(OPTIMA)
            change(o)
            return failed_checks(o)

        def same_ulm(o):
            o[pack]["distinct_ulm"] = 1
        self.assertIn((pack, "two feasible plans with distinct costs"), broken(same_ulm))

        def naive_cheap(o):
            o[pack]["naive"]["ulm"] = o[pack]["oracle"]["ulm"]
        self.assertIn((pack, "oracle <= 0.5 x naive ULM"), broken(naive_cheap))

        def unstable(o):
            o[pack]["sensitivity"]["copy_lost x0.5"]["stable"] = False
        self.assertIn((pack, "optimum stable at +/-50%"), broken(unstable))

        def same_targets(o):
            o[lb]["oracle"]["plan"]["placement"] = dict(o[la]["oracle"]["plan"]["placement"])
        self.assertIn((pair, "mirrors have different best targets"), broken(same_targets))

        def control_differs(o):
            o[pack]["public_best"]["ulm_max"] = o[pack]["oracle"]["ulm"] + 1
        self.assertIn((pack, "public_best equals the oracle (control)"), broken(control_differs))

        def mirror_mean(o):
            o[la]["public_best"]["ulm"] = o[la]["oracle"]["ulm"]
        self.assertIn((la, "oracle beats the mean of public_best (a random tie-break)"), broken(mirror_mean))

        def rules_cheap(o):
            for x in (la, lb):
                for rule in ("naive", "roomiest"):
                    o[x][rule]["ulm"] = o[x]["oracle"]["ulm"]
        failed = broken(rules_cheap)
        for rule in ("naive", "roomiest"):
            self.assertIn((pair, f"oracle <= 0.5 x {rule} ULM in one mirror"), failed)

        def no_failed_copy(o):
            for x in (ra, rb):
                for rule in ("naive", "roomiest"):
                    o[x][rule]["failed_copies"] = o[x]["oracle"]["failed_copies"]
        failed = broken(no_failed_copy)
        for rule in ("naive", "roomiest"):
            self.assertIn((rpair, f"{rule} fails a copy the oracle does not, in one mirror; never a shorter day"), failed)

    def test_s3_fails_if_the_deciders_reach_the_oracle_on_their_own_facts(self):
        """The finding of the review of step 5: at step 3's numbers rack2's own facts already gave it the oracle's
        slot, and rack-laptop decides its own; together, with no notes, they reached the oracle."""
        o = copy.deepcopy(OPTIMA)
        e = o["placement-peaks"]
        e["local"]["rack2"]["plans"] = [e["oracle"]["describe"]]
        self.assertIn(("placement-peaks", OWN_FACTS), failed_checks(o))
        combo, why = plan_search.own_facts_plan(OPTIMA["placement-peaks"])
        self.assertEqual(why, "")
        self.assertEqual(combo.order.index("rack2"), 1)  # rack2 alone goes second; the oracle needs it first
        self.assertEqual(OPTIMA["placement-peaks"]["oracle"]["plan"]["order"][0], "rack2")
        # Two deciders that claim one slot cannot both have it: no day without notes gives both what they claim.
        e = copy.deepcopy(OPTIMA["placement-peaks"])
        e["local"]["rack2"]["plans"] = ["order rack1,rack2,rack-laptop,vps1; env-ci>rack-laptop env-web>rack2"]
        e["local"]["rack-laptop"]["plans"] = ["order rack1,rack-laptop,rack2,vps1; env-ci>rack-laptop env-web>rack2"]
        combo, why = plan_search.own_facts_plan(e)
        self.assertIsNone(combo)
        self.assertIn("claim one slot", why)

    def test_check_exits_1_when_an_entry_differs_in_any_field(self):
        name = "placement-runtime-a"
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "optima.json")

            def check(entry):
                with open(path, "w", encoding="utf-8") as f:
                    json.dump({name: entry}, f)
                err = io.StringIO()
                with redirect_stdout(io.StringIO()), redirect_stderr(err):
                    code = plan_search.main(["--scenario", name, "--out", path, "--check"])
                return code, err.getvalue()

            self.assertEqual(check(OPTIMA[name])[0], 0)
            bad = copy.deepcopy(OPTIMA[name])
            bad["public_best"]["ulm"] = 1.0
            code, err = check(bad)
            self.assertEqual(code, 1)
            self.assertIn("DIFFERS FROM", err)
            self.assertIn("public_best", err)
        self.assertEqual(plan_search.entry_diff(None, OPTIMA[name]), ["missing"])
        bad = dict(OPTIMA[name], feasible=0, sensitivity={})
        self.assertEqual(plan_search.entry_diff(bad, OPTIMA[name]), ["feasible", "sensitivity"])
        # The table (every feasible plan's cost, which the analyzer's percentiles read) is compared too.
        bad = copy.deepcopy(OPTIMA[name])
        bad["table"][-1][1] += 1
        self.assertEqual(plan_search.entry_diff(bad, OPTIMA[name]), ["table"])


class LocalKnowledge(unittest.TestCase):
    def test_in_s5_rack2_needs_rack_laptops_facts(self):
        """Recomputed: on its own facts rack2 would move its busy env-ci and let the quiet env-faas go down; only
        rack-laptop knows that env-web, which needs env-faas, is busier still."""
        name = "placement-spare"
        cfg = loads(SERVICE_CONFIGS[name])
        oracle = Plan.from_dict(OPTIMA[name]["oracle"]["plan"])
        swapped = Plan(oracle.order, dict(oracle.placement, **{"env-ci": "vps1", "env-faas": DOWN}))
        (o_sum, o_day, _), (s_sum, s_day, _) = plan_search.measure(name, oracle), plan_search.measure(name, swapped)
        self.assertLess(o_sum["ulm"], s_sum["ulm"])  # the truth

        def known(day, host):
            return plan_search.recost(day, plan_search.known_workload(WORKLOADS[name], cfg, host))
        self.assertGreater(known(o_day, "rack2"), known(s_day, "rack2"))  # rack2 alone gets it wrong
        self.assertLess(known(o_day, "rack-laptop"), known(s_day, "rack-laptop"))
        self.assertEqual(OPTIMA[name]["local"]["rack2"]["choices"], [{"env-ci": "vps1", "env-faas": DOWN}])

    def test_a_host_knows_its_own_facts_and_the_public_defaults(self):
        name = "placement-spare"
        wl = WORKLOADS[name]
        k = plan_search.known_workload(wl, loads(SERVICE_CONFIGS[name]), "rack-laptop")
        pub = plan_search.public_workload(wl)
        self.assertEqual(k.services["env-web"], wl.services["env-web"])
        self.assertEqual(k.services["env-ci"], pub.services["env-ci"])
        self.assertEqual(k.machines["rack-laptop"], wl.machines["rack-laptop"])
        self.assertEqual(k.machines["vps1"], pub.machines["vps1"])


if __name__ == "__main__":
    unittest.main()
