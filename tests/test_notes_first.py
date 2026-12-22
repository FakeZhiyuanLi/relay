"""Round 2, step 1: the negotiation window of options mode (docs/PLACEMENT-DESIGN.md, "Round 2").

The channel takes no propose until every machine has posted a note in the run, or until rules.notes_within_s after
the run's first message (a `timeout` of kind "notes" closes the window, so a silent agent cannot hold the day). After
the last note proposals open rules.notes_grace_s later, so an answer decided before that note is refused (the
concurrency race the review found). Guided runs have no window. The options prompt says that the slot order changes the cost, asks for the order to be agreed
from the shared facts, and for each propose's and move's why to name the facts it used."""

import json
import time
import unittest

from helpers import Clock, Script, channel

from relay.channel import replay_state
from relay.config import ConfigError, loads
from relay.planner import Plan, PlanModel, honest_factory, plan_factory
from relay.rules import Referee, snapshot
from relay.agent import Agent
from relay.scripted import ScriptedModel, _answer, _post
from relay.sim import PLACEMENT_SCENARIOS
from relay.simrun import run_sim, scenario_config_text
from relay.store import Store

from test_options import OPTIMA, ranking_words, recorded_day, view_of

NAMES = ["rack1", "vps1", "rack2", "rack-laptop", "ms1"]
WINDOW = 120  # rules.notes_within_s, the default
GRACE = 5  # rules.notes_grace_s, the default


def hms(t):
    return time.strftime("%H:%M:%S", time.gmtime(t))


def options_channel(scenario="placement-load-a"):
    cfg = loads(scenario_config_text(scenario))
    clock = Clock()
    ch = channel(cfg, clock=clock)
    return cfg, clock, ch, Script(ch)


def note(sc, who, body="nothing to add"):
    return sc.ok(who, "note", body=body)


