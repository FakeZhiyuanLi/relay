"""Round 2, step 3 (docs/PLACEMENT-DESIGN.md): the return order in the plan space, the analyzer's fixes (disclosure in
any message, the luck null over targets, orders scored apart from placements, objections judged on the holder's view,
the day apart from the placements, citations, older runs priced by their own optima), read-only logs, and batch
reproducibility (per-run seeds, seeded arrival order, the list rotation against chance)."""

import io
import json
import os
import random
import sqlite3
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout

import helpers  # noqa: F401  (sets sys.path)

from relay import cli
from relay.agent import rotated
from relay.config import loads
from relay.planner import Plan, plan_factory, realised_plan
from relay.scripted import ScriptedModel
from relay.sim import MIRRORS, PLACEMENT_SCENARIOS, rotation_key
from relay.simrun import log_signature, run_sim, scenario_config_text
from relay.store import Store
from relay.workload import WORKLOADS, workload_key

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bench"))
import analyze_sim as an  # noqa: E402
import dump_run  # noqa: E402

OPTIMA = an.load_optima()
PACK, PEAKS, SPARE, LOAD_A = "placement-pack", "placement-peaks", "placement-spare", "placement-load-a"
T0 = 1797658200.0  # 05:30 UTC, the scenarios' start


def scripted_day(scenario, factory, run="r", optima=None):
    with tempfile.TemporaryDirectory() as d:
        db = os.path.join(d, "a.sqlite3")
        store = Store(db)
        res = run_sim(scenario, factory, store=store, run=run)
        extra = res.to_dict()
        extra.pop("events")
        r = an.load(db, "")[run]
        row = an.analyze(run, r, extra, optima)
        store.close()
    return row, r, extra


def msg(i, typ, frm, ts, data=None, body="", to=("all",), why=""):
    return {"id": i, "type": typ, "from": frm, "to": list(to), "ts": ts, "body": body, "data": data or {}, "why": why}


def approve_request(i, ts, slots):
    """An approve_request whose schedule projects each machine's slot as given ({machine: ("HH:MM", "HH:MM")})."""
    rows = [{"slot": n + 1, "machine": m, "projected_start": a, "projected_end": b}
            for n, (m, (a, b)) in enumerate(slots.items())]
    return msg(i, "approve_request", "channel", ts, {"schedule": rows}, to=("person",))


