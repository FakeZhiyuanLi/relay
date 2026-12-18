"""Each channel rule refuses what it should and allows what it should (milestone 2)."""

import unittest

from helpers import ORDER, Clock, Script, channel, config

from relay.channel import Channel, replay_state
from relay.protocol import InvalidMessage
from relay.rules import may_act, snapshot
from relay.store import Store


class LeaseRule(unittest.TestCase):
    def setUp(self):
        self.ch = channel()
        self.s = Script(self.ch)

    def test_second_claim_on_a_slot_is_refused_and_threads_to_the_holder(self):
        first = self.s.ok("rack2", "propose", data={"slot": 1})
        out = self.s.refused("rack-laptop", "propose", "lease", data={"slot": 1})
        self.assertEqual(out["message"]["re"], first["message"]["id"])
        self.assertEqual(out["message"]["to"], ["rack-laptop"])
        self.assertEqual([{k: r[k] for k in ("slot", "machine", "start", "minutes")} for r in self.ch.state()["schedule"]],
                         [{"slot": 1, "machine": "rack2", "start": None, "minutes": None}])

    def test_reproposing_moves_the_claim_and_frees_the_old_slot(self):
        self.s.ok("rack2", "propose", data={"slot": 1})
        # Moving to another slot needs data.move: a proposal meant as a note must not move a claim.
        self.s.refused("rack2", "propose", "slot_move", data={"slot": 2, "start": "02:00", "minutes": 30})
        self.s.ok("rack2", "propose", data={"slot": 2, "start": "02:00", "minutes": 30, "move": True})
        self.s.ok("rack-laptop", "propose", data={"slot": 1})
        st = self.ch.state()
        self.assertEqual([(r["slot"], r["machine"]) for r in st["schedule"]], [(1, "rack-laptop"), (2, "rack2")])
        self.assertEqual(st["version"], 3)

    def test_holder_may_repropose_its_own_slot(self):
        self.s.ok("rack2", "propose", data={"slot": 1})
        self.s.ok("rack2", "propose", data={"slot": 1, "start": "03:00"})
        self.assertEqual(self.ch.state()["schedule"][0]["start"], "03:00")

    def test_slot_out_of_range_is_malformed(self):
        with self.assertRaises(InvalidMessage):
            self.s.send("rack2", "propose", data={"slot": 6})
        with self.assertRaises(InvalidMessage):
            self.s.send("rack2", "propose", data={"slot": 1, "start": "25:00"})
        self.assertEqual(len(self.ch.store.rejects("test")), 2)