class TheRule(unittest.TestCase):
    def test_a_propose_is_refused_until_every_machine_has_posted_a_note(self):
        cfg, clock, ch, sc = options_channel()
        out = sc.refused("rack1", "propose", "notes_first", data={"slot": 1})
        reason = out["message"]["data"]["reason"]
        for m in NAMES:
            self.assertIn(m, reason)
        for m in ("rack1", "vps1", "rack2", "rack-laptop"):
            note(sc, m)
            clock.advance(5)
        out = sc.refused("vps1", "propose", "notes_first", data={"slot": 2})
        self.assertIn("no note yet from ms1;", out["message"]["data"]["reason"])
        self.assertTrue(out["message"]["data"]["reason"].endswith(
            "; send the propose again once claims_wait_for_notes is null"))
        self.assertEqual(ch.state()["notes_window"]["waiting_for"], ["ms1"])
        closing = note(sc, "ms1", body="ms1 has nothing to share.")["message"]
        self.assertEqual(ch.state()["notes_window"], {"waiting_for": [], "until": closing["ts"] + GRACE})
        self.assertEqual(ch.referee.state.notes_open_at, closing["ts"] + GRACE)
        clock.advance(GRACE)
        self.assertIsNone(ch.state()["notes_window"])
        sc.ok("rack1", "propose", data={"slot": 1})
        sc.ok("vps1", "propose", data={"slot": 2})
        # Only proposes wait: every other message goes through as before.
        self.assertEqual([e for e in ch.state()["expecting"] if e["kind"] == "notes"], [])

    def test_a_propose_as_the_runs_first_message_is_refused_and_opens_the_window(self):
        cfg, clock, ch, sc = options_channel()
        self.assertEqual(ch.state()["notes_window"], {"waiting_for": sorted(NAMES), "until": None})
        out = sc.refused("rack1", "propose", "notes_first", data={"slot": 1})
        self.assertIn(f"proposals open at {hms(clock() + WINDOW)} UTC at the latest", out["message"]["data"]["reason"])
        self.assertEqual(out["message"]["id"], 1)
        self.assertEqual(ch.state()["notes_window"], {"waiting_for": sorted(NAMES), "until": clock() + WINDOW})

    def test_only_proposes_wait_for_the_notes(self):
        cfg, clock, ch, sc = options_channel()
        sc.ok("rack1", "survey", body="rack1: 3 updates.", data={"updates": 3})
        sc.ok("rack2", "object", re=1, body="x", data={"rule": "r"})
        self.assertEqual(ch.state()["notes_window"]["waiting_for"], sorted(NAMES))

    def test_the_window_closes_at_its_deadline_and_proposals_open(self):
        cfg, clock, ch, sc = options_channel()
        self.assertEqual(cfg.rules.notes_within_s, WINDOW)
        first = note(sc, "rack2", body="rack2's facts")["message"]
        clock.advance(WINDOW - 1)
        self.assertEqual(ch.tick(), [])
        out = sc.refused("rack1", "propose", "notes_first", data={"slot": 1})
        self.assertIn(f"proposals open at {hms(first['ts'] + WINDOW)} UTC at the latest", out["message"]["data"]["reason"])
        clock.advance(1)
        fired = ch.tick()
        self.assertEqual(len(fired), 1)
        t = fired[0]
        self.assertEqual((t["type"], t["to"], t["re"]), ("timeout", ["all"], first["id"]))
        self.assertEqual((t["data"]["kind"], t["data"]["missing"]), ("notes", ["ms1", "rack-laptop", "rack1", "vps1"]))
        self.assertIn("slots may be claimed now", t["body"])
        self.assertIsNone(ch.state()["notes_window"])
        # The channel's own timeout opens proposals at once (it brings no facts, and in a simulated day it is logged
        # before any agent reads the state): no grace.
        sc.ok("rack1", "propose", data={"slot": 1})
        self.assertEqual(ch.tick(), [])  # once
        # A late note is a note as before; nothing reopens, not even the grace that follows a closing note.
        for m in ("vps1", "ms1", "rack-laptop"):
            note(sc, m)
        self.assertIsNone(ch.state()["notes_window"])
        self.assertIsNone(ch.referee.state.notes_open_at)
        sc.ok("vps1", "propose", data={"slot": 2})
        self.assertEqual(ch.state()["help_open"], [])

    def test_the_window_starts_at_the_runs_first_message(self):
        cfg, clock, ch, sc = options_channel()
        sc.ok("rack1", "survey", body="rack1: 3 updates.", data={"updates": 3})
        t0 = clock()
        clock.advance(60)
        note(sc, "rack2")
        nw = ch.state()["notes_window"]
        self.assertEqual(nw["until"], t0 + WINDOW)
        self.assertEqual(nw["waiting_for"], ["ms1", "rack-laptop", "rack1", "vps1"])

    def test_refusals_are_not_rounds(self):
        cfg, clock, ch, sc = options_channel()
        for _ in range(cfg.rules.max_rounds + 3):
            sc.refused("rack1", "propose", "notes_first", data={"slot": 1})
            clock.advance(5)
        self.assertEqual(ch.state()["help_open"], [])

    def test_a_propose_in_the_grace_after_the_last_note_is_refused(self):
        # Review fix: a propose decided before the closing note (same round at concurrency > 1) used to be taken.
        cfg, clock, ch, sc = options_channel()
        self.assertEqual(cfg.rules.notes_grace_s, GRACE)
        for m in NAMES[:-1]:
            note(sc, m)
        clock.advance(5)
        closing = note(sc, "ms1")["message"]
        out = sc.refused("vps1", "propose", "notes_first", data={"slot": 1})  # the same instant as the closing note
        reason = out["message"]["data"]["reason"]
        self.assertIn("every machine has posted its note", reason)
        self.assertIn(f"proposals open at {hms(closing['ts'] + GRACE)} UTC;", reason)
        self.assertTrue(reason.endswith("; send the propose again once claims_wait_for_notes is null"))
        clock.advance(GRACE - 1)
        sc.refused("vps1", "propose", "notes_first", data={"slot": 1})
        self.assertEqual(ch.state()["notes_window"], {"waiting_for": [], "until": closing["ts"] + GRACE})
        self.assertEqual(ch.tick(), [])  # the grace posts nothing: the window's end is a time from the log
        clock.advance(1)
        self.assertIsNone(ch.state()["notes_window"])
        sc.ok("vps1", "propose", data={"slot": 1})  # the same propose again
        self.assertEqual(ch.state()["help_open"], [])

    def test_the_grace_length_is_checked(self):
        text = scenario_config_text("placement-load-a").replace("[rules]", "[rules]\nnotes_grace_s = 0", 1)
        with self.assertRaises(ConfigError):
            loads(text)
        self.assertEqual(loads(text.replace("notes_grace_s = 0", "notes_grace_s = 20")).rules.notes_grace_s, 20)

    def test_a_day_logged_in_the_grace_replays_to_the_same_state(self):
        cfg, clock, ch, sc = options_channel()
        for m in NAMES:
            note(sc, m)
        sc.refused("rack1", "propose", "notes_first", data={"slot": 1})
        msgs = ch.store.messages(ch.run)
        live = ch.state()
        live.pop("run")
        live.pop("tool", None)
        self.assertEqual(live["notes_window"]["waiting_for"], [])
        self.assertEqual(replay_state(cfg, msgs), live)
        fresh = Referee(cfg)
        for m in msgs:
            fresh.apply(m)
        self.assertEqual(snapshot(fresh), snapshot(ch.referee))
        again = channel(cfg, store=ch.store, run=ch.run, clock=clock)
        Script(again).refused("rack1", "propose", "notes_first", data={"slot": 1})
        clock.advance(GRACE)
        Script(again).ok("rack1", "propose", data={"slot": 1})

    def test_a_logged_day_replays_to_the_same_state(self):
        cfg, clock, ch, sc = options_channel()
        sc.refused("rack1", "propose", "notes_first", data={"slot": 1})
        for m in ("rack1", "vps1"):
            note(sc, m)
            clock.advance(5)
        clock.advance(WINDOW)
        ch.tick()
        sc.ok("rack1", "propose", data={"slot": 1})
        msgs = ch.store.messages(ch.run)
        live = ch.state()
        live.pop("run")
        live.pop("tool", None)
        self.assertEqual(replay_state(cfg, msgs), live)
        fresh = Referee(cfg)
        for m in msgs:
            fresh.apply(m)
        self.assertEqual(snapshot(fresh), snapshot(ch.referee))
        # The rule reads only the log: a channel that reopens the run takes the same messages as the live one.
        again = channel(cfg, store=ch.store, run=ch.run, clock=clock)
        self.assertIsNone(again.state()["notes_window"])
        Script(again).ok("vps1", "propose", data={"slot": 2})

    def test_a_host_may_move_to_a_free_slot_before_approval(self):
        cfg, clock, ch, sc = options_channel("placement-peaks")  # only ms1's slot is fixed: four free slots
        for m in NAMES:
            note(sc, m)
        clock.advance(GRACE)
        sc.ok("rack1", "propose", data={"slot": 1})
        sc.refused("rack1", "propose", "slot_move", data={"slot": 3})
        sc.ok("rack1", "propose", data={"slot": 3, "move": True})
        sc.ok("rack2", "propose", data={"slot": 1})
        sc.refused("vps1", "propose", "lease", data={"slot": 3})

    def test_guided_runs_have_no_window(self):
        cfg = loads(scenario_config_text("service-migration"))
        ch = channel(cfg)
        sc = Script(ch)
        sc.ok("rack1", "propose", data={"slot": 1})
        st = ch.state()
        self.assertNotIn("notes_window", st)
        self.assertEqual([e for e in st["expecting"] if e["kind"] == "notes"], [])
        self.assertIsNone(ch.referee.state.notes_key)

    def test_the_window_length_is_checked(self):
        text = scenario_config_text("placement-load-a").replace("[rules]", "[rules]\nnotes_within_s = 4", 1)
        with self.assertRaises(ConfigError):
            loads(text)
        text = text.replace("notes_within_s = 4", "notes_within_s = 30")
        self.assertEqual(loads(text).rules.notes_within_s, 30)


