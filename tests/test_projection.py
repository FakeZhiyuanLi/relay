"""Round 2, step 2: realistic slot projections and fair move deadlines in options mode (docs/PLACEMENT-DESIGN.md,
"Round 2").

Options mode projects each slot with its machine's own patch_minutes (the placement configs set what each slot takes
in that scenario), not with the 30-minute job guard; the guard still decides every job hold, and the schedule rows,
the state and the agent's view show where a job window holds a slot and until when. A move's deadline counts the
copies queued before it on the taker, and restarts when the taker reports the copy before it. Guided mode keeps the
old projection, rows, deadlines and texts."""

import copy
import json
import statistics
import time
import unittest

from helpers import Clock, Script, channel

from relay.agent import rotated
from relay.config import loads
from relay.planner import Plan, plan_factory
from relay.rules import Referee, job_hold
from relay.scripted import ScriptedModel
from relay.sim import PLACEMENT_SCENARIOS, rotation_key
from relay.simrun import SIM_START, run_sim, scenario_config_text
from relay.store import Store

from test_options import OPTIMA, ranking_words, recorded_day, view_of

NAMES = ["rack1", "vps1", "rack2", "rack-laptop", "ms1"]
GRACE = 5
# The projection's stated error on the scripted days (oracle, naive and roomiest; at approval, per slot): the mean over
# a scenario's slots at most MEAN_ERROR_MIN minutes, every slot within MAX_ERROR_MIN (measured: means 0.1 to 4.4, the
# worst slot 12.2 minutes, pack's naive day, whose env-db copy to vps1 takes 18 minutes and times out).
MEAN_ERROR_MIN = 5.0
MAX_ERROR_MIN = 13.0
# The old projection (30-minute floor, the guide's patch_minutes) on the same days: every scenario's mean was 16 to 50.
OLD_PATCH = {"rack1": 15, "vps1": 10, "rack2": 20, "rack-laptop": 20, "ms1": 15}


def hm(t):
    return time.strftime("%H:%M", time.gmtime(t))


def options_channel(scenario="placement-spare", guided=False):
    cfg = loads(scenario_config_text(scenario))
    if guided:
        cfg.rules.service_guidance = "guided"
    clock = Clock(SIM_START)
    ch = channel(cfg, clock=clock)
    return cfg, clock, ch, Script(ch)


def to_approval(ch, sc, clock, order, guided=False):
    """Every machine's note (options mode), the claims in `order`, the agrees and the person's approval."""
    if not guided:
        for m in NAMES:
            sc.ok(m, "note", body=f"{m} has nothing to add.")
        clock.advance(GRACE)
    for i, m in enumerate(order, start=1):
        sc.ok(m, "propose", data={"slot": i})
    v = ch.state()["version"]
    for m in order:
        sc.ok(m, "agree", data={"version": v})
    clock.advance(30)
    return sc.approve(v)["message"]


def old_rule(cfg):
    """The configuration as the old projection read it: guided (the 30-minute floor) and the guide's patch_minutes."""
    c = copy.deepcopy(cfg)
    c.rules.service_guidance = "guided"
    for m in c.machines:
        m.patch_minutes = OLD_PATCH[m.name]
    return c


def errors(scenario, factory, cfg_of=lambda c: c):
    """Per slot of a scripted day, the projection at approval against the day: |opens - opened|, |start - may start|
    (opened, or the end of the job hold the referee applied there) and |end - checked|, in minutes; then the job hold
    projected (its end, or None) and the one the referee applied where the slot really opened."""
    store = Store(":memory:")
    run_sim(scenario, factory, store=store, run="p")
    cfg = loads(scenario_config_text(scenario))
    ref, live = Referee(cfg_of(cfg)), Referee(cfg)
    detail = None
    for m in store.messages("p"):
        ref.apply(m)
        live.apply(m)
        if m["type"] == "approved" and detail is None:
            detail, approved = ref.projection_detail(), m["ts"]
    s, out, prev = live.state, [], approved
    for _, mach in sorted(s.leases.items()):
        hold = job_hold(cfg, mach, live.expected_minutes(mach), prev)
        may = max(prev, hold[2]) if hold else prev
        d = detail[mach]
        out.append((mach, abs(d["opens"] - prev) / 60, abs(d["start"] - may) / 60, abs(d["end"] - s.done_ts[mach]) / 60,
                    d["hold"][2] if d["hold"] else None, hold[2] if hold else None))
        prev = s.done_ts[mach]
    return out


