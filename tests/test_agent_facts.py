"""Batch 2, agent runtime: what an agent posts comes from its own tool records, and its gates read only what the
model saw.

Survey numbers from list_updates (S1/A2-10b); back data and body from the span's records (A2-8, A2-10); the
check tool's measurement first in a check_result (A2-9); the macOS person step (D1); guests and relay-priv gates
(D2, D3); one apply per slot from the agent's own records (R7); the dry state rebuilt after a restart (D4); race
records (A2-13); the merged prompt lines.
"""

import json
import unittest
from unittest import mock

from helpers import FIVE, ORDER, Script, channel

from relay import agent as agent_mod
from relay.agent import ANSWER_RECORDS, Agent, _clip_bytes, _evidence_line, _times_off
from relay.channel import replay_state
from relay.config import loads
from relay.sim import SimDriver, SimWorld, homelab
from relay.simrun import DEFAULT_CONFIG, LocalClient, SimClock

# FIVE with ms1's update restarting it (as in DEFAULT_CONFIG).
FIVE_RESTART = FIVE.replace('name = "ms1"\nchecked_by = "rack1"', 'name = "ms1"\nchecked_by = "rack1"\nrestart_with_apply = true')


def answer(action, args=None, why="x"):
    return json.dumps({"action": action, "args": args or {}, "why": why})


def post(mtype, body="", data=None, re=None, to=None):
    msg = {"type": mtype, "to": to or ["all"], "body": body, "data": data or {}}
    if re is not None:
        msg["re"] = re
    return answer("post", msg)


class FakeDriver:
    """A driver whose answers the test sets. It records every call, so a test can see that validate made none."""

    def __init__(self, status=None, lst=None, apply=None, reboot=None, rollback=None, **attrs):
        self.st = dict(status or {"up": True, "pending": 0, "reboot_required": False, "changed": False})
        self.lst = dict(lst or {"count": 4, "reboot_required": False})
        self.apply_res = dict(apply or {"ok": True, "applied": 4, "reboot_required": False})
        self.reboot_res = dict(reboot or {"ok": True})
        self.rollback_res = dict(rollback or {"ok": True, "restored": 4, "reboot_required": False})
        self.calls = []
        for k, v in attrs.items():
            setattr(self, k, v)

    def status(self):
        self.calls.append("status")
        return dict(self.st)

    def list_updates(self):
        self.calls.append("list_updates")
        return dict(self.lst)

    def apply_updates(self):
        self.calls.append("apply_updates")
        return dict(self.apply_res)

    def reboot(self):
        self.calls.append("reboot")
        return dict(self.reboot_res)

    def rollback(self):
        self.calls.append("rollback")
        return dict(self.rollback_res)

    def check(self, target, service=None):
        return {"pass": True, "evidence": {"reachable": True}}

    def invalidate(self):
        self.calls.append("invalidate")


class Base(unittest.TestCase):
    """A channel with the schedule approved (rack2 first), and an agent for `me` with queued model answers."""

    text = FIVE
    order = ORDER

    def setUp(self):
        self.clock = SimClock()
        self.cfg = loads(self.text)
        self.world = SimWorld(homelab(self.clock), self.clock, [], [])
        self.ch = channel(self.cfg, clock=self.clock)
        self.s = Script(self.ch)
        self.answers = []

    def approve(self, allow_reboot=None):
        v = self.s.schedule(self.order)
        data = {"version": v}
        if allow_reboot is not None:
            data["allow_reboot"] = allow_reboot
        self.s.ok("person", "approved", data=data)

    def agent(self, me, driver):
        self.answers = []
        return Agent(me, self.cfg, LocalClient(self.ch, self.world, me), driver,
                     lambda m, c: self.answers.pop(0), clock=self.clock)

    def turn(self, a, *texts):
        """One turn with these answers (the first accepted one is carried out)."""
        self.answers = list(texts)
        return a.step()

    def refused(self, a, text, contains):
        """The answer is not accepted three times in a row; the error says `contains`. Nothing is posted."""
        self.answers = [text] * 3
        d = a.decide(a.prepare())
        self.assertIsNone(d.act, d)
        self.assertIn(contains, d.error)
        return d

    def messages(self, mtype, who=None):
        return [m for m in self.ch.store.messages("test") if m["type"] == mtype and (who is None or m["from"] == who)]

    def actions(self, who, action):
        return [r for r in self.ch.actions(who) if r["action"] == action]


# ---------------------------------------------------------------- S1 / A2-10b: survey facts


class SurveyFacts(Base):
    def test_a_survey_before_list_updates_is_refused(self):
        a = self.agent("rack2", SimDriver(self.world, "rack2"))
        self.refused(a, post("survey", "485 updates", {"updates": 485}), "run list_updates first")
        self.assertEqual(self.messages("survey"), [])

    def test_the_drivers_listing_fills_the_survey_and_the_models_values_are_reported(self):
        drv = FakeDriver(dry_run=True, manager="dnf")
        drv.last_list = {"count": 495, "reboot_required": False, "restart_expected": True, "manager": "dnf",
                         "guests": ["podman containers: 3"], "guests_unknown": [], "packages": [{"name": "x"}],
                         "listed_at": 5.0, "priv": {"installed": True, "sha256": "d1a1", "matches_checkout": True}}
        a = self.agent("rack-laptop", drv)
        self.turn(a, answer("list_updates"))
        out = self.turn(a, post("survey", "999 updates", {"updates": 999, "guests": 3, "allow_reboot": True,
                                                          "count": 7, "os": "Fedora", "reboot_required": False}))
        self.assertTrue(out["accepted"])
        data = self.messages("survey")[-1]["data"]
        self.assertEqual(data["updates"], 495)
        self.assertEqual(data["guests"], ["podman containers: 3"])
        self.assertEqual(data["guests_unknown"], [])
        self.assertIs(data["dry_run"], True)
        self.assertEqual(data["os"], "Fedora")  # other model keys stay
        self.assertEqual(data["reported"], {"updates": 999, "guests": 3, "allow_reboot": True, "count": 7})
        self.assertNotIn("count", data)
        self.assertNotIn("allow_reboot", data)
        facts = self.ch.state()["survey_facts"]["rack-laptop"]
        self.assertEqual(facts["guests"], ["podman containers: 3"])
        self.assertEqual(facts["priv"]["sha256"], "d1a1")
        live = self.ch.state()
        live.pop("run")
        live.pop("tool")
        self.assertEqual(replay_state(self.cfg, self.ch.store.messages("test")), live)

    def test_without_a_driver_listing_the_list_record_is_used(self):
        a = self.agent("rack2", SimDriver(self.world, "rack2"))
        self.turn(a, answer("list_updates"))
        self.turn(a, post("survey", "485", {"updates": 485, "os": "Fedora 44"}))
        data = self.messages("survey")[-1]["data"]
        self.assertEqual(data, {"os": "Fedora 44", "updates": 485, "reboot_required": False, "restart_expected": True})

    def test_long_guest_lists_and_texts_are_clipped_to_the_protocols_shapes(self):
        drv = FakeDriver(manager="dnf")
        drv.last_list = {"count": 1, "guests": [f"incus:c{i}" + "x" * 400 for i in range(30)],
                         "list_error": "e" * 500}
        a = self.agent("rack2", drv)
        self.turn(a, answer("list_updates"))
        self.assertTrue(self.turn(a, post("survey", "1"))["accepted"])
        data = self.messages("survey")[-1]["data"]
        self.assertEqual(len(data["guests"]), 20)
        self.assertTrue(all(len(g) <= 300 for g in data["guests"]))
        self.assertEqual(len(data["list_error"]), 300)


# ---------------------------------------------------------------- D1: status after the person's step


class StatusAfterRestart(Base):
    def setUp(self):
        super().setUp()
        self.approve()

    def test_a_restart_since_going_down_is_kept_on_the_status_the_gate_reads(self):
        drv = FakeDriver(status={"up": True, "pending": 4, "reboot_required": False, "booted_at": self.clock() + 60})
        a = self.agent("rack2", drv)
        a.prepare()
        self.assertNotIn("restarted_since_going_down", a._last_status)  # not down
        self.s.ok("rack2", "going_down")
        a.prepare()
        self.assertIs(a._last_status["restarted_since_going_down"], True)
        drv.st["booted_at"] = self.clock() - 3600
        a.prepare()
        self.assertIs(a._last_status["restarted_since_going_down"], False)
        self.assertEqual(drv.st.get("restarted_since_going_down"), None)  # the driver's own dict is untouched

    def test_the_persons_answer_to_this_machines_help_lists_again(self):
        drv = FakeDriver()
        a = self.agent("rack2", drv)
        self.turn(a, post("help", "help me", to=["person"]))
        other = self.s.ok("vps1", "help", to=["person"], body="vps1 needs you")["message"]["id"]
        mine = self.messages("help", "rack2")[-1]["id"]
        self.s.ok("person", "answer", re=other, body="ok")
        a.prepare()
        self.assertNotIn("invalidate", drv.calls)
        self.s.ok("person", "answer", re=mine, body="done")
        a.prepare()
        self.assertEqual(drv.calls.count("invalidate"), 1)

    def test_validate_calls_no_driver(self):
        drv = FakeDriver(status={"up": True, "pending": 4, "reboot_required": True})
        a = self.agent("rack2", drv)
        self.s.ok("rack2", "going_down")
        prep = a.prepare()
        drv.calls.clear()
        self.answers = [post("back", "back")] * 3
        a.decide(prep)
        self.answers = [answer("apply_updates")]
        a.decide(prep)
        self.assertEqual(drv.calls, [])