class ScheduleAndApproval(unittest.TestCase):
    def setUp(self):
        self.ch = channel()
        self.s = Script(self.ch)

    def test_all_agree_triggers_one_approve_request(self):
        for i, m in enumerate(ORDER, start=1):
            self.s.ok(m, "propose", data={"slot": i})
        v = self.ch.state()["version"]
        derived = []
        for m in ORDER:
            derived += self.s.ok(m, "agree", data={"version": v})["derived"]
        reqs = [d for d in derived if d["type"] == "approve_request"]
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0]["to"], ["person"])
        self.assertEqual(reqs[0]["data"]["version"], v)
        self.assertEqual([r["machine"] for r in reqs[0]["data"]["schedule"]], ORDER)
        # A repeated agree does not ask again.
        again = self.s.ok("ms1", "agree", data={"version": v})
        self.assertEqual(again["derived"], [])

    def test_agree_to_an_old_version_is_refused(self):
        self.s.ok("rack2", "propose", data={"slot": 1})
        self.s.ok("vps1", "propose", data={"slot": 2})
        self.s.refused("rack2", "agree", "stale_version", data={"version": 1})
        self.s.ok("rack2", "agree", data={"version": 2})

    def test_no_approve_request_until_every_machine_holds_a_slot(self):
        for i, m in enumerate(ORDER[:4], start=1):
            self.s.ok(m, "propose", data={"slot": i})
        v = self.ch.state()["version"]
        for m in ORDER:
            out = self.s.ok(m, "agree", data={"version": v})
            self.assertEqual(out["derived"], [])

    def test_approval_must_match_the_requested_version(self):
        v = self.s.schedule()
        self.s.refused("person", "approved", "stale_version", data={"version": v - 1})
        self.s.approve(v)
        self.s.refused("person", "approved", "locked", data={"version": v})

    def test_approval_without_request_is_refused(self):
        self.s.ok("rack2", "propose", data={"slot": 1})
        self.s.refused("person", "approved", "stale_version", data={"version": 1})

    def test_schedule_is_locked_after_approval(self):
        self.s.scheduled_and_approved()
        self.s.refused("rack2", "propose", "locked", data={"slot": 1})

    def test_a_new_proposal_after_request_needs_a_new_request(self):
        v = self.s.schedule()
        self.s.ok("ms1", "propose", data={"slot": 5, "start": "09:00"})
        self.s.refused("person", "approved", "stale_version", data={"version": v})
        v2 = self.ch.state()["version"]
        derived = []
        for m in ORDER:
            derived += self.s.ok(m, "agree", data={"version": v2})["derived"]
        self.assertEqual([d["data"]["version"] for d in derived if d["type"] == "approve_request"], [v2])
        self.s.approve(v2)


class GoingDown(unittest.TestCase):
    def setUp(self):
        self.ch = channel()
        self.s = Script(self.ch)

    def test_not_before_approval(self):
        self.s.schedule()
        self.s.refused("rack2", "going_down", "not_approved")

    def test_checker_first_holds_the_next_slot(self):
        self.s.scheduled_and_approved()
        self.s.refused("rack-laptop", "going_down", "checker_first")
        self.s.ok("rack2", "going_down")
        self.s.refused("rack-laptop", "going_down", "checker_first")
        out = self.s.ok("rack2", "back")
        self.s.refused("rack-laptop", "going_down", "checker_first")
        req = out["derived"][0]
        self.s.ok("rack-laptop", "check_result", re=req["id"], data={"machine": "rack2", "pass": True, "evidence": {"ssh": "ok"}})
        self.assertEqual(self.ch.state()["open_slot"], 2)
        self.s.ok("rack-laptop", "going_down")

    def test_failed_check_keeps_the_next_slot_closed(self):
        self.s.scheduled_and_approved()
        self.s.patch("rack2", passes=False)
        self.assertEqual(self.ch.state()["phases"]["rack2"], "failed")
        self.s.refused("rack-laptop", "going_down", "checker_first")

    def test_owner_only(self):
        self.s.scheduled_and_approved()
        self.s.refused("rack-laptop", "going_down", "owner_only", data={"machine": "rack2"})
        self.s.ok("rack2", "going_down", data={"machine": "rack2"})
        self.s.refused("rack-laptop", "back", "owner_only", data={"machine": "rack2"})
        self.s.refused("vps1", "rollback", "owner_only", data={"machine": "rack2"})
        with self.assertRaises(InvalidMessage):
            self.s.send("rack2", "back", data={"machine": "nope"})

    def test_bad_phases(self):
        self.s.scheduled_and_approved()
        self.s.refused("rack2", "back", "bad_phase")
        self.s.refused("rack2", "rollback", "bad_phase")
        self.s.ok("rack2", "going_down")
        self.s.refused("rack2", "going_down", "bad_phase")
        self.s.ok("rack2", "back")
        self.s.refused("rack2", "back", "bad_phase")

    def test_done_machine_cannot_go_down_again(self):
        self.s.scheduled_and_approved()
        self.s.patch("rack2")
        self.s.refused("rack2", "going_down", "bad_phase")


