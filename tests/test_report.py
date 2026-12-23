"""The report page: built from a run's log, escaped, self-contained."""

import re
import unittest
from unittest import mock

import helpers  # noqa: F401
from helpers import ORDER, Clock, Script, channel

from relay.config import loads
from relay.report import collect, render, summary_line
from relay.scripted import ScriptedModel
from relay.simrun import DEFAULT_CONFIG, run_sim
from relay.store import Store


class Report(unittest.TestCase):
    def test_simulated_run_report(self):
        store = Store(":memory:")
        res = run_sim("rsync-break", lambda m: ScriptedModel("rsync-break"), store=store)
        cfg = loads(DEFAULT_CONFIG)
        d = collect(cfg, store, res.run)
        self.assertEqual(d["done"], 5)
        self.assertEqual(d["rollbacks"], 1)
        vps1 = [m for m in d["machines"] if m["name"] == "vps1"][0]
        self.assertEqual((vps1["result"], vps1["failed_checks"]), ("Pass after rollback", 1))
        # Passing after a rollback is not "updated": vps1 runs its old packages.
        self.assertEqual((d["mode"], d["updated"], d["old_packages"]), ("real", 4, ["vps1"]))
        self.assertEqual(vps1["outcome"], "old_packages")
        self.assertEqual(len(vps1["down_minutes"]), 2)  # its slot, then the rollback's reboot
        page = render(cfg, store, res.run, reasoning="full")
        self.assertIn("Pass after rollback", page)
        self.assertIn("4 of 5", page)
        self.assertIn("passed their outside check", page)
        self.assertNotIn("DRY RUN", page)
        self.assertIn("Down → back by the hub", page)
        self.assertIn("rsync exit 23", page)
        # Self-contained: no external resources or scripts.
        self.assertNotIn("<script", page)
        self.assertEqual(re.findall(r'(?:src|href)="(https?:[^"]*)"', page), [])
        self.assertIn("Content-Security-Policy", page)

    def test_agent_text_is_escaped(self):
        ch = channel()
        s = Script(ch)
        s.ok("rack2", "survey", body='<script>alert("x")</script>', why="<img src=x onerror=alert(1)>",
             data={"note": "</pre><b>bold</b>"})
        page = render(ch.cfg, ch.store, "test", reasoning="full")
        self.assertNotIn("<script>alert", page)
        self.assertNotIn("<img src=x", page)
        self.assertNotIn("</pre><b>", page)
        self.assertIn("&lt;script&gt;", page)

    def test_reasoning_modes(self):
        ch = channel()
        Script(ch).ok("rack2", "survey", why="short why", reasoning="long private reasoning")
        self.assertNotIn("short why", render(ch.cfg, ch.store, "test", reasoning="hidden"))
        summary = render(ch.cfg, ch.store, "test", reasoning="summary")
        self.assertIn("short why", summary)
        self.assertNotIn("long private reasoning", summary)
        self.assertIn("long private reasoning", render(ch.cfg, ch.store, "test", reasoning="full"))


def apply_record(ch, machine, result, ok=None, action="apply_updates", **extra):
    rec = {"action": action, "ok": result.get("ok", True) if ok is None else ok, "result": result, **extra}
    return ch.log_action(machine, rec)["id"]