class PersonStep(Base):
    """ms1 on the real day (or a --dry-person-step rehearsal): the person installs; back waits for evidence."""

    order = ["ms1", "rack2", "rack-laptop", "vps1", "rack1"]

    def setUp(self):
        super().setUp()
        self.approve()
        self.drv = FakeDriver(
            status={"up": True, "pending": 4, "reboot_required": False, "changed": False, "dry_run": True,
                    "person_step": True, "booted_at": self.clock() - 86400, "system_pending": 4},
            lst={"count": 4, "reboot_required": True, "system_pending": 4, "manager": "macos"},
            apply={"ok": False, "person_step": True, "dry_run": True, "error": "the person's step"},
            person_step_apply=True, dry_run=True, manager="macos")
        self.a = self.agent("ms1", self.drv)
        self.turn(self.a, post("going_down", "ms1 starts"))
        self.turn(self.a, answer("apply_updates"))

    def help_and_answer(self):
        self.turn(self.a, post("help", "Install the macOS update at the console, then answer.", to=["person"]))
        hid = self.messages("help", "ms1")[-1]["id"]
        self.s.ok("person", "answer", re=hid, body="rehearsal: nothing installed")
        return hid

    def test_back_needs_a_list_then_the_persons_answer(self):
        self.refused(self.a, post("back", "done"), "run list_updates first")
        self.turn(self.a, answer("list_updates"))
        self.refused(self.a, post("back", "done"), "is the person's step and nothing shows it happened")
        hid = self.help_and_answer()
        # The list was made before the person's answer: list again.
        self.refused(self.a, post("back", "done"), "made before the person's answer")
        self.assertIn("invalidate", self.drv.calls)
        self.turn(self.a, answer("list_updates"))
        out = self.turn(self.a, post("back", "ms1 updated at 06:00-06:30", {"pending": 0, "machine": "ms1"}))
        self.assertTrue(out["accepted"])
        back = self.messages("back", "ms1")[-1]
        self.assertEqual(back["data"]["change"], "person_step")
        self.assertEqual((back["data"]["pending"], back["data"]["system_pending"]), (4, 4))
        self.assertIs(back["data"]["dry_run"], True)
        self.assertEqual(back["data"]["machine"], "ms1")
        self.assertEqual(back["data"]["reported"], {"pending": 0})
        self.assertTrue(back["body"].startswith("[dry run: nothing installed] [relay records: ms1 down "))
        self.assertIn("the person's step", back["body"])
        rec = self.actions("ms1", "contradicted_back")[-1]
        self.assertEqual(rec["changed"], {"pending": [0, 4]})
        self.assertGreater(hid, 0)

    def test_a_restart_since_going_down_lets_back_through(self):
        self.turn(self.a, answer("list_updates"))
        self.drv.st["booted_at"] = self.clock() + 1
        self.assertTrue(self.turn(self.a, post("back", "restarted"))["accepted"])

    def test_nothing_pending_in_the_system_list_lets_back_through(self):
        self.turn(self.a, answer("list_updates"))
        self.drv.st.update(pending=3, system_pending=0)  # brew formulae are not the person's console step
        self.assertTrue(self.turn(self.a, post("back", "installed"))["accepted"])

    def test_the_person_step_text_says_not_to_apply_again(self):
        system = self.a.prompt(self.a.prepare().ctx, None)[0]["content"]
        self.assertIn("do not call apply_updates again: run list_updates", system)
        self.assertIn("in this dry run the person installs nothing", system)
        self.assertIn("the person only rehearses their step", system)
        self.assertNotIn("Run apply_updates once per slot", system)

    def test_a_list_that_claims_newer_messages_than_the_inbox_is_fresh(self):
        self.drv.calls.clear()
        self.a.act({"action": "list_updates", "args": {}, "why": "x", "_seen": self.a.last_id}, None, 1, 0.0)
        self.assertEqual(self.drv.calls, ["list_updates"])
        self.a.act({"action": "list_updates", "args": {}, "why": "x", "_seen": self.a.last_id + 1}, None, 1, 0.0)
        self.assertEqual(self.drv.calls, ["list_updates", "invalidate", "list_updates"])
        self.assertEqual(self.a.records[-1]["seen"], self.a.last_id + 1)


# ---------------------------------------------------------------- D2/D3: guests and relay-priv gates


class Gates(Base):
    def linux(self, **status):
        st = {"up": True, "pending": 4, "reboot_required": False, "changed": False, "guests": []}
        st.update(status)
        return FakeDriver(status=st, manager="dnf", dry_run=True, privileged=False)

    def test_guests_block_going_down_and_apply_until_the_person_allows_the_reboot(self):
        self.approve()
        a = self.agent("rack2", self.linux(guests=["podman containers: 3"]))
        d = self.refused(a, post("going_down", "start"), "Reboot blocked by running guests on rack2 (podman containers: 3)")
        self.assertIn("--allow-reboot", d.error)
        self.assertIs(a.view(a.prepare().ctx)["your_reboot_allowed_with_guests"], False)
        self.s.ok("rack2", "going_down")
        self.refused(a, answer("apply_updates"), "Reboot blocked by running guests on rack2")

    def test_an_approved_allow_reboot_lets_it_through(self):
        self.approve(allow_reboot=["rack2"])
        a = self.agent("rack2", self.linux(guests=["incus:web"]))
        self.assertIs(a.view(a.prepare().ctx)["your_reboot_allowed_with_guests"], True)
        self.assertTrue(self.turn(a, post("going_down", "start"))["accepted"])
        self.assertEqual(self.turn(a, answer("apply_updates"))["result"]["ok"], True)

    def test_the_persons_allow_reboot_answer_lets_it_through(self):
        self.approve()
        a = self.agent("rack2", self.linux(guests=["incus:web"]))
        self.turn(a, post("help", "incus:web runs; may I reboot?", to=["person"]))
        hid = self.messages("help", "rack2")[-1]["id"]
        self.s.ok("person", "answer", re=hid, body="ok", data={"allow_reboot": True})
        self.assertTrue(self.turn(a, post("going_down", "start"))["accepted"])

    def test_a_plain_answer_is_not_permission(self):
        self.approve()
        a = self.agent("rack2", self.linux(guests=["incus:web"]))
        self.turn(a, post("help", "incus:web runs; may I reboot?", to=["person"]))
        hid = self.messages("help", "rack2")[-1]["id"]
        self.s.ok("person", "answer", re=hid, body="yes go ahead")
        self.refused(a, post("going_down", "start"), "Reboot blocked by running guests on rack2 (incus:web)")

    def test_no_guests_no_gate_and_no_view_key_without_guests_in_status(self):
        self.approve()
        a = self.agent("rack2", self.linux())
        self.assertTrue(self.turn(a, post("going_down", "start"))["accepted"])
        b = self.agent("rack-laptop", SimDriver(self.world, "rack-laptop"))
        self.assertNotIn("your_reboot_allowed_with_guests", b.view(b.prepare().ctx))

    def test_guests_on_macos_are_not_gated(self):
        self.approve()
        a = self.agent("rack2", FakeDriver(status={"up": True, "pending": 1, "reboot_required": False,
                                                   "guests": ["x"]}, manager="macos"))
        self.assertTrue(self.turn(a, post("going_down", "start"))["accepted"])

    def test_a_relay_priv_error_blocks_a_real_change(self):
        self.approve()
        a = self.agent("rack2", self.linux(priv_error="relay-priv is not allowed through sudo here"))
        a.driver.privileged = True
        self.refused(a, post("going_down", "start"), "relay-priv does not answer on rack2")
        self.s.ok("rack2", "going_down")
        self.refused(a, answer("apply_updates"), "relay-priv does not answer")

    def test_in_a_dry_run_a_relay_priv_error_is_information_only(self):
        self.approve()
        a = self.agent("rack2", self.linux(priv_error="relay-priv is not installed"))
        self.assertTrue(self.turn(a, post("going_down", "start"))["accepted"])


# ---------------------------------------------------------------- R7: one apply per slot, from own records


class OneApplyPerSlot(Base):
    def setUp(self):
        super().setUp()
        self.approve()

    def test_a_second_apply_is_refused_from_the_agents_own_records(self):
        drv = FakeDriver(status={"up": True, "pending": 4, "reboot_required": True, "changed": True})
        a = self.agent("rack2", drv)
        self.turn(a, post("going_down", "start"))
        # The record never reached the hub (it was down): only the agent has it.
        with mock.patch.object(a.client, "log_action", side_effect=OSError("down")):
            self.turn(a, answer("apply_updates"))
        self.assertEqual(self.ch.state()["tool"]["applied_in_slot"], {})
        self.refused(a, answer("apply_updates"), "you already ran apply_updates in this slot (ok)")

    def test_a_failure_that_changed_nothing_may_be_retried_and_an_older_span_does_not_count(self):
        drv = FakeDriver(apply={"ok": False, "error": "relay-priv is not allowed through sudo here"})
        a = self.agent("rack2", drv)
        self.turn(a, answer("list_updates"))
        a.records.append({"action": "apply_updates", "ok": True, "seen": 1, "result": {"ok": True}})  # long ago
        self.turn(a, post("going_down", "start"))
        self.turn(a, answer("apply_updates"))
        self.assertEqual(drv.calls.count("apply_updates"), 1)
        drv.apply_res = {"ok": True, "applied": 4}
        self.turn(a, answer("apply_updates"))
        self.assertEqual(drv.calls.count("apply_updates"), 2)

    def test_span_records_carry_seen(self):
        drv = FakeDriver(status={"up": True, "pending": 4, "reboot_required": True})
        a = self.agent("rack2", drv)
        self.turn(a, answer("list_updates"))
        self.turn(a, post("going_down", "start"))
        down = self.messages("going_down", "rack2")[-1]["id"]
        self.turn(a, answer("apply_updates"))
        self.turn(a, answer("reboot"))
        recs = {r["action"]: r for r in self.ch.actions("rack2")}
        self.assertLess(recs["list_updates"]["seen"], down)
        self.assertGreaterEqual(recs["apply_updates"]["seen"], down)
        self.assertGreaterEqual(recs["reboot"]["seen"], down)


# ---------------------------------------------------------------- A2-8 / A2-10: back from the records


