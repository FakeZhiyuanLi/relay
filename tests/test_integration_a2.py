"""Batch 3, integration: the real Agent, the channel, the scripted model and a real RealDriver together.

Every outside command goes through a scripted `drivers._run` (no sudo, no softwareupdate, no package manager);
boot_time and the guest probe are stubbed unless a test says otherwise. Each test drives one machine's slot
(and its checker's outside check) from list_updates to done.

- PersonStepRehearsal: ms1 with --dry-person-step (D5): help, the person's answer, a fresh list, back.
- GuestsGate: containers or VMs on a dnf machine stop going_down until the person allows the reboot (D2).
- DryLinuxSlot: a dry dnf slot answers as relay-priv would and the report calls it rehearsed (D4, A2-3).
- MacStatusAfterRestart: a real-mode macOS agent restarted after the person's install lists again (D1).
- DryArgvAllowlist: across whole dry slots, every command is a read-only one, never sudo or relay-priv (A3).
"""

import json
import os
import subprocess
import tempfile
import unittest
from unittest import mock

from helpers import FIVE, ORDER, Script, channel

from relay import drivers, report
from relay.agent import Agent
from relay.config import loads
from relay.drivers import RealDriver
from relay.rules import may_act_summary
from relay.scripted import ScriptedModel
from relay.sim import SimWorld, homelab
from relay.simrun import LocalClient, SimClock

SU_FOUR = ("Software Update Tool\n\nFinding available software\nSoftware Update found the following new or updated "
           "software:\n* Label: Command Line Tools for Xcode 27.3-27.3\n\tTitle: CLT, Version: 27.3, Size: 1KiB, "
           "Recommended: YES, \n* Label: macOS 27.3-26C62\n\tTitle: macOS 27.3, Version: 27.3, Size: 1KiB, "
           "Recommended: YES, Action: restart, \n* Label: Safari 27.3-1\n\tTitle: Safari, Version: 27.3, Size: 1KiB, "
           "Recommended: YES, \n* Label: XProtect-1\n\tTitle: XProtect, Version: 1, Size: 1KiB, Recommended: YES, \n")
SU_ONE = ("Software Update Tool\n\nFinding available software\nSoftware Update found the following new or updated "
          "software:\n* Label: Safari 27.3-1\n\tTitle: Safari, Version: 27.3, Size: 1KiB, Recommended: YES, \n")
SU_NONE = "Software Update Tool\n\nFinding available software\nNo new software available.\n"
DNF_THREE = ("glibc.x86_64  2.44-3.fc45  updates\nkernel.x86_64  6.20.1-1.fc45  updates\n"
             "openssl.x86_64  3.6.1-1.fc45  updates\n")

# Each machine's outside check is a local command, run through the scripted _run.
CHECKED = FIVE.replace('checked_by = "', 'checks = ["cmd:relay-test-check"]\nchecked_by = "')


class CheckerDriver:
    """The checker's own machine is idle; its outside check is RealDriver.check (through the scripted _run)."""

    def __init__(self, machine, cfg):
        self.real = RealDriver(machine, cfg, dry_run=True)

    def status(self):
        return {"up": True, "pending": 0, "reboot_required": False, "changed": False}

    def check(self, target, service=None):
        return self.real.check(target)