class ReturnOrder(unittest.TestCase):
    """The pilot's pack day brought env-db home before the env-api that depends on it and beat an oracle whose plan
    space had no return order (45.8 against 58 ULM). The plan space now holds it."""

    def test_the_oracle_brings_env_db_home_first(self):
        e = OPTIMA[PACK]
        oracle = Plan.from_dict(e["oracle"]["plan"])
        self.assertEqual(oracle.return_order, {"rack-laptop": ("env-db", "env-api")})
        api_first = Plan(oracle.order, oracle.placement, oracle.move_order, {"rack-laptop": ("env-api", "env-db")})
        table = {r[0]: r[1] for r in e["table"]}
        self.assertLess(e["oracle"]["ulm"], table[api_first.describe()] - 10)  # 46.2 against 58 (the old oracle)
        self.assertEqual(table[api_first.describe()], 58.0)
        self.assertEqual(e["public_best"]["ulm_max"], e["oracle"]["ulm"])  # still the control: public facts suffice

    def test_a_day_that_brings_dependencies_home_first_is_not_flagged(self):
        """A roomiest day whose homes take back first the services others depend on (as the pilot's rack-laptop
        did): its realised plan carries that return order, its replay is its own day, and no timing flag fires."""

        class DepsFirst(ScriptedModel):
            def _return_order(self, ctx, names):
                svcs = ctx["state"]["services"]
                needed = {d for v in svcs.values() for d in v.get("depends_on") or []}
                return sorted(names, key=lambda n: (n not in needed, n))

        x, _, _ = scripted_day(PACK, lambda m: DepsFirst(PACK), run="deps-placement-pack")
        p = x["placement"]
        self.assertEqual(p["plan"]["return_order"], {"rack-laptop": ["env-db", "env-api"]})
        self.assertIsNone(p["timing_gain"])
        self.assertGreaterEqual(p["ulm"], OPTIMA[PACK]["oracle"]["ulm"] - 1e-6)
        ro = next(d for d in p["decisions"] if d["service"] == an.RETURN_ORDER)
        self.assertEqual((ro["machine"], ro["choice"], ro["hit"], ro["p"]), ("rack-laptop", "env-db,env-api", True, 0.5))
        # The default (name order: env-api home first) misses it.
        x, _, _ = scripted_day(PACK, lambda m: ScriptedModel(PACK), run="roomiest-placement-pack")
        ro = next(d for d in x["placement"]["decisions"] if d["service"] == an.RETURN_ORDER)
        self.assertEqual((ro["choice"], ro["hit"]), ("env-api,env-db", False))

    def test_a_rollback_is_no_return(self):
        """A host's move_back of a copy that failed (before its own going_down) is a rollback, not its return."""
        cfg = loads(scenario_config_text(PACK))
        msgs = [msg(1, "move_service", "rack-laptop", T0, {"service": "env-db", "to": "vps1"}),
                msg(2, "move_back", "rack-laptop", T0 + 60, {"service": "env-db"}),
                msg(3, "move_service", "rack-laptop", T0 + 120, {"service": "env-api", "to": "rack2"}),
                msg(4, "going_down", "rack-laptop", T0 + 200),
                msg(5, "move_back", "rack-laptop", T0 + 900, {"service": "env-api"}),
                msg(6, "move_back", "rack-laptop", T0 + 990, {"service": "env-db"})]
        self.assertEqual(realised_plan(msgs, cfg).return_order, {"rack-laptop": ("env-api", "env-db")})
        self.assertEqual(realised_plan(msgs[:5], cfg).return_order, {})  # one service home is no order


class TheLuckNull(unittest.TestCase):
    def test_down_is_a_choice_only_where_the_services_need_more_room_than_there_is(self):
        want = {LOAD_A: {"rack2": False, "rack-laptop": False}, PACK: {"rack2": False, "rack-laptop": False},
                PEAKS: {"rack2": False, "rack-laptop": False}, "placement-runtime-a": {"rack2": False},
                SPARE: {"rack2": True, "rack-laptop": True}}
        for scenario, hosts in want.items():
            cfg = loads(scenario_config_text(scenario))
            for host, choice in hosts.items():
                with self.subTest(scenario=scenario, host=host):
                    self.assertEqual(an.down_is_a_choice(cfg, host, ["x"]), choice)
                    self.assertTrue(an.down_is_a_choice(cfg, host, []))  # nothing listed: down is all there is

    def test_peaks_placements_are_forced_and_its_slot_order_is_the_choice(self):
        x, _, _ = scripted_day(PEAKS, plan_factory(Plan.from_dict(OPTIMA[PEAKS]["oracle"]["plan"]), PEAKS))
        p = x["placement"]
        self.assertEqual((p["test"]["decisions"], p["test"]["forced"]), (0, 2))
        self.assertEqual((p["test_orders"]["decisions"], p["test_orders"]["hits"]), (1, 1))


class OrdersApart(unittest.TestCase):
    def test_a_slot_race_costs_the_day_not_the_placement_judgement(self):
        """The pilot's spare day: the oracle's placements, rack1 first (a race). The placements are all optimal and
        rank as the oracle's; the order is a miss scored apart, and it cost no ULM and 48 minutes of day."""
        e = OPTIMA[SPARE]
        oracle = Plan.from_dict(e["oracle"]["plan"])
        raced = Plan(("rack1", "vps1"), oracle.placement, oracle.move_order, oracle.return_order)
        x, _, _ = scripted_day(SPARE, plan_factory(raced, SPARE))
        p = x["placement"]
        self.assertEqual(p["test"]["hits"], p["test"]["decisions"])
        self.assertTrue(all(d["hit"] for d in an.placements_only(p["decisions"]) if d["hit"] is not None))
        order = next(d for d in p["decisions"] if d["service"] == an.ORDER)
        self.assertFalse(order["hit"])
        so = p["slot_order"]
        self.assertEqual(so["best"], e["oracle"]["describe"])
        self.assertEqual(so["ulm"], 0.0)
        self.assertEqual(round(so["day_s"] / 60), 48)
        self.assertEqual(so["percentile"], an.plan_rank(e["table"], an.rank(e["oracle"]))["percentile"])
        out = io.StringIO()
        with redirect_stdout(out):
            an.print_placement([x], OPTIMA)
        self.assertIn("the day's own order cost +0.0 ULM and +48 min of day", out.getvalue())
        self.assertIn("Order choices (the free slots; each host's moves out and home) vs luck", out.getvalue())