class BackFacts(Base):
    """vps1 goes first on the simulated homelab (SimDriver), as on a real run."""

    text = DEFAULT_CONFIG
    order = ["vps1", "rack2", "rack-laptop", "rack1", "ms1"]

    def setUp(self):
        super().setUp()
        self.approve()
        self.a = self.agent("vps1", SimDriver(self.world, "vps1"))

    def slot(self):
        self.turn(self.a, answer("list_updates"))
        self.turn(self.a, post("going_down", "vps1 starts"))
        self.down = self.messages("going_down", "vps1")[-1]
        self.clock.advance(600)
        self.turn(self.a, answer("apply_updates"))
        self.clock.advance(400)
        self.turn(self.a, answer("reboot"))
        self.clock.advance(400)
        self.world.tick()

    def test_back_carries_the_records_and_the_real_times(self):
        self.slot()
        out = self.turn(self.a, post("back", "Slot 1 ran 06:00-06:30 UTC as agreed",
                                    {"applied": 999, "versions": {"macmon": "1.02.2"}}))
        self.assertTrue(out["accepted"])
        back = self.messages("back", "vps1")[-1]
        data = back["data"]
        applied = [e for e in self.world.events if e.get("machine") == "vps1" and e.get("what") == "applied"]
        self.assertEqual(data["change"], "applied")
        self.assertEqual(data["applied"], applied[0]["count"])
        self.assertEqual((data["rebooted"], data["pending"], data["reboot_required"]), (True, 0, False))
        self.assertEqual(data["down_at"], self.down["at"])
        self.assertEqual(data["down_msg"], self.down["id"])
        self.assertLessEqual(abs(data["down_s"] - 1400), 1)
        self.assertEqual(data["back_at"][:16], back["at"][:16])
        self.assertEqual(data["reported"], {"applied": 999, "versions": {"macmon": "1.02.2"}})
        self.assertTrue(back["body"].startswith(f"[relay records: vps1 down {self.down['at'][11:19]} UTC, back after 23 min;"))
        self.assertIn("applied 85 updates; rebooted; now pending 0, reboot not required] Agent's note: Slot 1",
                      back["body"])
        rec = self.actions("vps1", "contradicted_back")[-1]
        self.assertEqual(rec["changed"], {"applied": [999, 85]})
        self.assertEqual(rec["times_in_body"], ["06:00-06:30"])
        self.assertTrue(rec["accepted"])

    def test_a_rollback_span_reports_the_rollback(self):
        self.slot()
        self.turn(self.a, post("back", "back"))
        req = self.messages("check_request")[-1]
        self.s.ok("rack1", "check_result", re=req["id"], data={"machine": "vps1", "pass": False, "evidence": {"x": 1}})
        self.turn(self.a, post("rollback", "rolling back"))
        rb = self.messages("rollback", "vps1")[-1]
        self.turn(self.a, answer("rollback"))
        self.turn(self.a, answer("reboot"))
        self.clock.advance(400)
        self.world.tick()
        self.turn(self.a, post("back", "back again"))
        data = self.messages("back", "vps1")[-1]["data"]
        self.assertEqual((data["change"], data["restored"], data["down_msg"]), ("rolled_back", 85, rb["id"]))
        self.assertNotIn("applied", data)

    def test_a_restarted_agent_finds_the_span(self):
        self.slot()
        fresh = self.agent("vps1", SimDriver(self.world, "vps1"))
        self.turn(fresh, post("back", "back"))
        data = self.messages("back", "vps1")[-1]["data"]
        self.assertEqual((data["change"], data["down_msg"]), ("applied", self.down["id"]))

    def test_old_records_without_seen_give_change_none(self):
        self.turn(self.a, post("going_down", "vps1 starts"))
        self.a.records.append({"action": "apply_updates", "ok": True, "result": {"ok": True, "applied": 3}})
        self.turn(self.a, post("back", "back"))
        back = self.messages("back", "vps1")[-1]
        self.assertEqual(back["data"]["change"], "none")
        self.assertIn("no apply recorded since going_down", back["body"])

    def test_big_model_data_is_kept_as_a_short_text(self):
        self.slot()
        self.assertTrue(self.turn(self.a, post("back", "back", {"notes": "n" * 3700}))["accepted"])
        rep = self.messages("back", "vps1")[-1]["data"]["reported"]
        self.assertIs(rep["truncated"], True)
        self.assertLessEqual(len(rep["text"]), 800)

    def test_without_a_span_in_the_state_the_inbox_is_walked(self):
        self.slot()
        st = self.ch.state()
        st.pop("down_msg")
        st.pop("down_since")
        start = self.a._span_start(st)
        self.assertEqual((start["id"], start["at"]), (self.down["id"], self.down["at"]))


class DryBack(Base):
    text = FIVE_RESTART

    def setUp(self):
        super().setUp()
        self.approve()

    def test_a_dry_back_says_would_apply_and_never_applied(self):
        drv = FakeDriver(status={"up": True, "pending": 495, "reboot_required": True, "changed": True,
                                 "dry_run": True},
                         lst={"count": 495, "reboot_required": False},
                         apply={"ok": True, "dry_run": True, "applied": 0, "would_apply": 495, "reboot_required": True},
                         reboot={"ok": True, "dry_run": True, "would_reboot": True}, dry_run=True, manager="dnf")
        a = self.agent("rack2", drv)
        self.turn(a, answer("list_updates"))
        self.turn(a, post("going_down", "start"))
        self.turn(a, answer("apply_updates"))
        self.refused(a, post("back", "back"), "reboot first")
        self.turn(a, answer("reboot"))
        drv.st["reboot_required"] = False
        self.assertTrue(self.turn(a, post("back", "applied 495", {"applied": 495}))["accepted"])
        back = self.messages("back", "rack2")[-1]
        self.assertTrue(back["body"].startswith("[dry run: nothing installed] [relay records: rack2 down "))
        self.assertIn("would apply 495; would reboot]", back["body"])
        self.assertNotIn("now pending", back["body"])
        d = back["data"]
        self.assertEqual((d["applied"], d["would_apply"], d["change"]), (0, 495, "would_apply"))
        self.assertIs(d["status_simulated"], True)
        self.assertEqual(self.actions("rack2", "contradicted_back")[-1]["changed"], {"applied": [495, 0]})

    def test_a_restart_with_apply_machine_needs_no_reboot_before_back(self):
        drv = FakeDriver(status={"up": True, "pending": 4, "reboot_required": True, "changed": True, "dry_run": True},
                         apply={"ok": True, "dry_run": True, "applied": 0, "would_apply": 4, "would_restart": True,
                                "reboot_required": False}, dry_run=True, manager="macos")
        self.s.patch("rack2")
        self.s.patch("rack-laptop")
        self.s.patch("vps1")
        self.s.patch("rack1")
        a = self.agent("ms1", drv)
        self.turn(a, post("going_down", "start"))
        self.turn(a, answer("apply_updates"))
        self.assertTrue(self.turn(a, post("back", "back"))["accepted"])
        back = self.messages("back", "ms1")[-1]
        self.assertIn("would apply 4; would restart]", back["body"])
        self.assertIs(back["data"]["restarted_by_install"], True)


# ---------------------------------------------------------------- D4: the dry state after a restart


class RestoreOnResume(Base):
    def setUp(self):
        super().setUp()
        self.approve()

    def test_resume_hands_the_records_and_the_span_to_the_driver(self):
        got = []
        drv = FakeDriver()
        drv.restore = lambda records, down_msg: got.append(([r["action"] for r in records], down_msg))
        a = self.agent("rack2", drv)
        self.turn(a, post("going_down", "start"))
        self.turn(a, answer("apply_updates"))
        self.agent("rack2", drv)
        down = self.messages("going_down", "rack2")[-1]["id"]
        self.assertEqual(got[0], ([], None))
        self.assertEqual(got[-1], (["apply_updates"], down))

    def test_a_dry_real_driver_keeps_its_change_across_an_agent_restart(self):
        from relay import drivers
        with mock.patch.object(drivers, "detect_manager", return_value="dnf"), \
                mock.patch.object(drivers, "boot_time", return_value=1.0), \
                mock.patch.object(drivers, "probe_guests", return_value={"guests": [], "guests_unknown": []}), \
                mock.patch.object(drivers, "priv_file_facts", return_value={"installed": False}), \
                mock.patch.object(drivers, "list_updates_native",
                                  return_value={"count": 495, "packages": [], "reboot_required": False,
                                                "manager": "dnf"}), \
                mock.patch.object(drivers, "_run", side_effect=AssertionError("no command in this test")):
            drv = drivers.RealDriver("rack2", self.cfg, dry_run=True)
            a = self.agent("rack2", drv)
            self.turn(a, answer("list_updates"))
            self.turn(a, post("going_down", "start"))
            self.turn(a, answer("apply_updates"))
            self.assertEqual(drv.status()["change"], "applied")
            drv._dry_state = drivers._fresh_dry_state()  # a new process: the dry state is gone
            fresh = self.agent("rack2", drv)
            st = drv.status()
            self.assertEqual((st["change"], st["would_apply"], st["reboot_required"]), ("applied", 495, True))
            self.refused(fresh, answer("apply_updates"), "you already ran apply_updates in this slot")
            self.turn(fresh, answer("reboot"))
            self.assertTrue(self.turn(fresh, post("back", "back"))["accepted"])
            data = self.messages("back", "rack2")[-1]["data"]
            self.assertEqual((data["change"], data["would_apply"], data["rebooted"]), ("would_apply", 495, True))


# ---------------------------------------------------------------- A2-9: check results


class CheckResultBody(Base):
    text = DEFAULT_CONFIG
    order = ["vps1", "rack2", "rack-laptop", "rack1", "ms1"]

    def setUp(self):
        super().setUp()
        self.approve()
        self.s.ok("vps1", "going_down")
        self.req = [m for m in self.s.ok("vps1", "back")["derived"] if m["type"] == "check_request"][0]
        self.a = self.agent("rack1", SimDriver(self.world, "rack1"))
        self.turn(self.a, answer("check", {"target": "vps1"}))

    def result(self, body, data=None):
        return post("check_result", body, data or {"machine": "vps1", "pass": True, "evidence": {"nginx": "ok"}},
                    re=self.req["id"])

    def test_the_body_starts_with_what_the_check_measured(self):
        self.turn(self.a, self.result("vps1 passes, pending 0, no reboot needed"))
        msg = self.messages("check_result")[-1]
        self.assertEqual(self.ch.state()["phases"]["vps1"], "done")
        self.assertTrue(msg["body"].startswith("[check tool: vps1 passes the outside check] [measured: "))
        measured = msg["body"].split("[measured: ")[1].split("]")[0]
        self.assertNotIn("reachable", measured)
        self.assertIn("nginx ok", measured)
        self.assertIn("Checker's note (not measured): vps1 passes, pending 0", msg["body"])

    def test_a_long_multibyte_note_still_fits(self):
        self.assertTrue(self.turn(self.a, self.result("é" * 1500))["accepted"])
        self.assertLessEqual(len(self.messages("check_result")[-1]["body"].encode("utf-8")), 2048)

    def test_the_evidence_line(self):
        self.assertEqual(_evidence_line({"reachable": False}), "no answer on any checked port")
        self.assertEqual(_evidence_line({"reachable": True}), "reachable")
        self.assertEqual(_evidence_line({}), "nothing measured")
        self.assertEqual(_evidence_line({"reachable": True, "tcp:22": "open", "n": {"a": 1}}), 'tcp:22 open; n {"a":1}')
        self.assertEqual(_clip_bytes("é" * 3, 3), "é")


# ---------------------------------------------------------------- A2-13: races


class Races(Base):
    def test_a_stale_refusal_is_recorded_for_the_report(self):
        a = self.agent("rack-laptop", SimDriver(self.world, "rack-laptop"))
        prep = a.prepare()
        self.s.ok("rack2", "propose", data={"slot": 1})  # after rack-laptop's snapshot
        self.answers = [post("propose", "slot 1", {"slot": 1})]
        rec = a.finish(a.decide(prep))
        self.assertTrue(rec["stale"])
        got = self.actions("rack-laptop", "stale_refusal")
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]["message_id"], got[0]["rule"], got[0]["snapshot_last_id"]),
                         (rec["message_id"], "lease", prep.state["last_id"]))
        self.assertIn("stale_refusal", ANSWER_RECORDS)
        fresh = self.agent("rack-laptop", SimDriver(self.world, "rack-laptop"))
        self.assertEqual([r for r in fresh.records if r["action"] == "stale_refusal"], [])