class Slot(unittest.TestCase):
    """A channel and helpers to run one machine's agent (the scripted model) through its slot."""

    me = "ms1"
    order = ["ms1", "rack2", "rack-laptop", "vps1", "rack1"]

    def setUp(self):
        self.clock = SimClock()
        self.cfg = loads(CHECKED)
        self.world = SimWorld(homelab(self.clock), self.clock, [], [])
        self.ch = channel(self.cfg, clock=self.clock)
        self.s = Script(self.ch)
        self.calls = []
        self.rules = []  # (substring of the joined argv, (rc, stdout, stderr))
        self.boot = 1000.0
        self.guests = []
        self.forced = []  # model answers given before the scripted model's own
        self.scripted = ScriptedModel("clean")
        for p in (mock.patch.object(drivers, "_run", self.fake_run),
                  mock.patch.object(drivers, "boot_time", lambda: self.boot),
                  mock.patch.object(drivers, "probe_guests",
                                    lambda manager: {"guests": list(self.guests), "guests_unknown": []}),
                  mock.patch.object(drivers.shutil, "which", lambda name: None)):
            p.start()
            self.addCleanup(p.stop)

    def fake_run(self, argv, timeout=120.0):
        self.calls.append(list(argv))
        line = " ".join(argv)
        for sub, ans in self.rules:
            if sub in line:
                return subprocess.CompletedProcess(argv, *ans)
        if "relay-test-check" in line:
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.CompletedProcess(argv, 1, "", "")

    def model(self, messages, ctx):
        return self.forced.pop(0) if self.forced else self.scripted(messages, ctx)

    def driver(self, manager, dry_run=True, **kw):
        d = RealDriver(self.me, self.cfg, dry_run=dry_run, **kw)
        d.manager = manager
        return d

    def agent(self, driver, me=None):
        return Agent(me or self.me, self.cfg, LocalClient(self.ch, self.world, me or self.me), driver, self.model,
                     clock=self.clock)

    def step(self, a, advance=30.0):
        """One turn, then the clock moves on. Returns what the agent did: an action, a message type, 'skip',
        or 'help' (its model gave invalid answers)."""
        out = a.step()
        self.clock.advance(advance)
        if out.get("skipped"):
            return "skip"
        if out["action"] == "post":
            return out["args"]["type"] + ("" if out.get("accepted") else " (refused)")
        return out["action"]

    def until(self, a, done, limit=20):
        trace = []
        for _ in range(limit):
            if done(trace):
                return trace
            trace.append(self.step(a))
        self.fail(f"not done after {limit} turns: {trace}")

    def survey_and_approve(self, a, allow_reboot=None):
        """The agent lists and posts its survey; the schedule (`order`) is agreed and approved."""
        trace = self.until(a, lambda t: "survey" in t)
        v = self.s.schedule(self.order)
        data = {"version": v}
        if allow_reboot is not None:
            data["allow_reboot"] = allow_reboot
        self.s.ok("person", "approved", data=data)
        return trace

    def refused(self, a, text, contains):
        """The model's answer is refused (three times); nothing is posted or done."""
        self.forced = [text] * 3
        d = a.decide(a.prepare())
        self.forced = []
        self.assertIsNone(d.act, d)
        self.assertIn(contains, d.error)

    def check_by_checker(self):
        """The machine's checker agent (the scripted model) checks it from outside and reports."""
        checker = self.cfg.machine(self.me).checked_by
        c = self.agent(CheckerDriver(checker, self.cfg), me=checker)
        trace = self.until(c, lambda t: "check_result" in t)
        self.assertEqual(trace, ["check", "check_result"])
        res = self.messages("check_result", checker)[-1]
        self.assertTrue(res["data"]["pass"])
        self.assertTrue(res["body"].startswith(f"[check tool: {self.me} passes the outside check]"), res["body"])

    def messages(self, mtype, who=None):
        return [m for m in self.ch.store.messages("test") if m["type"] == mtype and (who is None or m["from"] == who)]

    def records(self, action, who=None):
        return [r for r in self.ch.actions(who or self.me) if r["action"] == action]

    def down_deadline(self):
        exp = [e for e in self.ch.state()["expecting"] if e["kind"] in ("down", "rollback") and self.me in e["from"]]
        self.assertEqual(len(exp), 1, exp)
        return exp[0]["deadline"]


def answer(action, args=None):
    return json.dumps({"action": action, "args": args or {}, "why": "forced"})


def post(mtype, body="", data=None, to=None):
    return answer("post", {"type": mtype, "to": to or ["all"], "body": body, "data": data or {}})