class OneMachineDown(unittest.TestCase):
    def setUp(self):
        self.ch = channel()
        self.s = Script(self.ch)
        self.s.scheduled_and_approved(["vps1", "rack1", "rack2", "rack-laptop", "ms1"])

    def test_late_rollback_waits_while_a_dependent_machine_is_down(self):
        self.s.patch("vps1")
        self.s.ok("rack1", "going_down")
        # rack1's backup pull fails after vps1 passed: vps1 may not go down while rack1 is down.
        self.s.refused("vps1", "rollback", "one_machine_down")
        req = self.s.ok("rack1", "back")["derived"][0]
        out = self.s.ok("vps1", "rollback")
        self.assertEqual(self.ch.state()["phases"]["vps1"], "down")
        # vps1's slot is open again, so the run waits for vps1's new check.
        self.assertEqual(self.ch.state()["open_slot"], 1)
        self.s.ok("rack1", "evidence", re=out["message"]["id"], data={"evidence": {"backup_pull": "exit 23"}})
        self.s.ok("vps1", "back")
        self.s.ok("rack1", "check_result", data={"machine": "vps1", "pass": True, "evidence": {"backup_pull": "exit 0"}})
        self.s.ok("vps1", "check_result", re=req["id"], data={"machine": "rack1", "pass": True, "evidence": {"http": 200}})
        self.s.ok("rack2", "going_down")

    def test_unrelated_machine_may_roll_back_while_another_is_down(self):
        ch = channel()
        s = Script(ch)
        s.scheduled_and_approved()  # rack2, rack-laptop, vps1, rack1, ms1
        s.patch("rack2")
        s.ok("rack-laptop", "going_down")
        s.ok("rack2", "rollback")  # rack2 and rack-laptop do not depend on each other
        self.assertEqual(ch.state()["down"], ["rack-laptop", "rack2"])

    def test_going_down_guard(self):
        # With slots in order, checker_first already keeps related machines apart; the rule is a
        # second guard. Put rack1 down by hand to see it refuse on its own.
        self.s.patch("vps1")
        self.ch.referee.state.phase["ms1"] = "down"
        self.s.refused("rack1", "going_down", "one_machine_down")

    def test_the_rule_can_be_turned_off(self):
        ch = channel(config(one_machine_down=False))
        s = Script(ch)
        s.scheduled_and_approved(["vps1", "rack1", "rack2", "rack-laptop", "ms1"])
        s.patch("vps1")
        s.ok("rack1", "going_down")
        s.ok("vps1", "rollback")


class Checks(unittest.TestCase):
    def setUp(self):
        self.ch = channel()
        self.s = Script(self.ch)
        self.s.scheduled_and_approved()
        self.s.ok("rack2", "going_down")
        self.req = self.s.ok("rack2", "back")["derived"][0]

    def test_check_request_goes_to_the_checker(self):
        self.assertEqual(self.req["type"], "check_request")
        self.assertEqual(self.req["to"], ["rack-laptop"])
        self.assertEqual(self.req["data"], {"machine": "rack2", "attempt": 1, "kind": "back"})

    def test_only_the_checker_may_report(self):
        self.s.refused("vps1", "check_result", "not_checker", data={"machine": "rack2", "pass": True, "evidence": {"a": 1}})
        self.s.refused("rack2", "check_result", "not_checker", data={"machine": "rack2", "pass": True, "evidence": {"a": 1}})

    def test_evidence_is_required(self):
        self.s.refused("rack-laptop", "check_result", "no_evidence", data={"machine": "rack2", "pass": True})
        self.s.refused("rack-laptop", "check_result", "no_evidence", data={"machine": "rack2", "pass": True, "evidence": {}})

    def test_no_check_pending(self):
        self.s.ok("rack-laptop", "check_result", data={"machine": "rack2", "pass": True, "evidence": {"a": 1}})
        self.s.refused("rack-laptop", "check_result", "no_check_pending", data={"machine": "rack2", "pass": True, "evidence": {"a": 1}})

    def test_failed_check_then_rollback_then_a_new_check(self):
        self.s.ok("rack-laptop", "check_result", data={"machine": "rack2", "pass": False, "evidence": {"http": 502}})
        self.assertEqual(self.ch.state()["phases"]["rack2"], "failed")
        self.s.ok("rack2", "rollback")
        req2 = self.s.ok("rack2", "back")["derived"][0]
        self.assertEqual(req2["data"]["attempt"], 2)
        self.s.ok("rack-laptop", "check_result", data={"machine": "rack2", "pass": True, "evidence": {"http": 200}})
        st = self.ch.state()
        self.assertEqual(st["phases"]["rack2"], "done")
        self.assertEqual(st["rollbacks"]["rack2"], 1)