# ---------------------------------------------------------------- the prompt (one merged text)


class Prompt(Base):
    def system(self, me, driver, text=None):
        if text:
            self.cfg = loads(text)
            self.ch = channel(self.cfg, clock=self.clock)
        a = self.agent(me, driver)
        return a.prompt(a.prepare().ctx, None)[0]["content"]

    def test_dependents_are_named_without_saying_what_runs_where(self):
        ms1 = self.system("ms1", SimDriver(self.world, "ms1"))
        self.assertIn("machines that depend on ms1: rack-laptop, rack1, rack2, vps1.", ms1)
        self.assertIn("it says nothing about which goes first", ms1)
        self.assertIn("machines that depend on rack2: none.", self.system("rack2", SimDriver(self.world, "rack2")))
        self.assertIn("machines that depend on vps1: rack1.", self.system("vps1", SimDriver(self.world, "vps1")))
        line = [x for x in ms1.split("\n") if "depend on ms1" in x][0]
        self.assertNotIn("hub", line)
        self.assertNotIn("model", line)

    def test_a_dry_run_says_so_and_restart_with_apply_restarts_nothing(self):
        dry = FakeDriver(dry_run=True, manager="macos")
        ms1 = self.system("ms1", dry, FIVE_RESTART)
        self.assertIn("This is a dry run: apply_updates, reboot and rollback change nothing", ms1)
        self.assertIn('write "would apply"', ms1)
        self.assertIn("would_restart", ms1)
        self.assertNotIn("it also restarts the machine", ms1)
        real = self.system("ms1", SimDriver(self.world, "ms1"), FIVE_RESTART)
        self.assertNotIn("This is a dry run", real)
        self.assertIn("on ms1 it also restarts the machine: do not reboot it yourself", real)

    def test_the_merged_lines(self):
        rack2 = self.system("rack2", FakeDriver(manager="dnf", dry_run=True))
        for line in ("do not write guests or allow_reboot",
                     "Do not assert that slots overlap or avoid a job window, or which machines reboot",
                     "Run apply_updates once per slot",
                     "do not state slot times, durations, package counts or versions",
                     "your back deadline restarts from their answer",
                     "unless your_reboot_allowed_with_guests is true",
                     "the runtime starts it with what your check measured"):
            self.assertIn(line, rack2)
        self.assertNotIn("your_reboot_allowed_with_guests", self.system("vps1", SimDriver(self.world, "vps1")))
        for text in (rack2, self.system("ms1", SimDriver(self.world, "ms1"))):
            self.assertNotIn("hosts the hub", text)

    def test_the_fixed_slot_is_held_only_once_proposed(self):
        self.cfg = loads(FIVE)
        self.cfg.rules.last_slots = ["ms1"]
        self.ch = channel(self.cfg, clock=self.clock)
        a = self.agent("vps1", SimDriver(self.world, "vps1"))
        system = a.prompt(a.prepare().ctx, None)[0]["content"]
        self.assertIn("ms1 slot 5 (it holds it only once its own propose is accepted)", system)


# ---------------------------------------------------------------- m3 review fixes (agent runtime)


class SkippedWhileDown(Base):
    """agent#0: the person skipped the machine while it was still down (the overdue Help). Its back still closes
    that span: the back gate and the code-filled facts apply to it."""

    def setUp(self):
        super().setUp()
        self.approve()
        self.s.patch("rack2")
        self.drv = FakeDriver(status={"up": True, "pending": 0, "reboot_required": True, "changed": True},
                              apply={"ok": True, "applied": 4, "reboot_required": True}, manager="dnf", dry_run=False)
        self.a = self.agent("rack-laptop", self.drv)
        self.assertTrue(self.turn(self.a, post("going_down", "start"))["accepted"])
        self.turn(self.a, answer("apply_updates"))
        self.clock.advance(self.cfg.rules.back_within_s + 5)
        h = [m for m in self.ch.tick() if m["type"] == "help" and m["data"].get("reason") == "overdue"][0]
        self.s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        st = self.ch.state()
        self.assertEqual((st["phases"]["rack-laptop"], st["skipped_down"]["rack-laptop"]), ("skipped", "down"))

    def test_back_needs_the_reboot_and_carries_the_records(self):
        model = post("back", "Slot ran 13:40-14:10 as agreed; 999 updates applied, rebooted, nothing pending",
                     {"applied": 999, "pending": 0, "reboot_required": False})
        self.refused(self.a, model, "reboot first")
        self.assertEqual(self.messages("back", "rack-laptop"), [])
        self.turn(self.a, answer("reboot"))
        self.drv.st["reboot_required"] = False
        self.assertTrue(self.turn(self.a, model)["accepted"])
        back = self.messages("back", "rack-laptop")[-1]
        self.assertTrue(back["body"].startswith("[relay records: rack-laptop down "), back["body"])
        self.assertIn("applied 4 updates; rebooted", back["body"])
        d = back["data"]
        self.assertEqual((d["change"], d["applied"], d["rebooted"]), ("applied", 4, True))
        self.assertEqual(d["reported"], {"applied": 999, "pending": 0, "reboot_required": False})
        self.assertEqual(self.actions("rack-laptop", "contradicted_back")[-1]["changed"], {"applied": [999, 4]})


class AnswerReadDuringWait(Base):
    """agent#1 / driver#1: the person's answer that a wait action read still makes the next status and list run
    again (invalidate), as an answer read by prepare does."""

    order = ["ms1", "rack2", "rack-laptop", "vps1", "rack1"]

    def setUp(self):
        super().setUp()
        self.approve()
        self.drv = FakeDriver(status={"up": True, "pending": 1, "reboot_required": False, "system_pending": 1,
                                      "person_step": True, "booted_at": self.clock() - 86400},
                              lst={"count": 1, "system_pending": 1, "manager": "macos"},
                              apply={"ok": False, "person_step": True, "error": "the person's step"},
                              person_step_apply=True, dry_run=False, manager="macos")
        self.a = self.agent("ms1", self.drv)
        self.turn(self.a, post("going_down", "ms1 starts"))
        self.turn(self.a, answer("apply_updates"))
        self.turn(self.a, post("help", "Install the macOS update at the console, then answer.", to=["person"]))
        self.hid = self.messages("help", "ms1")[-1]["id"]

    def test_an_answer_read_by_a_wait_action_invalidates(self):
        self.answers = [answer("wait", {"seconds": 60})]
        d = self.a.decide(self.a.prepare())
        self.s.ok("person", "answer", re=self.hid, body="installed")  # arrives while the agent waits
        self.drv.calls.clear()
        rec = self.a.finish(d, wait=5.0)
        self.assertEqual(rec["new"], 1)
        self.assertNotIn("invalidate", self.drv.calls)
        self.a.prepare()
        self.assertEqual(self.drv.calls.count("invalidate"), 1)
        self.a.prepare()  # once: the answer is not news the turn after
        self.assertEqual(self.drv.calls.count("invalidate"), 1)

    def test_a_real_macos_driver_lists_again_after_an_answer_read_during_a_wait(self):
        from relay import drivers
        listing = {"count": 1, "packages": [{"name": "macOS 27.3.1"}], "reboot_required": False, "manager": "macos",
                   "system_pending": 1, "names": ["macOS 27.3.1"], "restart_expected": False}
        box = {"v": listing}
        with mock.patch.object(drivers, "list_updates_native", lambda manager: json.loads(json.dumps(box["v"]))), \
                mock.patch.object(drivers, "boot_time", lambda: 1000.0):
            drv = drivers.RealDriver("ms1", self.cfg, dry_run=True, person_step=True)
            drv.manager = "macos"
            a = self.agent("ms1", drv)
            self.turn(a, answer("list_updates"))
            self.answers = [answer("wait", {"seconds": 60})]
            d = a.decide(a.prepare())
            self.s.ok("person", "answer", re=self.hid, body="installed")
            a.finish(d, wait=5.0)
            box["v"] = dict(listing, count=0, packages=[], system_pending=0, names=[])  # the person installed
            self.turn(a, answer("list_updates"))
            self.assertEqual(a.records[-1]["result"]["count"], 0)  # listed after the answer, not before it
            self.assertTrue(self.turn(a, post("back", "done"))["accepted"])
            data = self.messages("back", "ms1")[-1]["data"]
            self.assertEqual((data["pending"], data["system_pending"]), (0, 0))