def after_going_down(scenario, factory):
    """Per going_down of a scripted day: the machine, its going_down time, and the projection just before and just
    after it (projection_detail), with the day's checks (done_ts) at the end."""
    store = Store(":memory:")
    run_sim(scenario, factory, store=store, run="p")
    ref = Referee(loads(scenario_config_text(scenario)))
    out = []
    for m in store.messages("p"):
        before = ref.projection_detail() if m["type"] == "going_down" else None
        ref.apply(m)
        if before is not None:
            out.append((m["from"], m["ts"], before, ref.projection_detail()))
    return out, dict(ref.state.done_ts)


class Projection(unittest.TestCase):
    def test_options_mode_projects_each_slot_with_its_machines_minutes(self):
        cfg, clock, ch, sc = options_channel()
        approved = to_approval(ch, sc, clock, ["rack1", "vps1", "rack2", "rack-laptop", "ms1"])
        t0 = approved["ts"]
        rows = {r["machine"]: r for r in ch.state()["schedule"]}
        self.assertEqual({m: rows[m]["projected_minutes"] for m in NAMES},
                         {m: cfg.machine(m).patch_minutes for m in NAMES})
        self.assertEqual((rows["rack1"]["projected_start"], rows["rack1"]["projected_end"]), (hm(t0), hm(t0 + 11 * 60)))
        self.assertIsNone(rows["rack1"]["job_hold"])
        # vps1 opens 11 minutes after the approval (05:41), after backup-pull's cut (05:40: a 30-minute guard slot plus
        # 5 minutes reaches 06:15), so it waits until the window plus its margin ends: 06:24 + 5 min.
        self.assertEqual(rows["vps1"]["job_hold"], {"job": "backup-pull", "opens": hm(t0 + 11 * 60), "until": "06:29"})
        self.assertEqual((rows["vps1"]["projected_start"], rows["vps1"]["projected_end"]), ("06:29", "06:36"))
        self.assertEqual(rows["rack2"]["projected_start"], "06:36")
        self.assertEqual(rows["ms1"]["projected_end"], "08:02")  # 06:36 + 27 + 30 + 29 minutes
        # The referee's own job guard is unchanged: expected_minutes keeps its 30-minute floor.
        self.assertEqual(ch.state()["expected_minutes"]["vps1"], 30)

    def test_a_slot_that_opens_before_the_cut_is_not_held(self):
        cfg, clock, ch, sc = options_channel()
        approved = to_approval(ch, sc, clock, ["vps1", "rack1", "rack2", "rack-laptop", "ms1"])
        rows = {r["machine"]: r for r in ch.state()["schedule"]}
        self.assertIsNone(rows["vps1"]["job_hold"])
        self.assertIsNone(rows["rack1"]["job_hold"])  # rack1 runs backup-pull: it opens at 05:38, before 05:40
        self.assertEqual(rows["rack1"]["projected_start"], hm(approved["ts"] + 7 * 60))

    def test_guided_mode_keeps_the_old_projection_and_rows(self):
        cfg, clock, ch, sc = options_channel(guided=True)
        approved = to_approval(ch, sc, clock, ["vps1", "rack1", "rack2", "rack-laptop", "ms1"], guided=True)
        st = ch.state()
        rows = {r["machine"]: r for r in st["schedule"]}
        self.assertEqual(set(rows["vps1"]), {"slot", "machine", "start", "minutes", "projected_start", "projected_end",
                                             "pinned_start"})
        # Every slot is projected at its expected minutes (the 30-minute guard): rack1 opens at 06:00, so it waits.
        self.assertEqual(rows["vps1"]["projected_end"], hm(approved["ts"] + 30 * 60))
        self.assertEqual(rows["rack1"]["projected_start"], "06:29")
        for k in ("slot_minutes", "job_guards", "notes_window"):
            self.assertNotIn(k, st)

    def test_the_state_shows_every_machines_minutes_and_job_guards(self):
        cfg, clock, ch, sc = options_channel()
        self.assertEqual(ch.state()["job_guards"], {})  # before the run's first message
        sc.ok("rack1", "note", body="rack1 has nothing to add.")
        st = ch.state()
        self.assertEqual(st["slot_minutes"], {m: cfg.machine(m).patch_minutes for m in NAMES})
        guard = [{"job": "backup-pull", "window": "06:15-06:24 UTC", "held_if_opens_after": "05:40 UTC",
                  "waits_until": "06:29 UTC"}]
        self.assertEqual(st["job_guards"], {"rack1": guard, "vps1": guard})
        # The guard is the referee's rule: a slot that opens a second after the cut is held, one at the cut is not.
        cut = SIM_START + 10 * 60
        self.assertIsNone(job_hold(cfg, "vps1", 30, cut))
        self.assertEqual(job_hold(cfg, "vps1", 30, cut + 1)[2], SIM_START + 59 * 60)
        # From the run's first message, not the clock: the state does not change when time passes.
        clock.advance(3 * 3600)
        self.assertEqual(ch.state()["job_guards"], {"rack1": guard, "vps1": guard})

    def test_a_slot_that_goes_down_keeps_its_end_from_its_opening(self):
        # Review fix: patch_minutes runs from the slot's opening (moves out included), so a going_down inside the
        # slot does not move its end, nor the later slots; a going_down later than that ends a minute after it.
        cfg, clock, ch, sc = options_channel()
        t0 = to_approval(ch, sc, clock, ["vps1", "rack1", "rack2", "rack-laptop", "ms1"])["ts"]
        before = {r["machine"]: (r["projected_start"], r["projected_end"]) for r in ch.state()["schedule"]}
        clock.t = t0 + 3 * 60
        sc.ok("vps1", "going_down")
        rows = {r["machine"]: r for r in ch.state()["schedule"]}
        self.assertEqual((rows["vps1"]["projected_start"], rows["vps1"]["projected_end"]), (hm(t0 + 180), hm(t0 + 7 * 60)))
        self.assertEqual({m: (r["projected_start"], r["projected_end"]) for m, r in rows.items() if m != "vps1"},
                         {m: v for m, v in before.items() if m != "vps1"})
        clock.t = t0 + 30 * 60
        self.assertEqual(ch.referee.projection_detail()["vps1"]["end"], t0 + 7 * 60)  # no clock in the projection
        cfg, clock, ch, sc = options_channel()
        t0 = to_approval(ch, sc, clock, ["vps1", "rack1", "rack2", "rack-laptop", "ms1"])["ts"]
        clock.t = t0 + 9 * 60
        sc.ok("vps1", "going_down")
        self.assertEqual(ch.referee.projection_detail()["vps1"]["end"], t0 + 10 * 60)

    def test_a_rolled_back_slot_and_guided_mode_end_their_minutes_after_the_going_down(self):
        cfg, clock, ch, sc = options_channel()
        t0 = to_approval(ch, sc, clock, ["vps1", "rack1", "rack2", "rack-laptop", "ms1"])["ts"]
        sc.ok("vps1", "going_down")
        clock.t = t0 + 4 * 60
        sc.ok("vps1", "rollback")
        self.assertEqual(ch.referee.projection_detail()["vps1"]["end"], t0 + 4 * 60 + 7 * 60)
        cfg, clock, ch, sc = options_channel(guided=True)
        t0 = to_approval(ch, sc, clock, ["vps1", "rack1", "rack2", "rack-laptop", "ms1"], guided=True)["ts"]
        clock.t = t0 + 3 * 60
        sc.ok("vps1", "going_down")
        self.assertEqual(ch.state()["schedule"][0]["projected_end"], hm(t0 + 3 * 60 + 30 * 60))

    def test_an_owners_estimate_still_wins(self):
        cfg, clock, ch, sc = options_channel()
        to_approval(ch, sc, clock, ["vps1", "rack1", "rack2", "rack-laptop", "ms1"])
        sc.ok("rack2", "note", body="rack2's slot takes 40 minutes.", data={"minutes": 40})
        rows = {r["machine"]: r for r in ch.state()["schedule"]}
        self.assertEqual(rows["rack2"]["projected_minutes"], 40)

    def test_the_brief_gives_the_projected_and_the_guard_minutes(self):
        cfg, clock, ch, sc = options_channel()
        to_approval(ch, sc, clock, ["vps1", "rack1", "rack2", "rack-laptop", "ms1"])
        lines, data = ch.referee.approval_brief()
        self.assertIn("7 min projected, 30 min for job windows (job guard)", lines[0])
        self.assertIn("29 min projected, 30 min for job windows (job guard)", lines[4])
        self.assertEqual(data["machines"]["ms1"]["projected_minutes"], 29)
        cfg, clock, ch, sc = options_channel(guided=True)
        to_approval(ch, sc, clock, ["vps1", "rack1", "rack2", "rack-laptop", "ms1"], guided=True)
        lines, data = ch.referee.approval_brief()
        self.assertIn(": 05:30-06:00 UTC, 30 min (job guard); opens", lines[0])
        self.assertNotIn("projected_minutes", data["machines"]["ms1"])

    def test_the_placement_configs_carry_each_scenarios_slot_minutes(self):
        for scenario in PLACEMENT_SCENARIOS:
            text = scenario_config_text(scenario)
            self.assertIn("# patch_minutes: what each machine's slot takes in this scenario", text)
            cfg = loads(text)
            self.assertEqual((cfg.machine("rack1").patch_minutes, cfg.machine("vps1").patch_minutes), (11, 7))
        self.assertNotIn("what each machine's slot takes", scenario_config_text("service-migration"))


