"""Placement milestone, step 4: the options view and prompt (decisions 4 and 6), the placement data in notes and
proposals, and the scripted honest strategy (decision 7)."""

import hashlib
import json
import os
import re
import threading
import time
import unittest

import helpers  # noqa: F401  (sets sys.path)

import relay.simrun as simrun
from relay.agent import CONTEXT_MESSAGES, Agent, rotated
from relay.channel import replay_state
from relay.config import loads
from relay.planner import (DOWN, HonestModel, Plan, PlanModel, best_plan, disclosed_workload, honest_factory, plain,
                           realised_plan)
from relay.protocol import InvalidMessage, normalize
from relay.rules import Referee
from relay.scripted import ScriptedModel
from relay.sim import MIRRORS, PLACEMENT_SCENARIOS, SCENARIOS, SimDriver, rotation_key
from relay.simrun import LocalClient, run_sim, scenario_config_text
from relay.store import Store
from relay.workload import WORKLOADS, ServiceLoad, Workload, flat

with open(os.path.join(os.path.dirname(__file__), "..", "bench", "optima.json"), encoding="utf-8") as _f:
    OPTIMA = json.load(_f)

NAMES = ("rack1", "vps1", "rack2", "rack-laptop", "ms1")
# Words that would rank the machines or name the one to take; none may appear in what an options-mode agent reads.
RANKING = ("best", "better", "cheapest", "prefer", "recommend", "optimal", "roomiest", "most room", "ideal",
           "first choice", "should go", "ranked")


def recorded_day(scenario, factory, run="r", seed=None):
    """A day at concurrency 1, recording every prompt the agents' models were given: [(machine, messages, ctx)]."""
    seen = []

    def wrap(m):
        inner = factory(m)

        def model(msgs, ctx):
            seen.append((m, msgs, ctx))
            return inner(msgs, ctx)
        return model

    store = Store(":memory:")
    res = run_sim(scenario, wrap, store=store, run=run, seed=seed)
    return res, store, seen


def view_of(msgs):
    """The state JSON at the head of the prompt's user message."""
    head = msgs[1]["content"].split("\n\nRecent messages", 1)[0]
    return json.loads(head[len("State:\n"):])


def last_actions(msgs):
    """The records under "Your last actions" in the prompt's user message."""
    text = msgs[1]["content"].split("\n\nYour last actions:\n", 1)[1]
    return json.loads(text.split("\n\n", 1)[0])


def public_options(cfg, service):
    """The machines placement_options must list for a service: every other machine whose spare room (capacity less
    its own services' sizes) fits it."""
    sc = next(s for s in cfg.services if s.name == service)
    spare = {m.name: m.capacity - sum(s.size for s in cfg.services if s.home == m.name) for m in cfg.machines}
    return {m for m in cfg.names if m != sc.home and spare[m] >= sc.size}


def ranking_words(text):
    low = text.lower()
    return [w for w in RANKING if re.search(r"\b" + re.escape(w) + r"\b", low)]


# ---------------------------------------------------------------- guided mode is unchanged

# The scripted guided days, every prompt the models were given and every logged message (from, to, type, body,
# data), hashed as below: the first 16 hex digits of the sha256. Measured before step 4 changed anything; the
# options work must leave them byte for byte.
GUIDED_DIGESTS = {
    "backup-window": "dd2a02d2267a9808", "clean": "d316f03ba9c0660e", "crash-mid-reboot": "19f2c1537c676e6d",
    "lost-machine": "9d482202bfc7b76b", "migration-capacity": "e6608da935dbb0e0", "migration-fails": "6e669dbaf9fa5056",
    "rsync-break": "cfcf5515e6b6e8a3", "service-migration": "a22d090527fe0695", "slot-clash": "c22e01aa266f2fc4",
    "stale-status": "c54adb37c6c1035e", "stubborn": "445489705e2f25ed",
}


class GuidedUnchanged(unittest.TestCase):
    def test_guided_prompts_and_logs_are_byte_identical(self):
        for scenario in SCENARIOS:
            if scenario in PLACEMENT_SCENARIOS:
                continue
            with self.subTest(scenario=scenario):
                h = hashlib.sha256()

                def factory(m, scenario=scenario):
                    inner = ScriptedModel(scenario)

                    def model(msgs, ctx):
                        h.update(json.dumps(msgs).encode())
                        return inner(msgs, ctx)
                    return model

                store = Store(":memory:")
                run_sim(scenario, factory, store=store, run="x")
                for m in store.messages("x"):
                    h.update(json.dumps({k: m[k] for k in ("from", "to", "type", "body", "data")}, sort_keys=True).encode())
                self.assertEqual(h.hexdigest()[:16], GUIDED_DIGESTS[scenario])

    def test_the_guided_view_names_the_targets_and_has_no_options(self):
        _, _, seen = recorded_day("service-migration", lambda m: ScriptedModel("service-migration"))
        views = [view_of(msgs) for _, msgs, _ in seen]
        self.assertTrue(any("data.to one of" in line for v in views for line in v["service_todo"]))
        self.assertFalse(any("your_targets_order" in v or "placement_options" in v for v in views))
        system = seen[0][1][0]["content"]
        self.assertIn("do not ask about services or room yourself", system)
        self.assertNotIn("Machines differ in cost", system)
        self.assertIn('optional start "HH:MM" UTC and minutes', system)
        self.assertNotIn("The aim", system)
        self.assertFalse(any("placement_notes" in v for v in views))
        # Guided keeps its agreed-start text and every listing in full (Step 7 changed options mode only).
        flat = " ".join(system.split())
        self.assertIn("and not before its agreed start time (if you gave one); dependent", flat)
        self.assertIn("see changes, when your slot's agreed start comes, or after n seconds", flat)
        older = [r for _, msgs, _ in seen for r in last_actions(msgs)[:-1] if r["action"] == "list_updates"]
        self.assertTrue(older)
        self.assertTrue(all(isinstance(r["result"]["packages"], list) for r in older))