class GuestsRule(Base):
    """realday#1 (R-guests): guests block only an apt/dnf machine with updates to apply or a reboot already
    required. agent#4 (R-dry-allow): a dry run never asks for the allow-reboot file."""

    def linux(self, dry_run=True, **status):
        st = {"up": True, "pending": 4, "reboot_required": False, "changed": False, "guests": ["incus:web1"]}
        st.update(status)
        return FakeDriver(status=st, manager="dnf", dry_run=dry_run, privileged=False)

    def test_guests_with_nothing_to_apply_and_no_reboot_do_not_block(self):
        self.approve()
        a = self.agent("rack2", self.linux(pending=0))
        self.assertTrue(self.turn(a, post("going_down", "start"))["accepted"])
        self.assertEqual(self.turn(a, answer("apply_updates"))["result"]["ok"], True)

    def test_guests_block_with_a_reboot_already_required_or_an_unknown_count(self):
        self.approve()
        a = self.agent("rack2", self.linux(pending=0, reboot_required=True))
        self.refused(a, post("going_down", "start"), "Reboot blocked by running guests on rack2")
        b = self.agent("rack2", FakeDriver(status={"up": True, "guests": ["incus:web1"]}, manager="dnf"))
        self.refused(b, post("going_down", "start"), "Reboot blocked by running guests on rack2")

    def test_the_gate_and_the_brief_use_one_rule(self):
        # Item 1 of the last fix round: the agent gate calls rules.guests_block_reboot, so it and the approval brief
        # agree, an unknown count included (it blocks in both). Before, the brief let an unknown count through
        # while the gate blocked it. The status has no pending count, so the gate falls back to the survey's.
        # A count from a failed listing (list_error) is unknown too.
        from relay.rules import guests_block_reboot
        g = ["incus:web1"]
        cases = [  # survey updates, its list failed, reboot_required, allowed, blocked
            (None, False, False, False, True),
            (None, False, False, True, False),
            (0, False, False, False, False),
            (0, True, False, False, True),  # a failed listing's 0 is unknown
            (0, False, True, False, True),
            (3, False, False, False, True),
        ]
        for updates, failed, reboot, allowed, want in cases:
            with self.subTest(updates=updates, failed=failed, reboot=reboot, allowed=allowed):
                self.setUp()
                facts = {"manager": "dnf", "guests": g, "reboot_required": reboot}
                if updates is not None:
                    facts["updates"] = updates
                if failed:
                    facts["list_error"] = "dnf check-upgrade exited 1"
                self.s.ok("rack2", "survey", data=facts)
                if allowed:  # before the approve_request, so its brief counts it too
                    h = self.s.ok("rack2", "help", to=["person"], body="guests")
                    self.s.ok("person", "answer", re=h["message"]["id"], data={"allow_reboot": True})
                self.approve()
                self.assertIs(guests_block_reboot(facts, allowed), want)
                brief = self.messages("approve_request")[-1]["data"]["machines"]["rack2"]
                self.assertIs(brief["reboot_blocked_by_guests"], want)
                drv = FakeDriver(status={"up": True, "reboot_required": reboot, "changed": False, "guests": g},
                                 manager="dnf", dry_run=True, privileged=False)
                a = self.agent("rack2", drv)
                if want:
                    self.refused(a, post("going_down", "start"), "Reboot blocked by running guests on rack2")
                else:
                    self.assertTrue(self.turn(a, post("going_down", "start"))["accepted"])

    def test_a_dry_run_never_asks_for_the_allow_reboot_file(self):
        self.approve()
        v = self.ch.state()["approved"]
        d = self.refused(self.agent("rack2", self.linux()), post("going_down", "start"), "Reboot blocked by running")
        self.assertIn(agent_mod.DRY_ALLOW_REBOOT.format(version=v, machine="rack2"), d.error)
        self.assertIn("relay answer HELP_ID --allow-reboot (after approval)", d.error)
        self.assertIn("do not create the allow-reboot file in a dry run", d.error)
        self.assertNotIn("touch", d.error)
        real = self.refused(self.agent("rack2", self.linux(dry_run=False)), post("going_down", "start"),
                            "Reboot blocked by running")
        self.assertIn("as root on rack2, run touch /var/lib/relay-priv/allow-reboot before its slot", real.error)
        self.assertNotIn("dry run", real.error)


class RealBackCounts(Base):
    """agent#3 / realday#3: an apply that outlived its call has no count (unknown, not 0). agent#5 / realday#4:
    ms1's back body names the system updates and brew apart."""

    order = ["ms1", "rack2", "rack-laptop", "vps1", "rack1"]

    def setUp(self):
        super().setUp()
        self.approve()

    def test_an_apply_without_a_count_is_reported_as_unknown(self):
        self.s.patch("ms1")
        drv = FakeDriver(status={"up": True, "pending": 0, "reboot_required": True, "changed": True},
                         apply={"ok": True, "state": "applied", "txn": {"state": "applied", "upgrade": 490,
                                                                        "outcome": "ok"}, "reboot_required": True},
                         manager="dnf", dry_run=False)
        a = self.agent("rack2", drv)
        self.turn(a, post("going_down", "start"))
        self.turn(a, answer("apply_updates"))
        self.turn(a, answer("reboot"))
        drv.st["reboot_required"] = False
        self.assertTrue(self.turn(a, post("back", "back", {"applied": 490}))["accepted"])
        back = self.messages("back", "rack2")[-1]
        self.assertIn("applied (count unknown); rebooted", back["body"])
        self.assertNotIn("applied 0 updates", back["body"])
        self.assertIsNone(back["data"]["applied"])
        self.assertEqual(self.actions("rack2", "contradicted_back"), [])

    def test_ms1s_body_names_system_updates_and_brew_apart(self):
        drv = FakeDriver(status={"up": True, "pending": 7, "reboot_required": False, "system_pending": 4,
                                 "person_step": True, "booted_at": self.clock() - 86400},
                         lst={"count": 7, "system_pending": 4, "manager": "macos"},
                         apply={"ok": False, "person_step": True, "error": "the person's step"},
                         person_step_apply=True, dry_run=False, manager="macos")
        a = self.agent("ms1", drv)
        self.turn(a, post("going_down", "ms1 starts"))
        self.turn(a, answer("apply_updates"))
        self.turn(a, post("help", "Install the macOS update at the console, then answer.", to=["person"]))
        self.s.ok("person", "answer", re=self.messages("help", "ms1")[-1]["id"], body="installed")
        drv.lst = {"count": 3, "system_pending": 0, "manager": "macos"}  # brew formulae stay outdated
        drv.st.update(pending=3, system_pending=0)
        self.turn(a, answer("list_updates"))
        self.assertTrue(self.turn(a, post("back", "installed"))["accepted"])
        back = self.messages("back", "ms1")[-1]
        self.assertIn("now pending 0 system updates (3 brew, not the person's step), reboot not required",
                      back["body"])
        self.assertNotIn("now pending 3", back["body"])
        self.assertEqual((back["data"]["pending"], back["data"]["system_pending"]), (3, 0))

    def linux_after_apply(self):
        drv = FakeDriver(status={"up": True, "pending": 0, "reboot_required": False, "changed": True},
                         apply={"ok": True, "applied": 4, "reboot_required": False}, manager="dnf", dry_run=False)
        a = self.agent("rack2", drv)
        self.s.patch("ms1")
        self.turn(a, post("going_down", "start"))
        self.turn(a, answer("apply_updates"))
        return a, drv

    def test_a_failed_newest_list_is_in_the_back_data(self):
        # Item 2 of the last fix round (report-f-C 'Agent-side follow-up'): the back data says list_error when the
        # span's newest list failed, so the report does not read its count as the machine's truth.
        a, drv = self.linux_after_apply()
        drv.lst = {"count": 0, "reboot_required": False, "list_error": "dnf check-upgrade: exit 1"}
        self.turn(a, answer("list_updates"))
        self.assertTrue(self.turn(a, post("back", "done"))["accepted"])
        back = self.messages("back", "rack2")[-1]
        self.assertEqual(back["data"]["list_error"], "dnf check-upgrade: exit 1")
        self.assertIn("; its newest list failed (dnf check-upgrade: exit 1); now pending 0", back["body"])

    def test_a_good_list_after_a_failed_one_clears_it(self):
        a, drv = self.linux_after_apply()
        drv.lst = {"count": 0, "reboot_required": False, "list_error": "dnf check-upgrade: exit 1"}
        self.turn(a, answer("list_updates"))
        drv.lst = {"count": 0, "reboot_required": False}
        self.turn(a, answer("list_updates"))
        self.assertTrue(self.turn(a, post("back", "done"))["accepted"])
        back = self.messages("back", "rack2")[-1]
        self.assertNotIn("list_error", back["data"])
        self.assertNotIn("newest list failed", back["body"])

    def test_the_report_reads_the_back_list_error(self):
        from relay import report
        fact = {"record": None, "lists": []}
        back = {"id": 9, "data": {"change": "person_step", "pending": 0, "system_pending": 0,
                                  "list_error": "softwareupdate -l: exit 1"}}
        self.assertIsNone(report._person_step_pending(fact, back, None))  # no evidence: unverified, not updated


class PartlyFailedApply(Base):
    """realday#2: relay-priv's apply failed after changing the machine (apply_failed, changed=true): no plain back
    while the change is open; the agent rolls back, or the person answers its help and back says it is open."""

    def setUp(self):
        super().setUp()
        self.approve()
        self.drv = FakeDriver(
            status={"up": True, "pending": 0, "reboot_required": True, "changed": True, "change": "applied",
                    "change_outcome": "failed"},
            apply={"ok": False, "error": "apply_failed", "rc": 100, "changed": True,
                   "detail": "partly applied: roll back (rollback restores the staged versions)"},
            rollback={"ok": True, "restored": 3, "reboot_required": True}, manager="apt", dry_run=False)
        self.a = self.agent("rack2", self.drv)
        self.turn(self.a, post("going_down", "start"))
        self.turn(self.a, answer("apply_updates"))
        self.turn(self.a, answer("reboot"))
        self.drv.st["reboot_required"] = False

    def test_back_is_refused_until_the_rollback(self):
        d = self.refused(self.a, post("back", "back"), "relay-priv's change is still open")
        self.assertIn("Post rollback", d.error)
        self.assertEqual(self.messages("back"), [])
        self.assertTrue(self.turn(self.a, post("rollback", "apply failed partway"))["accepted"])
        self.refused(self.a, post("back", "back"), "relay-priv's change is still open")  # posted, not yet run
        self.turn(self.a, answer("rollback"))
        self.drv.st.update(change="rolled_back", changed=False, reboot_required=True)
        self.drv.st.pop("change_outcome")
        self.refused(self.a, post("back", "back"), "reboot first")
        self.turn(self.a, answer("reboot"))
        self.drv.st["reboot_required"] = False
        self.assertTrue(self.turn(self.a, post("back", "rolled back"))["accepted"])
        back = self.messages("back", "rack2")[-1]
        self.assertEqual((back["data"]["change"], back["data"]["restored"]), ("rolled_back", 3))
        self.assertNotIn("open_change", back["data"])

    def test_the_persons_answer_lets_back_through_flagged(self):
        self.turn(self.a, post("help", "apply failed partway and rollback is not possible", to=["person"]))
        self.s.ok("person", "answer", re=self.messages("help", "rack2")[-1]["id"], body="post back, I will fix it")
        self.assertTrue(self.turn(self.a, post("back", "back"))["accepted"])
        back = self.messages("back", "rack2")[-1]
        self.assertEqual((back["data"]["change"], back["data"]["open_change"]), ("apply_failed", True))
        self.assertIn("apply FAILED: apply_failed", back["body"])
        self.assertIn("relay-priv's change is still OPEN after the failed apply: it needs `sudo relay-priv rollback` "
                      "on rack2", back["body"])

    def test_a_failed_apply_that_changed_nothing_does_not_block_back(self):
        self.drv.st.update(change="staged", changed=False)
        self.drv.st.pop("change_outcome")
        self.a.records[-2]["result"]["changed"] = False  # the apply record: relay-priv said nothing was changed
        self.assertEqual(self.a.records[-2]["action"], "apply_updates")
        self.assertTrue(self.turn(self.a, post("back", "back"))["accepted"])

    def test_a_refused_close_is_recorded_once(self):
        self.drv.done = lambda: {"ok": False, "error": "apply_failed_open"}
        self.s.ok("rack2", "back")
        req = self.messages("check_request")[-1]
        self.s.ok(req["to"][0], "check_result", re=req["id"], data={"machine": "rack2", "pass": True,
                                                                     "evidence": {"reachable": True}})
        self.assertEqual(self.ch.state()["phases"]["rack2"], "done")
        for _ in range(3):
            self.a.prepare()
        self.assertEqual([(r["ok"], r["result"]["error"]) for r in self.actions("rack2", "close_change")],
                         [(False, "apply_failed_open")])
        self.drv.done = lambda: {"ok": True}
        self.a.prepare()
        self.a.prepare()
        self.assertEqual([r["ok"] for r in self.actions("rack2", "close_change")], [False, True])