class PersonStepRehearsal(Slot):
    """`relay agent --machine ms1 --dry-person-step`: the rehearsal of the real day's macOS person step."""

    def test_help_answer_list_back_check_done(self):
        self.rules = [("softwareupdate", (0, SU_FOUR, ""))]
        drv = self.driver("macos", dry_run=True, person_step=True)
        a = self.agent(drv)
        self.assertEqual(self.survey_and_approve(a), ["list_updates", "survey"])
        survey = self.messages("survey", "ms1")[-1]["data"]
        self.assertEqual((survey["updates"], survey["manager"], survey["dry_run"]), (4, "macos", True))

        trace = self.until(a, lambda t: "help" in t)
        self.assertEqual(trace, ["going_down", "apply_updates", "help"])
        apply = self.records("apply_updates")[-1]
        self.assertEqual((apply["ok"], apply["result"]["person_step"], apply["result"]["dry_run"]), (False, True, True))
        hid = self.messages("help", "ms1")[-1]
        self.assertEqual(hid["to"], ["person"])
        self.assertIn("dry run", hid["body"])
        down_ts = self.ch.state()["down_since"]["ms1"]

        # Until the person answers: the agent waits, and back is refused.
        self.assertEqual([self.step(a) for _ in range(3)], ["wait", "skip", "skip"])
        self.refused(a, post("back", "ms1 is back"), "run list_updates first")
        self.assertEqual(self.messages("back"), [])
        self.assertEqual(len(self.messages("help", "ms1")), 1)  # asked once since going_down

        # The person answers late: the back deadline (R5b) restarts from the answer, so no overdue Help follows.
        self.clock.advance(1100)
        self.rules = [("softwareupdate", (0, SU_ONE, ""))]  # what the machine lists after the person's step
        ans = self.s.ok("person", "answer", re=hid["id"], body="rehearsed: nothing installed")["message"]
        deadline = self.down_deadline()
        self.assertEqual(deadline, ans["ts"] + self.cfg.rules.back_within_s)
        self.assertGreater(deadline, down_ts + self.cfg.rules.back_within_s)
        listed_before = len([c for c in self.calls if c[0] == "softwareupdate"])

        trace = self.until(a, lambda t: "back" in t)
        self.assertEqual(trace, ["list_updates", "back"])
        self.assertGreater(len([c for c in self.calls if c[0] == "softwareupdate"]), listed_before)  # listed again
        lst = self.records("list_updates")[-1]
        self.assertGreaterEqual(lst["seen"], ans["id"])
        back = self.messages("back", "ms1")[-1]
        data = back["data"]
        self.assertEqual((data["change"], data["dry_run"], data["applied"]), ("person_step", True, 0))
        self.assertEqual((data["pending"], data["system_pending"]), (1, 1))  # from the list after the answer
        self.assertTrue(back["body"].startswith("[dry run: nothing installed] [relay records: ms1 down "), back["body"])
        self.assertIn("the person's step", back["body"])
        self.ch.tick()
        self.assertNotIn("ms1", self.ch.state()["overdue"])

        self.check_by_checker()
        self.assertEqual(self.ch.state()["phases"]["ms1"], "done")
        self.assertEqual(len(self.messages("help", "ms1")), 1)
        self.assertEqual(a.invalid, 3)  # only the refused back this test forced
        d = report.collect(self.cfg, self.ch.store, "test", mode="dry")
        ms1 = next(m for m in d["machines"] if m["name"] == "ms1")
        self.assertEqual((ms1["outcome"], ms1["apply_state"]), ("rehearsed", "person_step"))
        self.assertEqual(d["updated"], 0)


class GuestsGate(Slot):
    """Containers or VMs run on a dnf machine: no going_down (or apply) until the person allows its reboot."""

    me = "rack2"
    order = ORDER

    def setUp(self):
        super().setUp()
        self.rules = [("check-upgrade", (100, DNF_THREE, ""))]
        self.guests = ["incus: web1"]
        self.drv = self.driver("dnf")
        self.a = self.agent(self.drv)

    def finish_slot(self):
        trace = self.until(self.a, lambda t: "back" in t)
        self.assertEqual(trace, ["apply_updates", "reboot", "back"])
        rb = self.records("reboot")[-1]["result"]
        self.assertEqual((rb["would_reboot"], rb["running_guests"]), (True, ["incus: web1"]))
        self.check_by_checker()
        self.assertEqual(self.ch.state()["phases"]["rack2"], "done")
        self.assertEqual(len([r for r in self.records("apply_updates") if r["ok"]]), 1)

    def test_going_down_waits_for_the_persons_allow_reboot_answer(self):
        self.survey_and_approve(self.a)
        survey = self.messages("survey", "rack2")[-1]["data"]
        self.assertEqual(survey["guests"], ["incus: web1"])
        self.assertIn("rack2", self.messages("approve_request")[-1]["data"]["reboot_blocked"])
        self.assertEqual(self.step(self.a), "help")  # three refused going_down: the agent asks the person
        self.assertEqual(self.messages("going_down"), [])
        help_msg = self.messages("help", "rack2")[-1]
        self.assertIn("Reboot blocked by running guests on rack2 (incus: web1)", help_msg["body"])
        self.assertIn("relay answer HELP_ID --allow-reboot (after approval)", help_msg["body"])
        self.assertIn("Do not stop any guest", help_msg["body"])
        self.assertNotIn("ask them to stop", help_msg["body"])
        self.refused(self.a, answer("apply_updates"), "Reboot blocked by running guests on rack2")
        self.assertEqual(self.records("apply_updates"), [])
        # A plain answer is not permission.
        self.s.ok("person", "answer", re=help_msg["id"], body="go ahead")
        self.assertEqual(self.step(self.a), "help")
        self.assertEqual(self.messages("going_down"), [])
        help2 = self.messages("help", "rack2")[-1]
        self.s.ok("person", "answer", re=help2["id"], body="allowed", data={"allow_reboot": True})
        self.assertEqual(self.ch.state()["allow_reboot"], ["rack2"])
        self.assertEqual(self.step(self.a), "going_down")
        self.finish_slot()

    def test_an_approval_with_allow_reboot_lets_the_slot_through(self):
        self.survey_and_approve(self.a, allow_reboot=["rack2"])
        # The brief (before the approval) shows the block; the approval itself carries the permission.
        self.assertEqual(self.messages("approve_request")[-1]["data"]["reboot_blocked"], ["rack2"])
        self.assertEqual(self.ch.state()["allow_reboot"], ["rack2"])
        self.assertEqual(self.step(self.a), "going_down")
        self.finish_slot()
        self.assertEqual(self.messages("help", "rack2"), [])

    def test_an_approval_for_another_machine_does_not_count(self):
        self.survey_and_approve(self.a, allow_reboot=["rack1"])
        self.assertEqual(self.step(self.a), "help")
        self.assertEqual(self.messages("going_down"), [])