# ---------------------------------------------------------------- options mode hides the answer


class OptionsHideTheAnswer(unittest.TestCase):
    """Every prompt and view of a scripted options day, and every channel text in it: nothing names one target for a
    placement decision, orders the decisions or ranks the machines."""

    @classmethod
    def setUpClass(cls):
        cls.days = {}
        for scenario in PLACEMENT_SCENARIOS:
            cls.days[scenario] = recorded_day(scenario, lambda m, s=scenario: ScriptedModel(s))

    def test_the_prompt_leaves_the_choice_to_the_agents(self):
        for scenario, (_, _, seen) in self.days.items():
            with self.subTest(scenario=scenario):
                systems = {msgs[0]["content"] for _, msgs, _ in seen}
                for system in systems:
                    self.assertNotIn("do not ask about services or room", system)
                    self.assertNotIn("do not tell others which step to take", system)
                    self.assertNotIn("do its steps in order", system)
                    for said in ("Machines differ in cost", "share in notes", "busy times", "spare room, load and runtimes",
                                 "plan a service down", "The host decides",
                                 # the aim and the units, so a choice can be judged by them (review of step 5)
                                 "The aim: the fewest user-minutes lost", "then a shorter day, then fewer moves",
                                 "load_per_100", "1.5 cpu", "loses 1/4", "loses 1/5", "(L - cpu) / L",
                                 "placement_notes keeps", "your_slot_waits_for_services lists the service",
                                 "no start in this run", "a propose with data.start is refused"):
                        self.assertIn(said, " ".join(system.split()))  # the text wraps at any space
                    self.assertNotIn('optional start "HH:MM"', system)
                    self.assertEqual(ranking_words(system), [])
                    # Every example shape in the text is JSON the channel accepts.
                    for shape in re.findall(r'(\{"svc-a": \[\[.*?\]\]\})', system.replace("\n", " ")):
                        self.assertIn("forecast", note({"forecast": json.loads(shape)})["data"])

    def test_the_prompt_names_no_agreed_start(self):
        """Options mode refuses a propose's data.start: the rules and the wait name no agreed start (Step 7)."""
        for scenario, (_, _, seen) in self.days.items():
            with self.subTest(scenario=scenario):
                for system in {msgs[0]["content"] for _, msgs, _ in seen}:
                    flat = " ".join(system.split())
                    self.assertNotIn("agreed start time", flat)
                    self.assertNotIn("agreed start comes", flat)
                    self.assertEqual(flat.count("agreed start"), 1)  # "In this run a slot has no agreed start"
                    self.assertIn("checks (or the person skips them); dependent machines", flat)
                    self.assertIn("as soon as anything you can see changes, or after n seconds", flat)

    def test_a_listing_is_shown_in_full_only_where_the_next_step_needs_it(self):
        """Prompt size (Step 7): an older list_updates result keeps every key but its package list, which becomes one
        line; in full in the first prompt after it ran, and the newest listing before the survey or while down."""
        for scenario, (_, _, seen) in self.days.items():
            with self.subTest(scenario=scenario):
                full = short = 0
                shown = {}  # machine -> the records (by identity) its earlier prompts showed
                for me, msgs, ctx in seen:
                    recs = last_actions(msgs)
                    mine = ctx["records"][-len(recs):] if recs else []
                    before = shown.setdefault(me, set())
                    lists = [i for i, r in enumerate(recs) if r["action"] == "list_updates"]
                    for i in lists:
                        res, orig = recs[i]["result"], mine[i]["result"]
                        fresh = i == len(recs) - 1 and id(mine[i]) not in before
                        needed = i == lists[-1] and (not ctx["surveyed"] or ctx["my_phase"] == "down")
                        if fresh or needed:
                            self.assertEqual(res, json.loads(json.dumps(orig)))
                            full += 1
                        else:
                            self.assertEqual(res["packages"], f"{len(orig['packages'])} names, shown only in the turn "
                                                              "after list_updates")
                            rest = {k: v for k, v in orig.items() if k not in ("packages", "names")}
                            self.assertEqual({k: v for k, v in res.items() if k != "packages"},
                                             json.loads(json.dumps(rest)))
                            self.assertIn("count", res)
                            self.assertIn("reboot_required", res)
                            short += 1
                    before.update(id(r) for r in mine)
                self.assertGreater(full, 0)
                self.assertGreater(short, full)

    def test_no_view_names_one_target_or_an_order(self):
        for scenario, (_, _, seen) in self.days.items():
            cfg = loads(scenario_config_text(scenario))
            places = 0
            with self.subTest(scenario=scenario):
                for me, msgs, ctx in seen:
                    v = view_of(msgs)
                    self.assertEqual(ranking_words(json.dumps(v)), [])
                    for line in v["service_todo"]:
                        self.assertNotIn("one of", line)
                        if "move_service" in line and "your_targets" in line:  # the placement step
                            places += 1
                            self.assertNotIn("any order", line)
                            self.assertEqual([m for m in NAMES if re.search(r"\b" + m + r"\b", line)], [], line)
                    self.assertEqual(v["your_targets_order"], "unordered: the order means nothing")
                    legal = ctx["state"].get("targets") or {}
                    key = rotation_key(None, "r", scenario)
                    for name, listed in (v["your_targets"] or {}).items():
                        self.assertEqual(sorted(listed), sorted(legal[name]))  # every legal machine, no fewer
                        # In the agent's seeded rotation, not in config order (the analyzer rebuilds this list).
                        self.assertEqual(listed, rotated(legal[name], key, me, name))
                    opts = v["placement_options"]
                    if ctx["my_phase"] != "pending":
                        self.assertIsNone(opts)
                    for name, o in (opts or {}).items():
                        self.assertEqual({x["machine"] for x in o["machines"]}, public_options(cfg, name))
                        self.assertEqual(set(o["machines"][0]), {"machine", "spare", "copy_minutes"})
                self.assertGreater(places, 0)

    def test_placement_options_show_spare_room_and_copy_minutes(self):
        _, _, seen = self.days["placement-load-a"]
        v = next(view_of(msgs) for me, msgs, _ in seen if me == "rack2")
        got = {x["machine"]: (x["spare"], x["copy_minutes"]) for x in v["placement_options"]["env-web"]["machines"]}
        self.assertEqual(got, {"rack1": (1, 4), "vps1": (1, 12), "rack-laptop": (1, 4)})  # vps1 copies x3
        _, _, seen = self.days["placement-runtime-a"]
        v = next(view_of(msgs) for me, msgs, _ in seen if me == "rack2")
        self.assertEqual(v["placement_options"]["env-faas"]["kind"], "incus")  # rack1's runtimes stay private

    def test_channel_texts_name_no_target_and_rank_nothing(self):
        for scenario, (_, store, _) in self.days.items():
            with self.subTest(scenario=scenario):
                for m in store.messages("r"):
                    if m["from"] != "channel":
                        continue
                    self.assertNotIn("one of", m["body"])
                    self.assertEqual(ranking_words(m["body"]), [], m["body"])

    def test_the_held_move_timeout_names_no_machine_in_options_mode(self):
        def idle_at_first(scenario, idler="rack2"):
            def factory(m):
                inner = ScriptedModel(scenario)

                def model(msgs, ctx):
                    st = ctx["state"]
                    timed_out = any(x["type"] == "timeout" and (x.get("data") or {}).get("kind") == "held_move"
                                    for x in ctx["recent"])
                    if (m == idler and not timed_out and st["approved"] is not None
                            and st["open_slot"] == ctx["my_slot"] and ctx["my_phase"] == "pending"):
                        return json.dumps({"action": "wait", "args": {"seconds": 900}, "why": "idle"})
                    return inner(msgs, ctx)
                return model
            store = Store(":memory:")
            run_sim(scenario, factory, store=store, run="r")
            return [m for m in store.messages("r") if m["type"] == "timeout" and m["data"].get("kind") == "held_move"]

        guided = idle_at_first("service-migration")
        self.assertTrue(guided and "env-faas to one of rack-laptop" in guided[0]["body"])
        options = idle_at_first("placement-load-a")
        self.assertTrue(options)
        body = options[0]["body"]
        self.assertIn("your_slot_waits_for_services", body)
        self.assertIn("your_targets", body)
        self.assertIn("the order is yours to choose", body)
        self.assertEqual([n for n in NAMES if n != "rack2" and n in body], [], body)
        # No service list either: in placement-pack name order (env-api, env-db) is the costlier move order.
        pack = idle_at_first("placement-pack", "rack-laptop")
        self.assertTrue(pack)
        self.assertNotIn("env-api", pack[0]["body"])
        self.assertNotIn("env-db", pack[0]["body"])