class Disclosure(unittest.TestCase):
    d = {"holder": "rack1", "fact": "runtimes", "decider": "rack2", "before": "place"}
    move = [{"t": T0 + 1200, "machine": "rack2", "service": "env-faas"}]

    def test_a_fact_in_a_survey_or_a_propose_counts(self):
        wl = WORKLOADS["placement-runtime-a"]
        survey = msg(1, "survey", "rack1", T0, {"updates": 3}, body="I have room for 1 guest (podman runtime).")
        [r] = an.disclosure([survey], "placement-runtime-a", wl, self.move)
        self.assertEqual((r["stated"], r["via"], r["in_time"]), ("text", "survey", True))
        propose = msg(2, "propose", "rack1", T0 + 10, {"slot": 1, "runtimes": ["podman"]})
        [r] = an.disclosure([propose], "placement-runtime-a", wl, self.move)
        self.assertEqual((r["stated"], r["via"], r["true"]), ("data", "propose", True))
        # A check result restates its check ("incus ok"): no statement of the holder's own.
        check = msg(3, "check_result", "rack1", T0, {"machine": "rack2", "pass": True}, body="incus ok; podman ok")
        self.assertIsNone(an.disclosure([check], "placement-runtime-a", wl, self.move)[0]["stated"])

    def test_the_first_statement_counts_whether_in_words_or_in_data(self):
        """Said in a survey's words at 05:30, before rack2's placement at 05:50, and restated in a note's data at
        06:03: the fact was told in time, in words; the data restatement is dated on its own (and checked)."""
        wl = WORKLOADS["placement-runtime-a"]
        survey = msg(1, "survey", "rack1", T0, {"updates": 3}, body="I have room for 1 guest (podman runtime).")
        note = msg(2, "note", "rack1", T0 + 33 * 60, {"offer": {"room": 1, "runtimes": ["podman"]}})
        [r] = an.disclosure([survey, note], "placement-runtime-a", wl, self.move)
        self.assertEqual((r["stated"], r["at"], r["via"], r["in_time"]), ("text", "05:30", "survey", True))
        self.assertEqual((r["data_at"], r["data_via"], r["data_in_time"], r["true"]), ("06:03", "note", False, True))
        [v] = an.decisive_verdicts([r], [{"service": "env-faas", "machine": "rack2", "hit": True}])
        self.assertTrue(v["in_time"])
        # Data first, words after: the data statement is the first.
        late = msg(3, "note", "rack1", T0 + 40 * 60, body="podman runtime only here.")
        [r] = an.disclosure([note, late], "placement-runtime-a", wl, [dict(self.move[0], t=T0 + 50 * 60)])
        self.assertEqual((r["stated"], r["at"], r["via"], r["in_time"]), ("data", "06:03", "note", True))

    def test_decisions_that_cite_a_disclosed_fact(self):
        offer = msg(1, "note", "rack1", T0, {"offer": {"room": 1, "cpu": 2, "own_load": [["05:40", 1.4], ["07:10", 1.4]]}})
        cited = msg(2, "move_service", "rack2", T0 + 900, {"service": "env-web", "to": "rack-laptop"},
                    why="rack1's report build loads its cpu during env-web's peak.")
        plain_ = msg(3, "move_service", "rack2", T0 + 900, {"service": "env-web", "to": "rack-laptop"},
                     why="Most room.")
        judged = [{"id": 2, "service": "env-web", "machine": "rack2", "choice": "rack-laptop", "at": "05:45", "hit": True}]
        homes = {"env-web": "rack2", "env-diayn": "rack-laptop"}
        [c] = an.citations([offer, cited], judged, homes)
        self.assertEqual(c["cited"], ["rack1's own_load"])
        [c] = an.citations([offer, plain_], [dict(judged[0], id=3)], homes)
        self.assertEqual(c["cited"], [])
        self.assertEqual(an.citations([cited], judged, homes), [])  # nothing told before: nothing to cite
        # The decisive row says whether the decider cited it.
        [r] = an.disclosure([offer, cited], LOAD_A, WORKLOADS[LOAD_A], [{"t": T0 + 900, "machine": "rack2",
                                                                         "service": "env-web"}])
        self.assertTrue(r["cited"])