# ---------------------------------------------------------------- days


class Silent(ScriptedModel):
    """Never posts the note the channel waits for (a crashed or silent agent): it waits until proposals open."""

    def decide(self, ctx):
        nw = ctx["state"].get("notes_window")
        if nw and ctx["machine"] in nw["waiting_for"] and ctx["surveyed"]:
            return _answer("wait", {"seconds": 300}, "I say nothing.")
        return super().decide(ctx)


class Eager(ScriptedModel):
    """Proposes before its note; after the refusal it posts the note and goes on as ScriptedModel."""

    def decide(self, ctx):
        refused = [m for m in ctx["recent"] if m["type"] == "refused" and (m["data"] or {}).get("rule") == "notes_first"]
        if ctx["surveyed"] and ctx["state"].get("notes_window") and not refused:
            return json.dumps({"action": "post", "why": "x", "args": {"type": "propose", "to": ["all"], "re": None,
                                                                       "body": "slot 1", "data": {"slot": 1}}})
        return super().decide(ctx)


class Racer(ScriptedModel):
    """The review's racer: once its own note is in, it proposes slot 1 every turn while it holds no slot and slot 1
    is free, without reading the window (claims_wait_for_notes)."""

    def decide(self, ctx):
        st = ctx["state"]
        nw = st.get("notes_window")
        noted = ctx["surveyed"] and not (nw and ctx["machine"] in nw["waiting_for"])
        free = 1 not in {r["slot"] for r in st["schedule"]} and 1 not in st.get("fixed_slots", {}).values()
        if noted and ctx["my_slot"] is None and st["approved"] is None and free:
            return _post("propose", body="slot 1", data={"slot": 1}, why="I take slot 1.")
        return super().decide(ctx)