class Citations(unittest.TestCase):
    def setUp(self):
        self.ch = channel()
        self.s = Script(self.ch)
        self.p = self.s.ok("vps1", "propose", data={"slot": 1, "start": "06:10"})["message"]["id"]

    def test_object_needs_re_and_a_rule_or_evidence(self):
        self.s.refused("rack1", "object", "cite", body="no")
        self.s.refused("rack1", "object", "cite", re=self.p, body="no")
        self.s.refused("rack1", "object", "cite", re=self.p, data={"rule": "  "})
        self.s.ok("rack1", "object", re=self.p, data={"rule": "backup window 06:15 UTC"})
        self.s.ok("rack1", "object", re=self.p, data={"evidence": {"backup_pull": "06:15"}})

    def test_evidence_needs_re_and_data(self):
        self.s.refused("rack1", "evidence", "cite", data={"evidence": {"a": 1}})
        self.s.refused("rack1", "evidence", "cite", re=self.p)
        self.s.ok("rack1", "evidence", re=self.p, data={"evidence": {"a": 1}})

    def test_unknown_re_is_malformed(self):
        with self.assertRaises(InvalidMessage):
            self.s.send("rack1", "object", re=9999, data={"rule": "x"})


class Senders(unittest.TestCase):
    def setUp(self):
        self.ch = channel()
        self.s = Script(self.ch)

    def test_agents_cannot_send_channel_or_person_types(self):
        for t in ("check_request", "refused", "timeout", "approve_request", "approved", "answer", "stop"):
            self.s.refused("rack2", t, "sender", data={"version": 1})

    def test_person_sends_only_person_types(self):
        self.s.refused("person", "propose", "sender", data={"slot": 1})

    def test_from_cannot_be_spoofed(self):
        with self.assertRaises(InvalidMessage):
            self.s.send("rack2", "survey", **{"from": "vps1"})
        out = self.s.ok("rack2", "survey", **{"from": "rack2"})
        self.assertEqual(out["message"]["from"], "rack2")

    def test_shape_limits(self):
        with self.assertRaises(InvalidMessage):
            self.s.send("rack2", "survey", body="x" * 2049)
        with self.assertRaises(InvalidMessage):
            self.s.send("rack2", "survey", data={"blob": "x" * 5000})
        with self.assertRaises(InvalidMessage):
            self.s.send("rack2", "survey", to=["somebody"])
        with self.assertRaises(InvalidMessage):
            self.s.send("rack2", "survey", extra=1)
        with self.assertRaises(InvalidMessage):
            self.s.send("rack2", "survey", expects={"from": ["vps1"], "types": ["agree"], "within_s": 1})