class DryLinuxSlot(Slot):
    """A dry dnf slot answers as relay-priv would: one apply, a reboot because of it, back says would apply."""

    me = "rack2"
    order = ORDER

    def test_one_apply_a_dry_reboot_back_and_the_report_says_rehearsed(self):
        self.rules = [("check-upgrade", (100, DNF_THREE, ""))]
        drv = self.driver("dnf")
        a = self.agent(drv)
        self.survey_and_approve(a)
        self.assertEqual(self.until(a, lambda t: "apply_updates" in t), ["going_down", "apply_updates"])
        res = self.records("apply_updates")[-1]["result"]
        self.assertEqual((res["ok"], res["dry_run"], res["applied"], res["would_apply"], res["reboot_required"]),
                         (True, True, 0, 3, True))
        # A second apply: the agent refuses it from its own records, the hub would too, and the dry driver answers
        # as relay-priv does.
        self.refused(a, answer("apply_updates"), "you already ran apply_updates in this slot (dry run: would apply)")
        ok, why = may_act_summary(self.ch.state(), self.cfg, "rack2", "apply_updates")
        self.assertFalse(ok)
        self.assertIn("already applied in this slot", why)
        self.assertEqual(drv.apply_updates()["error"], "transaction_open")
        self.assertTrue(a._last_status["reboot_required"])
        self.refused(a, post("back", "back"), "reboot first")

        self.assertEqual(self.until(a, lambda t: "back" in t), ["reboot", "back"])
        self.assertTrue(self.records("reboot")[-1]["result"]["would_reboot"])
        back = self.messages("back", "rack2")[-1]
        self.assertTrue(back["body"].startswith("[dry run: nothing installed] [relay records: rack2 down "), back["body"])
        self.assertIn("would apply 3", back["body"])
        data = back["data"]
        self.assertEqual((data["change"], data["would_apply"], data["applied"], data["rebooted"], data["dry_run"]),
                         ("would_apply", 3, 0, True, True))
        self.check_by_checker()
        self.assertEqual(self.ch.state()["phases"]["rack2"], "done")
        self.assertEqual(len([r for r in self.records("apply_updates") if r["ok"]]), 1)

        for mode in ("dry", None):  # the CLI's --mode dry, and inferred from the records
            d = report.collect(self.cfg, self.ch.store, "test", mode=mode)
            m = next(x for x in d["machines"] if x["name"] == "rack2")
            self.assertEqual((m["outcome"], m["apply_state"], m["would_apply"]), ("rehearsed", "would", 3))
            self.assertEqual(m["updates_text"], "would apply 3 (dry run)")
            self.assertEqual((d["mode"], d["updated"], d["rehearsed"]), ("dry run", 0, 1))
            page = report.render(self.cfg, self.ch.store, "test", mode=mode)
            self.assertIn("DRY RUN", page)
            self.assertIn("machines rehearsed (dry run: nothing installed)", page)
            self.assertNotIn("machines updated", page)
            self.assertNotIn("3 applied", page)
            self.assertIn("rehearsed (dry run: nothing installed)", report.summary_line(d))