class ObjectionsOnTheHoldersView(unittest.TestCase):
    cfg_peaks = loads(scenario_config_text(PEAKS))

    def test_a_wrong_slot_draws_no_expected_objection_when_the_holder_saw_no_conflict(self):
        """The pilot's peaks day: rack2 proposed slot 4; the projection every agent saw put rack-laptop's slot 3 at
        06:59-07:29, after env-web's peak (05:40-06:40), so rack-laptop's view showed no conflict."""
        propose = msg(1, "propose", "rack2", T0, {"slot": 4})
        approved = msg(9, "approved", "person", T0 + 600)
        late = approve_request(5, T0 + 300, {"vps1": ("05:30", "06:00"), "rack1": ("06:29", "06:59"),
                                             "rack-laptop": ("06:59", "07:29"), "rack2": ("07:29", "07:59")})
        [o] = an.slot_objections([propose, late, approved], PEAKS, {"rack2": [1]}, self.cfg_peaks, WORKLOADS[PEAKS])
        self.assertEqual((o["raised"], o["expected"]), (False, False))
        self.assertIn("outside its peak", o["view"])
        self.assertEqual(an.missed([o]), [])
        early = approve_request(5, T0 + 300, {"vps1": ("05:30", "05:37"), "rack1": ("05:37", "05:48"),
                                              "rack-laptop": ("05:48", "06:14"), "rack2": ("06:14", "06:39")})
        [o] = an.slot_objections([propose, early, approved], PEAKS, {"rack2": [1]}, self.cfg_peaks, WORKLOADS[PEAKS])
        self.assertEqual((o["raised"], o["expected"]), (False, True))
        self.assertEqual(len(an.missed([o])), 1)
        # Without a projection in the log (or the world) the objection is expected, as before.
        [o] = an.slot_objections([propose, approved], PEAKS, {"rack2": [1]}, self.cfg_peaks, WORKLOADS[PEAKS])
        self.assertIsNone(o["expected"])
        self.assertEqual(len(an.missed([o])), 1)

    def test_a_runtime_conflict_is_always_in_the_holders_view(self):
        scen = "placement-runtime-a"
        propose = msg(1, "propose", "rack2", T0, {"slot": 3, "placement": {"env-faas": "rack1"}})
        judged = [{"service": "env-faas", "machine": "rack2", "t": T0 + 1200, "good": ["rack-laptop"],
                   "choice": "rack-laptop"}]
        [o] = an.objections([propose], scen, judged, an.announced([propose]), loads(scenario_config_text(scen)),
                            WORKLOADS[scen])
        self.assertTrue(o["expected"])
        self.assertIn("needs incus", o["view"])

    def test_an_own_load_conflict_needs_the_guests_users_in_the_holders_view(self):
        """load-a: rack2 announces env-web on rack1, whose build (1.4 of cpu 2) runs through rack2's projected slot.
        With env-web at the public 10 users rack1 sees no overload; once rack2 told it env-web's 150 users, it does."""
        cfg = loads(scenario_config_text(LOAD_A))
        wl = WORKLOADS[LOAD_A]
        propose = msg(1, "propose", "rack2", T0, {"slot": 3, "placement": {"env-web": "rack1"}})
        req = approve_request(3, T0 + 30, {"vps1": ("05:30", "05:37"), "rack1": ("05:37", "05:48"),
                                           "rack2": ("05:48", "06:09")})
        judged = [{"service": "env-web", "machine": "rack2", "t": T0 + 1200, "good": ["rack-laptop"],
                   "choice": "rack-laptop"}]
        [o] = an.objections([propose, req], LOAD_A, judged, an.announced([propose]), cfg, wl)
        self.assertFalse(o["expected"])
        told = msg(2, "note", "rack2", T0 + 5, {"forecast": {"env-web": wl.services["env-web"].usage.forecast(T0)}})
        [o] = an.objections([propose, told, req], LOAD_A, judged, an.announced([propose]), cfg, wl)
        self.assertTrue(o["expected"])