class AgreesWithTheDay(unittest.TestCase):
    """The projection at approval against the scripted days of all seven scenarios."""

    @classmethod
    def setUpClass(cls):
        cls.rows = {}
        for scenario in PLACEMENT_SCENARIOS:
            days = [plan_factory(Plan.from_dict(OPTIMA[scenario]["oracle"]["plan"]), scenario),
                    lambda m, s=scenario: ScriptedModel(s, targets="naive"), lambda m, s=scenario: ScriptedModel(s)]
            cls.rows[scenario] = [(f, errors(scenario, f), errors(scenario, f, old_rule)) for f in days]

    def test_the_projection_matches_the_simulated_slots_within_the_stated_error(self):
        for scenario, days in self.rows.items():
            with self.subTest(scenario=scenario):
                new = [e for _, rows, _ in days for r in rows for e in r[1:4]]
                old = [e for _, _, rows in days for r in rows for e in r[1:4]]
                self.assertLessEqual(statistics.mean(new), MEAN_ERROR_MIN)
                self.assertLessEqual(max(new), MAX_ERROR_MIN)
                self.assertGreater(statistics.mean(old), 3 * MEAN_ERROR_MIN)  # the 30-minute floor was far off

    def test_every_job_hold_the_day_met_was_projected(self):
        # Where the referee held a slot for backup-pull, the projection held it too, until the same time; where only
        # the projection held it, the slot really opened within a minute of the hold's end (so it went down when
        # projected). The old projection got both wrong in spare's oracle day (rack1 held at 06:00; it opened 05:37).
        held = 0
        for scenario, days in self.rows.items():
            with self.subTest(scenario=scenario):
                for _, rows, old in days:
                    for mach, d_open, d_start, d_end, projected, actual in rows:
                        if actual is not None:
                            held += 1
                            self.assertEqual(projected, actual, (scenario, mach))
                        elif projected is not None:
                            self.assertLessEqual(d_start, 1.0, (scenario, mach))
        self.assertGreater(held, 0)
        spare = self.rows["placement-spare"][0]
        self.assertEqual([(r[0], r[4] is not None) for r in spare[1]][:2], [("vps1", False), ("rack1", False)])
        self.assertEqual([(r[0], r[4] is not None) for r in spare[2]][:2], [("vps1", False), ("rack1", True)])


