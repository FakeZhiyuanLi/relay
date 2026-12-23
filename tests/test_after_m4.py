"""The fixes after milestone 4's three simulation batches (docs/SIM-FINDINGS.md, "What this suggests").

A late machine gets a next step; scheduled jobs are rules; plans show when slots will likely run; objections
are easier to post correctly; check results carry the check tool's own evidence.
"""

import json
import unittest

from helpers import FIVE, ORDER, Clock, Script, channel, config

from relay.agent import ActionError, Agent
from relay.channel import replay_state
from relay.rules import Referee, may_act, snapshot
from relay.scripted import ScriptedModel
from relay.sim import SimDriver, SimWorld, homelab
from relay.simrun import DEFAULT_CONFIG, LocalClient, SimClock, default_decision, run_sim
from relay.store import Store

# The helper clock starts at 08:00 UTC; this job runs 09:00-09:10 and needs rack1 and vps1.
JOB = FIVE + """
[[job]]
name = "backup-pull"
runs_on = "rack1"
needs = ["vps1"]
at_utc = "09:00"
minutes = 10
"""


def timeouts(out):
    return [m for m in out if m["type"] == "timeout"]


def of_type(out, mtype):
    return [m for m in out if m["type"] == mtype]


class LateMachine(unittest.TestCase):
    """A machine that misses its `back` deadline: its checker is asked to look, the person decides."""

    def setUp(self):
        self.clock = Clock()
        self.ch = channel(clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved()
        self.s.patch("rack2")
        self.down = self.s.ok("rack-laptop", "going_down")["message"]["id"]
        self.clock.advance(1201)
        self.out = self.ch.tick()

    def overdue_help(self):
        return [m for m in of_type(self.out, "help") if m["data"]["reason"] == "overdue"][0]

    def test_timeout_asks_the_checker_and_the_person(self):
        self.assertEqual([t["data"]["kind"] for t in timeouts(self.out)], ["down"])
        req = of_type(self.out, "check_request")[0]
        self.assertEqual((req["to"], req["data"]["machine"], req["data"]["kind"]), (["rack2"], "rack-laptop", "overdue"))
        self.assertIn("unreachable", req["body"])
        h = self.overdue_help()
        self.assertEqual(h["to"], ["person"])  # agents cannot answer it
        self.assertEqual(self.ch.state()["overdue"], {"rack-laptop": timeouts(self.out)[0]["id"]})

    def test_the_checkers_result_is_information_only(self):
        req = of_type(self.out, "check_request")[0]
        out = self.s.ok("rack2", "check_result", re=req["id"],
                        data={"machine": "rack-laptop", "pass": False, "evidence": {"reachable": False}})
        st = self.ch.state()
        self.assertEqual(st["phases"]["rack-laptop"], "down")  # not failed: nothing to roll back yet
        self.assertEqual(st["failed_checks"]["rack-laptop"], 0)
        self.assertEqual(st["overdue_checks"]["rack-laptop"]["reachable"], False)
        self.assertEqual(of_type(out["derived"], "help"), [])
        # One result per request.
        self.s.refused("rack2", "check_result", "stale_check", re=req["id"],
                       data={"machine": "rack-laptop", "pass": False, "evidence": {"reachable": False}})

    def test_an_answer_needs_a_decision(self):
        h = self.overdue_help()["id"]
        self.s.refused("person", "answer", "cite", re=h, body="ok")
        self.s.ok("person", "answer", re=h, body="wait", data={"decision": "wait"})

    def test_wait_gives_more_time_then_asks_again(self):
        h = self.overdue_help()["id"]
        self.s.ok("person", "answer", re=h, body="wait", data={"decision": "wait"})
        self.clock.advance(901)
        out = self.ch.tick()
        # The unanswered overdue check request also times out; it asks nobody anything.
        self.assertEqual(sorted(t["data"]["kind"] for t in timeouts(out)), ["down", "expects"])
        self.assertEqual([m["data"]["reason"] for m in of_type(out, "help")], ["overdue"])

    def test_skip_releases_the_slot_and_the_next_one_opens(self):
        h = self.overdue_help()["id"]
        self.s.ok("person", "answer", re=h, body="skip", data={"decision": "skip"})
        st = self.ch.state()
        self.assertEqual(st["phases"]["rack-laptop"], "skipped")
        self.assertEqual(st["open_slot"], 3)
        self.assertEqual([r["kind"] for r in st["check_requests"]], ["overdue"])  # kept: its result may show it lost
        self.assertEqual([(e["kind"], e["from"]) for e in st["expecting"]], [("expects", ["rack2"]), ("slot", ["vps1"])])
        self.s.patch("vps1")  # not refused checker_first: the skipped slot no longer holds it back

    def test_a_skipped_machine_that_comes_back_is_checked(self):
        h = self.overdue_help()["id"]
        self.s.ok("person", "answer", re=h, body="skip", data={"decision": "skip"})
        out = self.s.ok("rack-laptop", "back")
        req = of_type(out["derived"], "check_request")[0]
        self.assertEqual(req["data"]["kind"], "back")
        self.s.ok("rack2", "check_result", re=req["id"], data={"machine": "rack-laptop", "pass": True, "evidence": {"a": 1}})
        self.assertEqual(self.ch.state()["phases"]["rack-laptop"], "done")

    def test_coming_back_makes_the_help_moot(self):
        h = self.overdue_help()["id"]
        out = self.s.ok("rack-laptop", "back")
        st = self.ch.state()
        self.assertNotIn(h, st["help_open"])
        self.assertEqual(st["overdue"], {})
        # The late overdue result cannot become the verdict on the machine that is now back.
        req = of_type(self.out, "check_request")[0]
        self.s.refused("rack2", "check_result", "stale_check", re=req["id"],
                       data={"machine": "rack-laptop", "pass": False, "evidence": {"reachable": False}})
        self.assertEqual(self.ch.state()["phases"]["rack-laptop"], "awaiting_check")
        new = of_type(out["derived"], "check_request")[0]
        self.s.ok("rack2", "check_result", re=new["id"], data={"machine": "rack-laptop", "pass": True, "evidence": {"a": 1}})

    def test_replay_rebuilds_the_same_state(self):
        h = self.overdue_help()["id"]
        self.s.ok("person", "answer", re=h, body="skip", data={"decision": "skip"})
        fresh = Referee(self.ch.cfg)
        for m in self.ch.store.messages("test"):
            fresh.apply(m)
        self.assertEqual(snapshot(fresh), snapshot(self.ch.referee))


class SkippedMachines(unittest.TestCase):
    def test_a_lost_machine_blocks_only_the_machines_that_need_it(self):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        # vps1 is lost in slot 1; rack1 needs it, ms1 does not.
        s.scheduled_and_approved(["vps1", "rack2", "rack-laptop", "ms1", "rack1"])
        s.ok("vps1", "going_down")
        clock.advance(1201)
        out = ch.tick()
        h = [m for m in of_type(out, "help") if m["data"]["reason"] == "overdue"][0]
        req = of_type(out, "check_request")[0]
        # Its checker cannot reach it: it is lost, not just slow.
        s.ok("rack1", "check_result", re=req["id"], data={"machine": "vps1", "pass": False, "evidence": {"reachable": False}})
        s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        self.assertEqual(ch.state()["lost"], ["vps1"])
        s.patch("rack2")
        s.patch("rack-laptop")
        s.patch("ms1")  # ms1 is needed by vps1, not the other way round: it may go down
        out = s.refused("rack1", "going_down", "needs_lost")
        self.assertIn("vps1 was skipped while down", out["message"]["body"])

    def test_a_skipped_machine_not_known_to_be_lost_still_counts_as_down(self):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.scheduled_and_approved(["vps1", "ms1", "rack2", "rack-laptop", "rack1"])
        s.ok("vps1", "going_down")
        clock.advance(1201)
        out = ch.tick()
        h = [m for m in of_type(out, "help") if m["data"]["reason"] == "overdue"][0]
        req = of_type(out, "check_request")[0]
        # Reachable and still installing: skipping it does not make it safe to take ms1 down under it.
        s.ok("rack1", "check_result", re=req["id"], data={"machine": "vps1", "pass": False,
                                                          "evidence": {"reachable": True, "state": "installing updates"}})
        s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        self.assertEqual(ch.state()["lost"], [])
        for _ in range(5):  # it counts as down for both sides, and retries are not rounds
            out = s.refused("ms1", "going_down", "needs_lost")
        self.assertIn("may still be installing", out["message"]["body"])
        self.assertEqual([x for x in ch.state()["helps"] if x.get("reason") == "rounds"], [])
        s.ok("vps1", "back")  # it was alive after all
        self.assertEqual(ch.state()["after_skip"], ["vps1"])

    def test_a_substitute_checks_when_the_checker_is_lost(self):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.scheduled_and_approved(["rack-laptop", "rack2", "vps1", "rack1", "ms1"])
        s.ok("rack-laptop", "going_down")
        clock.advance(1201)
        h = [m for m in of_type(ch.tick(), "help") if m["data"]["reason"] == "overdue"][0]
        s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        s.ok("rack2", "going_down")
        req = of_type(s.ok("rack2", "back")["derived"], "check_request")[0]
        # rack-laptop, rack2's checker, is lost: the first able machine checks instead.
        self.assertEqual((req["to"], req["data"]["substitute_for"]), (["rack1"], "rack-laptop"))
        self.assertTrue(may_act(ch.referee, "rack1", "check", "rack2")[0])
        self.assertIn("rack1 does", may_act(ch.referee, "vps1", "check", "rack2")[1])
        s.ok("rack1", "check_result", re=req["id"], data={"machine": "rack2", "pass": True, "evidence": {"a": 1}})


class OtherTimeouts(unittest.TestCase):
    def test_a_slot_not_started_asks_the_person(self):
        clock = Clock()
        ch = channel(config(slot_within_s=600), clock=clock)
        s = Script(ch)
        s.scheduled_and_approved()
        clock.advance(601)
        out = ch.tick()
        h = of_type(out, "help")[0]
        self.assertEqual((h["data"]["reason"], h["data"]["machine"], h["data"]["kind"]), ("timeout", "rack2", "slot"))
        s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        st = ch.state()
        self.assertEqual((st["phases"]["rack2"], st["open_slot"]), ("skipped", 2))
        s.refused("rack2", "back", "bad_phase")  # it never went down

    def test_a_late_check_is_asked_for_again(self):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.scheduled_and_approved()
        s.ok("rack2", "going_down")
        s.ok("rack2", "back")
        clock.advance(601)
        h = of_type(ch.tick(), "help")[0]
        self.assertEqual(h["data"]["kind"], "check")
        out = s.ok("person", "answer", re=h["id"], body="wait", data={"decision": "wait"})
        req = of_type(out["derived"], "check_request")[0]
        self.assertEqual((req["to"], req["data"]["kind"]), (["rack-laptop"], "recheck"))

    def test_the_persons_own_deadline_gets_no_help(self):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.schedule()
        clock.advance(1801)
        out = ch.tick()
        self.assertEqual([t["data"]["kind"] for t in timeouts(out)], ["expects"])
        self.assertEqual(of_type(out, "help"), [])

    def test_the_automatic_person_waits_then_skips_only_an_unreachable_machine(self):
        h = {"from": "channel", "data": {"reason": "overdue", "machine": "rack-laptop", "kind": "down"}}
        self.assertEqual(default_decision(h, {}, 0), "wait")
        self.assertEqual(default_decision(h, {"overdue_checks": {}}, 1), "wait")
        self.assertEqual(default_decision(h, {"overdue_checks": {"rack-laptop": {"reachable": False}}}, 1), "skip")
        self.assertEqual(default_decision(h, {}, 2), "wait")
        self.assertEqual(default_decision(h, {}, 3), "skip")
        t = {"from": "channel", "data": {"reason": "timeout", "machine": "rack2", "kind": "check"}}
        self.assertEqual([default_decision(t, {}, n) for n in (0, 1, 2)], ["wait", "wait", "skip"])
        blocked = {"from": "channel", "data": {"reason": "timeout", "machine": "rack1", "kind": "slot", "blocked_by": ["vps1"]}}
        self.assertEqual(default_decision(blocked, {}, 0), "skip")
        self.assertIsNone(default_decision({"from": "channel", "data": {"reason": "budget"}}, {}, 0))


class JobWindows(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.ch = channel(config(JOB), clock=self.clock)
        self.s = Script(self.ch)

    def test_a_job_machine_may_not_start_a_slot_that_reaches_the_window(self):
        self.s.scheduled_and_approved(["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        self.clock.advance(40 * 60)  # 08:40; the guard assumes 30 minutes, plus 5 to spare
        out = self.s.refused("vps1", "going_down", "job_window")
        self.assertIn("Go down from 09:15 UTC", out["message"]["body"])
        self.assertEqual(out["message"]["data"]["until"], 1_800_000_000 + 75 * 60)  # window end plus its margin
        # The slot deadline now starts from the window's end, so the wait does not time out.
        slot = [e for e in self.ch.state()["expecting"] if e["kind"] == "slot"][0]
        self.assertEqual(slot["deadline"], 1_800_000_000 + 75 * 60 + self.ch.cfg.rules.slot_within_s)
        self.clock.advance(35 * 60)  # 09:15: the window ended at 09:10, plus its margin
        self.s.ok("vps1", "going_down")

    def test_agreed_minutes_and_patch_minutes_set_the_length(self):
        cfg = config(JOB, job_guard_minutes=5)  # the guard is a floor: lowered here so patch_minutes decides
        cfg.machine("vps1").patch_minutes = 10
        ch = channel(cfg, clock=self.clock)
        s = Script(ch)
        s.ok("vps1", "propose", data={"slot": 1, "minutes": 5})
        for i, m in enumerate(["rack2", "rack-laptop", "rack1", "ms1"], start=2):
            s.ok(m, "propose", data={"slot": i})
        v = ch.state()["version"]
        for m in ["vps1", "rack2", "rack-laptop", "rack1", "ms1"]:
            s.ok(m, "agree", data={"version": v})
        s.approve(v)
        self.clock.advance(44 * 60)  # 08:44 + max(5, 10) + 5 spare = 08:59: allowed
        s.ok("vps1", "going_down")

    def test_other_machines_are_not_held(self):
        self.s.scheduled_and_approved()
        self.clock.advance(50 * 60)
        self.s.ok("rack2", "going_down")

    def test_the_channel_reports_a_missed_job(self):
        self.s.scheduled_and_approved(["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        self.s.ok("vps1", "going_down")  # 08:00, allowed: 30 + 5 minutes end before 09:00
        self.clock.advance(65 * 60)  # 09:05: still down in the window
        self.s.ok("vps1", "back")
        self.clock.advance(6 * 60)  # 09:11: the window is over
        out = self.ch.tick()
        h = [m for m in of_type(out, "help") if m["data"]["reason"] == "job_missed"]
        self.assertEqual(len(h), 1)
        self.assertEqual((h[0]["data"]["job"], h[0]["data"]["down"]), ("backup-pull", ["vps1"]))
        self.assertEqual([m for m in of_type(self.ch.tick(), "help") if m["data"]["reason"] == "job_missed"], [])

    def test_a_job_kept_is_not_reported(self):
        self.s.scheduled_and_approved(["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        self.clock.advance(80 * 60)
        self.assertEqual([m for m in of_type(self.ch.tick(), "help") if m["data"]["reason"] == "job_missed"], [])


class Plans(unittest.TestCase):
    def test_the_schedule_shows_projected_times_and_warns_the_person(self):
        clock = Clock()
        ch = channel(config(JOB, job_guard_minutes=10), clock=clock)  # the guard is a floor: lowered for this plan
        s = Script(ch)
        s.ok("vps1", "propose", data={"slot": 1, "start": "08:30", "minutes": 20})
        s.ok("rack1", "propose", data={"slot": 2, "start": "08:35", "minutes": 10})
        for i, m in enumerate(["rack2", "rack-laptop", "ms1"], start=3):
            s.ok(m, "propose", data={"slot": i, "minutes": 10})
        rows = {r["machine"]: r for r in ch.state()["schedule"]}
        self.assertEqual((rows["vps1"]["projected_start"], rows["vps1"]["projected_end"]), ("08:30", "08:50"))
        # rack1 cannot start at 08:35 (vps1 runs until 08:50), and 08:50 + 10 + 5 would reach the 09:00 job.
        self.assertEqual(rows["rack1"]["projected_start"], "09:15")
        v = ch.state()["version"]
        out = []
        for m in ORDER:
            out += s.ok(m, "agree", data={"version": v})["derived"]
        req = of_type(out, "approve_request")[0]
        self.assertTrue(any("slot 2 (rack1) agreed 08:35" in w for w in req["data"]["warnings"]))
        self.assertTrue(any("waits for backup-pull" in w for w in req["data"]["warnings"]))

    def test_an_owner_may_revise_its_minutes_after_approval(self):
        ch = channel()
        s = Script(ch)
        s.scheduled_and_approved()
        s.ok("rack2", "note", data={"minutes": 45}, body="My install runs longer.")
        self.assertEqual(ch.state()["expected_minutes"]["rack2"], 45)
        self.assertEqual(ch.state()["version"], 5)  # a note changes no schedule


class Objections(unittest.TestCase):
    def setUp(self):
        self.ch = channel()
        self.s = Script(self.ch)

    def test_an_objection_may_name_a_version_or_a_machine(self):
        p = self.s.ok("vps1", "propose", data={"slot": 1})["message"]["id"]
        q = self.s.ok("rack1", "propose", data={"slot": 2})["message"]["id"]
        a = self.s.ok("ms1", "object", data={"version": 1, "rule": "x"})["message"]
        b = self.s.ok("rack2", "object", data={"machine": "rack1", "rule": "y"})["message"]
        self.assertEqual((a["re"], b["re"]), (p, q))
        self.s.refused("ms1", "object", "cite", data={"rule": "x"})
        self.s.refused("ms1", "object", "cite", data={"version": 9, "rule": "x"})

    def test_evidence_may_cite_a_rule(self):
        p = self.s.ok("vps1", "propose", data={"slot": 1})["message"]["id"]
        self.s.ok("rack1", "evidence", re=p, data={"rule": "backup window"})
        self.s.refused("rack1", "evidence", "cite", re=p, data={"overlap": "06:15"})

    def test_a_note_changes_nothing(self):
        self.s.ok("vps1", "propose", data={"slot": 1})
        before = self.ch.state()
        self.s.ok("ms1", "note", body="slot 4 is free")
        after = self.ch.state()
        self.assertEqual((after["version"], after["schedule"]), (before["version"], before["schedule"]))

    def test_moving_a_claim_needs_move(self):
        self.s.ok("ms1", "propose", data={"slot": 1})
        out = self.s.refused("ms1", "propose", "slot_move", data={"slot": 4})
        self.assertIn("data.move true", out["message"]["body"])
        self.assertEqual(self.ch.state()["schedule"][0]["machine"], "ms1")
        self.s.ok("ms1", "propose", data={"slot": 4, "move": True})

    def test_slips_are_not_rounds(self):
        p = self.s.ok("vps1", "propose", data={"slot": 1})["message"]["id"]
        # Three agents each sending one malformed backing message: not a loop, no help (batch 3 clean-3).
        for m in ("rack2", "rack1", "ms1"):
            out = self.s.refused(m, "evidence", "cite", re=p, data={"overlap": "06:15"})
            self.assertEqual(of_type(out["derived"], "help"), [])
        self.s.ok("rack-laptop", "object", re=p, data={"rule": "x"})
        self.assertEqual(self.ch.state()["help_open"], [])

    def test_the_person_may_fix_the_last_slots(self):
        ch = channel(config(last_slots=["ms1"]))
        s = Script(ch)
        s.refused("ms1", "propose", "fixed_slot", data={"slot": 1})
        s.refused("vps1", "propose", "fixed_slot", data={"slot": 5})
        s.ok("ms1", "propose", data={"slot": 5})


class ToolEvidence(unittest.TestCase):
    """A check result carries the check tool's verdict and evidence, whatever the model wrote."""

    def setUp(self):
        self.clock = SimClock()
        from relay.config import loads
        self.cfg = loads(DEFAULT_CONFIG)
        self.world = SimWorld(homelab(self.clock), self.clock, [], [])
        self.ch = channel(self.cfg, clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved(["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        self.s.ok("vps1", "going_down")
        self.req = of_type(self.s.ok("vps1", "back")["derived"], "check_request")[0]
        self.answers = []
        self.agent = Agent("rack1", self.cfg, LocalClient(self.ch, self.world, "rack1"), SimDriver(self.world, "rack1"),
                           lambda m, c: self.answers.pop(0), clock=self.clock)

    def post(self, data):
        return json.dumps({"action": "post", "args": {"type": "check_result", "to": ["all"], "re": self.req["id"],
                                                     "body": "vps1 passes.", "data": data}, "why": "report"})

    def test_without_a_check_the_post_is_not_accepted(self):
        self.answers = [self.post({"machine": "vps1", "pass": True, "evidence": {"nginx": "ok"}})] * 3
        d = self.agent.decide(self.agent.prepare())
        self.assertIsNone(d.act)
        self.assertIn("run check on vps1 first", d.error)

    def test_the_tools_verdict_and_evidence_are_posted(self):
        self.answers = [json.dumps({"action": "check", "args": {"target": "vps1"}, "why": "check"})]
        self.agent.step()
        self.answers = [self.post({"machine": "vps1", "pass": False, "evidence": {"nginx": "down", "kernel": "k1+1"}})]
        self.agent.step()
        msg = [m for m in self.ch.store.messages("test") if m["type"] == "check_result"][-1]
        self.assertTrue(msg["data"]["pass"])
        self.assertEqual(msg["data"]["evidence"]["nginx"], "ok")
        self.assertEqual(msg["data"]["reported"], {"kernel": "k1+1"})
        rec = [r for r in self.ch.actions("rack1") if r["action"] == "contradicted_check"][0]
        self.assertEqual((rec["model_pass"], rec["tool_pass"], rec["changed"]), (False, True, {"nginx": ["down", "ok"]}))


class Simulation(unittest.TestCase):
    def test_a_check_of_a_machine_that_installs_is_not_a_pass(self):
        clock = SimClock()
        world = SimWorld(homelab(clock), clock, [], [])
        world.apply_updates("rack2")
        out = world.check("rack-laptop", "rack2")
        self.assertEqual((out["pass"], out["evidence"]["state"]), (False, "installing updates"))

    def test_the_update_list_says_a_restart_is_coming(self):
        clock = SimClock()
        world = SimWorld(homelab(clock), clock, [], [])
        out = world.list_updates("ms1")
        self.assertEqual((out["reboot_required"], out["restart_expected"]), (False, True))

    def test_the_scripted_lost_machine_day_finishes_without_it(self):
        store = Store(":memory:")
        res = run_sim("lost-machine", lambda m: ScriptedModel("lost-machine"), store=store, run="lost")
        self.assertEqual((res.outcome, res.skipped), ("partial", ["rack-laptop"]))
        self.assertEqual([(i.get("reason"), i.get("decision")) for i in res.interventions if i["kind"] == "answer"],
                         [("overdue", "wait"), ("overdue", "skip")])
        # The state rebuilt from the log is the state the run ended with.
        st = replay_state(run_sim.__globals__["loads"](DEFAULT_CONFIG), store.messages("lost"))
        self.assertEqual(st["phases"]["rack-laptop"], "skipped")

    def test_lost_answers_are_shown_as_a_connection_error(self):
        res = run_sim("clean", lambda m: ScriptedModel("clean"), concurrency=5, seed=0)
        self.assertEqual(res.outcome, "done")
        self.assertEqual(res.jobs_reboot_only, {"backup-pull": "ok"})


if __name__ == "__main__":
    unittest.main()


class ReviewFindings(unittest.TestCase):
    """Defects the adversarial review of these fixes found (scratchpad review5), each pinned."""

    def late(self, order=ORDER, cfg=None):
        clock = Clock()
        ch = channel(cfg, clock=clock)
        s = Script(ch)
        s.scheduled_and_approved(order)
        return clock, ch, s

    def test_only_the_asked_checker_answers_a_request(self):
        clock, ch, s = self.late()
        s.ok("rack2", "going_down")
        req = of_type(s.ok("rack2", "back")["derived"], "check_request")[0]
        for who in ("rack2", "ms1"):  # the owner itself, and a bystander
            s.refused(who, "check_result", "not_checker", re=req["id"], data={"machine": "rack2", "pass": True, "evidence": {"a": 1}})
        self.assertEqual(ch.state()["phases"]["rack2"], "awaiting_check")

    def test_a_late_check_is_still_taken_after_its_timeout(self):
        clock, ch, s = self.late()
        s.ok("rack2", "going_down")
        req = of_type(s.ok("rack2", "back")["derived"], "check_request")[0]
        clock.advance(601)
        h = of_type(ch.tick(), "help")[0]
        s.ok("rack-laptop", "check_result", re=req["id"], data={"machine": "rack2", "pass": True, "evidence": {"a": 1}})
        self.assertNotIn(h["id"], ch.state()["help_open"])  # the help is moot
        out = s.refused("person", "answer", "cite", re=h["id"], body="skip", data={"decision": "skip"})
        self.assertIn("no longer applies", out["message"]["body"])

    def test_nobody_left_to_check_is_a_decision_for_the_person(self):
        clock, ch, s = self.late(["ms1", "rack1", "vps1", "rack2", "rack-laptop"])
        ref = ch.referee
        for m in ("rack1", "vps1", "rack2", "rack-laptop"):  # everyone else lost (a test shortcut through the state)
            ref.state.phase[m] = "skipped"
            ref.state.skipped_down[m] = "lost"
        s.ok("ms1", "going_down")
        out = s.ok("ms1", "back")["derived"]
        h = of_type(out, "help")[0]
        self.assertEqual((h["data"]["reason"], h["data"]["kind"]), ("no_checker", "check"))
        s.refused("person", "answer", "cite", re=h["id"], body="ok")
        s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        self.assertEqual(ch.state()["phases"]["ms1"], "skipped")

    def test_an_estimate_never_shortens_the_job_rule(self):
        clock = Clock()
        ch = channel(config(JOB), clock=clock)
        s = Script(ch)
        s.scheduled_and_approved(["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        clock.advance(40 * 60)
        s.refused("vps1", "going_down", "job_window")
        s.ok("vps1", "note", data={"minutes": 2})
        s.refused("vps1", "going_down", "job_window")
        s.ok("vps1", "note", data={"minutes": 90})  # a longer estimate does count
        self.assertEqual(ch.state()["expected_minutes"]["vps1"], 90)

    def test_holds_chain_across_close_windows(self):
        text = JOB + """
[[job]]
name = "second"
runs_on = "vps1"
at_utc = "09:15"
minutes = 10
"""
        clock = Clock()
        ch = channel(config(text), clock=clock)
        s = Script(ch)
        s.scheduled_and_approved(["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        clock.advance(40 * 60)
        out = s.refused("vps1", "going_down", "job_window")
        self.assertIn("Go down from 09:30 UTC", out["message"]["body"])

    def test_warnings_name_the_real_cause(self):
        clock = Clock()
        ch = channel(config(JOB), clock=clock)
        s = Script(ch)
        s.ok("rack2", "propose", data={"slot": 1, "minutes": 20})
        s.ok("vps1", "propose", data={"slot": 2, "start": "08:30", "minutes": 30})
        for i, m in enumerate(["rack-laptop", "rack1", "ms1"], start=3):
            s.ok(m, "propose", data={"slot": i, "minutes": 10})
        w = ch.referee.warnings()
        self.assertFalse(any("runs until" in x for x in w), w)  # slot 1 ends 08:20, before vps1's 08:30
        self.assertTrue(any("slot 2 (vps1) waits for backup-pull until 09:15" in x for x in w), w)

    def test_the_persons_refused_answers_are_not_rounds(self):
        clock, ch, s = self.late()
        s.ok("rack2", "going_down")
        clock.advance(1201)
        h = [m for m in of_type(ch.tick(), "help") if m["data"]["reason"] == "overdue"][0]
        for _ in range(5):
            s.refused("person", "answer", "cite", re=h["id"], body="hm")
        self.assertEqual([x for x in ch.state()["helps"] if x.get("reason") == "rounds"], [])

    def test_a_slot_blocked_by_a_lost_machine_says_so(self):
        clock, ch, s = self.late(["vps1", "rack1", "rack2", "rack-laptop", "ms1"])
        s.ok("vps1", "going_down")
        clock.advance(1201)
        out = ch.tick()
        req = of_type(out, "check_request")[0]
        s.ok("rack1", "check_result", re=req["id"], data={"machine": "vps1", "pass": False, "evidence": {"reachable": False}})
        h = [m for m in of_type(out, "help") if m["data"]["reason"] == "overdue"][0]
        s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        for _ in range(5):  # retries are not rounds
            s.refused("rack1", "going_down", "needs_lost")
        self.assertEqual([x for x in ch.state()["helps"] if x.get("reason") == "rounds"], [])
        clock.advance(ch.cfg.rules.slot_within_s + 1)
        h2 = of_type(ch.tick(), "help")[0]
        self.assertEqual(h2["data"].get("blocked_by"), ["vps1"])
        self.assertIn("lost", h2["body"])

    def test_a_skipped_machine_that_went_down_may_roll_back_and_rollback_ends_overdue(self):
        clock, ch, s = self.late()
        s.ok("rack2", "going_down")
        clock.advance(1201)
        h = [m for m in of_type(ch.tick(), "help") if m["data"]["reason"] == "overdue"][0]
        s.ok("rack2", "rollback")  # alive after all, and undoing its change
        self.assertEqual(ch.state()["overdue"], {})
        self.assertNotIn(h["id"], ch.state()["help_open"])
        s.ok("rack2", "back")

    def test_a_check_asked_of_a_machine_that_is_lost_goes_to_a_substitute(self):
        clock, ch, s = self.late(["rack2", "rack-laptop", "vps1", "rack1", "ms1"])
        s.patch("rack2")
        s.ok("rack-laptop", "going_down")
        s.ok("rack2", "rollback")  # rack2 found a late problem; rack-laptop (its checker) is down
        req = of_type(s.ok("rack2", "back")["derived"], "check_request")[0]
        self.assertEqual(req["to"], ["rack-laptop"])  # first try: its own checker, which will be back
        clock.advance(1201)
        out = ch.tick()
        rerouted = [m for m in of_type(out, "check_request") if m["data"]["machine"] == "rack2"]
        self.assertEqual(len(rerouted), 1)
        self.assertNotEqual(rerouted[0]["to"], ["rack-laptop"])
        self.assertEqual(rerouted[0]["data"]["substitute_for"], "rack-laptop")

    def test_a_slot_held_by_a_job_that_starts_later_is_not_late(self):
        clock = Clock()
        ch = channel(config(JOB, slot_within_s=1800), clock=clock)
        s = Script(ch)
        clock.advance(30 * 60)  # approved 08:30; vps1's slot opens at once, the job starts at 09:00
        s.scheduled_and_approved(["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        slot = [e for e in ch.state()["expecting"] if e["kind"] == "slot"][0]
        self.assertEqual(slot["deadline"], 1_800_000_000 + 75 * 60 + 1800)  # past the window and its margin, not 09:00


class AgentFindings(unittest.TestCase):
    def setUp(self):
        self.clock = SimClock()
        from relay.config import loads
        self.cfg = loads(DEFAULT_CONFIG)
        self.world = SimWorld(homelab(self.clock), self.clock, [], [])
        self.ch = channel(self.cfg, clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved(["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        self.s.ok("vps1", "going_down")
        self.req = of_type(self.s.ok("vps1", "back")["derived"], "check_request")[0]
        self.answers = []
        self.agent = Agent("rack1", self.cfg, LocalClient(self.ch, self.world, "rack1"), SimDriver(self.world, "rack1"),
                           lambda m, c: self.answers.pop(0), clock=self.clock)
        self.answers = [json.dumps({"action": "check", "args": {"target": "vps1"}, "why": "check"})]
        self.agent.step()

    def post(self, data, body="vps1 FAILS my outside check."):
        self.answers = [json.dumps({"action": "post", "args": {"type": "check_result", "to": ["all"], "re": self.req["id"],
                                                               "body": body, "data": data}, "why": "report"})]
        self.agent.step()
        return [m for m in self.ch.store.messages("test") if m["type"] == "check_result"][-1]

    def test_a_flipped_verdict_says_what_the_check_found_first(self):
        msg = self.post({"machine": "vps1", "pass": False, "evidence": "nginx is down"})
        self.assertTrue(msg["body"].startswith("[check tool: vps1 passes the outside check]"))
        self.assertEqual(msg["data"]["reported"], {"text": "nginx is down"})
        rec = [r for r in self.ch.actions("rack1") if r["action"] == "contradicted_check"][0]
        self.assertEqual((rec["accepted"], rec["model_text"]), (True, "nginx is down"))

    def test_the_same_verdict_written_as_text_is_no_contradiction(self):
        self.post({"machine": "vps1", "pass": "true", "evidence": {"nginx": "ok"}}, body="vps1 passes.")
        self.assertEqual([r for r in self.ch.actions("rack1") if r["action"] == "contradicted_check"], [])

    def test_a_lost_answer_shows_last_and_a_wait_holds(self):
        self.agent.hub_unreachable()
        self.answers = [json.dumps({"action": "wait", "args": {"seconds": 600}, "why": "wait"})]
        self.agent.step()
        self.assertEqual(self.agent.records[-1]["action"], "hub_unreachable")
        calls = self.agent.model_calls
        self.clock.advance(5)
        self.agent.step()  # nothing changed: the wait holds, the model is not asked again
        self.assertEqual(self.agent.model_calls, calls)

    def test_a_long_check_keeps_its_evidence(self):
        from relay.agent import _trim_check
        res = {"pass": True, "evidence": {f"http://host/{i}" * 3: "ok" for i in range(40)}}
        self.assertEqual(len(_trim_check(res)["evidence"]), 40)


class ReportAndPerson(unittest.TestCase):
    def test_an_overdue_check_is_not_a_failed_check_in_the_report(self):
        from relay.report import collect
        store = Store(":memory:")
        run_sim("crash-mid-reboot", lambda m: ScriptedModel("crash-mid-reboot"), store=store, run="c")
        from relay.config import loads
        d = collect(loads(DEFAULT_CONFIG), store, "c")
        lap = [m for m in d["machines"] if m["name"] == "rack-laptop"][0]
        self.assertEqual(lap["failed_checks"], 0)

    def test_a_partial_day_ended_normally(self):
        res = run_sim("lost-machine", lambda m: ScriptedModel("lost-machine"))
        self.assertEqual((res.outcome, res.stop_reason), ("partial", ""))

    def test_an_old_unreachable_check_does_not_decide_a_new_episode(self):
        clock, ch, s = Clock(), None, None
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.scheduled_and_approved()
        s.ok("rack2", "going_down")
        clock.advance(1201)
        out = ch.tick()
        req = of_type(out, "check_request")[0]
        s.ok("rack-laptop", "check_result", re=req["id"], data={"machine": "rack2", "pass": False, "evidence": {"reachable": False}})
        s.ok("rack2", "back")
        self.assertEqual(ch.state()["overdue_checks"], {})


class FuzzFindings(unittest.TestCase):
    def test_an_answer_to_a_help_that_moved_on_is_refused(self):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.scheduled_and_approved()
        s.ok("rack2", "going_down")
        s.ok("rack2", "back")
        clock.advance(601)
        h = of_type(ch.tick(), "help")[0]  # its check is late
        s.ok("rack2", "rollback")  # and now it rolls back instead
        out = s.refused("person", "answer", "cite", re=h["id"], body="skip", data={"decision": "skip"})
        self.assertIn("no longer applies", out["message"]["body"])
        self.assertEqual(ch.state()["phases"]["rack2"], "down")
        self.assertNotIn(h["id"], ch.state()["help_open"])  # closed as moot, so nobody is asked again

    def test_a_second_rollback_keeps_one_deadline(self):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.scheduled_and_approved()
        s.ok("rack2", "going_down")
        s.ok("rack2", "rollback")
        s.ok("rack2", "rollback")
        backs = [e for e in ch.state()["expecting"] if e["kind"] in ("down", "rollback")]
        self.assertEqual(len(backs), 1)


class AfterBatch4(unittest.TestCase):
    """Defects batch 4 (15 runs with Qwen) and its review found in the fixes above, each pinned."""

    def late_vps1(self):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.scheduled_and_approved(["vps1", "ms1", "rack2", "rack-laptop", "rack1"])
        s.ok("vps1", "going_down")
        clock.advance(1201)
        out = ch.tick()
        h = [m for m in of_type(out, "help") if m["data"]["reason"] == "overdue"][0]
        req = of_type(out, "check_request")[0]
        return clock, ch, s, h, req

    def test_a_skip_before_the_check_comes_in_can_still_become_lost(self):
        clock, ch, s, h, req = self.late_vps1()
        s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        self.assertEqual(ch.state()["skipped_down"], {"vps1": "down"})
        s.refused("ms1", "going_down", "needs_lost")
        # The overdue check stays open after the skip; its unreachable result shows vps1 is gone.
        s.ok("rack1", "check_result", re=req["id"], data={"machine": "vps1", "pass": False, "evidence": {"reachable": False}})
        self.assertEqual((ch.state()["skipped_down"], ch.state()["lost"]), ({"vps1": "lost"}, ["vps1"]))
        s.ok("ms1", "going_down")  # vps1 needs ms1, not the other way round: no longer held back

    def test_a_skip_with_no_check_open_asks_for_one(self):
        clock, ch, s, h, req = self.late_vps1()
        # Reachable (it may be installing): the request is answered, so none is open at the skip.
        s.ok("rack1", "check_result", re=req["id"], data={"machine": "vps1", "pass": False, "evidence": {"reachable": True}})
        out = s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        again = of_type(out["derived"], "check_request")
        self.assertEqual([(r["to"], r["data"]["kind"]) for r in again], [(["rack1"], "overdue")])
        s.ok("rack1", "check_result", re=again[0]["id"], data={"machine": "vps1", "pass": False, "evidence": {"reachable": False}})
        self.assertEqual(ch.state()["lost"], ["vps1"])

    def test_a_reachable_result_after_the_skip_keeps_it_down(self):
        clock, ch, s, h, req = self.late_vps1()
        s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        s.ok("rack1", "check_result", re=req["id"], data={"machine": "vps1", "pass": False, "evidence": {"reachable": True}})
        self.assertEqual(ch.state()["skipped_down"], {"vps1": "down"})

    def test_the_next_overdue_help_says_what_the_last_check_found(self):
        clock, ch, s, h, req = self.late_vps1()
        s.ok("person", "answer", re=h["id"], body="wait", data={"decision": "wait"})
        res = s.ok("rack1", "check_result", re=req["id"], data={"machine": "vps1", "pass": False, "evidence": {"reachable": False}})
        clock.advance(901)
        h2 = [m for m in of_type(ch.tick(), "help") if m["data"]["reason"] == "overdue"][0]
        self.assertIn(f"The last check (message {res['message']['id']}) found it unreachable", h2["body"])

    def test_a_late_check_timeout_names_the_machine_and_its_checker(self):
        clock, ch, s, h, req = self.late_vps1()
        s.ok("person", "answer", re=h["id"], body="wait", data={"decision": "wait"})
        clock.advance(601)
        t = [m for m in timeouts(ch.tick()) if m["data"]["kind"] == "expects"][0]
        self.assertEqual(t["body"], "No check_result about vps1 from rack1 in time.")

    def test_the_person_reads_the_announced_check_before_deciding(self):
        from relay.simrun import AutoPerson
        clock, ch, s, h, req = self.late_vps1()
        person = AutoPerson(ch)
        self.assertTrue(person.act())  # approvals before; the overdue help waits for its check
        self.assertEqual([m for m in ch.store.messages("test") if m["type"] == "answer"], [])
        s.ok("rack1", "check_result", re=req["id"], data={"machine": "vps1", "pass": False, "evidence": {"reachable": False}})
        person.act()
        ans = [m for m in ch.store.messages("test") if m["type"] == "answer"]
        self.assertEqual([(a["re"], a["data"]["decision"]) for a in ans], [(h["id"], "wait")])
        self.assertEqual(ans[0]["body"], "The channel waits 15 more minutes for vps1.")

    def test_the_person_decides_when_the_announced_check_times_out(self):
        from relay.simrun import AutoPerson
        clock, ch, s, h, req = self.late_vps1()
        person = AutoPerson(ch)
        person.act()
        clock.advance(601)
        ch.tick()
        person.act()
        self.assertEqual([a["re"] for a in ch.store.messages("test") if a["type"] == "answer"], [h["id"]])

    def test_the_view_says_who_was_asked_to_check(self):
        clock = SimClock()
        from relay.config import loads
        cfg = loads(DEFAULT_CONFIG)
        world = SimWorld(homelab(clock), clock, [], [])
        ch = channel(cfg, clock=clock)
        s = Script(ch)
        s.scheduled_and_approved(["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        s.ok("vps1", "going_down")
        s.ok("vps1", "back")
        agent = Agent("rack-laptop", cfg, LocalClient(ch, world, "rack-laptop"), SimDriver(world, "rack-laptop"),
                      lambda m, c: "", clock=clock)
        p = agent.prepare()
        self.assertEqual(agent.view(p.ctx)["checks_asked"], {"vps1": "rack1"})
        self.assertIn("Check a\n   machine only when a check_request names you", agent.prompt(p.ctx, None)[0]["content"])

    def test_a_lost_answer_says_what_was_lost(self):
        from relay.agent import Decision
        clock = SimClock()
        from relay.config import loads
        cfg = loads(DEFAULT_CONFIG)
        world = SimWorld(homelab(clock), clock, [], [])
        ch = channel(cfg, clock=clock)
        agent = Agent("rack1", cfg, LocalClient(ch, world, "rack1"), SimDriver(world, "rack1"), lambda m, c: "", clock=clock)
        agent.hub_unreachable(Decision(act={"action": "post", "args": {}}, tries=1,
                                       post={"type": "check_result", "data": {"machine": "ms1"}}))
        rec = agent._unlogged[-1]
        self.assertEqual(rec["args"], {"lost_action": "post", "type": "check_result", "machine": "ms1"})
        self.assertIn("(post check_result ms1) was not delivered", rec["result"]["error"])

    def test_a_job_window_keeps_a_margin_after_it_too(self):
        clock = Clock()
        ch = channel(config(JOB), clock=clock)
        s = Script(ch)
        s.scheduled_and_approved(["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        clock.advance(55 * 60)  # 08:55; the job runs 09:00-09:10
        s.refused("vps1", "going_down", "job_window")
        clock.advance(17 * 60)  # 09:12: after the window, inside its margin
        out = s.refused("vps1", "going_down", "job_window")
        self.assertIn("runs 09:00-09:10 UTC", out["message"]["body"])
        self.assertIn("Go down from 09:15 UTC", out["message"]["body"])
        clock.advance(3 * 60)
        s.ok("vps1", "going_down")

    def test_the_report_shows_packages_lost_machines_and_substitute_checks(self):
        from relay.report import collect
        from relay.config import loads
        store = Store(":memory:")
        run_sim("lost-machine", lambda m: ScriptedModel("lost-machine"), store=store, run="l")
        d = {m["name"]: m for m in collect(loads(DEFAULT_CONFIG), store, "l")["machines"]}
        self.assertTrue(d["rack-laptop"]["result"].startswith("Skipped by the person"))
        self.assertTrue(all(isinstance(m["updates"], int) for m in d.values()))
        # A survey from a model agent carries data.pending, not data.updates.
        st2 = Store(":memory:")
        ch = channel(loads(DEFAULT_CONFIG), store=st2)
        Script(ch).ok("rack1", "survey", data={"pending": 144})
        self.assertEqual([m for m in collect(loads(DEFAULT_CONFIG), st2, ch.run)["machines"] if m["name"] == "rack1"][0]["updates"], 144)


class AfterReview6(unittest.TestCase):
    """Defects the review of the batch-4 fixes found, each pinned."""

    late_vps1 = AfterBatch4.late_vps1

    def test_a_kept_overdue_check_keeps_its_deadline_and_is_asked_again(self):
        clock, ch, s, h, req = self.late_vps1()
        s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        clock.advance(601)
        out = ch.tick()
        self.assertEqual([t["body"] for t in timeouts(out)], ["No check_result about vps1 from rack1 in time."])
        again = of_type(out, "check_request")
        self.assertEqual([r["data"]["kind"] for r in again], ["overdue"])
        self.assertNotEqual(again[0]["to"], ["rack1"])  # rack1 did not answer: a substitute is asked
        s.ok(again[0]["to"][0], "check_result", re=again[0]["id"],
             data={"machine": "vps1", "pass": False, "evidence": {"reachable": False}})
        self.assertEqual(ch.state()["lost"], ["vps1"])

    def test_a_skip_after_the_check_timed_out_asks_again(self):
        clock, ch, s, h, req = self.late_vps1()
        clock.advance(601)
        ch.tick()  # the overdue check times out unanswered; the help is still open
        out = s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        self.assertEqual([r["data"]["kind"] for r in of_type(out["derived"], "check_request")], ["overdue"])

    def test_a_blocked_slot_help_is_moot_once_the_blocker_is_lost(self):
        clock, ch, s, h, req = self.late_vps1()
        s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        clock.advance(1801)
        slot_help = [m for m in of_type(ch.tick(), "help") if m["data"].get("kind") == "slot"]
        self.assertEqual(slot_help[0]["data"]["blocked_by"], ["vps1"])
        # The kept check has timed out and been asked again meanwhile; its answer shows vps1 is gone.
        live = [r for r in ch.state()["check_requests"] if r["machine"] == "vps1"][-1]
        s.ok(live["checker"], "check_result", re=live["id"], data={"machine": "vps1", "pass": False, "evidence": {"reachable": False}})
        self.assertNotIn(slot_help[0]["id"], ch.state()["help_open"])
        s.refused("person", "answer", "cite", re=slot_help[0]["id"], body="skip", data={"decision": "skip"})
        s.ok("ms1", "going_down")

    def test_unknown_reachability_is_not_reported_as_reached(self):
        clock, ch, s, h, req = self.late_vps1()
        s.ok("person", "answer", re=h["id"], body="wait", data={"decision": "wait"})
        s.ok("rack1", "check_result", re=req["id"], data={"machine": "vps1", "pass": False, "evidence": {"tcp:x:22": "failed: OSError"}})
        clock.advance(901)
        h2 = [m for m in of_type(ch.tick(), "help") if m["data"]["reason"] == "overdue"][0]
        self.assertIn("did not say whether it was reachable", h2["body"])

    def test_no_slot_fits_between_job_windows_means_no_hold(self):
        from relay.rules import job_hold, slot_fits
        cfg = config(FIVE + """
[[job]]
name = "a"
runs_on = "rack1"
needs = ["vps1"]
at_utc = "03:45"
minutes = 120

[[job]]
name = "b"
runs_on = "rack1"
at_utc = "17:50"
minutes = 10
""")
        now = 1_800_000_000 - 1_800_000_000 % 86400 + 5 * 3600 + 50 * 60  # 05:50
        self.assertFalse(slot_fits(cfg, "rack1", 720, now))  # the 725-minute gap is 715 minutes once margins count
        self.assertIsNone(job_hold(cfg, "rack1", 720, now))
        self.assertTrue(slot_fits(cfg, "rack1", 60, now))

    def test_after_a_skip_with_nobody_to_check_no_help_is_posted(self):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.scheduled_and_approved(["vps1", "ms1", "rack2", "rack-laptop", "rack1"])
        s.ok("vps1", "going_down")
        clock.advance(1201)
        out = ch.tick()
        h = [m for m in of_type(out, "help") if m["data"]["reason"] == "overdue"][0]
        req = of_type(out, "check_request")[0]
        s.ok("rack1", "check_result", re=req["id"], data={"machine": "vps1", "pass": False, "evidence": {"reachable": True}})
        # Make every other machine unable to check: nobody is left once vps1 is skipped.
        for m in ("rack1", "rack2", "rack-laptop", "ms1"):
            ch.referee.state.phase[m] = "down"
            ch.referee.state.overdue[m] = 1
        out = s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        self.assertEqual(of_type(out["derived"], "help"), [])

    def test_the_person_waits_only_briefly_for_the_announced_check(self):
        from relay.simrun import READ_CHECK_S, AutoPerson
        clock, ch, s, h, req = self.late_vps1()
        person = AutoPerson(ch)
        person.act()
        self.assertEqual(person.wake_at, h["ts"] + READ_CHECK_S)
        clock.advance(61)
        person.act()
        self.assertEqual([a["re"] for a in ch.store.messages("test") if a["type"] == "answer"], [h["id"]])

    def test_a_result_without_re_to_an_overdue_request_is_no_verdict_in_the_report(self):
        from relay.report import collect
        clock, ch, s, h, req = self.late_vps1()
        s.ok("rack1", "check_result", re=None, data={"machine": "vps1", "pass": False, "evidence": {"reachable": False}})
        d = {m["name"]: m for m in collect(ch.cfg, ch.store, ch.run)["machines"]}
        self.assertEqual((d["vps1"]["checks"], d["vps1"]["failed_checks"]), (0, 0))


class AfterVerify7(unittest.TestCase):
    """Defects the verification of the review fixes found, each pinned."""

    late_vps1 = AfterBatch4.late_vps1

    def test_re_asks_go_to_another_checker_replace_each_other_and_stop(self):
        clock, ch, s, h, req = self.late_vps1()
        s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        checkers = []
        for _ in range(6):
            clock.advance(601)
            for r in of_type(ch.tick(), "check_request"):
                checkers.append(r["to"][0])
        self.assertEqual(len(checkers), 3)  # MAX_REASKS, then it is left to the person
        self.assertNotEqual(checkers[0], "rack1")  # rack1 let the kept request time out
        open_reqs = [r for r in ch.state()["check_requests"] if r["machine"] == "vps1"]
        self.assertEqual(len(open_reqs), 1)  # each re-ask replaced the one before

    def test_with_no_fit_a_running_window_still_holds(self):
        from relay.rules import job_hold, slot_fits
        cfg = config(FIVE + """
[[job]]
name = "nightly"
runs_on = "rack1"
needs = ["vps1"]
at_utc = "03:45"
minutes = 120

[[job]]
name = "evening"
runs_on = "rack1"
needs = ["vps1"]
at_utc = "17:50"
minutes = 10
""")
        day = 1_800_000_000 - 1_800_000_000 % 86400
        self.assertFalse(slot_fits(cfg, "vps1", 720, day + 4 * 3600))
        hold = job_hold(cfg, "vps1", 720, day + 4 * 3600)  # 04:00, inside nightly
        self.assertEqual((hold[0], hold[2]), ("nightly", day + 5 * 3600 + 50 * 60))  # its end plus the margin
        self.assertIsNone(job_hold(cfg, "vps1", 720, day + 6 * 3600))  # between windows: nothing to protect


class FixedLastSlot(unittest.TestCase):
    """The person chose ms1 last for the real day (last_slots in relay.example.toml)."""

    def test_the_example_config_puts_ms1_last(self):
        import os
        from relay.config import loads
        with open(os.path.join(os.path.dirname(__file__), "..", "relay.example.toml")) as f:
            cfg = loads(f.read())
        self.assertEqual(cfg.rules.last_slots, ["ms1"])
        self.assertEqual(Referee(cfg).fixed_slots(), {"ms1": 5})

    def test_agents_are_told_the_fixed_slot_but_not_why(self):
        clock = SimClock()
        from relay.config import loads
        cfg = loads(DEFAULT_CONFIG)
        cfg.rules.last_slots = ["ms1"]
        world = SimWorld(homelab(clock), clock, [], [])
        ch = channel(cfg, clock=clock)
        for me, line in (("ms1", "ms1 claims slot 5."), ("vps1", "The other machines claim slots 1-4.")):
            agent = Agent(me, cfg, LocalClient(ch, world, me), SimDriver(world, me), lambda m, c: "", clock=clock)
            system = agent.prompt(agent.prepare().ctx, None)[0]["content"]
            self.assertIn("The person fixed these slots before the day: ms1 slot 5", system)
            self.assertIn(line, system)
            self.assertNotIn("hub", system.split("fixed these slots")[1].split("\n")[0])
        self.assertEqual(ch.state()["fixed_slots"], {"ms1": 5})

    def test_a_scripted_day_keeps_the_fixed_slot(self):
        from relay.config import loads
        cfg = loads(DEFAULT_CONFIG)
        cfg.rules.last_slots = ["rack2"]  # rack2 would rather go first
        res = run_sim("clean", lambda m: ScriptedModel("clean"), cfg=cfg)
        self.assertEqual(res.outcome, "done")
        self.assertEqual(res.order[-1], "rack2")
        self.assertEqual(res.refused.get("fixed_slot", 0), 0)


class RestartWithApply(unittest.TestCase):
    """The person chose: ms1's update step restarts it, so its agent needs no model answer mid-outage."""

    def test_the_configs_restart_ms1_within_apply(self):
        import os
        from relay.config import loads
        with open(os.path.join(os.path.dirname(__file__), "..", "relay.example.toml")) as f:
            cfg = loads(f.read())
        self.assertEqual([m.name for m in cfg.machines if m.restart_with_apply], ["ms1"])
        self.assertEqual([m.name for m in loads(DEFAULT_CONFIG).machines if m.restart_with_apply], ["ms1"])

    def test_the_sim_restarts_ms1_when_its_install_ends_and_asks_nobody(self):
        for c in (1, 5):
            asked = []

            def factory(m):
                inner = ScriptedModel("clean")

                def model(messages, ctx):
                    asked.append((m, ctx["now"]))
                    return inner(messages, ctx)
                return model

            res = run_sim("clean", factory, concurrency=c, seed=0)
            self.assertEqual(res.outcome, "done")
            ev = [e for e in res.events if e["machine"] == "ms1"]
            applied = [e for e in ev if e["what"] == "applied"][0]
            reboot = [e for e in ev if e["what"] == "reboot"][0]
            booted = [e for e in ev if e["what"] == "booted"][0]
            self.assertEqual(reboot["t"], applied["t"] + applied["seconds"])  # no agent turn in between
            self.assertEqual(len([e for e in ev if e["what"] == "reboot"]), 1)
            self.assertEqual([a for a in asked if applied["t"] < a[1] < booted["t"]], [], f"concurrency {c}")

    def test_the_apply_result_says_the_machine_restarts(self):
        clock = SimClock()
        world = SimWorld(homelab(clock), clock, [], [])
        world.machines["ms1"].restart_with_apply = True
        out = world.apply_updates("ms1")
        self.assertEqual((out["restarts"], out["reboot_required"]), (True, False))
        clock.advance(out["back_in_s"] - world.machines["ms1"].reboot_s)
        world.tick()
        self.assertFalse(world.machines["ms1"].up)
        clock.advance(world.machines["ms1"].reboot_s)
        world.tick()
        self.assertTrue(world.machines["ms1"].up)
        self.assertEqual(world.status("ms1")["reboot_required"], False)

    def test_the_real_driver_leaves_the_macos_update_to_the_person(self):
        # The milestone-6 critique found that a macOS update needs a volume owner's password and, with
        # FileVault on, the person at the console after the restart: on ms1 it is the person's step.
        from relay.config import loads
        from relay.drivers import RealDriver
        cfg = loads(DEFAULT_CONFIG)
        self.assertTrue(RealDriver("ms1", cfg).apply_updates()["would_restart"])  # dry run
        self.assertNotIn("would_restart", RealDriver("rack1", cfg).apply_updates())
        calls = []
        d = RealDriver("ms1", cfg, dry_run=False, priv=["echo"])
        d.manager = "macos"
        d._priv = lambda sub, timeout: calls.append(sub) or {"ok": True}
        out = d.apply_updates()
        self.assertEqual((calls, out["person_step"]), ([], True))

    def test_the_agent_is_told_not_to_reboot_ms1(self):
        clock = SimClock()
        from relay.config import loads
        cfg = loads(DEFAULT_CONFIG)
        world = SimWorld(homelab(clock), clock, [], [])
        ch = channel(cfg, clock=clock)
        prompts = {}
        for me in ("ms1", "rack1"):
            agent = Agent(me, cfg, LocalClient(ch, world, me), SimDriver(world, me), lambda m, c: "", clock=clock)
            prompts[me] = agent.prompt(agent.prepare().ctx, None)[0]["content"]
        self.assertIn("on ms1 it also restarts the machine: do not reboot it yourself", prompts["ms1"])
        self.assertIn("apply_updates, reboot if required, then post back.", prompts["rack1"])

    def test_a_bad_value_is_refused(self):
        from relay.config import ConfigError, loads
        with self.assertRaises(ConfigError):
            loads(DEFAULT_CONFIG.replace("restart_with_apply = true", 'restart_with_apply = "yes"'))


class RestartReview(unittest.TestCase):
    """What the review of restart_with_apply found, pinned."""

    def test_a_reboot_cancels_a_pending_restart(self):
        clock = SimClock()
        world = SimWorld(homelab(clock), clock, [], [])
        world.machines["ms1"].restart_with_apply = True
        world.apply_updates("ms1")
        clock.advance(600)
        world.reboot("ms1")
        clock.advance(2000)
        world.tick()
        self.assertEqual([e["what"] for e in world.events if e["machine"] == "ms1"], ["applied", "reboot", "booted"])

    def test_ms1_may_reboot_only_after_a_rollback(self):
        from relay.config import loads
        cfg = loads(DEFAULT_CONFIG)
        ch = channel(cfg)
        s = Script(ch)
        s.scheduled_and_approved(["ms1", "vps1", "rack2", "rack-laptop", "rack1"])
        s.ok("ms1", "going_down")
        ok, why = may_act(ch.referee, "ms1", "reboot")
        self.assertFalse(ok)
        self.assertIn("apply_updates restarts ms1 itself", why)
        self.assertTrue(may_act(ch.referee, "rack1", "apply_updates")[0] is False)
        s.ok("ms1", "rollback")
        self.assertTrue(may_act(ch.referee, "ms1", "reboot")[0])

    def test_a_privileged_call_that_times_out_is_a_failure_not_a_crash(self):
        from relay.drivers import _run
        p = _run(["sleep", "5"], timeout=0.2)
        self.assertEqual(p.returncode, 124)
        self.assertIn("timed out", p.stderr)


class ModelKey(unittest.TestCase):
    """A model server that needs a key (oMLX after its setup): the simulation's model lookup sends it too."""

    def test_the_model_lookup_sends_the_key(self):
        import http.server
        import threading
        from relay.cli import _first_model

        seen = []

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                seen.append(self.headers.get("Authorization"))
                ok = self.headers.get("Authorization") == "Bearer k1"
                body = b'{"data": [{"id": "m1"}]}' if ok else b"{}"
                self.send_response(200 if ok else 401)
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = http.server.HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/v1"
            self.assertEqual(_first_model(url, "k1"), "m1")
            with self.assertRaises(SystemExit):
                _first_model(url)
            self.assertEqual(seen, ["Bearer k1", None])
        finally:
            srv.shutdown()
            srv.server_close()