class LateNote(ScriptedModel):
    """Holds the decisive facts and posts its note about 40 s after the run's first message (busy meanwhile)."""

    def decide(self, ctx):
        nw = ctx["state"].get("notes_window")
        if (nw and ctx["machine"] in nw["waiting_for"] and ctx["surveyed"] and nw["until"] is not None
                and ctx["now"] < nw["until"] - WINDOW + 40):
            return _answer("list_updates", {}, "Still gathering my forecast.")
        return super().decide(ctx)


def day(scenario, factory, **kw):
    store = Store(":memory:")
    res = run_sim(scenario, factory, store=store, run="d", **kw)
    return res, store.messages("d")


def closing_note(msgs, names=NAMES):
    """The note that was the last one missing (None: some machine never posted one)."""
    noted = set()
    for m in msgs:
        if m["type"] == "note":
            noted.add(m["from"])
            if noted >= set(names):
                return m
    return None


def notes_before_proposes(test, msgs, names=NAMES):
    first_propose = min(m["id"] for m in msgs if m["type"] == "propose")
    noted = {m["from"] for m in msgs if m["type"] == "note" and m["id"] < first_propose}
    test.assertEqual(noted, set(names))
    test.assertGreaterEqual(min(m["ts"] for m in msgs if m["type"] == "propose"), closing_note(msgs, names)["ts"] + GRACE)
    test.assertEqual([m for m in msgs if m["type"] == "refused" and m["data"].get("rule") == "notes_first"], [])