class MacStatusAfterRestart(Slot):
    """ms1 for real: the person installs and restarts; the agent comes back as a new process (a new driver, a new
    boot) and lists again: pending is the new listing, never a silent 0."""

    def test_the_restarted_agent_lists_again_and_back_reports_it(self):
        self.rules = [("softwareupdate", (0, SU_FOUR, ""))]
        drv = self.driver("macos", dry_run=False)
        self.assertTrue(drv.person_step_apply)
        a = self.agent(drv)
        self.survey_and_approve(a)
        self.assertEqual(self.until(a, lambda t: "help" in t), ["going_down", "apply_updates", "help"])
        self.assertEqual((a._last_status["pending"], a._last_status["system_pending"]), (4, 4))
        self.assertIs(a._last_status["restarted_since_going_down"], False)
        hid = self.messages("help", "ms1")[-1]["id"]

        # The person installs and the machine restarts: a new boot and a new agent process with a new driver.
        self.clock.advance(900)
        self.boot = self.clock()
        self.rules = [("softwareupdate", (0, SU_NONE, ""))]
        before = len(self.calls)
        drv2 = self.driver("macos", dry_run=False)
        a2 = self.agent(drv2)
        self.assertEqual(self.step(a2), "wait")  # asked once already; waits for the person's answer
        self.assertIn(["softwareupdate", "-l"], self.calls[before:])  # the new process listed before its status
        st = a2._last_status
        self.assertEqual((st["pending"], st["system_pending"], st.get("list_error")), (0, 0, None))
        self.assertIs(st["restarted_since_going_down"], True)
        self.assertEqual(st["booted_at"], self.boot)
        self.assertEqual(len(self.messages("help", "ms1")), 1)

        ans = self.s.ok("person", "answer", re=hid, body="installed and restarted")["message"]
        self.assertEqual(self.until(a2, lambda t: "back" in t), ["list_updates", "back"])
        self.assertGreaterEqual(self.records("list_updates")[-1]["seen"], ans["id"])
        back = self.messages("back", "ms1")[-1]
        self.assertEqual((back["data"]["change"], back["data"]["pending"], back["data"]["system_pending"],
                          back["data"]["dry_run"]), ("person_step", 0, 0, False))
        self.assertIn("now pending 0", back["body"])
        self.check_by_checker()
        d = report.collect(self.cfg, self.ch.store, "test", mode="real")
        ms1 = next(m for m in d["machines"] if m["name"] == "ms1")
        self.assertEqual((ms1["outcome"], ms1["apply_state"]), ("updated", "person_step"))

    def test_a_failed_listing_after_the_restart_is_not_zero_pending(self):
        self.rules = [("softwareupdate", (0, SU_FOUR, ""))]
        a = self.agent(self.driver("macos", dry_run=False))
        self.survey_and_approve(a)
        self.until(a, lambda t: "help" in t)
        self.clock.advance(900)
        self.boot = self.clock()
        self.rules = [("softwareupdate", (1, "", "softwareupdate: cannot reach the catalog"))]
        a2 = self.agent(self.driver("macos", dry_run=False))
        self.step(a2)
        st = a2._last_status
        self.assertEqual(st["list_error"], "softwareupdate -l exited 1")
        # The new process knows no good listing: the back data cannot claim the install finished.
        self.assertNotEqual((st["pending"], st.get("list_error")), (0, None))
        hid = self.messages("help", "ms1")[-1]["id"]
        self.s.ok("person", "answer", re=hid, body="installed")
        self.until(a2, lambda t: "back" in t)
        back = self.messages("back", "ms1")[-1]["data"]
        self.assertEqual(back["change"], "person_step")
        d = report.collect(self.cfg, self.ch.store, "test", mode="real")
        self.assertNotEqual(next(m for m in d["machines"] if m["name"] == "ms1")["outcome"], "updated")