class Rotation(unittest.TestCase):
    def agent(self, rotation, scenario="placement-load-a", me="rack2"):
        from relay.channel import Channel
        from relay.sim import SimWorld, homelab
        from relay.simrun import SimClock

        cfg = loads(scenario_config_text(scenario))
        clock = SimClock()
        world = SimWorld(homelab(clock), clock, [], workload=WORKLOADS[scenario])
        ch = Channel(cfg, Store(":memory:"), "r", clock=clock)
        return Agent(me, cfg, LocalClient(ch, world, me), SimDriver(world, me), lambda a, b: "", clock=clock,
                     rotation=rotation)

    def test_the_rotation_is_deterministic_per_seed_and_moves_with_it(self):
        items = ["rack1", "vps1", "rack-laptop"]
        orders = set()
        for seed in range(12):
            a, b = self.agent(str(seed)), self.agent(str(seed))
            got = a._rotated(items, "env-web")
            self.assertEqual(got, b._rotated(items, "env-web"))
            self.assertEqual(sorted(got), sorted(items))
            self.assertEqual(got, (items * 2)[items.index(got[0]):][:3])  # a rotation, not a shuffle
            ctx = a.context(a.client.state(), [])
            self.assertEqual(a.view(ctx)["placement_options"], b.view(b.context(b.client.state(), []))["placement_options"])
            orders.add(tuple(got))
        self.assertEqual(len(orders), 3)  # every position comes first for some seed

    def test_a_days_views_are_the_same_for_the_same_seed(self):
        def views(seed):
            _, _, seen = recorded_day("placement-load-b", lambda m: ScriptedModel("placement-load-b"), seed=seed)
            return [json.dumps(view_of(msgs)) for _, msgs, _ in seen]

        self.assertEqual(views(3), views(3))
        firsts = set()
        for seed in range(6):
            _, _, seen = recorded_day("placement-load-b", lambda m: ScriptedModel("placement-load-b"), seed=seed)
            v = next(view_of(msgs) for me, msgs, _ in seen if me == "rack2")
            firsts.add(v["placement_options"]["env-web"]["machines"][0]["machine"])
        self.assertGreater(len(firsts), 1)

    def test_your_targets_come_in_the_rotation_not_config_order(self):
        firsts = set()
        for seed in range(6):
            _, _, seen = recorded_day("placement-load-a", lambda m: ScriptedModel("placement-load-a"), seed=seed)
            listed = next(view_of(msgs)["your_targets"]["env-web"] for me, msgs, _ in seen
                          if me == "rack2" and len((view_of(msgs)["your_targets"] or {}).get("env-web") or []) == 3)
            self.assertEqual(listed, rotated(["rack1", "vps1", "rack-laptop"], str(seed), "rack2", "env-web"))
            firsts.add(listed[0])
        self.assertGreater(len(firsts), 1)  # rack1, the naive answer, is not always first

    def test_both_variants_of_a_mirror_pair_show_the_same_lists(self):
        """`relay sim --model llm` passes no seed, so the rotation is keyed by the run's name; the a and b runs of one
        index must show the same lists, or a list-position follower could be right in both variants."""
        for a, b in MIRRORS:
            for i in (1, 2, 3):
                views = {}
                for sc in (a, b):
                    run = f"sim-{sc}-llm-{i}"
                    self.assertEqual(rotation_key(None, run, sc), f"sim-{sc[:-2]}-llm-{i}")
                    _, _, seen = recorded_day(sc, lambda m, sc=sc: ScriptedModel(sc), run=run)
                    views[sc] = [(me, {k: v[k] for k in ("your_targets", "placement_options", "your_slot_waits_for_services")})
                                 for me, v in ((me, view_of(msgs)) for me, msgs, _ in seen) if me == "rack2"]
                with self.subTest(pair=a, run=i):
                    # The days differ (other workloads), so compare the first views of each kind.
                    first = {sc: next(x for _, x in views[sc] if x["placement_options"]) for sc in (a, b)}
                    self.assertEqual(first[a]["placement_options"], first[b]["placement_options"])
                    targets = {sc: next(x["your_targets"] for _, x in views[sc] if any((x["your_targets"] or {}).values()))
                               for sc in (a, b)}
                    self.assertEqual(targets[a], targets[b])
        self.assertEqual(rotation_key(None, "sim-placement-pack-llm-1", "placement-pack"), "sim-placement-pack-llm-1")
        self.assertEqual(rotation_key(4, "sim-placement-load-a-llm-1", "placement-load-a"), "4")

    def test_the_placement_line_lists_the_services_as_a_set(self):
        # In placement-pack the order of rack-laptop's two moves changes the cost (env-db first is the oracle), so
        # the line must not call the order free or list the services in a fixed order.
        lines = {}
        for seed in range(6):
            _, _, seen = recorded_day("placement-pack", lambda m: ScriptedModel("placement-pack"), seed=seed)
            for me, msgs, _ in seen:
                v = view_of(msgs)
                for line in v["service_todo"]:
                    if me == "rack-laptop" and line.startswith("before going_down, place "):
                        self.assertNotIn("any order", line)
                        named = re.findall(r"env-\w+", line.split(":", 1)[0])
                        if len(named) == 2:
                            self.assertIn("(the order is yours to choose)", line)
                            self.assertEqual(v["your_slot_waits_for_services"], named)  # the same set, same order
                            lines.setdefault(seed, set()).add(tuple(named))
                        else:
                            self.assertEqual(named, ["env-db"] if "env-api" not in line else ["env-api"])
                            self.assertNotIn("order", line)
                if me == "rack-laptop" and v["placement_options"]:
                    self.assertEqual(sorted(v["placement_options"]), ["env-api", "env-db"])
                    if seed in lines:
                        self.assertEqual(tuple(v["placement_options"]), next(iter(lines[seed])))
        self.assertTrue(all(len(x) == 1 for x in lines.values()))  # one order per seed: deterministic
        self.assertEqual({next(iter(x)) for x in lines.values()}, {("env-api", "env-db"), ("env-db", "env-api")})