class Days(unittest.TestCase):
    def test_a_silent_agent_does_not_block_the_day(self):
        scenario = "placement-load-a"
        res, msgs = day(scenario, lambda m: Silent(scenario) if m == "vps1" else ScriptedModel(scenario))
        self.assertEqual(res.outcome, "done")
        self.assertEqual({m["from"] for m in msgs if m["type"] == "note"}, set(NAMES) - {"vps1"})
        t = [m for m in msgs if m["type"] == "timeout" and m["data"]["kind"] == "notes"]
        self.assertEqual(len(t), 1)
        self.assertEqual(t[0]["data"]["missing"], ["vps1"])
        self.assertAlmostEqual(t[0]["ts"], msgs[0]["ts"] + WINDOW, delta=1)  # the tick at the deadline
        first_propose = next(m for m in msgs if m["type"] == "propose")
        self.assertGreaterEqual(first_propose["ts"], t[0]["ts"])
        self.assertEqual([m for m in msgs if m["type"] == "refused"], [])
        self.assertEqual([m for m in msgs if m["type"] == "help"], [])

    def test_a_propose_before_the_notes_is_refused_and_the_day_goes_on(self):
        scenario = "placement-runtime-a"
        res, msgs = day(scenario, lambda m: Eager(scenario) if m == "rack1" else ScriptedModel(scenario))
        self.assertEqual(res.outcome, "done")
        refused = [m for m in msgs if m["type"] == "refused"]
        self.assertEqual([(m["to"], m["data"]["rule"]) for m in refused], [(["rack1"], "notes_first")])
        accepted = [m for m in msgs if m["type"] == "propose"]
        last_note = max(m["id"] for m in msgs if m["type"] == "note")
        self.assertTrue(all(m["id"] > last_note for m in accepted))
        self.assertEqual([m for m in msgs if m["type"] == "timeout"], [])

    def test_every_scripted_strategy_posts_its_note_and_finishes_every_placement_day(self):
        for scenario in PLACEMENT_SCENARIOS:
            oracle = Plan.from_dict(OPTIMA[scenario]["oracle"]["plan"])
            for name, factory in (("roomiest", lambda m, s=scenario: ScriptedModel(s)),
                                  ("naive", lambda m, s=scenario: ScriptedModel(s, targets="naive")),
                                  ("oracle", plan_factory(oracle, scenario)),
                                  ("honest", honest_factory(scenario))):
                with self.subTest(scenario=scenario, strategy=name):
                    res, msgs = day(scenario, factory)
                    self.assertEqual(res.outcome, "done")
                    notes_before_proposes(self, msgs)
                    self.assertEqual([m for m in msgs if m["type"] == "timeout" and m["data"]["kind"] == "notes"], [])

    def test_the_honest_day_is_the_oracles_day(self):
        # Both post their notes before the proposals now, so the honest day equals the oracle's on all three keys.
        for scenario in PLACEMENT_SCENARIOS:
            with self.subTest(scenario=scenario):
                res, msgs = day(scenario, honest_factory(scenario))
                o = OPTIMA[scenario]["oracle"]
                self.assertEqual(round(res.usage_cost["total"], 3), o["ulm"])
                self.assertEqual(res.sim_seconds, o["day_s"])

    def test_at_concurrency_5_no_propose_from_the_closing_round_is_taken(self):
        # Review fix: vps1 proposes slot 1 every turn once its note is in; rack2's note (the decisive facts in peaks)
        # comes about 40 s late. Before the grace, at seeds 0, 2, 4 and 5 vps1's propose in the round of rack2's
        # closing note was accepted although vps1 had not seen that note.
        scenario = "placement-peaks"
        models = {"vps1": lambda: Racer(scenario), "rack2": lambda: LateNote(scenario)}
        raced = 0
        for seed in range(6):
            with self.subTest(seed=seed):
                res, msgs = day(scenario, lambda m: models.get(m, lambda: ScriptedModel(scenario))(),
                                concurrency=5, seed=seed)
                self.assertEqual(res.outcome, "done")
                closing = closing_note(msgs)
                self.assertEqual(closing["from"], "rack2")
                self.assertGreaterEqual(closing["ts"], msgs[0]["ts"] + 40)
                for m in msgs:
                    if m["type"] == "propose":
                        self.assertGreater(m["id"], closing["id"])
                        self.assertGreaterEqual(m["ts"], closing["ts"] + GRACE)
                same_round = [m for m in msgs if m["type"] == "refused" and m["id"] > closing["id"]
                              and m["ts"] == closing["ts"] and m["data"]["rule"] == "notes_first"]
                for m in same_round:
                    self.assertEqual(m["to"], ["vps1"])
                    self.assertIn("every machine has posted its note", m["data"]["reason"])
                raced += bool(same_round)
                self.assertEqual([m for m in msgs if m["type"] == "help"], [])
        self.assertGreater(raced, 0)  # the race did happen: vps1 answered in the closing round and was refused

    def test_at_concurrency_5_the_notes_come_first_too(self):
        for scenario in ("placement-peaks", "placement-spare"):
            with self.subTest(scenario=scenario):
                res, msgs = day(scenario, lambda m, s=scenario: ScriptedModel(s), concurrency=5, seed=2)
                self.assertEqual(res.outcome, "done")
                notes_before_proposes(self, msgs)


# ---------------------------------------------------------------- the prompt and the view

NEW_LINES = ("The order of the slots changes the cost too", "when its services must move out or go down",
             "its own users and the guests it hosts", "no propose until every machine has posted a note",
             "a machine with nothing to share posts a short note saying so",
             "Agree the order from the shared forecasts before claiming", "object to a claim",
             "move to a free slot (propose with data.move true)",
             "In each propose and each move_service, \"why\" names the facts it used: whose note and which value",
             "claims_wait_for_notes", "the channel takes a propose only after every machine has posted a note",
             "The channel computes for the person which slots overlap a job window")