class DryArgvAllowlist(Slot):
    """A3 across whole dry slots, with the real guest probe and boot_time: every command a dry agent runs is a
    read-only one from this list, never sudo and never relay-priv (even installed, with sudo on PATH)."""

    ALLOWED = {"apt-get": "-s", "dnf": "check-upgrade", "dnf5": "needs-restarting", "needs-restarting": "-r",
               "softwareupdate": "-l", "brew": "outdated", "incus": "list", "pgrep": None, "docker": "ps",
               "sysctl": "kern.boottime", "relay-test-check": None}

    def setUp(self):
        super().setUp()
        tools = {"apt-get", "dnf", "dnf5", "needs-restarting", "brew", "incus", "docker", "sudo"}
        fd, fake_priv = tempfile.mkstemp()
        os.close(fd)
        self.addCleanup(os.unlink, fake_priv)
        real_boot = dict(drivers._BOOT)
        drivers._BOOT.clear()
        self.addCleanup(lambda: (drivers._BOOT.clear(), drivers._BOOT.update(real_boot)))
        for p in (mock.patch.object(drivers, "probe_guests", _real_probe),
                  mock.patch.object(drivers, "boot_time", _real_boot_time),
                  mock.patch.object(drivers, "PRIV_PATH", fake_priv),
                  mock.patch.object(drivers.platform, "system", lambda: "Darwin"),  # boot_time asks sysctl
                  mock.patch.object(drivers.shutil, "which",
                                    lambda name: "/usr/bin/" + name if name in tools else None)):
            p.start()
            self.addCleanup(p.stop)
        self.rules = [("softwareupdate", (0, SU_FOUR, "")), ("sysctl", (0, "{ sec = 1000, usec = 0 }\n", "")),
                      ("incus list", (1, "", "Error: not authorized")), ("docker ps", (0, "", "")),
                      ("pgrep", (1, "", "")), ("check-upgrade", (100, DNF_THREE, "")),
                      ("needs-restarting", (0, "", "")),
                      ("apt-get", (0, "Inst sudo [1.0] (1.1 Ubuntu [amd64])\n", "")),
                      ("brew", (0, json.dumps({"formulae": []}), ""))]

    def slot(self, me, manager, person_step=False):
        self.me = me
        self.order = [me] + [m for m in ORDER if m != me]
        a = self.agent(self.driver(manager, person_step=person_step))
        self.survey_and_approve(a, allow_reboot=[me])
        if person_step:
            self.until(a, lambda t: "help" in t)
            self.s.ok("person", "answer", re=self.messages("help", me)[-1]["id"], body="rehearsed")
        trace = self.until(a, lambda t: "back" in t)
        self.check_by_checker()
        self.step(a)  # done: the agent closes its change (a dry run calls nothing)
        self.assertEqual(self.ch.state()["phases"][me], "done")
        return trace

    def test_every_command_of_a_dry_slot_is_allowed(self):
        self.assertEqual(self.slot("rack2", "dnf"), ["going_down", "apply_updates", "reboot", "back"])
        self.assertTrue(any(c[0] == "dnf" for c in self.calls))
        self.setUp_next()
        self.assertEqual(self.slot("rack1", "apt"), ["going_down", "apply_updates", "reboot", "back"])
        self.assertTrue(any(c[0] == "apt-get" for c in self.calls))
        self.setUp_next()
        self.slot("ms1", "macos", person_step=True)
        self.assertTrue(any(c[0] == "softwareupdate" for c in self.calls))
        self.assertTrue(any(c[0] == "incus" for c in self.calls))  # the real probe ran
        for argv in self.calls:
            self.assertNotIn("sudo", argv)
            self.assertFalse(any(drivers.PRIV_PATH in x or "relay-priv" in x for x in argv), argv)
            self.assertIn(argv[0], self.ALLOWED, argv)
            if self.ALLOWED[argv[0]]:
                self.assertIn(self.ALLOWED[argv[0]], " ".join(argv), argv)

    def setUp_next(self):
        """A fresh channel for the next machine's slot; the command log is kept."""
        self.clock = SimClock()
        self.world = SimWorld(homelab(self.clock), self.clock, [], [])
        self.ch = channel(self.cfg, clock=self.clock)
        self.s = Script(self.ch)


_real_probe = drivers.probe_guests
_real_boot_time = drivers.boot_time


class FakePriv:
    """`sudo -n relay-priv SUB` for real-mode slots, answering as tools/relay-priv does (no sudo is ever run)."""

    def __init__(self, t, count=3, manager="apt"):
        self.t, self.count, self.manager = t, count, manager
        self.txn = None  # {"state", "boot", "outcome"}
        self.listed_boot = None
        self.apply_answer = None  # (rc, answer, txn) instead of a clean apply
        self.rollback_answer = None  # (rc, answer, txn state) instead of a clean rollback
        self.calls = []

    def summary(self):
        if not self.txn:
            return {"state": "none"}
        return {"id": "t1", "state": self.txn["state"], "upgrade": self.count,
                **({"outcome": self.txn["outcome"]} if self.txn.get("outcome") else {})}

    def is_open(self):
        return bool(self.txn) and self.txn["state"] in ("applied", "rollback_failed")

    def reboot_needed(self):
        return bool(self.txn) and self.txn["state"] in ("applied", "rolled_back") and self.txn["boot"] == self.t.boot

    def __call__(self, sub):
        self.calls.append(sub)
        if sub == "list":
            self.listed_boot = self.t.boot
            return 0, {"ok": True, "manager": self.manager, "count": self.count, "reboot_required": False,
                       "restart_expected": True, "packages": [{"name": f"p{i}", "from": "1", "to": "2"}
                                                              for i in range(self.count)],
                       "running_guests": [], "txn": self.summary()}
        if sub == "status":
            pending = 0 if self.txn else self.count
            return 0, {"ok": True, "up": True, "pending": pending, "reboot_required": self.reboot_needed(),
                       "changed": self.is_open(), "running": False, "txn": self.summary()}
        if sub == "apply":
            if self.is_open():
                return 1, {"ok": False, "error": "transaction_open", "txn": self.summary()}
            if self.apply_answer is not None:
                rc, out, txn = self.apply_answer
                self.txn = dict(txn, boot=self.t.boot)
                return rc, out
            self.txn = {"state": "applied", "boot": self.t.boot, "outcome": "ok"}
            return 0, {"ok": True, "applied": self.count, "new": 0, "held": [], "reboot_required": True, "txn": "t1"}
        if sub == "reboot":
            if not self.reboot_needed():
                return 1, {"ok": False, "error": "no_reboot_needed"}
            return 0, {"ok": True, "in_s": 5}
        if sub == "rollback":
            if not self.is_open():
                return 1, {"ok": False, "error": "nothing_to_roll_back", "txn": self.summary()}
            if self.rollback_answer is not None:
                rc, out, state = self.rollback_answer
                self.txn.update(state=state, boot=self.t.boot)
                return rc, out
            self.txn.update(state="rolled_back", boot=self.t.boot, outcome=None)
            return 0, {"ok": True, "restored": self.count, "reboot_required": True}
        if sub == "done":
            if self.txn and self.txn["state"] == "applied" and self.txn.get("outcome") != "ok":
                return 1, {"ok": False, "error": "apply_failed_open"}
            if not self.txn or self.txn["state"] not in ("applied", "rolled_back") or self.txn.get("closed"):
                return 1, {"ok": False, "error": "nothing_to_close", "txn": self.summary()}  # as relay-priv cmd_done
            if self.reboot_needed():
                return 1, {"ok": False, "error": "reboot_pending"}
            self.txn["closed"] = True
            return 0, {"ok": True, "txn": self.summary()}
        return 2, {"ok": False, "error": "usage"}