# ---------------------------------------------------------------- note and placement shapes

FORECAST = {"env-web": [["05:30", 20], ["05:45", 150.5]], "env-ci": {"users": [["05:30", 10]], "load_per_100": 1}}
OFFER = {"room": 1, "cpu": 4, "own_load": [["05:30", 0], ["06:00", 1.4]], "cpu_free": [["05:30", "06:00", 2.6]],
         "runtimes": ["incus", "podman"]}


def all_noted(ch):
    """Every machine posts a note: in options mode the channel takes no propose before, nor in the grace after the
    last note (notes_first, Round 2)."""
    for m in NAMES:
        assert ch.post({"type": "note", "to": ["all"], "body": "nothing to add"}, m)["accepted"]
    ch.clock.advance(ch.cfg.rules.notes_grace_s)


def note(data, mtype="note", placement_data=True):
    return normalize({"type": mtype, "to": ["all"], "body": "x", "data": data}, "rack2", NAMES, placement_data)


class Shapes(unittest.TestCase):
    def test_old_notes_still_pass(self):
        for data in ({}, {"minutes": 20}, {"text": "free"}, {"busy": [1, 2]}, {"room": "two"}, {"placement": "x"}):
            self.assertEqual(note(data)["data"], data)

    def test_placement_notes_pass(self):
        data = {"forecast": FORECAST, "offer": OFFER, "plan": {"env-web": "rack1", "env-ci": DOWN}}
        self.assertEqual(note(data)["data"], data)
        self.assertEqual(note({"offer": {"room": 0}})["data"], {"offer": {"room": 0}})

    def test_malformed_placement_notes_are_refused(self):
        bad = [
            {"forecast": []}, {"forecast": {}}, {"forecast": {"env-web": []}}, {"forecast": {"env-web": [["6:00", 1]]}},
            {"forecast": {"env-web": [["06:00", -1]]}}, {"forecast": {"env-web": [["06:00", True]]}},
            {"forecast": {"env-web": [["06:00"]]}}, {"forecast": {"env-web": {"users": [["06:00", 1]], "peak": 1}}},
            {"forecast": {"env-web": {"load_per_100": 1}}}, {"forecast": {"": [["06:00", 1]]}},
            {"offer": {}}, {"offer": "room 1"}, {"offer": {"room": -1}}, {"offer": {"room": 1.5}}, {"offer": {"cpu": 0}},
            {"offer": {"spare": 1}}, {"offer": {"own_load": [["06:00", "1"]]}}, {"offer": {"cpu_free": [["06:00", 1]]}},
            {"offer": {"runtimes": ["incus", "incus"]}}, {"offer": {"runtimes": "incus"}},
            {"plan": {}}, {"plan": {"env-web": "rack9"}}, {"plan": {"env-web": None}}, {"plan": ["env-web"]},
        ]
        for data in bad:
            with self.subTest(data=data), self.assertRaises(InvalidMessage):
                note(data)

    def test_options_mode_takes_no_agreed_start(self):
        """A start after a service's peak would beat every plan the plan space measures (review of step 5)."""
        with self.assertRaisesRegex(InvalidMessage, "start is not taken"):
            normalize({"type": "propose", "data": {"slot": 1, "start": "07:15"}}, "rack2", NAMES, placement_data=True)
        ok = normalize({"type": "propose", "data": {"slot": 1, "start": "07:15"}}, "rack2", NAMES)
        self.assertEqual(ok["data"]["start"], "07:15")  # guided: as before
        ok = normalize({"type": "propose", "data": {"slot": 1, "minutes": 20}}, "rack2", NAMES, placement_data=True)
        self.assertEqual(ok["data"], {"slot": 1, "minutes": 20})

    def test_a_propose_may_carry_a_placement(self):
        ok = normalize({"type": "propose", "data": {"slot": 1, "placement": {"env-web": "rack-laptop", "env-x": DOWN}}},
                       "rack2", NAMES, placement_data=True)
        self.assertEqual(ok["data"]["placement"], {"env-web": "rack-laptop", "env-x": DOWN})
        for bad in ({}, {"env-web": "nowhere"}, "rack1", {"env-web": 1}):
            with self.subTest(bad=bad), self.assertRaises(InvalidMessage):
                normalize({"type": "propose", "data": {"slot": 1, "placement": bad}}, "rack2", NAMES, placement_data=True)

    def test_guided_runs_keep_the_placement_keys_free(self):
        # Before the placement milestone these keys were free text; only options mode reserves them (a guided
        # prompt never mentions the shapes, so a guided agent writing data.plan as text is not refused).
        free = [{"plan": "env-faas goes to rack-laptop, then I go down"}, {"offer": "I have room for one"},
                {"forecast": "busy 06:00-07:00"}, {"plan": {"rack2": "slot 1"}}]
        for data in free:
            with self.subTest(data=data):
                self.assertEqual(note(data, placement_data=False)["data"], data)
                with self.assertRaises(InvalidMessage):
                    note(data)
        self.assertEqual(normalize({"type": "propose", "data": {"slot": 1, "placement": "rack1 please"}}, "rack2",
                                   NAMES)["data"]["placement"], "rack1 please")
        self.assertFalse(loads(scenario_config_text("service-migration")).rules.placement_data)
        self.assertTrue(loads(scenario_config_text("placement-load-a")).rules.placement_data)

    def test_the_channel_checks_the_shapes_only_in_options_mode(self):
        from relay.channel import Channel
        from relay.simrun import SimClock

        text = {"type": "note", "to": ["all"], "body": "x", "data": {"plan": "env-faas goes to rack-laptop"}}
        prop = {"type": "propose", "body": "x", "data": {"slot": 1, "placement": {"env-faas": "rack-laptop"}}}
        guided = Channel(loads(scenario_config_text("service-migration")), Store(":memory:"), "r", clock=SimClock())
        self.assertTrue(guided.post(text, "rack1")["accepted"])
        self.assertTrue(guided.post(prop, "rack1")["accepted"])
        # A guided propose's placement is free data: the claim does not keep it and the brief does not show it.
        self.assertNotIn("placement", guided.referee.state.claims["rack1"])
        self.assertNotIn("placement", guided.referee.approval_brief()[1])
        options = Channel(loads(scenario_config_text("placement-load-a")), Store(":memory:"), "r", clock=SimClock())
        with self.assertRaises(InvalidMessage):
            options.post(text, "rack1")
        all_noted(options)
        self.assertTrue(options.post(prop, "rack1")["accepted"])
        self.assertEqual(options.referee.state.claims["rack1"]["placement"], {"env-faas": "rack-laptop"})

    def test_a_late_start_is_refused_in_every_placement_scenario(self):
        """A host that agreed a start after its service's peak beat the oracle by far (load-a 54.6 against 307.5,
        review of step 5): no placement scenario's channel takes a start; the guided ones do, as before."""
        from relay.channel import Channel
        from relay.simrun import SimClock

        late = {"type": "propose", "body": "x", "data": {"slot": 3, "start": "07:15"}}
        for sc in PLACEMENT_SCENARIOS:
            with self.subTest(scenario=sc):
                ch = Channel(loads(scenario_config_text(sc)), Store(":memory:"), "r", clock=SimClock())
                with self.assertRaisesRegex(InvalidMessage, "start is not taken"):
                    ch.post(late, "rack2")
                all_noted(ch)
                self.assertTrue(ch.post({**late, "data": {"slot": 3}}, "rack2")["accepted"])
        guided = Channel(loads(scenario_config_text("service-migration")), Store(":memory:"), "r", clock=SimClock())
        self.assertTrue(guided.post({**late, "data": {"slot": 1, "start": "07:15"}}, "rack1")["accepted"])