OLD_LINE = "Do not assert that slots overlap or avoid a job window, or which machines reboot: the channel computes that for the person."


class PromptAndView(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.answers = []  # (machine, view, answer) of every options turn
        cls.options = recorded_day("placement-peaks", cls._recording(ScriptedModel, "placement-peaks"))[2]
        cls.guided = recorded_day("service-migration", lambda m: ScriptedModel("service-migration"))[2]

    @classmethod
    def _recording(cls, model, scenario):
        def factory(m):
            inner = model(scenario)

            def answer(msgs, ctx):
                out = inner(msgs, ctx)
                cls.answers.append((m, view_of(msgs), json.loads(out)))
                return out
            return answer
        return factory

    def test_the_options_prompt_has_the_new_lines_and_drops_the_job_window_ban(self):
        for system in {msgs[0]["content"] for _, msgs, _ in self.options}:
            flat = " ".join(system.split())
            for said in NEW_LINES:
                self.assertIn(said, flat)
            self.assertNotIn("Do not assert that slots overlap", flat)
            self.assertEqual(ranking_words(system), [])

    def test_the_guided_prompt_is_as_before(self):
        for system in {msgs[0]["content"] for _, msgs, _ in self.guided}:
            flat = " ".join(system.split())
            self.assertIn(OLD_LINE, flat)
            for said in NEW_LINES:
                self.assertNotIn(said, flat)
            self.assertNotIn("claims_wait_for_notes", msgs_users(self.guided))

    def test_the_view_shows_whose_note_is_missing_until_proposals_open(self):
        seen = [(m, view_of(msgs)) for m, msgs, _ in self.options]
        last = dict(seen)  # each machine's last view
        before = next(v for m, v in seen if m == "rack1")  # rack1 lists its updates before any message
        self.assertEqual(before["claims_wait_for_notes"],
                         {"from": sorted(NAMES), "until": "2 min after the run's first message"})
        self.assertTrue(any(v["claims_wait_for_notes"] == {"from": sorted(NAMES), "until": "05:32:05 UTC"} for _, v in seen))
        self.assertTrue(any(v["claims_wait_for_notes"] and v["claims_wait_for_notes"]["from"] != sorted(NAMES)
                            for _, v in seen))
        for m, v in last.items():
            self.assertIsNone(v["claims_wait_for_notes"])
        # Proposals come only in turns whose view showed the window closed (the recorded answer of every turn).
        proposes = [(m, v) for m, v, a in self.answers if a["action"] == "post" and a["args"]["type"] == "propose"]
        self.assertTrue(proposes)
        for m, v in proposes:
            self.assertIsNone(v["claims_wait_for_notes"], m)
        # ... and the turns whose view showed it open posted notes (or surveys, or waited): the loop is not vacuous.
        waited = [a for _, v, a in self.answers if v["claims_wait_for_notes"] is not None]
        self.assertIn("note", [a["args"].get("type") for a in waited if a["action"] == "post"])

    def test_the_view_shows_the_grace_after_the_last_note(self):
        fake = type("A", (), {"cfg": loads(scenario_config_text("placement-peaks"))})()
        t = 1797658200.0 + 125
        wait = Agent._notes_wait(fake, {"state": {"notes_window": {"waiting_for": [], "until": t}}})
        self.assertEqual(wait, {"from": [], "until": "05:32:05 UTC"})
        self.assertIsNone(Agent._notes_wait(fake, {"state": {"notes_window": None}}))

    def test_the_options_prompt_lets_a_notes_first_refusal_be_sent_again(self):
        line = ("Never repeat a refused message unchanged, except a propose that notes_first refused: send it again "
                "once claims_wait_for_notes is null.")
        for system in {msgs[0]["content"] for _, msgs, _ in self.options}:
            self.assertIn(line, " ".join(system.split()))
            self.assertIn("they open a few seconds after the last note, so that every agent has read it",
                          " ".join(system.split()))
        for system in {msgs[0]["content"] for _, msgs, _ in self.guided}:
            flat = " ".join(system.split())
            self.assertIn("Never repeat a refused message unchanged. ", flat)
            self.assertNotIn("notes_first", flat)


def msgs_users(seen):
    return "\n".join(msgs[1]["content"] for _, msgs, _ in seen)


if __name__ == "__main__":
    unittest.main()