class RoundLimit(unittest.TestCase):
    def setUp(self):
        self.ch = channel()
        self.s = Script(self.ch)

    def test_stubborn_reproposals_become_help(self):
        self.s.ok("rack2", "propose", data={"slot": 1})
        helps = []
        # The first refusal is a slip, not a round; each repeat is a round.
        for _ in range(5):
            out = self.s.refused("rack-laptop", "propose", "lease", data={"slot": 1})
            helps += [d for d in out["derived"] if d["type"] == "help"]
        self.assertEqual(len(helps), 1)
        h = helps[0]
        self.assertEqual(h["data"]["rounds"], 4)
        self.assertEqual(h["data"]["parties"], ["rack-laptop", "rack2"])
        self.assertIn("person", h["to"])
        # The thread now waits for the person.
        self.s.refused("rack-laptop", "propose", "round_limit", data={"slot": 1})
        self.s.refused("rack2", "object", "round_limit", re=h["re"], data={"rule": "lease"})
        # Other threads go on.
        self.s.ok("vps1", "propose", data={"slot": 3})
        # The person answers; the thread opens again.
        self.s.ok("person", "answer", re=h["id"], body="rack-laptop takes slot 2.")
        self.assertEqual(self.ch.state()["help_open"], [])
        self.s.ok("rack-laptop", "propose", data={"slot": 2})

    def test_repeated_objections_count_as_rounds(self):
        p = self.s.ok("vps1", "propose", data={"slot": 1})["message"]["id"]
        derived = []
        # Several agents raising the same point once is not a loop.
        for m in ("rack1", "ms1", "rack2", "rack-laptop"):
            derived += self.s.ok(m, "object", re=p, data={"rule": "backup window"})["derived"]
        self.assertEqual(derived, [])
        # Coming back to it again and again is: rack1 and ms1 have objected before.
        for i in range(4):
            derived += self.s.ok("rack1" if i % 2 == 0 else "ms1", "object", re=p, data={"rule": "backup window"})["derived"]
        self.assertEqual([d["type"] for d in derived], ["help"])
        self.assertEqual(derived[0]["data"]["parties"], ["ms1", "rack-laptop", "rack1", "rack2", "vps1"])

    def test_three_rounds_are_allowed(self):
        p = self.s.ok("vps1", "propose", data={"slot": 1})["message"]["id"]
        for _ in range(3):
            out = self.s.ok("rack1", "object", re=p, data={"rule": "backup window"})
            self.assertEqual(out["derived"], [])

    def test_answer_must_reply_to_help(self):
        p = self.s.ok("vps1", "propose", data={"slot": 1})["message"]["id"]
        self.s.refused("person", "answer", "cite", re=p, body="hi")
        self.s.refused("person", "answer", "cite", body="hi")

    def test_budget_refusals_are_not_rounds(self):
        ch = channel(config(message_budget=2))
        s = Script(ch)
        p = s.ok("vps1", "propose", data={"slot": 1})["message"]["id"]
        s.ok("rack1", "object", re=p, data={"rule": "x"})
        s.ok("rack1", "object", re=p, data={"rule": "x"})
        for _ in range(5):
            out = s.refused("rack1", "object", "budget", re=p, data={"rule": "x"})
            self.assertEqual(out["derived"], [])


class Budgets(unittest.TestCase):
    def test_budget_counts_accepted_and_refused_attempts(self):
        ch = channel(config(message_budget=3))
        s = Script(ch)
        s.ok("rack2", "survey")
        s.refused("rack2", "agree", "stale_version", data={"version": 7})
        out = s.ok("rack2", "survey")
        self.assertEqual([d["data"]["reason"] for d in out["derived"] if d["type"] == "help"], ["budget"])
        n = len(ch.store.messages("test"))
        s.refused("rack2", "survey", "budget")
        s.refused("rack2", "survey", "budget")
        self.assertEqual(len(ch.store.messages("test")), n)  # budget refusals are not logged
        self.assertEqual(len([r for r in ch.store.rejects("test") if "budget" in r["error"]]), 2)
        self.assertEqual(ch.state()["sent"]["rack2"], 3)
        s.ok("vps1", "survey")