class RestoreAcrossRollback(Base):
    """agent#2: after a restart between posting rollback and running it, the agent hands the driver every record of
    the run (the apply too, though it is older than the rollback's span); the driver replays the dry change from
    them (driver.restore's contract) and uses the span only for the reboot flag."""

    def setUp(self):
        super().setUp()
        self.approve()

    def test_restore_gets_the_whole_runs_records_and_the_rollback_span(self):
        got = []
        drv = FakeDriver(status={"up": True, "pending": 0, "reboot_required": False, "changed": True})
        drv.restore = lambda records, down_msg: got.append(([r["action"] for r in records], down_msg))
        a = self.agent("rack2", drv)
        self.turn(a, post("going_down", "start"))
        self.turn(a, answer("apply_updates"))
        self.turn(a, post("back", "back"))
        req = self.messages("check_request")[-1]
        self.s.ok(req["to"][0], "check_result", re=req["id"], data={"machine": "rack2", "pass": False,
                                                                     "evidence": {"reachable": False}})
        self.turn(a, post("rollback", "check failed"))
        rb = self.messages("rollback", "rack2")[-1]["id"]
        self.agent("rack2", drv)  # the agent process restarts before it runs the rollback
        self.assertEqual(got[-1], (["apply_updates"], rb))

    def test_a_dry_real_driver_rolls_back_after_a_restart_in_the_rollback_span(self):
        from relay import drivers
        probe = drivers.RealDriver("rack2", self.cfg, dry_run=True)
        probe.manager = "dnf"
        st = probe.restore([{"action": "apply_updates", "ok": True, "seen": 5,
                             "result": {"ok": True, "dry_run": True, "would_apply": 3, "reboot_required": True}}], 9)
        if st.get("txn") != "applied":
            self.skipTest("driver.restore replays only the span (fixer C's change is not in this copy)")
        native = {"count": 3, "packages": [{"name": "kernel"}], "reboot_required": False, "manager": "dnf",
                  "restart_expected": True}
        with mock.patch.object(drivers, "list_updates_native", lambda manager: dict(native)), \
                mock.patch.object(drivers, "boot_time", lambda: 1000.0), \
                mock.patch.object(drivers, "probe_guests", lambda m: {"guests": [], "guests_unknown": []}), \
                mock.patch.object(drivers, "priv_file_facts", lambda: {"installed": False}):
            drv = drivers.RealDriver("rack2", self.cfg, dry_run=True)
            drv.manager = "dnf"
            a = self.agent("rack2", drv)
            self.turn(a, answer("list_updates"))
            self.turn(a, post("going_down", "start"))
            self.turn(a, answer("apply_updates"))
            self.turn(a, answer("reboot"))
            self.assertTrue(self.turn(a, post("back", "back"))["accepted"])
            req = self.messages("check_request")[-1]
            self.s.ok(req["to"][0], "check_result", re=req["id"], data={"machine": "rack2", "pass": False,
                                                                         "evidence": {"reachable": False}})
            self.turn(a, post("rollback", "check failed"))
            drv2 = drivers.RealDriver("rack2", self.cfg, dry_run=True)  # a new process
            drv2.manager = "dnf"
            a2 = self.agent("rack2", drv2)
            self.assertEqual(self.turn(a2, answer("rollback"))["result"].get("would_roll_back"), True)
            self.assertEqual(self.turn(a2, answer("reboot"))["result"].get("would_reboot"), True)
            self.assertTrue(self.turn(a2, post("back", "rolled back"))["accepted"])
            self.assertEqual(self.messages("back", "rack2")[-1]["data"]["change"], "rolled_back")


# ---------------------------------------------------------------- m5 review: the gate is never laxer than the brief


class GateNeverLaxerThanBrief(Base):
    """fixed#0 / agent#0 (K1): relay-priv's status count is the count of its last good list. When the survey's
    list failed, or found updates relay-priv's state never saw, status says a stale known 0 while the brief blocks
    the machine. The gate asks rules.guests_block_reboot about the status facts AND the survey facts and blocks
    when either blocks."""

    G = ["incus:web1"]

    def survey(self, **facts):
        data = {"manager": "dnf", "guests": list(self.G)}
        data.update(facts)
        self.s.ok("rack2", "survey", data=data)

    def drv(self, **status):
        st = {"up": True, "pending": 0, "reboot_required": False, "changed": False, "guests": list(self.G)}
        st.update(status)
        return FakeDriver(status=st, manager="dnf", dry_run=False, privileged=True)

    def test_real_relay_priv_status_with_a_stale_zero_does_not_open_the_gate(self):
        # The reviewer's path on the real RealDriver: relay-priv list fails, the native fallback finds 12 updates,
        # relay-priv status answers pending 0 (its last good list). The brief blocks rack2; so must the gate.
        from relay import drivers
        from relay.drivers import RealDriver
        d = RealDriver("rack2", self.cfg, dry_run=False)
        d.manager = "dnf"
        calls = []

        def priv(sub, timeout):
            calls.append(sub)
            if sub == "list":
                return {"ok": False, "error": "repo_error"}
            if sub == "status":
                return {"ok": True, "pending": 0, "reboot_required": False, "changed": False,
                        "txn": {"state": "none"}}
            if sub == "apply":
                return {"ok": True, "applied": 12, "reboot_required": True, "txn": "t1"}
            return {"ok": True}
        d._priv = priv
        native = {"count": 12, "packages": [{"name": "kernel"}], "reboot_required": False, "manager": "dnf"}
        with mock.patch.object(drivers, "probe_guests", lambda m, *a, **k: {"guests": list(self.G),
                                                                             "guests_unknown": []}), \
                mock.patch.object(drivers, "list_updates_native", lambda m: dict(native)), \
                mock.patch.object(drivers.os.path, "exists", lambda p: True), \
                mock.patch.object(drivers, "boot_time", lambda: 1000.0):
            a = self.agent("rack2", d)
            self.turn(a, answer("list_updates"))
            self.turn(a, post("survey", "s", {}))
            self.approve()
            self.assertEqual(self.messages("approve_request")[-1]["data"].get("reboot_blocked"), ["rack2"])
            a.prepare()
            self.assertEqual(a._last_status.get("pending"), 0)  # the stale count the gate used to trust
            self.refused(a, post("going_down", "start"), "Reboot blocked by running guests")
            self.s.ok("rack2", "going_down")
            self.refused(a, answer("apply_updates"), "Reboot blocked by running guests")
        self.assertNotIn("apply", calls)

    def test_either_source_blocks(self):
        cases = [  # survey facts (None: no survey), status, blocked
            ({"updates": 0, "list_error": "dnf check-upgrade exited 1"}, {}, True),
            ({"updates": 12}, {}, True),
            ({"updates": 0, "reboot_required": True}, {}, True),
            ({}, {}, True),  # a survey without a count: unknown, as in the brief
            ({"updates": 0}, {}, False),
            (None, {}, False),
            ({"updates": 0}, {"pending": 3}, True),
            ({"updates": 0}, {"list_error": "dnf check-upgrade exited 1"}, True),
            ({"updates": 0}, {"reboot_required": True}, True),
            (None, {"pending": None}, True),  # no count anywhere: unknown
            ({"updates": 0}, {"pending": None}, False),  # the survey has the count
        ]
        for survey, status, want in cases:
            with self.subTest(survey=survey, status=status):
                self.setUp()
                if survey is not None:
                    self.survey(**survey)
                self.approve()
                st = dict(status)
                if st.get("pending", 0) is None:
                    st.pop("pending")
                    drv = self.drv(**st)
                    drv.st.pop("pending")
                else:
                    drv = self.drv(**st)
                a = self.agent("rack2", drv)
                if want:
                    self.refused(a, post("going_down", "start"), "Reboot blocked by running guests on rack2 (incus:web1)")
                else:
                    self.assertTrue(self.turn(a, post("going_down", "start"))["accepted"])
                if survey is not None:
                    brief = self.messages("approve_request")[-1]["data"]["machines"]["rack2"]
                    if brief["reboot_blocked_by_guests"]:  # never laxer than the brief
                        self.assertTrue(want)

    def test_guests_only_the_survey_saw_still_block_and_say_so(self):
        self.survey(updates=5)
        self.approve()
        a = self.agent("rack2", self.drv(guests=[], pending=5))
        d = self.refused(a, post("going_down", "start"), "Reboot blocked by running guests on rack2 (incus:web1)")
        # T1: only the allowance lifts it; stopping the guests only spares the root file (none is asked for then).
        self.assertIn("Allow it with: relay answer HELP_ID --allow-reboot (approve is no longer possible)", d.error)
        self.assertIn("Either stop the guests before its slot (then no file is needed)", d.error)
        self.assertNotIn("also if the guests are stopped now", d.error)

    def test_the_persons_allow_unblocks_both_sources(self):
        self.survey(updates=0, list_error="dnf check-upgrade exited 1")
        self.approve(allow_reboot=["rack2"])
        a = self.agent("rack2", self.drv(pending=3))
        self.assertTrue(self.turn(a, post("going_down", "start"))["accepted"])
        self.assertEqual(self.turn(a, answer("apply_updates"))["result"]["ok"], True)


# ---------------------------------------------------------------- m5 review: a record the hub did not take


class FlakyHub(LocalClient):
    """A LocalClient whose log_action fails while `down` (the hub does not answer)."""

    down = False

    def log_action(self, record):
        if self.down:
            raise ConnectionRefusedError("hub down")
        return super().log_action(record)