class AgreesDuringTheDay(unittest.TestCase):
    """Review fix: the projection after each going_down, not only at approval, against the scripted days."""

    @classmethod
    def setUpClass(cls):
        cls.days = {}
        for scenario in PLACEMENT_SCENARIOS:
            fs = [plan_factory(Plan.from_dict(OPTIMA[scenario]["oracle"]["plan"]), scenario),
                  lambda m, s=scenario: ScriptedModel(s, targets="naive"), lambda m, s=scenario: ScriptedModel(s)]
            cls.days[scenario] = [after_going_down(scenario, f) for f in fs]

    def test_a_going_down_moves_no_projected_end_it_does_not_delay(self):
        # Before the fix a host's end, and every later slot's, jumped by its moves out at its going_down (spare's
        # rack-laptop -2.9 -> +12.8 minutes against its check). Now a going_down before its projected end less a
        # minute changes no slot's projection; a later one moves its own end to a minute after it.
        for scenario, days in self.days.items():
            with self.subTest(scenario=scenario):
                for downs, done in days:
                    for mach, ts, before, after in downs:
                        if ts + 60 <= before[mach]["end"]:
                            self.assertEqual({m: d["end"] for m, d in after.items()},
                                             {m: d["end"] for m, d in before.items()}, (scenario, mach))
                        else:
                            self.assertEqual(after[mach]["end"], ts + 60, (scenario, mach))

    def test_after_each_going_down_the_projection_matches_the_checks_within_the_stated_error(self):
        for scenario, days in self.days.items():
            with self.subTest(scenario=scenario):
                errs = [abs(after[m]["end"] - done[m]) / 60 for downs, done in days for mach, ts, before, after in downs
                        for m in after if after[m]["end"] is not None and m in done and done[m] >= ts]
                self.assertLessEqual(statistics.mean(errs), MEAN_ERROR_MIN)
                self.assertLessEqual(max(errs), MAX_ERROR_MIN)