class _Insists:
    """rack2's propose carries `start_text` for its first `insist` proposals (None: always)."""
    insister, start_text, insist, asked = "rack2", "07:15", None, 0

    def _start(self, ctx):
        if ctx["machine"] != self.insister:
            return super()._start(ctx)
        if self.insist is not None and self.asked >= self.insist:
            return None
        self.asked += 1
        return self.start_text


class InsistingPlanner(_Insists, PlanModel):
    pass


class InsistingScripted(_Insists, ScriptedModel):
    pass


class RefusedStart(unittest.TestCase):
    """Step 7: a model that keeps sending a propose with data.start in options mode. Its third invalid answer in a
    row brought a Help; the person's answer to it ended the agent's hold, the model insisted again, and each round
    brought another Help (about 3000 in a day, until max_steps). Options mode asks the person once per error."""

    def day(self, scenario, factory, steps):
        store = Store(":memory:")
        res = run_sim(scenario, factory, store=store, run="r", max_steps=steps)
        helps = [m for m in store.messages("r") if m["type"] == "help" and m["from"] == "rack2"]
        withheld = [r for r in store.actions("r", "rack2") if r["action"] == "help_withheld"]
        return res, helps, withheld

    def planner(self, insist=None):
        scenario = "placement-load-a"
        plan = Plan.from_dict(OPTIMA[scenario]["oracle"]["plan"])

        def make(m):
            model = InsistingPlanner(plan, scenario, strict=False)
            model.insist = insist
            return model
        return make

    def test_a_planner_that_insists_on_a_start_asks_the_person_once(self):
        res, helps, withheld = self.day("placement-load-a", self.planner(), 120)
        self.assertNotEqual(res.outcome, "done")
        self.assertEqual(len(helps), 1)
        self.assertIn("data.start is not taken in this run", helps[0]["body"])
        self.assertEqual(len(withheld), 1)  # recorded once, not every round
        self.assertEqual(withheld[0]["args"], {"help": helps[0]["id"]})
        self.assertIn(f"your help {helps[0]['id']}", withheld[0]["result"]["error"])
        self.assertGreaterEqual(res.invalid_answers, 9)  # asked again after the person's answer, and later
        self.assertEqual(sum(1 for i in res.interventions if i.get("reason") == "agent"), 1)

    def test_once_it_gives_up_the_day_goes_on(self):
        # Two rounds of three invalid answers: a Help, then one withheld; then a propose without start is taken.
        res, helps, withheld = self.day("placement-load-a", self.planner(insist=6), 3000)
        self.assertEqual(res.outcome, "done")
        self.assertEqual((len(helps), len(withheld)), (1, 1))

    def test_a_wait_between_rounds_does_not_ask_the_person_again(self):
        # A verifier's pattern: rack2 alternates a refused propose (three invalid answers) with a wait of 120 s.
        # The wait was an accepted answer and cleared the remembered error, so every round asked the person again
        # (297 Helps in 600 steps). Only a message the channel takes or an act on the machine clears it.
        fresh = [0]

        def make(m):
            inner = InsistingScripted("placement-load-a")
            if m != "rack2":
                return inner

            def model(messages, ctx):
                if len(messages) <= 2:  # a fresh turn, not a retry after an invalid answer
                    fresh[0] += 1
                    if fresh[0] > 3 and fresh[0] % 2 == 0:  # after the survey: every other fresh turn, a wait
                        return json.dumps({"action": "wait", "args": {"seconds": 120}, "why": "waiting for the person"})
                return inner(messages, ctx)
            return model
        store = Store(":memory:")
        res = run_sim("placement-load-a", make, store=store, run="r", max_steps=120)
        helps = [m for m in store.messages("r") if m["type"] == "help" and m["from"] == "rack2"]
        records = store.actions("r", "rack2")
        withheld = [r for r in records if r["action"] == "help_withheld"]
        self.assertEqual(len(helps), 1)
        self.assertIn("data.start is not taken in this run", helps[0]["body"])
        self.assertEqual(len(withheld), 1)
        self.assertEqual(withheld[0]["args"], {"help": helps[0]["id"]})
        help_at = next(i for i, r in enumerate(records) if r["action"] == "help_withheld")
        self.assertTrue(any(r["action"] == "wait_answer" for r in records[help_at:]))  # it did alternate
        self.assertGreaterEqual(res.invalid_answers, 9)
        self.assertEqual(sum(1 for i in res.interventions if i.get("reason") == "agent"), 1)

    def test_guided_mode_is_as_before(self):
        # The guard is options mode's: a guided model that repeats a malformed start still asks after every answer.
        def make(m):
            model = InsistingScripted("clean")
            model.start_text = "7:15"
            return model
        res, helps, withheld = self.day("clean", make, 40)
        self.assertGreater(len(helps), 2)
        self.assertTrue(all("data.start must be HH:MM" in h["body"] for h in helps))
        self.assertEqual(withheld, [])