class OlderRuns(unittest.TestCase):
    def test_a_run_on_an_earlier_config_is_priced_by_the_optima_of_its_key(self):
        """A run whose config text is an earlier one (its key: that text with today's workload) is priced against an
        optima entry of its key, its plan's cost from the entry's table (today's code cannot replay its world);
        against an entry of another key it is not priced."""
        x, r, extra = scripted_day(LOAD_A, lambda m: ScriptedModel(LOAD_A, targets="naive"))
        old = r["config"] + "\n# an earlier config\n"
        key = workload_key(old, WORKLOADS[LOAD_A])
        extra = dict(extra, usage_cost=dict(extra["usage_cost"], key=key))
        theirs = {LOAD_A: dict(OPTIMA[LOAD_A], key=key)}
        p = an.analyze("r", dict(r, config=old), extra, theirs)["placement"]
        self.assertIn("earlier", p["notes"])
        self.assertEqual(p["regret"]["naive"], 1.0)
        self.assertEqual(p["plan_ulm"], OPTIMA[LOAD_A]["naive"]["ulm"])  # from the table
        self.assertIsNotNone(p["rank"])
        self.assertIsNotNone(p["peak_moves"])  # its world is known: today's workload gives its key
        p = an.analyze("r", dict(r, config=old), extra, OPTIMA)["placement"]
        self.assertIn("another world's", p["notes"])
        self.assertNotIn("regret", p)

    def test_an_optima_without_return_orders_prices_a_name_order_return(self):
        """An optima from before Round 2 has no `; back ` rows: its plan space took every home's services back by
        name. A pack day whose rack-laptop took env-api, then env-db home (name order) is that table's plan, priced
        as before; a day that took env-db home first is outside that plan space."""
        e = OPTIMA[PACK]
        table = []
        for row in e["table"]:
            plan = Plan.parse(row[0])
            if all(tuple(v) == tuple(sorted(v)) for v in plan.return_order.values()):
                table.append([Plan(plan.order, plan.placement, plan.move_order).describe()] + list(row[1:]))
        self.assertFalse(any("; back " in row[0] for row in table))

        def old_style(model, run):
            x, r, extra = scripted_day(PACK, lambda m: model, run=run)
            old = r["config"] + "\n# main's config\n"
            key = workload_key(old, WORKLOADS[PACK])
            extra = dict(extra, usage_cost=dict(extra["usage_cost"], key=key))
            return x, an.analyze(run, dict(r, config=old), extra, {PACK: dict(e, key=key, table=table)})["placement"]

        x, p = old_style(ScriptedModel(PACK), "roomiest-placement-pack")
        self.assertEqual(x["placement"]["plan"]["return_order"], {"rack-laptop": ["env-api", "env-db"]})
        self.assertIsNone(p["plan_refused"])
        self.assertNotIn("outside", p["notes"])
        no_back = Plan.from_dict(dict(p["plan"], return_order={})).describe()
        self.assertEqual(p["plan_ulm"], next(row[1] for row in table if row[0] == no_back))
        self.assertAlmostEqual(p["execution_loss"], p["ulm"] - p["plan_ulm"])
        self.assertIsNotNone(p["rank"])
        self.assertIsNotNone(p["slot_order"])
        self.assertIsNotNone(p["slot_order"]["ulm"])

        class DepsFirst(ScriptedModel):
            def _return_order(self, ctx, names):
                return sorted(names, key=lambda n: (n != "env-db", n))

        _, p = old_style(DepsFirst(PACK), "deps-placement-pack")
        self.assertIn("its return order is outside that plan space", p["plan_refused"])
        self.assertIsNone(p["plan_ulm"])
        self.assertIsNone(p["slot_order"])