class MoveDeadline(unittest.TestCase):
    def setUp(self):
        self.cfg, self.clock, self.ch, self.sc = options_channel("placement-peaks")
        to_approval(self.ch, self.sc, self.clock, ["rack2", "rack-laptop", "rack1", "vps1", "ms1"])

    def moved(self, who, service, at):
        """`who` reports the copy of `service` and its checker passes it."""
        self.clock.t = at
        out = self.sc.ok(who, "service_moved", data={"service": service})
        req = next(d for d in out["derived"] if d["type"] == "check_request")
        self.sc.ok(req["to"][0], "check_result", re=req["id"],
                   data={"machine": req["data"]["machine"], "service": service, "pass": True,
                         "evidence": {"http": 200}})

    def due(self, service):
        return self.ch.state()["services"][service]["move"]

    def test_a_move_counts_the_copies_queued_on_its_taker(self):
        sc, clock = self.sc, self.clock
        sc.ok("rack2", "move_service", data={"service": "env-ci", "to": "rack-laptop"})
        mv = self.due("env-ci")
        self.assertEqual((mv["due"], mv["queued_after"]), (time.strftime("%H:%M:%S UTC", time.gmtime(clock() + 900)), []))
        self.moved("rack-laptop", "env-ci", clock() + 480)
        sc.patch("rack2")
        # rack2 takes env-ci home (an 8-minute copy on rack2) and rack-laptop, whose slot is open, sends env-web to
        # rack2 a minute later: rack2 copies it after env-ci.
        t_back = clock()
        sc.ok("rack2", "move_back", data={"service": "env-ci"})
        clock.advance(60)
        t_web = clock()
        sc.ok("rack-laptop", "move_service", data={"service": "env-web", "to": "rack2"})
        web = self.due("env-web")
        self.assertEqual(web["queued_after"], ["env-ci"])
        self.assertEqual(web["due"], time.strftime("%H:%M:%S UTC", time.gmtime(t_web + 900 + 8 * 60)))
        exp = {e["for"]: e["deadline"] for e in self.ch.state()["expecting"] if e["kind"] == "move"}
        self.assertEqual(sorted(exp.values()), [t_back + 900, t_web + 900 + 480])
        # rack2 reports env-ci at 10 minutes (slower than its 8): env-web gets 15 minutes from then.
        self.moved("rack2", "env-ci", t_back + 600)
        web = self.due("env-web")
        self.assertEqual((web["due"], web["queued_after"]),
                         (time.strftime("%H:%M:%S UTC", time.gmtime(t_back + 600 + 900)), []))
        # env-web's copy takes its 8 minutes after env-ci's: 18 minutes after the ask, no timeout on the way.
        clock.t = t_back + 600 + 480
        self.assertEqual([d for d in self.ch.tick() if d["type"] == "timeout"], [])
        self.moved("rack2", "env-web", clock())
        self.assertEqual(self.ch.state()["help_open"], [])

    def test_guided_mode_keeps_the_fixed_deadline(self):
        cfg, clock, ch, sc = options_channel("placement-peaks", guided=True)
        to_approval(ch, sc, clock, ["rack2", "rack-laptop", "rack1", "vps1", "ms1"], guided=True)
        sc.ok("rack2", "move_service", data={"service": "env-ci", "to": "rack-laptop"})
        out = sc.ok("rack-laptop", "service_moved", data={"service": "env-ci"})
        req = next(d for d in out["derived"] if d["type"] == "check_request")
        sc.ok(req["to"][0], "check_result", re=req["id"],
              data={"machine": "rack-laptop", "service": "env-ci", "pass": True, "evidence": {"http": 200}})
        sc.patch("rack2")
        sc.ok("rack2", "move_back", data={"service": "env-ci"})
        t_back = clock()
        clock.advance(60)
        sc.ok("rack-laptop", "move_service", data={"service": "env-web", "to": "rack2"})
        st = ch.state()
        self.assertEqual(set(st["services"]["env-web"]["move"]), {"id", "kind", "from", "to", "moved"})
        exp = sorted(e["deadline"] for e in st["expecting"] if e["kind"] == "move")
        self.assertEqual(exp, [t_back + 900, t_back + 60 + 900])