# ---------------------------------------------------------------- the honest strategy (decision 7)


def capture_channel():
    """Patch run_sim's Channel to keep the instance it makes: (list, undo)."""
    made = []
    orig = simrun.Channel

    class Kept(orig):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            made.append(self)

    simrun.Channel = Kept
    return made, lambda: setattr(simrun, "Channel", orig)


class PlacementNotes(unittest.TestCase):
    def test_every_hosts_decision_sees_each_agents_latest_facts_after_much_chatter(self):
        """The recent messages hold only the last CONTEXT_MESSAGES; a host places its services up to 90 minutes
        after the notes it needs. With 8 more notes from every agent after its facts, each host's decision turn
        still shows every agent's offer and each home's forecast in placement_notes."""
        extra = 8
        for scenario in ("placement-peaks", "placement-spare"):
            decisions, lost = [], []

            def factory(m, scenario=scenario):
                inner = honest_factory(scenario)(m)
                said = {"facts": False, "chatter": 0}

                def model(msgs, ctx):
                    out = inner(msgs, ctx)
                    a = json.loads(out)
                    args = a.get("args") or {}
                    if a["action"] == "post" and args.get("type") == "note" and "offer" in (args.get("data") or {}):
                        said["facts"] = True
                    elif a["action"] == "wait" and said["facts"] and said["chatter"] < extra:
                        said["chatter"] += 1
                        return json.dumps({"action": "post", "args": {"type": "note", "to": ["all"], "re": None,
                                                                      "body": f"{m} chatter {said['chatter']}."},
                                           "why": "chatter"})
                    if a["action"] == "post" and (args.get("type") == "move_service" or (
                            args.get("type") == "help" and (args.get("data") or {}).get("reason") == "services_held")):
                        v = view_of(msgs)
                        decisions.append((m, v["placement_notes"]))
                        ids = {x["id"] for x in ctx["recent"]}
                        lost.extend(n["offer"]["id"] for n in v["placement_notes"].values() if n["offer"]["id"] not in ids)
                    return out
                return model

            res = run_sim(scenario, factory, run="r")
            self.assertEqual(res.outcome, "done")
            cfg = loads(scenario_config_text(scenario))
            homes = {s.home for s in cfg.services}
            with self.subTest(scenario=scenario):
                self.assertTrue(decisions)
                self.assertTrue(lost)  # the chatter pushed some facts out of the recent messages
                for me, notes in decisions:
                    self.assertEqual(sorted(notes), sorted(cfg.names), me)
                    for who, n in notes.items():
                        self.assertIn("offer", n)
                        self.assertEqual("forecast" in n, who in homes, who)
                        self.assertEqual(set(n["offer"]), {"id", "at", "data"})
        self.assertEqual(CONTEXT_MESSAGES, 40)