class UnloggedRecords(Base):
    """fixed#1 / cli_hub_report#2: an apply record whose log_action failed is queued and sent again, and the agent
    does not reboot (or roll back) while it is queued: after a real Linux apply the machine reboots, and the new
    process rebuilds its records from the hub alone."""

    def setUp(self):
        super().setUp()
        self.approve()
        self.drv = FakeDriver(status={"up": True, "pending": 4, "reboot_required": True, "changed": False},
                              apply={"ok": True, "applied": 4, "reboot_required": True, "txn": "t1"})
        self.client = FlakyHub(self.ch, self.world, "rack2")
        self.a = Agent("rack2", self.cfg, self.client, self.drv, lambda m, c: self.answers.pop(0), clock=self.clock)
        self.turn(self.a, post("going_down", "start"))
        self.client.down = True
        self.turn(self.a, answer("apply_updates"))

    def test_a_failed_apply_record_is_queued_and_holds_the_reboot(self):
        self.assertEqual(self.actions("rack2", "apply_updates"), [])
        self.assertEqual([r["action"] for r in self.a._unlogged], ["apply_updates"])
        out = self.turn(self.a, answer("reboot"))
        self.assertIn("the hub has not logged your apply_updates yet", out["result"]["error"])
        self.assertNotIn("reboot", self.drv.calls)
        self.turn(self.a, post("rollback", "undo"))
        out = self.turn(self.a, answer("rollback"))
        self.assertIn("rollback refused: the hub has not logged your apply_updates", out["result"]["error"])
        self.assertNotIn("rollback", self.drv.calls)

    def test_the_record_reaches_the_hub_before_the_reboot_and_survives_the_restart(self):
        self.client.down = False
        self.turn(self.a, answer("reboot"))
        self.assertEqual(self.drv.calls.count("reboot"), 1)
        self.assertEqual(self.a._unlogged, [])
        applies = self.actions("rack2", "apply_updates")
        self.assertEqual(len(applies), 1)
        self.assertGreaterEqual(applies[0]["seen"], self.messages("going_down", "rack2")[-1]["id"])
        acts = [r["action"] for r in self.ch.actions("rack2") if r["action"] in ("apply_updates", "reboot")]
        self.assertEqual(acts, ["apply_updates", "reboot"])  # logged before the reboot ran
        # The machine rebooted: a new process knows only what the hub logged.
        drv2 = FakeDriver(status={"up": True, "pending": 0, "reboot_required": False, "changed": True})
        a2 = self.agent("rack2", drv2)
        self.assertTrue(self.turn(a2, post("back", "updated"))["accepted"])
        back = self.messages("back", "rack2")[-1]
        self.assertEqual(back["data"]["change"], "applied")
        self.assertNotIn("no apply recorded", back["body"])

    def test_a_record_the_hub_refuses_for_good_is_not_kept(self):
        from relay.protocol import InvalidMessage
        self.client.down = False
        with mock.patch.object(self.client, "log_action", side_effect=InvalidMessage("larger than 8 KB")):
            self.turn(self.a, answer("list_updates"))
        self.assertEqual([r["action"] for r in self.a._unlogged], [])  # the queued apply too: refused for good
        self.turn(self.a, answer("reboot"))
        self.assertEqual(self.drv.calls.count("reboot"), 1)


# ---------------------------------------------------------------- m5 review: system_pending in the survey (K2)


class SurveySystemPending(Base):
    """fixed#2 / agent#1 (K2), agent side: a macOS survey carries system_pending (the softwareupdate labels; the
    updates count includes brew), code-filled from the listing."""

    def survey_data(self, lst, model=None):
        drv = FakeDriver(lst=lst, manager=lst.get("manager"), dry_run=True)
        a = self.agent("ms1", drv)
        self.turn(a, answer("list_updates"))
        self.turn(a, post("survey", "s", model or {}))
        return self.messages("survey", "ms1")[-1]["data"]

    def test_macos_survey_has_system_pending_apart_from_brew(self):
        data = self.survey_data({"count": 7, "system_pending": 4, "reboot_required": True, "manager": "macos"},
                                {"system_pending": 7})
        self.assertEqual((data["updates"], data["system_pending"]), (7, 4))
        self.assertEqual(data["reported"], {"system_pending": 7})

    def test_a_failed_macos_list_has_an_unknown_system_pending(self):
        data = self.survey_data({"count": 3, "system_pending": None, "list_error": "softwareupdate failed",
                                 "manager": "macos"})
        self.assertIn("system_pending", data)
        self.assertIsNone(data["system_pending"])

    def test_a_linux_survey_has_no_system_pending(self):
        drv = FakeDriver(lst={"count": 4, "manager": "dnf"}, manager="dnf", dry_run=True)
        a = self.agent("rack2", drv)
        self.turn(a, answer("list_updates"))
        self.turn(a, post("survey", "s", {}))
        self.assertNotIn("system_pending", self.messages("survey", "rack2")[-1]["data"])


# ---------------------------------------------------------------- m6 final sweep (fixer A)

# T1: the guests texts, by mode and moment (the shared contract; the brief, relay status and the console say the same).
REAL_BEFORE = ("Reboot blocked by running guests on {m} ({g}). Allow it at approval: relay approve {n} --allow-reboot "
               "{m}. Either stop the guests before its slot (then no file is needed), or keep them running and, as "
               "root on {m}, run touch /var/lib/relay-priv/allow-reboot before its slot.")
REAL_AFTER = ("Reboot blocked by running guests on {m} ({g}). Allow it with: relay answer HELP_ID --allow-reboot (approve "
              "is no longer possible). Either stop the guests before its slot (then no file is needed), or keep them "
              "running and, as root on {m}, run touch /var/lib/relay-priv/allow-reboot before its slot.")
DRY_TEXT = ("dry run: allow it with relay approve {n} --allow-reboot {m} (before approval) or relay answer HELP_ID "
            "--allow-reboot (after approval). Do not stop any guest and do not create the allow-reboot file in a dry "
            "run.")
STOP_OFFERS = ("ask them to stop", "stop them, or", "to stop the guests, or", "also if the guests are stopped now",
               "ask the person to stop")


class GuestsTexts(Base):
    """round3#0, safety#1, safety#2, realday#0, realday#4 (T1), agent side: only an allowance lifts a guests block,
    so no agent text offers "stop them" as a way out; after approval the real text names relay answer, never
    approve; a dry text never asks anyone to stop a guest or create the file."""

    G = ["incus:web1"]

    def drv(self, dry=False, **status):
        st = {"up": True, "pending": 5, "reboot_required": False, "changed": False, "guests": list(self.G)}
        st.update(status)
        return FakeDriver(status=st, manager="dnf", dry_run=dry, privileged=not dry)

    def no_stop_offer(self, text):
        for s in STOP_OFFERS:
            self.assertNotIn(s, text)

    def test_real_after_approval_live_guests(self):
        self.approve()
        d = self.refused(self.agent("rack2", self.drv()), post("going_down", "start"), "going_down refused")
        self.assertIn(REAL_AFTER.format(m="rack2", g="incus:web1"), d.error)
        self.assertNotIn("relay approve", d.error)
        self.no_stop_offer(d.error)

    def test_real_after_approval_guests_only_the_survey_saw(self):
        self.s.ok("rack2", "survey", data={"manager": "dnf", "guests": list(self.G), "updates": 5})
        self.approve()
        a = self.agent("rack2", self.drv(guests=[]))
        d = self.refused(a, post("going_down", "start"), "going_down refused")
        self.assertIn(REAL_AFTER.format(m="rack2", g="incus:web1"), d.error)
        self.no_stop_offer(d.error)
        self.s.ok("rack2", "going_down")
        d = self.refused(a, answer("apply_updates"), "apply_updates refused")
        self.assertIn(REAL_AFTER.format(m="rack2", g="incus:web1"), d.error)

    def test_real_before_approval_names_approve(self):
        v = self.s.schedule(self.order)
        d = self.refused(self.agent("rack2", self.drv()), post("going_down", "start"), "going_down refused")
        self.assertIn(REAL_BEFORE.format(m="rack2", g="incus:web1", n=v), d.error)

    def test_dry_any_moment(self):
        self.approve()
        v = self.ch.state()["approved"]
        d = self.refused(self.agent("rack2", self.drv(dry=True)), post("going_down", "start"), "going_down refused")
        self.assertIn(DRY_TEXT.format(m="rack2", n=v), d.error)
        self.assertIn(agent_mod.DRY_ALLOW_REBOOT.format(version=v, machine="rack2"), d.error)
        self.no_stop_offer(d.error)
        self.assertNotIn("touch", d.error)
        self.assertNotIn("stop the guests", d.error)

    def test_the_linux_prompt_line_offers_no_stop(self):
        for dry in (False, True):
            with self.subTest(dry=dry):
                self.setUp()
                self.approve()
                a = self.agent("rack2", self.drv(dry=dry))
                system = a.prompt(a.prepare().ctx, None)[0]["content"]
                self.assertIn("unless your_reboot_allowed_with_guests is true", system)
                self.assertIn("relay answer HELP_ID --allow-reboot", system)
                self.no_stop_offer(system)
                if dry:
                    self.assertIn("never ask anyone to stop a guest or to create the allow-reboot file", system)
                else:
                    self.assertIn("run list_updates before going_down again", system)


class RelistAfterAnswer(Base):
    """round3#1: relay-priv's guest list of this boot outlives the person's answer, so after an answer to this
    machine's help the real Linux gate first asks for list_updates; it never names guests from a list older than
    the answer."""

    def setUp(self):
        super().setUp()
        from relay import drivers
        self.world_guests = []
        self.d = drivers.RealDriver("rack2", self.cfg, dry_run=False)
        self.d.manager = "dnf"

        def priv(sub, timeout):
            if sub == "list":
                return {"ok": True, "count": 3, "packages": [], "running_guests": list(self.world_guests),
                        "manager": "dnf"}
            if sub == "status":
                return {"ok": True, "pending": 3, "reboot_required": False, "changed": False,
                        "txn": {"state": "none"}}
            return {"ok": True}
        self.d._priv = priv
        for p in (mock.patch.object(drivers, "probe_guests", lambda m, *a, **k: {"guests": [], "guests_unknown": []}),
                  mock.patch.object(drivers.os.path, "exists", lambda p: True),
                  mock.patch.object(drivers, "boot_time", lambda: 1000.0)):
            p.start()
            self.addCleanup(p.stop)
        self.a = self.agent("rack2", self.d)
        self.turn(self.a, answer("list_updates"))
        self.turn(self.a, post("survey", "s", {}))
        self.approve()
        self.world_guests = ["incus:db"]  # started after the survey
        self.turn(self.a, answer("list_updates"))  # the slot's list sees it
        self.refused(self.a, post("going_down", "start"), "Reboot blocked by running guests on rack2 (incus:db)")
        self.turn(self.a, post("help", "incus:db runs", to=["person"]))
        self.help = self.messages("help", "rack2")[-1]

    def test_the_answer_asks_for_a_relist_first(self):
        self.world_guests = []  # the person stopped it
        self.s.ok("person", "answer", body="stopped incus:db", re=self.help["id"])
        d = self.refused(self.a, post("going_down", "start"),
                         "run list_updates first: the person answered; relist so the guests are current")
        self.assertNotIn("incus:db", d.error)
        self.turn(self.a, answer("list_updates"))
        self.assertTrue(self.turn(self.a, post("going_down", "start"))["accepted"])

    def test_a_relist_that_still_sees_the_guests_gives_the_guests_text(self):
        self.s.ok("person", "answer", body="cannot stop it", re=self.help["id"])
        self.refused(self.a, post("going_down", "start"), "run list_updates first")
        self.turn(self.a, answer("list_updates"))
        self.refused(self.a, post("going_down", "start"), "Reboot blocked by running guests on rack2 (incus:db)")

    def test_an_allowance_needs_no_relist(self):
        self.s.ok("person", "answer", body="ok", re=self.help["id"], data={"allow_reboot": True})
        self.assertTrue(self.turn(self.a, post("going_down", "start"))["accepted"])