class ReportCounts(unittest.TestCase):
    """Counts come from the agents' apply records, a dry run says so, and a pass is not always an update."""

    def setUp(self):
        self.clock = Clock()
        self.ch = channel(clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved()
        self.names = self.ch.cfg.names

    def patch_all(self, skip=()):
        for m in [x for x in ORDER if x not in skip]:
            self.s.ok(m, "going_down")
            self.clock.advance(600)
            out = self.s.ok(m, "back")
            req = [x for x in out["derived"] if x["type"] == "check_request"][0]
            self.s.ok(self.s.checker(m), "check_result", re=req["id"],
                      data={"machine": m, "pass": True, "evidence": {"http": 200}})

    def machine(self, d, name):
        return [m for m in d["machines"] if m["name"] == name][0]

    def test_dry_run_report_says_would_apply(self):
        for m in self.names:
            apply_record(self.ch, m, {"ok": True, "dry_run": True, "applied": 0, "would_apply": 7})
        self.patch_all()
        d = collect(self.ch.cfg, self.ch.store, self.ch.run)
        self.assertEqual((d["mode"], d["run_mode"], d["rehearsed"], d["updated"], d["done"]), ("dry run", "dry", 5, 0, 5))
        self.assertEqual({m["updates_text"] for m in d["machines"]}, {"would apply 7 (dry run)"})
        self.assertEqual({m["apply_state"] for m in d["machines"]}, {"would"})
        self.assertEqual({m["would_apply"] for m in d["machines"]}, {7})
        page = render(self.ch.cfg, self.ch.store, self.ch.run)
        self.assertIn("DRY RUN", page)
        self.assertIn("class=banner", page)
        self.assertIn("machines rehearsed", page)
        self.assertNotIn("machines updated", page)
        self.assertIn("Patch day report (dry run)", page)
        self.assertIn("rehearsed (dry run", summary_line(d))

    def test_a_dry_apply_with_nothing_listed_is_nothing_dry_not_nothing(self):
        apply_record(self.ch, "rack2", {"ok": True, "dry_run": True, "applied": 0, "would_apply": 0, "nothing_to_apply": True})
        self.patch_all()
        r2 = self.machine(collect(self.ch.cfg, self.ch.store, self.ch.run), "rack2")
        self.assertEqual((r2["apply_state"], r2["outcome"], r2["updates_text"]),
                         ("nothing_dry", "rehearsed", "nothing to apply (dry run)"))

    def test_updates_come_from_apply_records(self):
        self.s.ok("rack1", "survey", data={"pending": 999})
        apply_record(self.ch, "rack1", {"ok": True, "applied": 12, "new": 1, "seconds": 300, "txn": "t1"})
        self.patch_all()
        d = collect(self.ch.cfg, self.ch.store, self.ch.run)
        r1 = self.machine(d, "rack1")
        self.assertEqual((r1["updates_text"], r1["applied"], r1["outcome"], r1["updates"]), ("12 applied, 1 new", 12, "updated", 999))
        self.assertEqual((r1["apply_seconds"], r1["down_minutes"]), (300, [10.0]))
        self.assertEqual(d["mode"], "real")
        page = render(self.ch.cfg, self.ch.store, self.ch.run)
        self.assertNotIn("999 packages", page)
        self.assertIn("12 applied, 1 new", page)
        self.assertIn("(10 min)", page)

    def test_done_without_apply_record_is_unverified(self):
        self.patch_all()
        d = collect(self.ch.cfg, self.ch.store, self.ch.run)
        self.assertEqual((d["mode"], d["updated"], d["done"]), ("none", 0, 5))
        self.assertEqual(sorted(d["unverified"]), sorted(self.names))
        page = render(self.ch.cfg, self.ch.store, self.ch.run)
        self.assertIn("0 of 5", page)
        self.assertIn("5 of 5", page)

    def test_a_later_refusal_does_not_undo_an_apply(self):
        apply_record(self.ch, "rack1", {"ok": True, "applied": 3, "txn": "t1"})
        apply_record(self.ch, "rack1", {"ok": False, "error": "transaction_open", "txn": {"state": "applied"}})
        apply_record(self.ch, "vps1", {"ok": False, "error": "relay-priv apply exited 2"})
        self.patch_all()
        d = collect(self.ch.cfg, self.ch.store, self.ch.run)
        self.assertEqual((self.machine(d, "rack1")["apply_state"], self.machine(d, "rack1")["outcome"]), ("applied", "updated"))
        v = self.machine(d, "vps1")
        self.assertEqual((v["apply_state"], v["outcome"], v["updates_text"]),
                         ("failed", "unverified", "apply failed: relay-priv apply exited 2"))

    def test_skipped_then_back_is_not_updated(self):
        ch, s, clock = self.ch, self.s, self.clock
        apply_record(ch, "rack2", {"ok": True, "applied": 5})
        s.ok("rack2", "going_down")
        clock.advance(1201)
        out = ch.tick()
        h = [m for m in out if m["type"] == "help" and m["data"].get("reason") == "overdue"][0]
        s.ok("person", "answer", re=h["id"], body="skip", data={"decision": "skip"})
        out = s.ok("rack2", "back")
        req = [x for x in out["derived"] if x["type"] == "check_request"][0]
        s.ok(s.checker("rack2"), "check_result", re=req["id"], data={"machine": "rack2", "pass": True, "evidence": {"http": 200}})
        d = collect(ch.cfg, ch.store, ch.run)
        r2 = self.machine(d, "rack2")
        self.assertTrue(r2["result"].startswith("Pass after it was skipped"))
        self.assertEqual((r2["outcome"], d["not_applied"], d["updated"]), ("not_applied", ["rack2"], 0))

    def person_step(self, back_data, record_dry=False):
        res = {"ok": False, "person_step": True, "error": "the person installs"}
        if record_dry:
            res["dry_run"] = True
        self.patch_all(skip={"ms1"})
        self.s.ok("ms1", "going_down")
        apply_record(self.ch, "ms1", res)
        self.clock.advance(900)
        out = self.s.ok("ms1", "back", data=back_data)
        req = [x for x in out["derived"] if x["type"] == "check_request"][0]
        self.s.ok(self.s.checker("ms1"), "check_result", re=req["id"], data={"machine": "ms1", "pass": True, "evidence": {"http": 200}})
        return self.machine(collect(self.ch.cfg, self.ch.store, self.ch.run), "ms1")

    def test_person_step_counts_only_with_pending_zero(self):
        ms1 = self.person_step({"change": "person_step", "pending": 0})
        self.assertEqual((ms1["apply_state"], ms1["outcome"]), ("person_step", "updated"))

    def test_person_step_with_pending_left_is_unverified(self):
        ms1 = self.person_step({"change": "person_step", "pending": 2})
        self.assertEqual((ms1["outcome"], ms1["updates_text"]), ("unverified", "the person's step, 2 still pending"))

    def test_person_step_reads_system_pending_before_pending(self):
        # brew formulae count in pending but the person's install never touches them
        ms1 = self.person_step({"change": "person_step", "pending": 6, "system_pending": 0})
        self.assertEqual(ms1["outcome"], "updated")

    def test_person_step_reads_a_list_made_after_it(self):
        self.patch_all(skip={"ms1"})
        ms1_down = self.s.ok("ms1", "going_down")["message"]["id"]
        apply_record(self.ch, "ms1", {"ok": False, "person_step": True, "error": "x"})
        apply_record(self.ch, "ms1", {"count": 3, "system_pending": 0}, ok=True, action="list_updates", seen=ms1_down + 1)
        out = self.s.ok("ms1", "back", data={"change": "person_step", "pending": 3})
        req = [x for x in out["derived"] if x["type"] == "check_request"][0]
        self.s.ok(self.s.checker("ms1"), "check_result", re=req["id"], data={"machine": "ms1", "pass": True, "evidence": {"http": 200}})
        ms1 = self.machine(collect(self.ch.cfg, self.ch.store, self.ch.run), "ms1")
        self.assertEqual(ms1["outcome"], "updated")

    def test_a_reused_or_older_list_is_no_evidence(self):
        self.patch_all(skip={"ms1"})
        self.s.ok("ms1", "going_down")
        apply_record(self.ch, "ms1", {"ok": False, "person_step": True, "error": "x"})
        h = self.s.ok("ms1", "help", to=["person"], body="Please install the macOS updates.")["message"]["id"]
        apply_record(self.ch, "ms1", {"count": 3, "system_pending": 0, "reused": True}, ok=True, action="list_updates", seen=h + 1)
        apply_record(self.ch, "ms1", {"count": 3, "system_pending": 0}, ok=True, action="list_updates", seen=h)
        self.s.ok("person", "answer", re=h, body="installed")
        out = self.s.ok("ms1", "back", data={"pending": 3})
        req = [x for x in out["derived"] if x["type"] == "check_request"][0]
        self.s.ok(self.s.checker("ms1"), "check_result", re=req["id"], data={"machine": "ms1", "pass": True, "evidence": {"http": 200}})
        ms1 = self.machine(collect(self.ch.cfg, self.ch.store, self.ch.run), "ms1")
        self.assertEqual(ms1["outcome"], "unverified")

    def test_a_dry_person_step_is_rehearsed_and_says_the_persons_step(self):
        ms1 = self.person_step({}, record_dry=True)
        self.assertEqual((ms1["apply_state"], ms1["outcome"], ms1["updates_text"]),
                         ("person_step", "rehearsed", "the person's step (dry run)"))

    def test_an_explicit_dry_run_shows_the_banner_before_any_apply(self):
        d = collect(self.ch.cfg, self.ch.store, self.ch.run, mode="dry")
        self.assertEqual((d["mode"], d["run_mode"]), ("dry run", "dry"))
        self.assertIn("DRY RUN", render(self.ch.cfg, self.ch.store, self.ch.run, mode="dry"))
        self.assertEqual(collect(self.ch.cfg, self.ch.store, self.ch.run, mode="sim")["run_mode"], "sim")
        self.assertNotIn("DRY RUN", render(self.ch.cfg, self.ch.store, self.ch.run))
        with self.assertRaises(ValueError):
            collect(self.ch.cfg, self.ch.store, self.ch.run, mode="pretend")

    def test_a_back_with_dry_run_marks_the_run_dry(self):
        self.s.ok("rack2", "going_down")
        self.s.ok("rack2", "back", data={"dry_run": True})
        self.assertEqual(collect(self.ch.cfg, self.ch.store, self.ch.run)["mode"], "dry run")

    def test_one_real_agent_in_a_dry_run_is_mixed(self):
        apply_record(self.ch, "rack1", {"ok": True, "applied": 4})
        apply_record(self.ch, "rack2", {"ok": True, "dry_run": True, "would_apply": 9})
        self.patch_all()
        d = collect(self.ch.cfg, self.ch.store, self.ch.run)
        self.assertEqual((d["mode"], d["updated"], d["rehearsed"], d["dry_machines"]), ("mixed", 1, 1, ["rack2"]))
        page = render(self.ch.cfg, self.ch.store, self.ch.run)
        self.assertIn("PARTLY A DRY RUN", page)
        self.assertIn("machines updated", page)
        self.assertIn("machines rehearsed", page)

    def back_after_help(self, back_data, lists=()):
        """ms1's real person step as its prompt tells it: going_down, help, the person's answer, lists, back.
        No apply_updates record."""
        self.patch_all(skip={"ms1"})
        self.s.ok("ms1", "going_down")
        h = self.s.ok("ms1", "help", to=["person"], body="Please install the macOS updates at the console.")["message"]["id"]
        a = self.s.ok("person", "answer", re=h, body="installed and restarted")["message"]["id"]
        for res in lists:
            apply_record(self.ch, "ms1", res, ok=True, action="list_updates", seen=a)
        self.clock.advance(900)
        out = self.s.ok("ms1", "back", data={"facts_from": "relay records", **back_data})
        req = [x for x in out["derived"] if x["type"] == "check_request"][0]
        self.s.ok(self.s.checker("ms1"), "check_result", re=req["id"], data={"machine": "ms1", "pass": True, "evidence": {"http": 200}})
        return self.machine(collect(self.ch.cfg, self.ch.store, self.ch.run), "ms1")

    def test_a_person_step_without_an_apply_record_is_read_from_the_back(self):
        # realday#0: the back data says change person_step and nothing pending; no apply_updates record exists.
        ms1 = self.back_after_help({"change": "person_step", "dry_run": False, "pending": 0, "system_pending": 0},
                                   lists=[{"count": 0, "system_pending": 0}])
        self.assertEqual((ms1["apply_state"], ms1["outcome"], ms1["apply_from"]), ("person_step", "updated", "back"))
        self.assertIn("the person's step", ms1["updates_text"])
        self.assertIn("from the agent's records", ms1["updates_text"])

    def test_a_person_step_from_the_back_with_updates_left_is_unverified(self):
        ms1 = self.back_after_help({"change": "person_step", "dry_run": False, "pending": 6, "system_pending": 2})
        self.assertEqual((ms1["apply_state"], ms1["outcome"]), ("person_step", "unverified"))
        self.assertIn("2 still pending", ms1["updates_text"])

    def test_a_back_after_a_failed_listing_is_not_updated(self):
        # driver#0: the list after the person's answer failed; old agents wrote system_pending 0 beside list_error.
        ms1 = self.back_after_help({"change": "person_step", "dry_run": False, "pending": 0},
                                   lists=[{"count": 0, "system_pending": 0, "list_error": "softwareupdate -l exited 1"}])
        self.assertEqual((ms1["apply_state"], ms1["outcome"]), ("person_step", "unverified"))
        ms1_err = self.machine(self.fresh_back({"change": "person_step", "pending": 0, "system_pending": 0,
                                                "list_error": "softwareupdate -l exited 1"}), "ms1")
        self.assertEqual(ms1_err["outcome"], "unverified")

    def test_a_failed_list_after_the_person_step_record_is_no_evidence(self):
        # driver#0 as the reviewer ran it: apply_updates answered person_step, the list after the person's answer
        # failed but said system_pending 0, and the back copied that 0.
        self.patch_all(skip={"ms1"})
        self.s.ok("ms1", "going_down")
        apply_record(self.ch, "ms1", {"ok": False, "person_step": True, "error": "the person installs"})
        h = self.s.ok("ms1", "help", to=["person"], body="Please install the macOS updates.")["message"]["id"]
        a = self.s.ok("person", "answer", re=h, body="installed")["message"]["id"]
        apply_record(self.ch, "ms1", {"count": 0, "system_pending": 0, "list_error": "softwareupdate -l exited 1"},
                     ok=True, action="list_updates", seen=a)
        out = self.s.ok("ms1", "back", data={"change": "person_step", "pending": 0, "system_pending": 0})
        req = [x for x in out["derived"] if x["type"] == "check_request"][0]
        self.s.ok(self.s.checker("ms1"), "check_result", re=req["id"], data={"machine": "ms1", "pass": True, "evidence": {"http": 200}})
        ms1 = self.machine(collect(self.ch.cfg, self.ch.store, self.ch.run), "ms1")
        self.assertEqual((ms1["apply_state"], ms1["outcome"]), ("person_step", "unverified"))

    def fresh_back(self, back_data):
        self.ch = channel(clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved()
        self.back_after_help(back_data)
        return collect(self.ch.cfg, self.ch.store, self.ch.run)

    def test_an_apply_lost_by_the_hub_is_read_from_the_back(self):
        # cli_hub_report#2: the apply record never reached the hub; the back carries the runtime-filled facts.
        self.s.ok("rack2", "going_down")
        out = self.s.ok("rack2", "back", data={"facts_from": "relay records", "dry_run": False, "change": "applied",
                                                 "applied": 492, "new": 3})
        req = [x for x in out["derived"] if x["type"] == "check_request"][0]
        self.s.ok(self.s.checker("rack2"), "check_result", re=req["id"], data={"machine": "rack2", "pass": True, "evidence": {"http": 200}})
        d = collect(self.ch.cfg, self.ch.store, self.ch.run)
        r2 = self.machine(d, "rack2")
        self.assertEqual((r2["apply_state"], r2["applied"], r2["outcome"], r2["apply_from"]), ("applied", 492, "updated", "back"))
        self.assertEqual(r2["updates_text"], "492 applied, 3 new (from the agent's records, in its back message)")
        self.assertEqual((d["mode"], d["updated"]), ("real", 1))
        # A model-written back (no facts_from) is not a record.
        self.s.ok("rack-laptop", "going_down")
        self.s.ok("rack-laptop", "back", data={"change": "applied", "applied": 9})
        rl = self.machine(collect(self.ch.cfg, self.ch.store, self.ch.run), "rack-laptop")
        self.assertEqual((rl["apply_state"], rl["apply_from"]), ("none", None))

    def test_a_lost_apply_with_an_unknown_count_is_read_from_the_back(self):
        # driver_report#2: the real apply outlived its call (the back says change applied, applied None: "applied
        # (count unknown)") and its record never reached the hub. The check passed: the machine is updated.
        self.s.ok("rack2", "going_down")
        out = self.s.ok("rack2", "back", data={"facts_from": "relay records", "dry_run": False, "change": "applied",
                                                 "applied": None, "rebooted": True})
        req = [x for x in out["derived"] if x["type"] == "check_request"][0]
        self.s.ok(self.s.checker("rack2"), "check_result", re=req["id"], data={"machine": "rack2", "pass": True, "evidence": {"http": 200}})
        d = collect(self.ch.cfg, self.ch.store, self.ch.run)
        r2 = self.machine(d, "rack2")
        self.assertEqual((r2["apply_state"], r2["applied"], r2["outcome"], r2["apply_from"]), ("applied", None, "updated", "back"))
        self.assertEqual(r2["updates_text"], "applied (count unknown) (from the agent's records, in its back message)")
        self.assertEqual((d["mode"], d["updated"]), ("real", 1))
        # A rollback's back carries applied (None here) only when its span had an ok apply: still applied, then
        # rolled back. Without the key, no apply was in that span (an older back may say).
        for data, want in (({"applied": None}, ("applied", "back")), ({}, ("none", None))):
            self.ch = channel(clock=self.clock)
            self.s = Script(self.ch)
            self.s.scheduled_and_approved()
            self.s.ok("rack2", "going_down")
            self.s.ok("rack2", "back", data={"facts_from": "relay records", "dry_run": False, "change": "rolled_back",
                                             "restored": 4, **data})
            r2 = self.machine(collect(self.ch.cfg, self.ch.store, self.ch.run), "rack2")
            self.assertEqual((r2["apply_state"], r2["apply_from"]), want)

    def test_a_dry_apply_lost_by_the_hub_is_read_from_the_back(self):
        self.s.ok("rack2", "going_down")
        self.s.ok("rack2", "back", data={"facts_from": "relay records", "dry_run": True, "change": "would_apply",
                                         "applied": 0, "would_apply": 7})
        r2 = self.machine(collect(self.ch.cfg, self.ch.store, self.ch.run), "rack2")
        self.assertEqual((r2["apply_state"], r2["would_apply"], r2["apply_from"]), ("would", 7, "back"))

    def test_an_apply_record_wins_over_the_back(self):
        apply_record(self.ch, "rack2", {"ok": True, "applied": 12})
        self.s.ok("rack2", "going_down")
        self.s.ok("rack2", "back", data={"facts_from": "relay records", "change": "applied", "applied": 99})
        r2 = self.machine(collect(self.ch.cfg, self.ch.store, self.ch.run), "rack2")
        self.assertEqual((r2["applied"], r2["apply_from"]), (12, "records"))

    def test_an_inferred_mode_reads_the_surveys_dry_run(self):
        # cli_hub_report#3: surveyed and approved, nothing applied yet; the hub's /report passes no mode.
        for m in self.names:
            self.s.ok(m, "survey", data={"updates": 3, "dry_run": True})
        d = collect(self.ch.cfg, self.ch.store, self.ch.run)
        self.assertEqual((d["mode"], d["run_mode"], d["dry_machines"]), ("dry run", "dry", sorted(self.names)))
        page = render(self.ch.cfg, self.ch.store, self.ch.run)
        self.assertIn("DRY RUN", page)
        self.assertNotIn("machines updated", page)

    def test_a_survey_dry_run_does_not_hide_a_real_apply(self):
        self.s.ok("rack1", "survey", data={"updates": 3, "dry_run": True})  # surveyed in a dry run, then started for real
        self.s.ok("rack2", "survey", data={"updates": 3, "dry_run": False})
        apply_record(self.ch, "rack1", {"ok": True, "applied": 3})
        d = collect(self.ch.cfg, self.ch.store, self.ch.run)
        self.assertEqual((d["mode"], d["dry_machines"]), ("real", []))

    def test_a_machine_still_down_shows_an_open_span(self):
        self.s.ok("rack2", "going_down")
        d = collect(self.ch.cfg, self.ch.store, self.ch.run)
        self.assertEqual(self.machine(d, "rack2")["down_minutes"], [None])
        self.assertIn("(not back)", render(self.ch.cfg, self.ch.store, self.ch.run))


class RollbackOutcome(unittest.TestCase):
    """T3 (realday#1): a rollback that did not work is never "Pass after rollback" / old_packages."""

    def setUp(self):
        self.clock = Clock()
        self.ch = channel(clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved()

    def check(self, m, ok):
        out = self.s.ok(m, "back")
        req = [x for x in out["derived"] if x["type"] == "check_request"][0]
        self.s.ok(self.s.checker(m), "check_result", re=req["id"],
                  data={"machine": m, "pass": ok, "evidence": {"http": 200 if ok else "failed: ConnectionRefusedError"}})

    def pass_before(self, m):
        for x in ORDER[:ORDER.index(m)]:
            self.s.ok(x, "going_down")
            self.check(x, True)

    def rolled(self, m, rollback_results, back_data=None, close=()):
        """m applies, fails its check, rolls back (one record per result), comes back and passes."""
        self.pass_before(m)
        apply_record(self.ch, m, {"ok": True, "applied": 3})
        self.s.ok(m, "going_down")
        self.clock.advance(600)
        self.check(m, False)
        self.s.ok(m, "rollback")
        for res in rollback_results:
            apply_record(self.ch, m, res, action="rollback")
        self.clock.advance(300)
        if back_data is None:
            self.check(m, True)
        else:
            out = self.s.ok(m, "back", data=back_data)
            req = [x for x in out["derived"] if x["type"] == "check_request"][0]
            self.s.ok(self.s.checker(m), "check_result", re=req["id"],
                      data={"machine": m, "pass": True, "evidence": {"http": 200}})
        for res in close:
            apply_record(self.ch, m, res, action="close_change")
        d = collect(self.ch.cfg, self.ch.store, self.ch.run, mode="real")
        return d, [x for x in d["machines"] if x["name"] == m][0]

    def test_an_incomplete_linux_rollback_is_rollback_failed_not_old_packages(self):
        d, r2 = self.rolled("rack2", [{"ok": False, "error": "rollback_incomplete", "restored": 2}],
                            close=[{"ok": False, "error": "nothing_to_close"}])
        self.assertEqual((r2["outcome"], r2["rollback_state"]), ("rollback failed", "failed"))
        self.assertNotIn("after rollback", r2["result"])
        self.assertIn("rollback failed", r2["result"])
        self.assertIn("rollback failed (relay-priv's change is still open", r2["updates_text"])
        self.assertEqual((d["old_packages"], d["rollback_failed"]), ([], ["rack2"]))
        self.assertIn("rollback failed on rack2", summary_line(d))
        self.assertIn("rack2's rollback failed", " ".join(c["ended"] for c in d["conflicts"]))
        page = render(self.ch.cfg, self.ch.store, self.ch.run, mode="real")
        self.assertNotIn("Pass after rollback", page)
        self.assertIn("CHANGE STILL OPEN", page)

    def test_a_macos_rollback_is_not_possible_not_old_packages(self):
        d, ms1 = self.rolled("ms1", [{"ok": False, "person_step": True,
                                      "error": "macOS has no rollback of system updates: ask the person (help)."}])
        self.assertEqual((ms1["outcome"], ms1["rollback_state"]), ("rollback not possible", "impossible"))
        self.assertNotIn("after rollback", ms1["result"])
        self.assertIn("rollback not possible", ms1["result"])
        self.assertEqual((d["old_packages"], d["rollback_impossible"]), ([], ["ms1"]))
        page = render(self.ch.cfg, self.ch.store, self.ch.run, mode="real")
        self.assertNotIn("Pass after rollback", page)
        self.assertIn("ROLLBACK NOT POSSIBLE", page)

    def test_a_rollback_read_from_the_back_when_its_record_is_lost(self):
        for change, outcome in (("rollback_failed", "rollback failed"), ("rollback_impossible", "rollback not possible"),
                                ("rolled_back", "old_packages")):
            self.setUp()
            d, r2 = self.rolled("rack2", [], back_data={"facts_from": "relay records", "dry_run": False,
                                                        "change": change, "open_change": change != "rolled_back"})
            self.assertEqual(r2["outcome"], outcome, change)

    def test_a_working_rollback_is_still_old_packages(self):
        d, r2 = self.rolled("rack2", [{"ok": True, "restored": 3, "reboot_required": True},
                                      {"ok": False, "error": "nothing_to_roll_back", "txn": {"state": "rolled_back"}}],
                            close=[{"ok": True}])
        self.assertEqual((r2["outcome"], r2["rollback_state"], r2["result"]), ("old_packages", "rolled_back",
                                                                               "Pass after rollback"))
        self.assertEqual((d["old_packages"], d["rollback_failed"], d["close_failed"]), (["rack2"], [], []))
        # A failed rollback retried with success counts as rolled back.
        self.setUp()
        d, r2 = self.rolled("rack2", [{"ok": False, "error": "rollback_incomplete"}, {"ok": True, "restored": 3}])
        self.assertEqual(r2["outcome"], "old_packages")

    def test_a_refused_close_is_shown(self):
        self.pass_before("rack1")
        apply_record(self.ch, "rack1", {"ok": True, "applied": 3})
        self.s.ok("rack1", "going_down")
        self.check("rack1", True)
        apply_record(self.ch, "rack1", {"ok": False, "error": "apply_failed_open"}, action="close_change")
        d = collect(self.ch.cfg, self.ch.store, self.ch.run, mode="real")
        r1 = [x for x in d["machines"] if x["name"] == "rack1"][0]
        self.assertEqual((r1["close_error"], d["close_failed"]), ("apply_failed_open", ["rack1"]))
        self.assertIn("relay-priv done refused (apply_failed_open)", r1["updates_text"])
        self.assertIn("CHANGE STILL OPEN", render(self.ch.cfg, self.ch.store, self.ch.run, mode="real"))
        # A later close that worked, or only nothing_to_close (an earlier process closed it), is not shown.
        apply_record(self.ch, "rack1", {"ok": True}, action="close_change")
        apply_record(self.ch, "vps1", {"ok": False, "error": "nothing_to_close"}, action="close_change")
        d = collect(self.ch.cfg, self.ch.store, self.ch.run, mode="real")
        self.assertEqual(d["close_failed"], [])


class ConflictLabels(unittest.TestCase):
    def clash(self):
        ch = channel()
        s = Script(ch)
        s.ok("rack-laptop", "propose", data={"slot": 1})
        out = s.refused("rack2", "propose", "lease", data={"slot": 1})
        return ch, out["message"]["id"]

    def test_a_refusal_is_labelled_with_the_refused_attempt(self):
        ch, _ = self.clash()
        d = collect(ch.cfg, ch.store, ch.run)
        self.assertEqual(d["conflicts"][0]["what"], "rack2's propose (slot 1) refused (lease): slot 1 is held by rack-laptop")
        self.assertEqual(d["races"], 0)

    def test_a_stale_refusal_is_a_race_not_a_conflict(self):
        ch, rid = self.clash()
        ch.log_action("rack2", {"action": "stale_refusal", "ok": True, "message_id": rid, "rule": "lease", "snapshot_last_id": 0})
        d = collect(ch.cfg, ch.store, ch.run)
        self.assertEqual((d["conflicts"], d["races"]), ([], 1))
        self.assertIn("refusals from races (agents acted on the same snapshot)", render(ch.cfg, ch.store, ch.run))

    def test_only_race_rules_can_be_races(self):
        ch = channel()
        s = Script(ch)
        out = s.refused("rack2", "agree", "stale_version", data={"version": 7})
        rid = out["message"]["id"]
        s.ok("rack-laptop", "propose", data={"slot": 1})
        out2 = s.send("rack2", "check_result", data={"machine": "rack1", "pass": True, "evidence": {}})
        self.assertFalse(out2["accepted"])
        rule2 = out2["message"]["data"]["rule"]
        for mid, rule in ((rid, "stale_version"), (out2["message"]["id"], rule2)):
            ch.log_action("rack2", {"action": "stale_refusal", "ok": True, "message_id": mid, "rule": rule})
        from relay.rules import RACE_RULES
        self.assertNotIn(rule2, RACE_RULES)  # a mistake, whatever the agent's record says
        d = collect(ch.cfg, ch.store, ch.run)
        self.assertEqual(d["races"], 1)
        self.assertEqual(len(d["conflicts"]), 1)
        self.assertIn(f"rack2's check_result refused ({rule2})", d["conflicts"][0]["what"])


class MachineResults(unittest.TestCase):
    """The result codes of GET /state, which the approval app words for the person."""

    def results(self, phase, rollbacks=0, after_skip=(), skipped_down=None, change=None):
        from relay.report import machine_results
        from relay.store import Store

        store = Store(":memory:")
        self.addCleanup(store.close)
        backs = [{"type": "back", "from": "a", "data": {"facts_from": "relay records", "change": change}}] if change else []
        with mock.patch.object(store, "messages", return_value=backs):
            return machine_results(store, "r", {"phases": {"a": phase}, "rollbacks": {"a": rollbacks},
                                                "after_skip": list(after_skip), "skipped_down": skipped_down or {}})["a"]

    def test_codes(self):
        self.assertEqual(self.results("done"), "done")
        self.assertEqual(self.results("done", after_skip=["a"]), "after_skip")
        self.assertEqual(self.results("done", rollbacks=1), "rolled_back")
        self.assertEqual(self.results("done", rollbacks=1, change="rollback_failed"), "rollback_failed")
        self.assertEqual(self.results("done", rollbacks=1, change="rollback_impossible"), "rollback_impossible")
        self.assertEqual(self.results("skipped", skipped_down={"a": "lost"}), "lost")
        self.assertEqual(self.results("skipped", skipped_down={"a": "down"}), "skipped_down")
        for phase in ("pending", "down", "awaiting_check", "failed", "skipped"):
            self.assertEqual(self.results(phase), phase)


if __name__ == "__main__":
    unittest.main()


class ConsolePage(unittest.TestCase):
    def test_console_is_served_with_a_strict_policy_and_builds_no_html_from_text(self):
        import urllib.request

        from test_hub import HubCase

        from relay.console import CONSOLE_JS

        self.assertNotIn("innerHTML", CONSOLE_JS)
        self.assertNotIn("insertAdjacentHTML", CONSOLE_JS)
        self.assertNotIn("eval(", CONSOLE_JS)
        case = HubCase("run")
        case.setUp()
        try:
            for path, kind in (("/console", "text/html"), ("/console.js", "text/javascript")):
                with urllib.request.urlopen(case.url + path, timeout=5) as r:
                    self.assertTrue(r.headers["Content-Type"].startswith(kind))
                    self.assertIn("script-src 'self'", r.headers["Content-Security-Policy"])
            req = urllib.request.Request(case.url + "/report")
            req.add_header("Authorization", "Bearer " + __import__("test_hub").CONSOLE_TOKEN)
            with urllib.request.urlopen(req, timeout=5) as r:
                self.assertIn("Patch day report", r.read().decode())
        finally:
            case.tearDown()