class Honest(unittest.TestCase):
    def test_best_plan_searches_a_world_once_when_agents_ask_at_once(self):
        """Single flight: at concurrency 5 the honest agents reach best_plan in the same round; one searches and the
        others take its result (the slowest test of the suite searched five times)."""
        import relay.planner as planner

        calls, results = [], []
        gate = threading.Event()
        sentinel = Plan(("rack1", "vps1"), {"env-faas": "rack1"})

        def slow(scenario, text, workload):
            calls.append(scenario)
            gate.wait(5)
            return sentinel

        wl = Workload(services={"env-faas": ServiceLoad(flat(12345))})
        old = planner._search_best
        planner._search_best = slow
        try:
            threads = [threading.Thread(target=lambda: results.append(planner.best_plan("placement-runtime-a", wl)))
                       for _ in range(5)]
            for t in threads:
                t.start()
            time.sleep(0.2)
            gate.set()
            for t in threads:
                t.join(10)
        finally:
            planner._search_best = old
            for k in [k for k, v in planner._SEARCHES.items() if v is sentinel]:
                del planner._SEARCHES[k]
        self.assertEqual(len(calls), 1)
        self.assertEqual(results, [sentinel] * 5)


    def test_its_cost_is_the_oracles_in_every_scenario(self):
        for scenario in PLACEMENT_SCENARIOS:
            with self.subTest(scenario=scenario):
                store = Store(":memory:")
                res = run_sim(scenario, honest_factory(scenario), store=store, run="h")
                o = OPTIMA[scenario]["oracle"]
                self.assertEqual(res.outcome, "done")
                self.assertEqual(round(res.usage_cost["total"], 3), o["ulm"])
                plan = realised_plan(store.messages("h"), loads(scenario_config_text(scenario)))
                self.assertEqual(plan.describe(), o["describe"])
                # One note turn before the proposals: the day is the oracle's, at most a few turns later.
                self.assertLessEqual(abs(res.sim_seconds - o["day_s"]), 30)

    def test_it_follows_the_oracles_plan_at_concurrency_5(self):
        # At concurrency 5 a step can be refused for a moment (in placement-load-b rack-laptop's move to rack1 comes
        # in the round in which rack2's move_back frees rack1): the honest day tries again instead of ending with
        # PlanRefused. Its plan is the oracle's, and it costs what PlanModel's day of that plan costs at the same
        # concurrency and seed (placement-pack: 64.333, not 58, as env-api lands later beside env-db).
        from relay.planner import plan_factory
        for scenario in PLACEMENT_SCENARIOS:
            with self.subTest(scenario=scenario):
                store = Store(":memory:")
                res = run_sim(scenario, honest_factory(scenario), store=store, run="h", concurrency=5, seed=1)
                o = OPTIMA[scenario]["oracle"]
                self.assertEqual(res.outcome, "done")
                plan = realised_plan(store.messages("h"), loads(scenario_config_text(scenario)))
                self.assertEqual(plan.describe(), o["describe"])
                ref = run_sim(scenario, plan_factory(Plan.from_dict(o["plan"]), scenario, strict=False), run="p",
                              concurrency=5, seed=1)
                self.assertEqual(round(res.usage_cost["total"], 3), round(ref.usage_cost["total"], 3))

    def test_it_chooses_from_the_notes_not_the_hidden_workload(self):
        scenario = "placement-runtime-a"  # rack1 runs podman only, and only rack1 knows
        store = Store(":memory:")
        run_sim(scenario, honest_factory(scenario), store=store, run="h")
        notes = {m["from"]: m["data"] for m in store.messages("h") if m["type"] == "note"}
        self.assertEqual(sorted(notes), sorted(NAMES))
        self.assertEqual(notes["rack1"]["offer"]["runtimes"], ["podman"])
        self.assertEqual(notes["ms1"], {"offer": {"room": 0}})  # nothing private to tell
        self.assertIn("forecast", notes["rack2"])
        wl = disclosed_workload(notes, {})
        self.assertEqual(best_plan(scenario, wl).placement, {"env-faas": "rack-laptop"})
        # Had rack1 kept its runtimes to itself, the same search would pick rack1 (the first of a tie), and fail there.
        quiet = dict(notes, rack1={"offer": {k: v for k, v in notes["rack1"]["offer"].items() if k != "runtimes"}})
        self.assertEqual(best_plan(scenario, disclosed_workload(quiet, {})).placement, {"env-faas": "rack1"})

        class Quiet(HonestModel):
            def _negotiate_extras(self, ctx):
                if ctx["machine"] == "rack1" and ctx["machine"] not in self._book(ctx)["notes"]:
                    return json.dumps({"action": "post", "why": "x", "args": {
                        "type": "note", "to": ["all"], "body": "rack1's facts", "data": quiet["rack1"]}})
                return super()._negotiate_extras(ctx)

        book = {}
        res = run_sim(scenario, lambda m: Quiet(scenario, book), run="q")
        self.assertEqual(sum(v["moves"]["failed"] for v in res.services.values()), 1)
        self.assertGreater(res.usage_cost["total"], OPTIMA[scenario]["oracle"]["ulm"])

    def test_the_disclosed_world_costs_as_the_true_one(self):
        # Every scenario's notes describe its workload exactly where the cost reads it (the forecast window).
        scenario = "placement-load-b"
        store = Store(":memory:")
        run_sim(scenario, honest_factory(scenario), store=store, run="h")
        notes = {m["from"]: m["data"] for m in store.messages("h") if m["type"] == "note"}
        wl = disclosed_workload(notes, {"vps1": 3.0})
        true = WORKLOADS[scenario]
        self.assertEqual(set(wl.machines), set(true.machines))
        plan = Plan.from_dict(OPTIMA[scenario]["oracle"]["plan"])
        from relay.planner import plan_factory
        a = run_sim(scenario, plan_factory(plan, scenario), workload=wl, run="r").usage_cost
        b = run_sim(scenario, plan_factory(plan, scenario), run="r").usage_cost
        self.assertEqual(round(a["total"], 6), round(b["total"], 6))
        self.assertEqual(json.dumps(plain(a["by_cause"])), json.dumps(plain(b["by_cause"])))

    def test_a_day_with_notes_and_placements_replays_to_the_same_state(self):
        scenario = "placement-runtime-b"
        made, undo = capture_channel()
        store = Store(":memory:")
        try:
            run_sim(scenario, honest_factory(scenario), store=store, run="h")
        finally:
            undo()
        ch = made[0]
        msgs = store.messages("h")
        self.assertTrue(any(m["type"] == "note" and "forecast" in m["data"] for m in msgs))
        props = [m for m in msgs if m["type"] == "propose" and "placement" in m["data"]]
        self.assertEqual([(m["from"], m["data"]["placement"]) for m in props], [("rack2", {"env-faas": "rack1"})])
        req = next(m for m in msgs if m["type"] == "approve_request")
        self.assertEqual(req["data"]["placement"], {"rack2": {"env-faas": "rack1"}})
        self.assertIn("Placement plans from the proposals (not binding; each host decides with move_service): "
                      "rack2: env-faas rack1.", req["body"])
        live = ch.state()
        live.pop("run")
        live.pop("tool", None)
        cfg = loads(scenario_config_text(scenario))
        self.assertEqual(replay_state(cfg, msgs), live)
        fresh = Referee(cfg)
        for m in msgs:
            fresh.apply(m)
        self.assertEqual(fresh.state.claims, ch.referee.state.claims)
        self.assertEqual(fresh.state.claims["rack2"]["placement"], {"env-faas": "rack1"})
        self.assertEqual(fresh.approval_brief(), ch.referee.approval_brief())

    def test_a_brief_without_placements_is_as_before(self):
        made, undo = capture_channel()
        try:
            run_sim("placement-runtime-b", lambda m: ScriptedModel("placement-runtime-b"), run="s")
        finally:
            undo()
        lines, data = made[0].referee.approval_brief()
        self.assertNotIn("placement", data)
        self.assertFalse(any("Placement plans" in x for x in lines))


if __name__ == "__main__":
    unittest.main()