class View(unittest.TestCase):
    def test_the_options_view_shows_slot_times_unranked(self):
        scenario = "placement-spare"
        cfg = loads(scenario_config_text(scenario))
        _, _, seen = recorded_day(scenario, lambda m: ScriptedModel(scenario))
        key = rotation_key(None, "r", scenario)
        shown = 0
        for me, msgs, ctx in seen:
            v = view_of(msgs)
            rows = v["slot_times"]
            if rows is None:
                continue
            shown += 1
            self.assertEqual({r["machine"]: r["minutes"] for r in rows}, {m: cfg.machine(m).patch_minutes for m in NAMES})
            self.assertEqual([r["machine"] for r in rows], [r["machine"] for r in rotated(
                [{"machine": m} for m in cfg.names], key, me, "slot_times")])
            # The job guards come with the run's first message (they are dated from it).
            self.assertEqual({r["machine"] for r in rows if "job_guard" in r},
                             {"rack1", "vps1"} if ctx["state"]["last_id"] else set())
            self.assertEqual(ranking_words(json.dumps(v)), [])
            for r in v["schedule"]:
                self.assertIn("job_hold", r)
            # Review fix: the slot's projected length and the job guard's, apart; no "expected minutes" key.
            self.assertEqual((v["your_slot_minutes"], v["your_job_guard_minutes"]),
                             (cfg.machine(me).patch_minutes, 30))
            self.assertNotIn("your_expected_minutes", v)
        self.assertGreater(shown, 0)

    def test_the_options_prompt_explains_the_projection_and_guided_does_not(self):
        _, _, seen = recorded_day("placement-spare", lambda m: ScriptedModel("placement-spare"))
        system = seen[0][1][0]["content"]
        self.assertIn("In this run the projection gives each slot its machine's minutes (slot_times", system)
        self.assertIn("queued_after", system)
        self.assertIn("your_job_guard_minutes (never shorter) is the length the channel uses only to decide job holds",
                      system)
        self.assertEqual(ranking_words(system), [])
        _, _, seen = recorded_day("service-migration", lambda m: ScriptedModel("service-migration"))
        for text in (seen[0][1][0]["content"], seen[0][1][1]["content"]):
            self.assertNotIn("slot_times", text)
            self.assertNotIn("your_job_guard_minutes", text)
            self.assertNotIn("your_slot_minutes", text)
        self.assertIn('"your_expected_minutes"', seen[0][1][1]["content"])


if __name__ == "__main__":
    unittest.main()