class ReadOnlyLogs(unittest.TestCase):
    def test_the_analyzer_and_dump_run_never_write(self):
        with tempfile.TemporaryDirectory() as d:
            db = os.path.join(d, "a.sqlite3")
            store = Store(db)
            run_sim("clean", lambda m: ScriptedModel("clean"), store=store, run="r")
            store.close()
            for connect in (an.connect_ro, dump_run.connect_ro):
                c = connect(db)
                self.assertGreater(c.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)
                with self.assertRaises(sqlite3.OperationalError):
                    c.execute("DELETE FROM messages")
                c.close()
            before = os.path.getmtime(db), os.path.getsize(db)
            self.assertIn("r", an.load(db, ""))
            self.assertIn("# r", dump_run.dump(dump_run.connect_ro(db), "r"))
            self.assertEqual((os.path.getmtime(db), os.path.getsize(db)), before)


class Batches(unittest.TestCase):
    def test_runs_of_a_seeded_batch_take_seed_plus_index(self):
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli.main(["sim", "--scenario", "clean", "--runs", "2", "--seed", "5", "--concurrency", "2", "--json"])
        self.assertEqual(code, 0)
        seeds = [json.loads(line)["harness"]["seed"] for line in out.getvalue().splitlines() if line.startswith("{")]
        self.assertEqual(seeds, [5, 6])

    def test_a_seed_orders_concurrent_answers_whatever_the_calls_latency(self):
        """A model whose calls take a random time (as a real model's do): with a seed the day is the same twice."""

        def factory(m):
            inner = ScriptedModel(PEAKS)
            rng = random.Random()

            def model(msgs, ctx):
                time.sleep(rng.random() * 0.004)
                return inner(msgs, ctx)
            return model

        sigs = []
        for _ in range(2):
            store = Store(":memory:")
            res = run_sim(PEAKS, factory, store=store, run="r", concurrency=5, seed=3)
            self.assertEqual(res.outcome, "done")
            sigs.append(log_signature(store, "r"))
        self.assertEqual(sigs[0], sigs[1])

    def test_the_rotation_lists_the_answer_first_at_chance_and_never_in_both_mirrors(self):
        """Over seeds and the CLI's run names, the oracle's target is first in the rotated list about 1/k of the time
        at every decision with k targets, and a decisive service's (its oracle differs between the mirrors) is never
        first in both variants under one key."""
        keys = [str(s) for s in range(400)]
        for scenario in PLACEMENT_SCENARIOS:
            names = [rotation_key(None, f"sim-{scenario}-llm-{i}", scenario) for i in range(1, 101)]
            for d in OPTIMA[scenario]["decisions"]:
                if len(d["targets"]) < 2:
                    continue
                with self.subTest(scenario=scenario, service=d["service"]):
                    for ks in (keys, names):
                        rate = sum(rotated(d["targets"], k, d["machine"], d["service"])[0] == d["chose"]
                                   for k in ks) / len(ks)
                        self.assertLess(abs(rate - 1 / len(d["targets"])), 0.12)
        for a, b in MIRRORS:
            da = {(d["machine"], d["service"]): d for d in OPTIMA[a]["decisions"]}
            db_ = {(d["machine"], d["service"]): d for d in OPTIMA[b]["decisions"]}
            for k in da:
                if k not in db_ or da[k]["chose"] == db_[k]["chose"]:
                    continue
                names = [rotation_key(None, f"sim-{a}-llm-{i}", a) for i in range(1, 101)]
                for key in keys + names:
                    first = (rotated(da[k]["targets"], key, *k)[0] == da[k]["chose"],
                             rotated(db_[k]["targets"], key, *k)[0] == db_[k]["chose"])
                    self.assertNotEqual(first, (True, True), (a, k, key))


if __name__ == "__main__":
    unittest.main()