class RealLinuxSlot(Slot):
    """A real-mode apt slot through a fake relay-priv: a partly failed apply (realday#2) and an apply that outlived
    its call (realday#3)."""

    me = "rack2"
    order = ORDER

    def setUp(self):
        super().setUp()
        self.priv = FakePriv(self)
        exists = os.path.exists
        for p in (mock.patch.object(drivers.os.path, "exists", lambda q: q == drivers.PRIV_PATH or exists(q)),
                  mock.patch("time.sleep", lambda s: None)):
            p.start()
            self.addCleanup(p.stop)

    def fake_run(self, argv, timeout=120.0):
        if argv[:3] == ["sudo", "-n", drivers.PRIV_PATH]:
            self.calls.append(list(argv))
            rc, out = self.priv(argv[-1])
            return subprocess.CompletedProcess(argv, rc, json.dumps(out), "")
        return super().fake_run(argv, timeout)

    def rebooted(self):
        """The machine restarts: a new boot, and a new agent process with a new driver."""
        self.clock.advance(60)
        self.boot = self.clock()
        return self.agent(self.driver("apt", dry_run=False))

    def test_a_partly_failed_apply_is_rolled_back_not_ended_with_a_plain_back(self):
        self.priv.apply_answer = (1, {"ok": False, "error": "apply_failed", "rc": 100, "changed": True,
                                      "detail": "partly applied: roll back (rollback restores the staged versions)"},
                                  {"state": "applied", "outcome": "failed"})
        a = self.agent(self.driver("apt", dry_run=False))
        self.survey_and_approve(a)
        self.assertEqual(self.until(a, lambda t: "reboot" in t), ["going_down", "apply_updates", "reboot"])
        a2 = self.rebooted()
        self.assertEqual(a2._read_status()["change_outcome"], "failed")
        self.assertEqual(self.step(a2), "help")  # the model's back is refused three times: it asks the person
        self.assertEqual(self.messages("back"), [])
        help_msg = self.messages("help", "rack2")[-1]
        self.assertIn("relay-priv's change is still open", help_msg["body"])
        self.s.ok("person", "answer", re=help_msg["id"], body="roll it back")
        self.forced = [post("rollback", "apply failed partway: rolling back")]
        self.assertEqual(self.step(a2), "rollback")
        self.assertEqual(self.until(a2, lambda t: "reboot" in t), ["rollback", "reboot"])
        a3 = self.rebooted()
        self.assertEqual(self.until(a3, lambda t: "back" in t), ["back"])
        back = self.messages("back", "rack2")[-1]
        self.assertEqual((back["data"]["change"], back["data"]["restored"]), ("rolled_back", 3))
        self.assertIn("rolled back (restored 3)", back["body"])
        self.check_by_checker()
        self.step(a3)
        self.assertTrue(self.priv.txn.get("closed"))
        self.assertEqual([r["ok"] for r in self.records("close_change")], [True])

    def test_an_apply_that_outlived_its_call_is_not_reported_as_0_updates(self):
        self.priv.count = 490
        self.priv.apply_answer = (124, {}, {"state": "applied", "outcome": "ok"})  # the 3600 s call timed out
        a = self.agent(self.driver("apt", dry_run=False))
        self.survey_and_approve(a)
        self.assertEqual(self.until(a, lambda t: "reboot" in t), ["going_down", "apply_updates", "reboot"])
        res = self.records("apply_updates")[-1]["result"]
        self.assertEqual((res["ok"], res["state"]), (True, "applied"))
        a2 = self.rebooted()
        self.assertEqual(self.until(a2, lambda t: "back" in t), ["back"])
        back = self.messages("back", "rack2")[-1]
        self.assertNotIn("applied 0 updates", back["body"])
        self.assertIn(back["data"]["applied"], (None, 490))  # unknown, or relay-priv's txn count
        if back["data"]["applied"] is None:
            self.assertIn("applied (count unknown); rebooted", back["body"])


    def test_a_failed_rollback_keeps_the_change_open(self):
        # realday#1 (T3): relay-priv's rollback ends rollback_incomplete (txn rollback_failed, still open). back
        # waits for the person, says rollback_failed with open_change, and relay-priv's nothing_to_close (done
        # takes only applied or rolled_back) is not taken as closed: the agent asks the person instead.
        self.priv.rollback_answer = (1, {"ok": False, "error": "rollback_incomplete", "restored": 2,
                                         "not_restored": ["p1"], "reboot_required": False}, "rollback_failed")
        a = self.agent(self.driver("apt", dry_run=False))
        self.survey_and_approve(a)
        self.assertEqual(self.until(a, lambda t: "reboot" in t), ["going_down", "apply_updates", "reboot"])
        a2 = self.rebooted()
        self.assertEqual(self.until(a2, lambda t: "back" in t), ["back"])
        checker = self.cfg.machine(self.me).checked_by
        self.rules = [("relay-test-check", (1, "", "down"))]
        c = self.agent(CheckerDriver(checker, self.cfg), me=checker)
        self.until(c, lambda t: "check_result" in t)
        self.assertFalse(self.messages("check_result", checker)[-1]["data"]["pass"])
        self.rules = []
        self.forced = [post("rollback", "the check failed"), answer("rollback")]
        self.assertEqual([self.step(a2), self.step(a2)], ["rollback", "rollback"])
        self.assertEqual(self.records("rollback")[-1]["result"]["error"], "rollback_incomplete")
        self.assertEqual(a2._read_status()["change"], "rollback_failed")
        self.forced = [post("back", "back after the rollback")] * 3
        self.assertEqual(self.step(a2), "help")  # back is refused until the person answers
        self.assertEqual(len(self.messages("back", "rack2")), 1)
        help_msg = self.messages("help", "rack2")[-1]
        self.assertIn("the rollback on rack2 did not succeed", help_msg["body"])
        self.s.ok("person", "answer", re=help_msg["id"], body="post back; I will fix relay-priv's change")
        self.forced = [post("back", "back after the rollback")]
        self.assertEqual(self.step(a2), "back")
        back = self.messages("back", "rack2")[-1]
        self.assertEqual((back["data"]["change"], back["data"]["open_change"]), ("rollback_failed", True))
        self.check_by_checker()
        self.step(a2)
        self.step(a2)
        self.assertFalse(a2._closed)
        self.assertEqual([(r["ok"], r["result"]["error"]) for r in self.records("close_change")],
                         [(False, "nothing_to_close")])
        helps = [m for m in self.messages("help", "rack2") if "rollback_failed" in m["body"]]
        self.assertEqual(len(helps), 1)
        self.assertEqual(self.priv.txn["state"], "rollback_failed")


class GuestsNothingToApply(Slot):
    """R-guests end to end: guests on a dnf machine with nothing to apply and no reboot required. The brief does
    not block it, and neither does the agent gate: the slot goes down and comes back."""

    me = "rack2"
    order = ORDER

    def test_the_slot_runs_without_an_allowance(self):
        self.rules = [("check-upgrade", (0, "", ""))]
        self.guests = ["incus: web1"]
        a = self.agent(self.driver("dnf"))
        self.survey_and_approve(a)
        self.assertEqual(self.messages("survey", "rack2")[-1]["data"]["updates"], 0)
        self.assertEqual(self.messages("approve_request")[-1]["data"]["reboot_blocked"], [])
        self.assertEqual(self.until(a, lambda t: "back" in t), ["going_down", "back"])
        self.assertEqual(self.messages("help", "rack2"), [])
        self.check_by_checker()
        self.assertEqual(self.ch.state()["phases"]["rack2"], "done")


class ConsoleBodies(unittest.TestCase):
    def test_message_bodies_keep_their_lines(self):
        from relay.console import CONSOLE_JS
        self.assertIn("el('div', {style: 'white-space:pre-line', text: m.body})", CONSOLE_JS)


if __name__ == "__main__":
    unittest.main()