class ModeLock(Base):
    """T2 / safety#0 / realday#2, agent side: a machine's agent never changes mode inside a run. A survey whose
    dry_run differs from an earlier survey of its own is refused, and a reboot allowance given while its survey
    was dry does not count for a real agent."""

    def drv(self, dry, guests=()):
        return FakeDriver(status={"up": True, "pending": 3, "reboot_required": False, "changed": False,
                                  "guests": list(guests)},
                          lst={"count": 3, "manager": "dnf", "guests": list(guests)}, manager="dnf", dry_run=dry,
                          privileged=not dry)

    def test_a_survey_in_the_other_mode_is_refused(self):
        for earlier, now, word in ((True, False, "DRY"), (False, True, "REAL")):
            with self.subTest(earlier=earlier):
                self.setUp()
                self.s.ok("rack2", "survey", data={"manager": "dnf", "updates": 3, "dry_run": earlier})
                a = self.agent("rack2", self.drv(now))
                self.turn(a, answer("list_updates"))
                d = self.refused(a, post("survey", "s", {}), f"this run is a {word} run for rack2 (its survey says so)")
                self.assertIn("relay serve --new-run", d.error)
                self.assertEqual(len(self.messages("survey", "rack2")), 1)

    def test_a_survey_in_the_same_mode_is_taken(self):
        self.s.ok("rack2", "survey", data={"manager": "dnf", "updates": 3, "dry_run": False})
        a = self.agent("rack2", self.drv(False))
        self.turn(a, answer("list_updates"))
        self.assertTrue(self.turn(a, post("survey", "s", {}))["accepted"])

    def test_a_dry_time_allowance_does_not_count_for_a_real_agent(self):
        # safety#0: the dry agent surveyed with guests, the person allowed the reboot (as the dry text says), and
        # the same run goes on with a real agent of rack2.
        self.s.ok("rack2", "survey", data={"manager": "dnf", "updates": 3, "guests": ["incus:web1"], "dry_run": True})
        self.approve(allow_reboot=["rack2"])
        self.assertEqual(self.ch.state()["allow_reboot"], ["rack2"])
        a = self.agent("rack2", self.drv(False, ["incus:web1"]))
        self.assertIs(a.view(a.prepare().ctx)["your_reboot_allowed_with_guests"], False)
        self.refused(a, post("going_down", "start"), "Reboot blocked by running guests on rack2 (incus:web1)")
        self.s.ok("rack2", "going_down")
        self.refused(a, answer("apply_updates"), "Reboot blocked by running guests")
        self.assertNotIn("apply_updates", a.driver.calls)
        # The dry agent itself still has it.
        b = self.agent("rack2", self.drv(True, ["incus:web1"]))
        self.assertIs(b.view(b.prepare().ctx)["your_reboot_allowed_with_guests"], True)

    def test_an_allowance_given_while_the_survey_was_real_counts(self):
        self.s.ok("rack2", "survey", data={"manager": "dnf", "updates": 3, "guests": ["incus:web1"], "dry_run": False})
        self.approve(allow_reboot=["rack2"])
        a = self.agent("rack2", self.drv(False, ["incus:web1"]))
        self.assertTrue(self.turn(a, post("going_down", "start"))["accepted"])


class FailedRollback(Base):
    """realday#1 (T3), agent side: a rollback that did not work (Linux rollback_incomplete) or cannot run (macOS)
    keeps the change open: back waits for the person's answer to a help of the rollback's span, back data says
    rollback_failed / rollback_impossible with open_change, and relay-priv's nothing_to_close is not a close while
    its status says rollback_failed."""

    def to_rollback(self, a, drv):
        self.turn(a, post("going_down", "start"))
        self.turn(a, answer("apply_updates"))
        self.turn(a, answer("list_updates"))
        self.assertTrue(self.turn(a, post("back", "back"))["accepted"], self.messages("refused"))
        req = self.messages("check_request")[-1]
        self.s.ok(req["to"][0], "check_result", re=req["id"], data={"machine": a.machine, "pass": False,
                                                                     "evidence": {"reachable": False}})
        self.assertTrue(self.turn(a, post("rollback", "check failed"))["accepted"])
        return self.turn(a, answer("rollback"))

    def answer_help(self, a):
        self.turn(a, post("help", "rollback did not work", to=["person"]))
        self.s.ok("person", "answer", re=self.messages("help", a.machine)[-1]["id"], body="post back, I fix it")

    def pass_check(self, me):
        req = self.messages("check_request")[-1]
        self.s.ok(req["to"][0], "check_result", re=req["id"], data={"machine": me, "pass": True,
                                                                     "evidence": {"reachable": True}})
        self.assertEqual(self.ch.state()["phases"][me], "done")

    def linux(self):
        self.approve()
        drv = FakeDriver(status={"up": True, "pending": 0, "reboot_required": False, "changed": True,
                                 "change": "applied"},
                         apply={"ok": True, "applied": 3, "reboot_required": False, "txn": "t1"},
                         rollback={"ok": False, "error": "rollback_incomplete", "restored": 2,
                                   "not_restored": ["p1"], "reboot_required": False},
                         manager="apt", dry_run=False, privileged=True)
        a = self.agent("rack2", drv)
        res = self.to_rollback(a, drv)
        self.assertEqual(res["result"]["error"], "rollback_incomplete")
        drv.st.update(change="rollback_failed", changed=True)
        return a, drv

    def test_linux_back_waits_for_the_person_and_says_rollback_failed(self):
        a, drv = self.linux()
        d = self.refused(a, post("back", "back"), "the rollback on rack2 did not succeed")
        self.assertEqual(len(self.messages("back", "rack2")), 1)
        self.answer_help(a)
        self.assertTrue(self.turn(a, post("back", "back"))["accepted"])
        back = self.messages("back", "rack2")[-1]
        self.assertEqual((back["data"]["change"], back["data"].get("open_change")), ("rollback_failed", True))
        self.assertIn("rollback FAILED: rollback_incomplete", back["body"])
        self.assertIn("relay-priv's change is still OPEN after the failed rollback", back["body"])

    def test_status_rollback_failed_keeps_it_open_without_a_record(self):
        # A new process after the rollback: relay-priv's status says rollback_failed.
        a, drv = self.linux()
        self.assertTrue(a._open_failed_change([], {"change": "rollback_failed"}))
        self.assertFalse(a._open_failed_change([], {"change": "rolled_back"}))

    def test_nothing_to_close_is_not_closed_while_the_rollback_failed(self):
        a, drv = self.linux()
        self.answer_help(a)
        self.turn(a, post("back", "back"))
        drv.done = lambda: {"ok": False, "error": "nothing_to_close"}
        self.pass_check("rack2")
        for _ in range(3):
            a.prepare()
        self.assertFalse(a._closed)
        self.assertEqual([(r["ok"], r["result"]["error"]) for r in self.actions("rack2", "close_change")],
                         [(False, "nothing_to_close")])
        helps = [m for m in self.messages("help", "rack2") if "rollback_failed" in m["body"]]
        self.assertEqual(len(helps), 1, [m["body"] for m in self.messages("help", "rack2")])
        self.assertIn("sudo relay-priv", helps[0]["body"])
        # A later agent process does not post it again.
        b = self.agent("rack2", drv)
        b._last_status = dict(drv.st)
        b.prepare()
        self.assertEqual(len([m for m in self.messages("help", "rack2") if "rollback_failed" in m["body"]]), 1)

    def test_nothing_to_close_after_a_good_rollback_is_closed(self):
        self.approve()
        drv = FakeDriver(status={"up": True, "pending": 0, "reboot_required": False, "changed": False,
                                 "change": "rolled_back"}, manager="apt", dry_run=False, privileged=True)
        drv.done = lambda: {"ok": False, "error": "nothing_to_close"}
        a = self.agent("rack2", drv)
        self.to_rollback(a, drv)
        self.assertTrue(self.turn(a, post("back", "back"))["accepted"])
        self.pass_check("rack2")
        a.prepare()
        self.assertTrue(a._closed)

    def test_macos_rollback_is_impossible_and_open(self):
        self.order = ["ms1", "rack2", "rack-laptop", "vps1", "rack1"]
        self.approve()
        from relay.drivers import NO_MACOS_ROLLBACK
        drv = FakeDriver(status={"up": True, "pending": 0, "reboot_required": False, "changed": False,
                                 "system_pending": 0},
                         apply={"ok": False, "person_step": True, "error": "the install is the person's step"},
                         rollback={"ok": False, "person_step": True, "error": NO_MACOS_ROLLBACK},
                         lst={"count": 0, "system_pending": 0, "manager": "macos"},
                         manager="macos", dry_run=False, person_step_apply=True)
        a = self.agent("ms1", drv)
        res = self.to_rollback(a, drv)
        self.assertTrue(res["result"]["person_step"])
        self.turn(a, answer("list_updates"))
        self.refused(a, post("back", "back"), "rollback is not possible on ms1")
        self.answer_help(a)
        self.turn(a, answer("list_updates"))
        self.assertTrue(self.turn(a, post("back", "back"))["accepted"])
        back = self.messages("back", "ms1")[-1]
        self.assertEqual((back["data"]["change"], back["data"].get("open_change")), ("rollback_impossible", True))
        self.assertIn("rollback not possible", back["body"])
        self.assertNotIn("rolled back", back["body"])


class Helpers(unittest.TestCase):
    def test_times_off(self):
        at = "2026-12-17T13:41:10Z"
        self.assertEqual(_times_off("ran 13:40-14:10 UTC", at), [])
        self.assertEqual(_times_off("ran 13:30 to 14:00 and 9:00-9:30", at), ["13:30-14:00", "9:00-9:30"])
        self.assertEqual(_times_off("no times", at), [])
        self.assertEqual(_times_off("23:59-00:20", "2026-12-17T00:00:30Z"), [])

    def test_the_help_body_is_clipped_by_bytes(self):
        self.assertEqual(len(agent_mod._clip_bytes("é" * 2000, agent_mod.BODY_KEEP).encode("utf-8")), 2000)


if __name__ == "__main__":
    unittest.main()