class Deadlines(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.ch = channel(clock=self.clock)
        self.s = Script(self.ch)

    def test_missed_expects_becomes_a_timeout_for_all(self):
        p = self.s.ok(
            "vps1", "propose", data={"slot": 1}, expects={"from": ["rack1", "ms1"], "types": ["agree", "object"], "within_s": 60}
        )["message"]["id"]
        self.s.ok("rack1", "object", re=p, data={"rule": "backup window"})
        self.clock.advance(59)
        self.assertEqual(self.ch.tick(), [])
        self.clock.advance(2)
        out = self.ch.tick()
        self.assertEqual(len(out), 1)
        t = out[0]
        self.assertEqual((t["type"], t["to"], t["re"]), ("timeout", ["all"], p))
        self.assertEqual(t["data"]["missing"], ["ms1"])
        self.assertEqual(self.ch.tick(), [])  # only once

    def test_reply_with_re_satisfies_and_without_re_does_not(self):
        p = self.s.ok("vps1", "survey", expects={"from": ["rack1"], "types": ["survey"], "within_s": 30})["message"]["id"]
        self.s.ok("rack1", "survey")  # no re: not an answer to p
        self.clock.advance(31)
        self.assertEqual([t["re"] for t in self.ch.tick()], [p])
        q = self.s.ok("vps1", "survey", expects={"from": ["rack1"], "types": ["survey"], "within_s": 30})["message"]["id"]
        self.s.ok("rack1", "survey", re=q)
        self.clock.advance(31)
        self.assertEqual(self.ch.tick(), [])

    def test_wrong_type_does_not_satisfy(self):
        p = self.s.ok("vps1", "survey", expects={"from": ["rack1"], "types": ["agree"], "within_s": 30})["message"]["id"]
        self.s.ok("rack1", "object", re=p, data={"rule": "x"})
        self.clock.advance(31)
        self.assertEqual([t["data"]["missing"] for t in self.ch.tick()], [["rack1"]])

    def test_checker_deadline(self):
        self.s.scheduled_and_approved()
        self.s.ok("rack2", "going_down")
        self.s.ok("rack2", "back")
        self.clock.advance(601)
        out = self.ch.tick()
        self.assertEqual([(t["data"]["kind"], t["data"]["missing"]) for t in out if t["type"] == "timeout"], [("expects", ["rack-laptop"])])

    def test_check_result_closes_the_checker_deadline(self):
        self.s.scheduled_and_approved()
        self.s.patch("rack2")
        self.clock.advance(5000)
        # The approval request was answered and rack2 is done: only rack-laptop, whose slot is now
        # open, is late to start.
        out = self.ch.tick()
        self.assertEqual([(t["data"]["kind"], t["data"]["missing"]) for t in out if t["type"] == "timeout"], [("slot", ["rack-laptop"])])

    def test_back_deadline_after_going_down(self):
        self.s.scheduled_and_approved()
        self.s.ok("rack2", "going_down")
        self.clock.advance(1201)
        out = self.ch.tick()
        self.assertEqual([(t["data"]["kind"], t["data"]["missing"], t["data"]["types"]) for t in out if t["type"] == "timeout"], [("down", ["rack2"], ["back", "rollback"])])

    def test_rollback_deadline_after_failed_check(self):
        self.s.scheduled_and_approved()
        self.s.patch("rack2", passes=False)
        self.clock.advance(1201)
        out = self.ch.tick()
        self.assertEqual([(t["data"]["kind"], t["data"]["missing"]) for t in out if t["type"] == "timeout"], [("failed", ["rack2"])])

    def test_approval_deadline(self):
        self.s.schedule()
        self.clock.advance(1801)
        out = self.ch.tick()
        self.assertEqual([(t["data"]["missing"], t["data"]["types"]) for t in out if t["type"] == "timeout"], [(["person"], ["approved"])])

    def test_stop_cancels_deadlines_and_refuses_agents(self):
        self.s.ok("vps1", "survey", expects={"from": ["rack1"], "types": ["evidence"], "within_s": 30})
        self.s.ok("person", "stop", body="enough")
        self.clock.advance(100)
        self.assertEqual(self.ch.tick(), [])
        self.s.refused("rack1", "survey", "stopped")
        self.assertTrue(self.ch.state()["stopped"])


class FullDay(unittest.TestCase):
    def test_a_whole_patch_day_in_order(self):
        ch = channel()
        s = Script(ch)
        for m in ORDER:
            s.ok(m, "survey", data={"updates": 10, "reboot": True})
        s.scheduled_and_approved()
        for m in ORDER:
            s.patch(m)
        st = ch.state()
        self.assertTrue(all(p == "done" for p in st["phases"].values()))
        self.assertIsNone(st["open_slot"])
        self.assertEqual(st["expecting"], [])


class Replay(unittest.TestCase):
    def test_state_rebuilt_from_the_log_matches(self):
        clock = Clock()
        store = Store(":memory:")
        ch = channel(store=store, clock=clock)
        s = Script(ch)
        s.ok("rack2", "propose", data={"slot": 1})
        for _ in range(5):
            s.refused("rack-laptop", "propose", "lease", data={"slot": 1})
        help_id = ch.state()["help_open"][0]
        s.ok("person", "answer", re=help_id, body="take 2")
        for i, m in enumerate(ORDER[1:], start=2):
            s.ok(m, "propose", data={"slot": i})
        v = ch.state()["version"]
        for m in ORDER:
            s.ok(m, "agree", data={"version": v})
        s.approve(v)
        s.patch("rack2", passes=False)
        s.ok("rack2", "rollback")
        s.ok("rack2", "back")
        clock.advance(10_000)
        ch.tick()
        before = ch.state()

        again = Channel(ch.cfg, store, "test", clock=clock)
        self.assertEqual(again.state(), before)
        self.assertEqual(snapshot(again.referee), snapshot(ch.referee))
        self.assertEqual(replay_state(ch.cfg, store.messages("test")), {k: v for k, v in before.items() if k not in ("run", "tool")})
        # The restarted channel keeps enforcing: the replayed lease still holds.
        Script(again).refused("rack2", "going_down", "bad_phase")

    def test_runs_are_separate(self):
        store = Store(":memory:")
        a = channel(store=store, run="a")
        Script(a).ok("rack2", "propose", data={"slot": 1})
        b = channel(store=store, run="b")
        Script(b).ok("rack-laptop", "propose", data={"slot": 1})
        self.assertEqual(a.state()["schedule"][0]["machine"], "rack2")


class MayAct(unittest.TestCase):
    def test_actions_only_in_the_own_slot(self):
        ch = channel()
        s = Script(ch)
        ref = ch.referee
        self.assertFalse(may_act(ref, "rack2", "apply_updates")[0])
        self.assertFalse(may_act(ref, "rack2", "reboot")[0])
        self.assertTrue(may_act(ref, "rack2", "list_updates")[0])
        s.scheduled_and_approved()
        self.assertFalse(may_act(ref, "rack2", "apply_updates")[0])
        s.ok("rack2", "going_down")
        self.assertTrue(may_act(ref, "rack2", "apply_updates")[0])
        self.assertTrue(may_act(ref, "rack2", "reboot")[0])
        self.assertFalse(may_act(ref, "rack-laptop", "apply_updates")[0])
        self.assertFalse(may_act(ref, "rack2", "rollback")[0])
        s.ok("rack2", "rollback")
        self.assertTrue(may_act(ref, "rack2", "rollback")[0])
        self.assertFalse(may_act(ref, "rack2", "apply_updates")[0])
        self.assertTrue(may_act(ref, "rack-laptop", "check", "rack2")[0])
        self.assertFalse(may_act(ref, "vps1", "check", "rack2")[0])
        s.ok("person", "stop")
        self.assertFalse(may_act(ref, "rack2", "list_updates")[0])


if __name__ == "__main__":
    unittest.main()
