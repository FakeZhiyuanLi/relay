"""Stage A pass 2 review, rules and hub half: items 4, 5 and 7, survey facts, the allowed reboots, the down spans
in the summary and the tool index (batch 1); the approval brief and the survey warnings (batch 2)."""

import unittest
from unittest import mock

from helpers import FIVE, ORDER, Clock, Script, channel, config

from relay.channel import Channel, replay_state
from relay.config import ConfigError, loads
from relay.protocol import InvalidMessage, normalize
from relay.rules import (OPEN_STATES, SURVEY_FACT_KEYS, Referee, apply_opened_change, may_act_summary, snapshot)
from relay.store import Store

JOB = FIVE + """
[[job]]
name = "backup-pull"
runs_on = "rack1"
needs = ["vps1"]
at_utc = "09:00"
minutes = 10
"""

T0 = 1_800_000_000.0  # 08:00 UTC


def of_type(out, mtype):
    return [m for m in out if m["type"] == mtype]


def agree_all(s, ch, order=ORDER):
    v = ch.state()["version"]
    out = []
    for m in order:
        out += s.ok(m, "agree", data={"version": v})["derived"]
    return v, out


class GuardIsAFloor(unittest.TestCase):
    def test_an_agents_short_guess_does_not_shrink_the_job_guard(self):
        clock = Clock()
        ch = channel(config(JOB), clock=clock)
        s = Script(ch)
        s.ok("vps1", "propose", data={"slot": 1, "minutes": 10})
        for i, m in enumerate(["rack2", "rack-laptop", "rack1", "ms1"], start=2):
            s.ok(m, "propose", data={"slot": i})
        v, _ = agree_all(s, ch, ["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        s.approve(v)
        self.assertEqual(ch.state()["expected_minutes"]["vps1"], 30)
        clock.advance(40 * 60)  # 08:40: 10 + 5 would fit before 09:00, 30 + 5 does not
        out = s.refused("vps1", "going_down", "job_window")
        self.assertIn("30-minute slot", out["message"]["body"])

    def test_measured_patch_minutes_above_the_guard_count(self):
        cfg = config(JOB)
        cfg.machine("vps1").patch_minutes = 45
        ch = channel(cfg)
        Script(ch).schedule()
        self.assertEqual(ch.state()["expected_minutes"]["vps1"], 45)

    def test_warns_when_minutes_come_only_from_an_agent(self):
        ch = channel(config(JOB))
        s = Script(ch)
        for i, m in enumerate(ORDER, start=1):
            s.ok(m, "propose", data={"slot": i, "minutes": 20})
        _, out = agree_all(s, ch)
        warnings = of_type(out, "approve_request")[0]["data"]["warnings"]
        self.assertTrue(any("slot 1 (rack2): 20 minutes is the agent's guess (no patch_minutes); 30 assumed" in w
                            for w in warnings), warnings)

    def test_no_guess_warning_when_patch_minutes_are_set(self):
        cfg = config(JOB)
        for m in cfg.machines:
            m.patch_minutes = 25
        ch = channel(cfg)
        s = Script(ch)
        for i, m in enumerate(ORDER, start=1):
            s.ok(m, "propose", data={"slot": i, "minutes": 20})
        _, out = agree_all(s, ch)
        self.assertFalse(any("guess" in w for w in of_type(out, "approve_request")[0]["data"]["warnings"]))

    def test_warns_when_a_slot_ends_close_to_a_job_it_is_needed_for(self):
        clock = Clock()
        ch = channel(config(JOB), clock=clock)
        s = Script(ch)
        # vps1 runs 08:10-08:40 (30 min); the window opens 09:00: 15 min of slack after the 5-minute margin.
        s.ok("vps1", "propose", data={"slot": 1, "start": "08:10"})
        for i, m in enumerate(["rack2", "rack-laptop", "rack1", "ms1"], start=2):
            s.ok(m, "propose", data={"slot": i})
        _, out = agree_all(s, ch, ["vps1", "rack2", "rack-laptop", "rack1", "ms1"])
        warnings = of_type(out, "approve_request")[0]["data"]["warnings"]
        self.assertTrue(any("slot 1 (vps1) is projected to end 08:40 UTC, 15 min before backup-pull" in w
                            for w in warnings), warnings)


class PinnedStarts(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.ch = channel(config(FIVE, pin_starts=["ms1"]), clock=self.clock)
        self.s = Script(self.ch)

    def test_a_pinned_slot_waits_for_its_approved_projection(self):
        v = self.s.scheduled_and_approved()
        pin = self.ch.state()["pinned_starts"]["ms1"]
        self.assertEqual(pin, T0 + 4 * 30 * 60)  # four 30-minute slots before it
        self.assertEqual(self.ch.state()["starts_at"]["ms1"], pin)
        for m in ["rack2", "rack-laptop", "vps1", "rack1"]:
            self.s.patch(m)  # each takes no time
        out = self.s.refused("ms1", "going_down", "too_early")
        self.assertIn("approved to start at 10:00 UTC", out["message"]["body"])
        self.clock.advance(4 * 30 * 60 - 30)  # within START_GRACE_S
        self.s.ok("ms1", "going_down")
        self.assertEqual(v, self.ch.state()["approved"])

    def test_unpinned_slots_still_open_as_soon_as_the_previous_passes(self):
        self.s.scheduled_and_approved()
        self.s.patch("rack2")
        self.s.ok("rack-laptop", "going_down")

    def test_an_agreed_start_wins_over_the_pin(self):
        for i, m in enumerate(ORDER, start=1):
            self.s.ok(m, "propose", data={"slot": i, **({"start": "08:05"} if m == "ms1" else {})})
        v, _ = agree_all(self.s, self.ch)
        self.s.approve(v)
        self.assertNotIn("ms1", self.ch.state()["pinned_starts"])

    def test_the_pin_replays(self):
        self.s.scheduled_and_approved()
        fresh = Referee(self.ch.cfg)
        for m in self.ch.store.messages("test"):
            fresh.apply(m)
        self.assertEqual(snapshot(fresh), snapshot(self.ch.referee))

    def test_pin_starts_must_name_machines(self):
        with self.assertRaises(ConfigError):
            loads(FIVE.replace("[rules]", '[rules]\npin_starts = ["nope"]'))


class BackDeadlineWaitsForThePerson(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.ch = channel(config(FIVE), clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved()
        self.s.ok("rack2", "going_down")
        self.within = self.ch.cfg.rules.back_within_s

    def deadline(self):
        return [e["deadline"] for e in self.ch.state()["expecting"] if e["kind"] == "down"][0]

    def test_a_help_while_down_and_its_answer_move_the_back_deadline(self):
        self.clock.advance(600)
        help_ = self.s.ok("rack2", "help", to=["person"], body="install at the console, please")
        self.assertEqual(self.deadline(), T0 + 600 + self.within)
        self.clock.advance(900)
        self.s.ok("person", "answer", re=help_["message"]["id"], body="installing now")
        self.assertEqual(self.deadline(), T0 + 1500 + self.within)
        self.clock.advance(self.within - 1)
        self.assertEqual(of_type(self.ch.tick(), "timeout"), [])
        self.clock.advance(2)
        self.assertEqual(len(of_type(self.ch.tick(), "timeout")), 1)

    def test_an_overdue_machine_is_not_extended(self):
        self.clock.advance(self.within + 1)
        self.ch.tick()
        self.s.ok("rack2", "help", to=["person"], body="still installing")
        self.assertIn("rack2", self.ch.state()["overdue"])
        self.assertEqual([e for e in self.ch.state()["expecting"] if e["kind"] == "down"], [])

    def test_the_moved_deadline_replays(self):
        self.clock.advance(600)
        self.s.ok("rack2", "help", to=["person"], body="x")
        fresh = Referee(self.ch.cfg)
        for m in self.ch.store.messages("test"):
            fresh.apply(m)
        self.assertEqual(snapshot(fresh), snapshot(self.ch.referee))


class OneApplyPerSlot(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.store = Store(":memory:")
        self.ch = channel(config(FIVE), store=self.store, clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved()
        self.s.ok("rack2", "going_down")

    def may_apply(self, ch=None):
        ch = ch or self.ch
        return may_act_summary(ch.state(), ch.cfg, "rack2", "apply_updates")

    def test_a_second_apply_is_refused_after_an_ok_one(self):
        self.assertTrue(self.may_apply()[0])
        self.clock.advance(5)
        rid = self.ch.log_action("rack2", {"action": "apply_updates", "ok": True,
                                           "result": {"ok": True, "dry_run": True, "would_apply": 495}})["id"]
        ok, why = self.may_apply()
        self.assertFalse(ok)
        self.assertIn(f"you already applied in this slot (action {rid}", why)

    def test_an_apply_that_changed_nothing_may_be_tried_again(self):
        self.ch.log_action("rack2", {"action": "apply_updates", "ok": False,
                                     "result": {"ok": False, "error": "apply_failed", "changed": False}})
        self.assertTrue(self.may_apply()[0])

    def test_an_apply_that_failed_partway_counts(self):
        self.ch.log_action("rack2", {"action": "apply_updates", "ok": False,
                                     "result": {"ok": False, "error": "apply_failed", "changed": True}})
        self.assertFalse(self.may_apply()[0])

    def test_the_refusal_survives_a_hub_restart(self):
        self.ch.log_action("rack2", {"action": "apply_updates", "ok": True, "result": {"ok": True}})
        again = Channel(self.ch.cfg, self.store, "test", clock=self.clock)
        self.assertFalse(self.may_apply(again)[0])

    def test_the_tool_facts_are_not_part_of_the_replayed_state(self):
        self.ch.log_action("rack2", {"action": "apply_updates", "ok": True, "result": {"ok": True}})
        live = self.ch.state()
        self.assertIn("rack2", live["tool"]["applied_in_slot"])
        self.assertNotIn("tool", replay_state(self.ch.cfg, self.store.messages("test")))


class OneApplyPerSlotTxnShapes(unittest.TestCase):
    """relay-priv's txn is the transaction id (str) after a real apply and a summary (dict) in a failure (C10)."""

    def setUp(self):
        self.clock = Clock()
        self.ch = channel(config(FIVE), clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved()
        self.s.ok("rack2", "going_down")

    def may_apply(self):
        return may_act_summary(self.ch.state(), self.ch.cfg, "rack2", "apply_updates")

    def test_a_real_apply_with_a_txn_id_counts(self):
        self.ch.log_action("rack2", {"action": "apply_updates", "ok": True,
                                     "result": {"ok": True, "applied": 492, "reboot_required": True,
                                                "txn": "20261217T061500Z-rack2", "seconds": 640}})
        ok, why = self.may_apply()
        self.assertFalse(ok)
        self.assertIn("ok): do not apply again", why)

    def test_a_failure_with_an_open_txn_summary_counts(self):
        self.ch.log_action("rack2", {"action": "apply_updates", "ok": False,
                                     "result": {"ok": False, "error": "timeout", "state": None,
                                                "txn": {"id": "t1", "state": "applying"}}})
        ok, why = self.may_apply()
        self.assertFalse(ok)
        self.assertIn("failed after changing the machine", why)

    def test_transaction_open_counts(self):
        self.ch.log_action("rack2", {"action": "apply_updates", "ok": False,
                                     "result": {"ok": False, "error": "transaction_open",
                                                "txn": {"id": "t0", "state": "applied"}}})
        self.assertFalse(self.may_apply()[0])

    def test_a_closed_txn_or_a_person_step_does_not_count(self):
        self.ch.log_action("rack2", {"action": "apply_updates", "ok": False,
                                     "result": {"ok": False, "error": "apply_failed", "changed": False,
                                                "txn": {"id": "t1", "state": "done"}}})
        self.ch.log_action("rack2", {"action": "apply_updates", "ok": False,
                                     "result": {"ok": False, "person_step": True, "error": "the person installs",
                                                "dry_run": True}})
        self.assertTrue(self.may_apply()[0])
        self.assertEqual(self.ch.state()["tool"], {"applied_in_slot": {}})

    def test_an_apply_before_this_going_down_does_not_count(self):
        self.s.ok("rack2", "back")
        self.ch.log_action("rack2", {"action": "apply_updates", "ok": True, "result": {"ok": True, "txn": "a"}})
        self.clock.advance(10)
        self.s.ok("rack2", "rollback")  # down again, but for a rollback: apply_updates is not allowed then anyway
        self.assertEqual(self.ch.state()["tool"]["applied_in_slot"], {})

    def test_the_helper_never_fails_on_odd_records(self):
        for rec in ({}, {"result": None}, {"result": "x"}, {"result": {"txn": 5}}, {"result": {"txn": {"state": 3}}},
                    {"result": {"state": ["applied"]}}):
            self.assertFalse(apply_opened_change(rec), rec)
        for st in OPEN_STATES:
            self.assertTrue(apply_opened_change({"result": {"state": st}}))
            self.assertTrue(apply_opened_change({"result": {"txn": {"state": st}}}))


class SurveyFacts(unittest.TestCase):
    """S1, rules part: the code-filled survey keys are kept per machine, typed, and replay the same."""

    FACTS = {"updates": 495, "reboot_required": False, "restart_expected": True, "manager": "dnf",
             "guests": ["podman containers: 3"], "guests_unknown": [], "list_error": "", "priv_error": "",
             "priv": {"installed": True, "sha256": "d1a1", "matches_checkout": True}, "dry_run": True,
             "system_pending": None}

    def setUp(self):
        self.ch = channel(config(FIVE))
        self.s = Script(self.ch)

    def test_the_survey_facts_are_in_the_state(self):
        self.s.ok("rack-laptop", "survey", body="495 updates",
                  data={**self.FACTS, "reported": {"updates": 999}, "note": "the model's own words"})
        facts = self.ch.state()["survey_facts"]
        self.assertEqual(facts, {"rack-laptop": self.FACTS})
        self.assertEqual(set(SURVEY_FACT_KEYS), set(self.FACTS))

    def test_the_latest_survey_wins_and_keeps_only_its_own_keys(self):
        self.s.ok("rack2", "survey", data={"updates": 4, "guests": ["incus:web"]})
        self.s.ok("rack2", "survey", data={"updates": 0})
        self.assertEqual(self.ch.state()["survey_facts"]["rack2"], {"updates": 0})

    def test_a_survey_without_facts_is_kept_empty(self):
        self.s.ok("vps1", "survey", body="no data")
        self.assertEqual(self.ch.state()["survey_facts"], {"vps1": {}})

    def test_the_facts_replay(self):
        self.s.ok("rack-laptop", "survey", data=self.FACTS)
        self.s.ok("rack2", "survey", data={"updates": 4, "guests": ["incus:a", "incus:b"]})
        live = self.ch.state()
        live.pop("run")
        live.pop("tool")
        self.assertEqual(replay_state(self.ch.cfg, self.ch.store.messages("test")), live)

    def test_the_code_filled_keys_are_typed(self):
        good = normalize({"type": "survey", "data": self.FACTS}, "rack2", ORDER)
        self.assertEqual(good["data"], self.FACTS)
        normalize({"type": "survey", "data": {"updates": None, "list_error": None, "priv": None}}, "rack2", ORDER)
        normalize({"type": "survey", "data": {"updates": 7, "system_pending": 4, "manager": "macos"}}, "ms1", ORDER)
        for bad in ({"guests": 3}, {"guests": "incus:a"}, {"guests": [1]}, {"guests": ["x"] * 21},
                    {"guests_unknown": [None]}, {"updates": "495"}, {"updates": -1}, {"updates": True},
                    {"reboot_required": "no"}, {"restart_expected": 1}, {"dry_run": "true"}, {"manager": 5},
                    {"list_error": ["x"]}, {"priv_error": {"e": 1}}, {"priv": "ok"}, {"guests": ["x" * 301]},
                    {"system_pending": "4"}, {"system_pending": -1}, {"system_pending": True},
                    {"system_pending": 4.0}):
            with self.assertRaises(InvalidMessage, msg=bad):
                normalize({"type": "survey", "data": bad}, "rack2", ORDER)

    def test_other_survey_keys_are_free(self):
        # The model's own values are moved under data.reported by the runtime; other keys stay as they were.
        normalize({"type": "survey", "data": {"reported": {"guests": 3}, "allow_reboot": "maybe", "count": "x"}},
                  "rack2", ORDER)


class DownSpans(unittest.TestCase):
    """D1/C7: the summary says when and with which message each machine last went down."""

    def setUp(self):
        self.clock = Clock()
        self.ch = channel(config(FIVE), clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved()

    def test_going_down_and_rollback_set_the_span(self):
        st = self.ch.state()
        self.assertEqual((st["down_since"], st["down_msg"]), ({}, {}))
        self.clock.advance(60)
        gd = self.s.ok("rack2", "going_down")["message"]
        st = self.ch.state()
        self.assertEqual(st["down_since"], {"rack2": T0 + 60})
        self.assertEqual(st["down_msg"], {"rack2": gd["id"]})
        self.clock.advance(300)
        self.s.ok("rack2", "back")
        self.assertEqual(self.ch.state()["down_msg"], {"rack2": gd["id"]})  # the span's start stays after back
        self.clock.advance(60)
        rb = self.s.ok("rack2", "rollback")["message"]
        st = self.ch.state()
        self.assertEqual((st["down_since"]["rack2"], st["down_msg"]["rack2"]), (T0 + 420, rb["id"]))

    def test_the_span_replays(self):
        self.s.ok("rack2", "going_down")
        live = self.ch.state()
        replayed = replay_state(self.ch.cfg, self.ch.store.messages("test"))
        self.assertEqual((replayed["down_since"], replayed["down_msg"]), (live["down_since"], live["down_msg"]))


class AllowReboot(unittest.TestCase):
    """D2(d): the person allows a machine's reboot with guests running, on the approval or in an answer."""

    def setUp(self):
        self.clock = Clock()
        self.ch = channel(config(FIVE), clock=self.clock)
        self.s = Script(self.ch)

    def test_the_approval_names_the_machines(self):
        v = self.s.schedule()
        self.s.ok("person", "approved", data={"version": v, "allow_reboot": ["rack-laptop", "rack2"]})
        self.assertEqual(self.ch.state()["allow_reboot"], ["rack-laptop", "rack2"])

    def test_no_allowance_by_default(self):
        self.s.scheduled_and_approved()
        self.assertEqual(self.ch.state()["allow_reboot"], [])

    def test_the_approval_must_name_participants(self):
        v = self.s.schedule()
        for bad in (["nope"], "rack2", [1], ["rack2", "rack2"], True):
            with self.assertRaises(InvalidMessage, msg=bad):
                self.ch.post({"type": "approved", "to": ["all"], "data": {"version": v, "allow_reboot": bad}}, "person")
        self.assertIsNone(self.ch.state()["approved"])
        self.s.ok("person", "approved", data={"version": v, "allow_reboot": []})
        self.assertEqual(self.ch.state()["allow_reboot"], [])

    def test_an_answer_to_that_machines_help_allows_it(self):
        self.s.scheduled_and_approved()
        h = self.s.ok("rack-laptop", "help", to=["person"], body="3 podman containers run: may I reboot?")
        self.s.ok("person", "answer", re=h["message"]["id"], body="yes", data={"allow_reboot": True})
        self.assertEqual(self.ch.state()["allow_reboot"], ["rack-laptop"])

    def test_a_plain_answer_does_not_allow_it(self):
        self.s.scheduled_and_approved()
        h = self.s.ok("rack-laptop", "help", to=["person"], body="may I reboot?")
        self.s.ok("person", "answer", re=h["message"]["id"], body="not now", data={"allow_reboot": False})
        self.assertEqual(self.ch.state()["allow_reboot"], [])

    def test_allow_reboot_answers_only_a_machines_own_help(self):
        # The overdue help is the channel's, not rack2's: an allowance there would name nobody.
        self.s.scheduled_and_approved()
        self.s.ok("rack2", "going_down")
        self.clock.advance(self.ch.cfg.rules.back_within_s + 1)
        helps = [m for m in self.ch.tick() if m["type"] == "help"]
        self.assertEqual(helps[0]["data"]["reason"], "overdue")
        out = self.s.refused("person", "answer", "cite", re=helps[0]["id"],
                             data={"decision": "wait", "allow_reboot": True})
        self.assertIn("help from a machine's agent", out["message"]["data"]["reason"])
        self.s.ok("person", "answer", re=helps[0]["id"], data={"decision": "wait", "allow_reboot": False})
        self.assertEqual(self.ch.state()["allow_reboot"], [])

    def test_answer_allow_reboot_must_be_a_boolean(self):
        for bad in ("yes", 1, 0, ["rack2"]):
            with self.assertRaises(InvalidMessage, msg=bad):
                normalize({"type": "answer", "re": 3, "data": {"allow_reboot": bad}}, "person", ORDER)

    def test_the_allowance_replays(self):
        v = self.s.schedule()
        self.s.ok("person", "approved", data={"version": v, "allow_reboot": ["rack2"]})
        h = self.s.ok("rack-laptop", "help", to=["person"], body="guests")
        self.s.ok("person", "answer", re=h["message"]["id"], data={"allow_reboot": True})
        fresh = Referee(self.ch.cfg)
        for m in self.ch.store.messages("test"):
            fresh.apply(m)
        self.assertEqual(snapshot(fresh), snapshot(self.ch.referee))
        self.assertEqual(fresh.summary()["allow_reboot"], ["rack2", "rack-laptop"])


class MinutesSource(unittest.TestCase):
    """R4a: which input sets a slot's expected minutes (for the approval brief)."""

    def test_each_source(self):
        cfg = config(FIVE)
        cfg.machine("vps1").patch_minutes = 45
        ch = channel(cfg)
        s = Script(ch)
        s.ok("rack2", "propose", data={"slot": 1, "minutes": 50})
        s.ok("rack-laptop", "propose", data={"slot": 2, "minutes": 10})
        s.ok("vps1", "propose", data={"slot": 3, "minutes": 20})
        src = {m: ch.referee.minutes_source(m) for m in ("rack2", "rack-laptop", "vps1", "ms1")}
        self.assertEqual(src, {"rack2": "agreed", "rack-laptop": "guard", "vps1": "patch_minutes", "ms1": "guard"})
        self.assertEqual(ch.state()["expected_minutes"]["rack-laptop"], 30)


class ApprovalBrief(unittest.TestCase):
    """APP (C2, C3, C11): the approve_request carries a brief the channel computes from logged messages only."""

    GUESTS = [f"incus:c{i}" for i in range(7)]

    def setUp(self):
        self.clock = Clock()
        self.ch = channel(config(JOB), clock=self.clock)
        self.s = Script(self.ch)

    def request(self, order=ORDER, starts=None):
        for i, m in enumerate(order, start=1):
            data = {"slot": i}
            if starts and m in starts:
                data["start"] = starts[m]
            self.s.ok(m, "propose", data=data)
        _, out = agree_all(self.s, self.ch, order)
        return of_type(out, "approve_request")[0]

    def test_overlap_with_each_job_window_is_computed_by_the_channel(self):
        # rack-laptop runs 09:00-09:30 over backup-pull, which does not need it; vps1, which it needs, comes after.
        req = self.request(["rack2", "ms1", "rack-laptop", "vps1", "rack1"])
        rows = req["data"]["machines"]
        self.assertEqual(list(rows), ["rack2", "ms1", "rack-laptop", "vps1", "rack1"])  # slot order
        self.assertEqual(rows["rack-laptop"]["job_overlaps"],
                         [{"job": "backup-pull", "window": "09:00-09:10", "overlap_minutes": 10, "needs_machine": False}])
        self.assertIn("Overlaps backup-pull 09:00-09:10 UTC by 10 min (the job does not need rack-laptop)", req["body"])
        self.assertEqual(rows["vps1"]["job_overlaps"], [])
        self.assertEqual(rows["vps1"]["projected"], "09:30-10:00")

    def test_a_machine_the_job_needs_is_held_past_it(self):
        req = self.request(["rack2", "vps1", "rack-laptop", "rack1", "ms1"])
        vps1 = req["data"]["machines"]["vps1"]
        self.assertEqual((vps1["projected"], vps1["job_overlaps"]), ("09:15-09:45", []))
        self.assertIn("slot 2 (vps1) waits for backup-pull until 09:15 UTC", req["data"]["warnings"])

    def test_overlaps_name_the_jobs_that_need_the_machine(self):
        ref = self.ch.referee
        # 08:55-09:05 for vps1 (needed): 5 min; 08:59:30-09:00:30 counts as a whole minute, never as 0.
        self.assertEqual(ref.job_overlaps("vps1", (T0 + 55 * 60, T0 + 65 * 60)),
                         [{"job": "backup-pull", "window": "09:00-09:10", "overlap_minutes": 5, "needs_machine": True}])
        self.assertEqual(ref.job_overlaps("ms1", (T0 + 3570, T0 + 3630))[0]["overlap_minutes"], 1)
        self.assertEqual(ref.job_overlaps("vps1", (T0, T0 + 3600)), [])  # ends as the window opens
        self.assertEqual(ref.job_overlaps("vps1", (None, None)), [])
        # The next day's window counts for a slot that runs past midnight.
        self.assertEqual(ref.job_overlaps("rack2", (T0 + 24 * 3600 + 50 * 60, T0 + 25 * 3600 + 20 * 60))[0]["window"],
                         "09:00-09:10")

    def test_production_machines_reboots_and_guests(self):
        self.s.ok("rack1", "survey", data={"updates": 144, "manager": "apt", "guests": self.GUESTS})
        self.s.ok("vps1", "survey", data={"updates": 85, "manager": "apt", "guests": []})
        req = self.request()
        v = req["data"]["version"]
        rows = req["data"]["machines"]
        self.assertEqual(req["data"]["production"], ["vps1", "rack1"])
        self.assertEqual({k: rows["vps1"][k] for k in ("updates", "reboot_expected", "source", "guests")},
                         {"updates": 85, "reboot_expected": True, "source": "survey", "guests": []})
        self.assertEqual((rows["rack1"]["guests"], rows["rack1"]["allow_reboot"]), (self.GUESTS, False))
        self.assertTrue(rows["rack1"]["reboot_blocked_by_guests"])
        self.assertEqual(req["data"]["reboot_blocked"], ["rack1"])
        self.assertIn("Production: vps1 slot 3", req["body"])
        self.assertIn("guests: incus:c0, incus:c1, incus:c2, +4 more", req["body"])
        self.assertIn("touch /var/lib/relay-priv/allow-reboot", req["body"])
        self.assertIn(f"relay approve {v} --allow-reboot rack1.", req["body"])
        self.assertNotIn("Dry run on", req["body"])
        self.assertNotIn("stop them", req["body"])  # T1: only the allowance lifts the block
        # The guests text is in the brief only; the warnings do not repeat it (C2).
        self.assertFalse(any("guest" in w or "allow-reboot" in w for w in req["data"]["warnings"]))

    def test_a_machine_without_a_survey_is_unknown(self):
        req = self.request()
        row = req["data"]["machines"]["rack2"]
        self.assertEqual({k: row[k] for k in ("source", "updates", "reboot_expected", "guests", "reboot_blocked_by_guests")},
                         {"source": "unknown", "updates": None, "reboot_expected": None, "guests": None,
                          "reboot_blocked_by_guests": False})
        self.assertIn("Slot 1 rack2: 08:00-08:30 UTC, 30 min (job guard); opens as soon as the schedule is approved. "
                      "No survey: updates, reboot and guests unknown.", req["body"])
        self.assertEqual(req["data"]["production"], ["vps1", "rack1"])

    def test_the_persons_allowance_clears_the_block(self):
        self.s.ok("rack1", "survey", data={"updates": 144, "manager": "apt", "guests": self.GUESTS})
        h = self.s.ok("rack1", "help", to=["person"], body="7 incus containers run on rack1: may it reboot?")
        self.s.ok("person", "answer", re=h["message"]["id"], data={"allow_reboot": True}, body="yes")
        req = self.request()
        row = req["data"]["machines"]["rack1"]
        self.assertEqual((row["allow_reboot"], row["reboot_blocked_by_guests"]), (True, False))
        self.assertEqual(req["data"]["reboot_blocked"], [])
        self.assertIn("reboot allowed by the person", req["body"])
        self.assertNotIn("Reboot refused", req["body"])

    def test_no_block_without_a_reboot(self):
        self.s.ok("rack1", "survey", data={"updates": 0, "manager": "apt", "guests": self.GUESTS})
        self.assertEqual(self.request()["data"]["reboot_blocked"], [])

    def test_a_dry_run_needs_only_the_allowance(self):
        from relay.rules import DRY_ALLOW_TEXT

        self.s.ok("rack-laptop", "survey", data={"updates": 488, "manager": "dnf", "dry_run": True,
                                                 "guests": ["podman containers: 3"]})
        req = self.request()
        body = req["body"]
        v = req["data"]["version"]
        self.assertIn("Reboot blocked by running guests on rack-laptop (podman containers: 3); ", body)
        # R-dry-allow (cli_hub_report#1): a dry run is never told to create relay-priv's allow-reboot file.
        self.assertIn(DRY_ALLOW_TEXT.replace("approve N --allow-reboot M", f"approve {v} --allow-reboot rack-laptop"),
                      body)
        self.assertNotIn("touch /var/lib/relay-priv/allow-reboot", body)
        self.assertNotIn("stop them", body)

    def test_r_dry_allow_text(self):
        from relay.rules import DRY_ALLOW_TEXT

        self.assertEqual(DRY_ALLOW_TEXT, "dry run: allow it with relay approve N --allow-reboot M (before approval) or "
                                         "relay answer HELP_ID --allow-reboot (after approval). Do not stop any guest "
                                         "and do not create the allow-reboot file in a dry run.")

    def test_a_real_and_a_dry_machine_get_their_own_text(self):
        from relay.rules import DRY_ALLOW_TEXT

        self.s.ok("rack1", "survey", data={"updates": 144, "manager": "apt", "dry_run": False, "guests": self.GUESTS})
        self.s.ok("rack-laptop", "survey", data={"updates": 488, "manager": "dnf", "dry_run": True,
                                                 "guests": ["podman containers: 3"]})
        req = self.request()
        body, v = req["body"], req["data"]["version"]
        self.assertEqual(req["data"]["reboot_blocked"], ["rack-laptop", "rack1"])  # slot order
        self.assertIn("as root on rack1, run touch /var/lib/relay-priv/allow-reboot before its slot", body)
        self.assertIn(f"Allow it at approval: relay approve {v} --allow-reboot rack1.", body)
        self.assertIn(DRY_ALLOW_TEXT.replace("approve N --allow-reboot M", f"approve {v} --allow-reboot rack-laptop"),
                      body)
        self.assertIn(f"One approval allows them all: relay approve {v} --allow-reboot rack-laptop,rack1.", body)
        self.assertNotIn("stop them", body)

    def test_r_guests_the_brief_blocks_only_with_something_to_apply(self):
        # rules#0 / R-guests: guests block only on apt/dnf with updates to apply (count > 0), an unknown count (the
        # safe side, as the agent gate) or a reboot already required, and not allowed. Never on macOS.
        cfg = config(JOB)
        cfg.machine("ms1").restart_with_apply = True
        self.ch = channel(cfg, clock=self.clock)
        self.s = Script(self.ch)
        g = ["podman containers: 3"]
        self.s.ok("rack2", "survey", data={"manager": "dnf", "guests": g})  # no count: unknown blocks
        self.s.ok("rack-laptop", "survey", data={"updates": 0, "manager": "dnf", "guests": g})
        self.s.ok("vps1", "survey", data={"updates": 0, "manager": "apt", "reboot_required": True, "guests": g})
        self.s.ok("rack1", "survey", data={"updates": 3, "manager": "apt", "guests": g})
        self.s.ok("ms1", "survey", data={"updates": 2, "manager": "macos", "guests": g})  # its install restarts it
        req = self.request()
        rows = req["data"]["machines"]
        self.assertEqual({m: r["reboot_blocked_by_guests"] for m, r in rows.items()},
                         {"rack2": True, "rack-laptop": False, "vps1": True, "rack1": True, "ms1": False})
        self.assertEqual(req["data"]["reboot_blocked"], ["rack2", "vps1", "rack1"])
        self.assertIn("Slot 2 rack-laptop: ", req["body"])
        self.assertIn("guests: podman containers: 3 (nothing to apply and no reboot pending: they do not block it).",
                      req["body"])
        line = next(x for x in req["body"].split("\n") if "rack2:" in x and x.startswith("Slot"))
        self.assertIn("Unknown updates", line)
        self.assertIn("(update count unknown: they block it until the person allows the reboot).", line)
        v = req["data"]["version"]
        for m in ("rack2", "vps1", "rack1"):  # T1: one text per machine, the same as relay status and the console
            self.assertIn(f"Reboot blocked by running guests on {m} (podman containers: 3). Allow it at approval: "
                          f"relay approve {v} --allow-reboot {m}.", req["body"])
            self.assertIn(f"as root on {m}, run touch", req["body"])
        self.assertIn(f"One approval allows them all: relay approve {v} --allow-reboot rack2,vps1,rack1.", req["body"])

    # m6 sweep, T1 (round3#0, safety#1, safety#2, realday#0): only the allowance lifts a guests block (K1), so the
    # brief never offers "stop them" as a way round it, and a dry run is never told to stop a guest.
    def test_m6_t1_the_real_brief_says_only_the_allowance_lifts_the_block(self):
        self.s.ok("rack2", "survey", data={"updates": 5, "manager": "dnf", "dry_run": False, "guests": ["incus:web1"]})
        req = self.request()
        v = req["data"]["version"]
        self.assertIn(
            f"Reboot blocked by running guests on rack2 (incus:web1). Allow it at approval: relay approve {v} "
            "--allow-reboot rack2. Either stop the guests before its slot (then no file is needed), or keep them "
            "running and, as root on rack2, run touch /var/lib/relay-priv/allow-reboot before its slot.", req["body"])
        self.assertNotIn("stop them", req["body"])

    def test_m6_t1_the_dry_brief_never_asks_to_stop_a_guest(self):
        self.s.ok("rack2", "survey", data={"updates": 5, "manager": "dnf", "dry_run": True, "guests": ["incus:web1"]})
        req = self.request()
        v = req["data"]["version"]
        self.assertIn(
            f"Reboot blocked by running guests on rack2 (incus:web1); dry run: allow it with relay approve {v} "
            "--allow-reboot rack2 (before approval) or relay answer HELP_ID --allow-reboot (after approval). Do not "
            "stop any guest and do not create the allow-reboot file in a dry run.", req["body"])
        self.assertNotIn("stop them", req["body"])
        self.assertNotIn("touch", req["body"])

    def test_m6_t1_the_text_functions(self):
        from relay.rules import dry_allow_text, real_allow_text

        self.assertEqual(real_allow_text("rack1", "incus:db", 4, approved=True, help_id=17),
                         "Reboot blocked by running guests on rack1 (incus:db). Allow it with: relay answer 17 "
                         "--allow-reboot (approve is no longer possible). Either stop the guests before its slot (then "
                         "no file is needed), or keep them running and, as root on rack1, run touch "
                         "/var/lib/relay-priv/allow-reboot before its slot. Remove it after the day if it was not "
                         "used: sudo rm -f /var/lib/relay-priv/allow-reboot.")
        self.assertEqual(dry_allow_text(4, "rack2", 17),
                         "dry run: allow it with relay approve 4 --allow-reboot rack2 (before approval) or relay "
                         "answer 17 --allow-reboot (after approval). Do not stop any guest and do not create the "
                         "allow-reboot file in a dry run.")

    def test_r_guests_predicate(self):
        from relay.rules import guests_block_reboot

        g = ["incus:web1"]
        cases = [
            ({"manager": "dnf", "guests": g, "updates": 0}, False, False),
            ({"manager": "dnf", "guests": g, "updates": 0, "reboot_required": True}, False, True),
            ({"manager": "apt", "guests": g, "updates": 4}, False, True),
            ({"manager": "apt", "guests": g, "updates": 4}, True, False),  # the person allowed it
            ({"manager": "apt", "guests": [], "updates": 4}, False, False),
            ({"manager": "macos", "guests": g, "updates": 4}, False, False),
            ({"manager": "apt", "guests": g}, False, True),  # no count: unknown blocks (the safe side)
            ({"manager": "apt", "guests": g}, True, False),  # ... unless the person allowed it
            ({"manager": "apt", "guests": g, "pending": None}, False, True),  # a status without a count
            ({"manager": "dnf", "guests": g, "updates": 0, "list_error": "dnf check-upgrade exited 1"}, False, True),
            ({"manager": "dnf", "guests": g, "updates": 0, "list_error": "x"}, True, False),
            ({"manager": "dnf", "guests": g, "pending": 2}, False, True),  # a status
            ({"manager": "dnf", "guests": g, "count": 0}, False, False),  # a listing
        ]
        for facts, allowed, want in cases:
            self.assertIs(guests_block_reboot(facts, allowed), want, (facts, allowed))

    def test_the_expected_reboot(self):
        cfg = config(JOB)
        cfg.machine("ms1").restart_with_apply = True
        ref = Referee(cfg)
        cases = {
            "rack1": ({"updates": 3, "manager": "dnf"}, True),
            "vps1": ({"updates": 0, "manager": "apt", "reboot_required": True}, True),  # one is already pending
            "rack2": ({"updates": 0, "manager": "apt"}, False),
            "rack-laptop": ({"updates": 2, "manager": "macos", "restart_expected": False}, False),
            "ms1": ({"updates": 2, "manager": "macos", "restart_expected": False}, True),  # its install restarts it
        }
        for m, (facts, _) in cases.items():
            ref.state.survey_facts[m] = facts
        self.assertEqual({m: ref.reboot_expected(m) for m in cases}, {m: want for m, (_, want) in cases.items()})
        ref.state.survey_facts["rack1"] = {"updates": 2, "manager": "pkg"}
        self.assertIsNone(ref.reboot_expected("rack1"))
        ref.state.survey_facts["rack1"] = {"manager": "apt"}  # no count
        self.assertIsNone(ref.reboot_expected("rack1"))

    def test_each_slot_says_how_it_opens(self):
        self.ch = channel(config(JOB, pin_starts=["rack1"]), clock=self.clock)
        self.s = Script(self.ch)
        rows = self.request(starts={"vps1": "10:00"})["data"]["machines"]
        self.assertEqual(rows["rack2"]["opens"], "as soon as the schedule is approved")
        self.assertEqual(rows["rack-laptop"]["opens"],
                         "as soon as rack2 passes its check: it may start before its projected time")
        self.assertEqual(rows["vps1"]["opens"], "at 10:00 UTC (agreed), after rack-laptop passes its check")
        self.assertEqual(rows["rack1"]["opens"],
                         "after vps1 passes its check, not before its projected start at approval (pinned)")
        self.assertEqual((rows["rack1"]["minutes_from"], rows["rack1"]["expected_minutes"]), ("guard", 30))

    def test_survey_warnings(self):
        self.s.ok("vps1", "survey", data={"updates": 85, "manager": "apt",
                                          "priv_error": "relay-priv is not allowed through sudo here"})
        self.s.ok("rack2", "survey", data={"updates": 4, "manager": "dnf", "dry_run": True,
                                           "priv": {"installed": False, "sha256": None, "matches_checkout": None}})
        self.s.ok("rack1", "survey", data={"updates": 4, "manager": "apt", "dry_run": True,
                                           "priv": {"installed": True, "sha256": "00aa11bb22", "matches_checkout": False},
                                           "guests_unknown": ["incus list refused for this account; counted from processes"]})
        self.s.ok("rack-laptop", "survey", data={"updates": 4, "manager": "dnf", "dry_run": True,
                                                 "priv": {"installed": True, "sha256": "d1a1", "matches_checkout": True}})
        req = self.request()
        mine = [w for w in req["data"]["warnings"] if "relay-priv" in w or "containers or VMs" in w]
        self.assertEqual(mine, [  # slot order
            "rack2: relay-priv is not installed (a dry run does not need it; the real day does)",
            "vps1: relay-priv did not answer at its survey (relay-priv is not allowed through sudo here); its apply "
            "will fail until the person fixes it",
            "rack1: the installed relay-priv (sha256 00aa11bb) differs from the one relay expects (RELAY_PRIV_SHA256): "
            "a --for-real start would be refused",
            "rack1: could not tell whether containers or VMs run (incus list refused for this account; counted from "
            "processes)",
        ])
        self.assertEqual(req["data"]["machines"]["vps1"]["priv_error"], "relay-priv is not allowed through sudo here")
        self.assertEqual(req["data"]["machines"]["rack1"]["guests_unknown"],
                         ["incus list refused for this account; counted from processes"])
        self.assertEqual(req["data"]["reboot_blocked"], [])  # unknown guests only warn
        self.assertIn("Note: ", req["body"])

    def test_the_brief_is_derived_from_the_messages(self):
        self.s.ok("rack1", "survey", data={"updates": 144, "manager": "apt", "guests": self.GUESTS,
                                           "guests_unknown": ["x"]})
        h = self.s.ok("rack-laptop", "help", to=["person"], body="guests")
        self.s.ok("person", "answer", re=h["message"]["id"], data={"allow_reboot": True})
        req = self.request()
        msgs = self.ch.store.messages("test")
        fresh = Referee(self.ch.cfg)
        for m in msgs:
            if m["id"] < req["id"]:
                fresh.apply(m)
        lines, brief = fresh.approval_brief()
        self.assertEqual({k: req["data"][k] for k in brief}, brief)
        self.assertEqual(fresh.warnings(), req["data"]["warnings"])
        self.assertTrue(all(line in req["body"] for line in lines))
        live = self.ch.state()
        live.pop("run")
        live.pop("tool")
        self.assertEqual(replay_state(self.ch.cfg, msgs), live)

    def test_the_body_is_capped_and_the_data_is_whole(self):
        self.s.ok("rack1", "survey", data={"updates": 144, "manager": "apt", "guests": self.GUESTS})
        with mock.patch("relay.rules.BRIEF_MAX", 300):
            req = self.request()
        self.assertLessEqual(len(req["body"]), 300)
        self.assertTrue(req["body"].endswith("... (the rest is in data.machines and data.warnings)"))
        self.assertEqual(req["data"]["reboot_blocked"], ["rack1"])
        self.assertEqual(len(req["data"]["machines"]), 5)


if __name__ == "__main__":
    unittest.main()
