"""m8: the seven LOW findings of the m7 review (fixed4#0-#3, new4#0-#2), each with a test that fails before its fix.

- fixed4#0 / new4#2: relay-priv uses the allow-reboot file up only in a reboot that finds guests running. The real
  T1 texts and the docs say to remove an unused file, and the report names each allowed machine that finished
  without such a reboot.
- fixed4#1: after a list newer than the person's answer shows no guest running, the gate names the survey's guests
  as seen at the survey, keeps the allow command and offers no file.
- fixed4#2: the agent's guests help carries data.guests (and data.guests_stopped); the console prefers them.
- fixed4#3: the dry reboot note says whether the reboot was allowed.
- new4#0: a failed rollback the person finished (a later relay-priv done closed the change) is closed_by_person.
- new4#1: the host check accepts any of this host's names (on macOS also LocalHostName and HostName).
"""

import json
import os
import shutil
import subprocess
import time
import unittest
from unittest import mock

import helpers  # noqa: F401  (sets sys.path)
from helpers import ORDER, Clock, Script, channel

import test_agent_facts as taf
import test_drivers as tdrv
from relay import cli, drivers, rules
from relay.config import loads
from relay.console import CONSOLE_JS
from relay.report import collect, render, summary_line

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RM = "sudo rm -f /var/lib/relay-priv/allow-reboot"
REMOVE = f"Remove it after the day if it was not used: {RM}."


def doc(path):
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        return " ".join(f.read().split())


def log(ch, machine, action, result, ok=None):
    rec = {"action": action, "ok": result.get("ok", True) if ok is None else ok, "result": result}
    return ch.log_action(machine, rec)["id"]


# ------------------------------------------------------------------------------------------ fixed4#0 / new4#2

class UnusedAllowFile(unittest.TestCase):
    """The allow-reboot file is used up only by a reboot that finds guests running; an unused one is removed."""

    def test_the_real_texts_say_to_remove_an_unused_file(self):
        for approved in (False, True):
            text = rules.guests_text("rack2", ["incus:web1"], 3, approved=approved, help_id=9)
            self.assertTrue(text.endswith("before its slot. " + REMOVE), text)
        self.assertNotIn("rm -f", rules.guests_text(dry=True))  # a dry run creates no file
        # the console's copies are the same (the m7 T1 test fills them in for every mode and moment)
        self.assertIn(f"const REAL_BEFORE =\n    '{rules.guests_text()}';", CONSOLE_JS)
        self.assertIn(f"const REAL_AFTER =\n    '{rules.guests_text(approved=True)}';", CONSOLE_JS)
        self.assertEqual(CONSOLE_JS.count(RM), 2)

    def test_the_docs_say_only_a_reboot_with_guests_running_uses_the_file_up(self):
        for path in ("README.md", "docs/DESIGN.md", "docs/RELAY-PRIV.md"):
            with self.subTest(path=path):
                text = doc(path)
                self.assertIn(RM, text)
                self.assertNotIn("The file is used up by that reboot", text)
                self.assertNotIn("one reboot uses the file up", text)
                self.assertIn("finds guests running", text)

    def setup_run(self, allow, surveys):
        self.clock = Clock()
        self.ch = channel(clock=self.clock)
        self.s = Script(self.ch)
        for m, data in surveys.items():
            self.s.ok(m, "survey", data=data)
        v = self.s.schedule()
        self.s.ok("person", "approved", data={"version": v, "allow_reboot": allow})

    def patch(self, m, reboot=None):
        log(self.ch, m, "apply_updates", {"ok": True, "applied": 3})
        self.s.ok(m, "going_down")
        if reboot is not None:
            log(self.ch, m, "reboot", reboot)
        self.clock.advance(600)
        out = self.s.ok(m, "back")
        req = [x for x in out["derived"] if x["type"] == "check_request"][0]
        self.s.ok(self.s.checker(m), "check_result", re=req["id"],
                  data={"machine": m, "pass": True, "evidence": {"http": 200}})

    def test_the_report_names_an_allowed_machine_whose_reboot_never_found_guests(self):
        real = {"manager": "dnf", "updates": 3, "guests": ["incus:web1"], "dry_run": False}
        self.setup_run(["rack2", "rack1"], {"rack2": real, "rack1": real})
        self.patch("rack2", reboot={"ok": True, "in_s": 5, "running_guests": []})  # guests stopped: file unused
        d = collect(self.ch.cfg, self.ch.store, self.ch.run, mode="real")
        self.assertEqual(d["allow_file_left"], ["rack2"])  # rack1 is not finished yet: its reboot may still use it
        for m in ORDER[1:]:
            if m == "rack1":
                self.patch(m, reboot={"ok": True, "in_s": 5, "running_guests": ["incus:web1"]})  # used up
            else:
                self.patch(m)
        d = collect(self.ch.cfg, self.ch.store, self.ch.run, mode="real")
        self.assertEqual(d["allow_file_left"], ["rack2"])
        r2 = [m for m in d["machines"] if m["name"] == "rack2"][0]
        self.assertTrue(r2["allow_file_left"])
        self.assertIn(f"as root on rack2, {RM}", r2["updates_text"])
        self.assertIn(f"remove an unused allow-reboot file on rack2 ({RM})", summary_line(d))
        page = render(self.ch.cfg, self.ch.store, self.ch.run, mode="real")
        self.assertIn("REMOVE AN UNUSED ALLOW-REBOOT FILE on rack2", page)
        self.assertIn(RM, page)

    def test_no_reminder_in_a_dry_run(self):
        dry = {"manager": "dnf", "updates": 3, "guests": ["incus:web1"], "dry_run": True}
        self.setup_run(["rack2"], {"rack2": dry})
        for m in ORDER:
            self.patch(m)
        d = collect(self.ch.cfg, self.ch.store, self.ch.run, mode="dry")
        self.assertEqual(d["allow_file_left"], [])
        self.assertNotIn("ALLOW-REBOOT FILE", render(self.ch.cfg, self.ch.store, self.ch.run, mode="dry"))


# ------------------------------------------------------------------------------------------ fixed4#1 / fixed4#2

class GuestsStopped(taf.Base):
    """Real rack2: the survey saw incus:web1; the person stops it and answers without allowing the reboot."""

    def setUp(self):
        super().setUp()
        self.world_guests = ["incus:web1"]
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
        for p in (mock.patch.object(drivers, "probe_guests",
                                    lambda m, *a, **k: {"guests": list(self.world_guests), "guests_unknown": []}),
                  mock.patch.object(drivers.os.path, "exists", lambda p: True),
                  mock.patch.object(drivers, "boot_time", lambda: 1000.0)):
            p.start()
            self.addCleanup(p.stop)
        self.a = self.agent("rack2", self.d)
        self.turn(self.a, taf.answer("list_updates"))
        self.turn(self.a, taf.post("survey", "s", {}))
        self.assertEqual(self.messages("survey", "rack2")[-1]["data"]["guests"], ["incus:web1"])
        self.approve()
        self.refused(self.a, taf.post("going_down", "start"), "Reboot blocked by running guests on rack2 (incus:web1)")
        self.turn(self.a, taf.post("help", "Reboot blocked by running guests on rack2 (incus:web1)", to=["person"]))
        self.help = self.messages("help", "rack2")[-1]

    def stop_and_relist(self):
        self.world_guests = []
        self.d._cache.pop("guests", None)
        self.s.ok("person", "answer", body="stopped incus:web1", re=self.help["id"])
        self.refused(self.a, taf.post("going_down", "start"), "run list_updates first")
        self.turn(self.a, taf.answer("list_updates"))
        self.assertEqual(self.a._read_status().get("guests"), [])

    def test_fixed4_1_the_gate_names_the_survey_guests_as_seen_and_offers_no_file(self):
        self.stop_and_relist()
        v = self.ch.state()["approved"]
        d = self.refused(self.a, taf.post("going_down", "start"), "seen at the survey")
        want = rules.guests_text("rack2", ["incus:web1"], v, approved=True, stopped=True)
        self.assertIn(want, d.error)
        self.assertEqual(want, "Reboot blocked by guests on rack2 seen at the survey (incus:web1); the latest list "
                               "shows none running, so no allow-reboot file is needed. Allow it with: relay answer "
                               "HELP_ID --allow-reboot (approve is no longer possible).")
        self.assertNotIn("running guests on rack2", d.error)
        self.assertNotIn("touch", d.error)
        # the allowance still lifts it (the answer to the help the agent posts with this text)
        self.turn(self.a, taf.post("help", want, to=["person"]))
        h = self.messages("help", "rack2")[-1]
        self.assertNotEqual(h["id"], self.help["id"])
        self.s.ok("person", "answer", body="ok", re=h["id"], data={"allow_reboot": True})
        self.turn(self.a, taf.answer("list_updates"))
        self.assertTrue(self.turn(self.a, taf.post("going_down", "start"))["accepted"])

    def test_fixed4_1_guests_still_running_after_the_relist_keep_the_running_text(self):
        self.d._cache.pop("guests", None)
        self.s.ok("person", "answer", body="cannot stop it", re=self.help["id"])
        self.turn(self.a, taf.answer("list_updates"))
        d = self.refused(self.a, taf.post("going_down", "start"), "Reboot blocked by running guests on rack2")
        self.assertNotIn("seen at the survey", d.error)
        self.assertIn("touch /var/lib/relay-priv/allow-reboot", d.error)

    def test_fixed4_2_the_help_carries_the_guests_the_gate_names(self):
        self.assertEqual(self.help["data"].get("guests"), ["incus:web1"])
        self.assertNotIn("guests_stopped", self.help["data"])
        self.stop_and_relist()
        self.turn(self.a, taf.post("help", "rack2: guests seen at the survey block my reboot; allow it?",
                                   data={"guests": ["made up"]}, to=["person"]))
        h = self.messages("help", "rack2")[-1]
        self.assertEqual((h["data"]["guests"], h["data"]["guests_stopped"]), (["incus:web1"], True))
        self.assertEqual(h["data"]["reported"], {"guests": ["made up"]})  # the model's value is kept aside

    def test_fixed4_2_a_help_about_something_else_gets_no_guests(self):
        raw = {"type": "help", "to": ["person"], "body": "the check of vps1 timed out", "data": {}}
        self.assertEqual(self.a._help_guests(dict(raw), self.ch.state()), raw)


class HelpGuestsLiveOnly(taf.Base):
    """fixed4#2: the survey saw no guests; incus:db started later; the help names incus:db in data.guests."""

    def test_the_help_names_the_live_guests(self):
        drv = taf.FakeDriver(status={"up": True, "pending": 3, "reboot_required": False, "changed": False,
                                     "guests": ["incus:db"]},
                             lst={"count": 3, "manager": "dnf", "guests": []}, manager="dnf")
        self.s.ok("rack2", "survey", data={"manager": "dnf", "updates": 3, "guests": [], "dry_run": False})
        a = self.agent("rack2", drv)
        self.approve()
        self.refused(a, taf.post("going_down", "start"), "Reboot blocked by running guests on rack2 (incus:db)")
        self.turn(a, taf.post("help", "Reboot blocked by running guests on rack2 (incus:db). Allow it?",
                              to=["person"]))
        self.assertEqual(self.messages("help", "rack2")[-1]["data"].get("guests"), ["incus:db"])


class ConsoleHelpGuests(unittest.TestCase):
    """fixed4#2 / fixed4#1, console side: the help item names the help's guests (data.guests), and a help whose
    guests were stopped gets the stopped text."""

    def test_the_console_reads_the_help_data(self):
        self.assertIn("function helpGuests(id, m)", CONSOLE_JS)
        self.assertIn("G: guestNames(m, hd && hd.guests)", CONSOLE_JS)
        self.assertIn("(approved ? REAL_STOPPED_AFTER : REAL_STOPPED_BEFORE)", CONSOLE_JS)
        self.assertIn(f"const REAL_STOPPED_BEFORE =\n    '{rules.guests_text(stopped=True)}';", CONSOLE_JS)
        self.assertIn(f"const REAL_STOPPED_AFTER =\n    '{rules.guests_text(stopped=True, approved=True)}';",
                      CONSOLE_JS)
        self.assertNotIn("touch", rules.guests_text(stopped=True))

    def items(self, survey_guests, help_data, body):
        src = CONSOLE_JS
        fns = src[src.index("const REAL_BEFORE"):src.index("function approveRequest")]
        items = src[src.index("    const items = [];"):src.index("    if (state.stopped) items.push")]
        appr = src[src.index("function approveRequest"):]
        appr = appr[:appr.index("\n  }\n") + 4]
        state = {"survey_facts": {"rack2": {"guests": survey_guests, "dry_run": False, "updates": 5}}, "approved": 5,
                 "approve_requested": 5, "helps": [{"id": 12, "reason": "agent", "machine": "rack2"}],
                 "allow_reboot": [], "reboot_blocked": ["rack2"]}
        msgs = [{"id": 12, "from": "rack2", "type": "help", "to": ["person"], "body": body, "data": help_data}]
        prog = "var state=%s; var msgs=%s;\n%s\n%s\n(function(){%s\nconsole.log(items.join('\\n'));})();" % (
            json.dumps(state), json.dumps(msgs), fns, appr, items)
        r = subprocess.run(["node", "-e", prog], capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_console_runs_with_the_help_guests(self):
        body = rules.guests_text("rack2", ["incus:db"], 5, approved=True)
        out = self.items([], {"guests": ["incus:db"]}, "going_down refused: " + body)
        self.assertIn(rules.guests_text("rack2", ["incus:db"], 5, approved=True, help_id=12), out)
        self.assertNotIn("guests unknown", out)
        out = self.items(["incus:web1"], {"guests": ["incus:web1"], "guests_stopped": True},
                         "guests seen at the survey")
        self.assertIn(rules.guests_text("rack2", ["incus:web1"], 5, approved=True, help_id=12, stopped=True), out)
        self.assertNotIn("touch", out)
        out = self.items(["incus:web1"], {}, "guests run on rack2")  # no help data: the survey's guests
        self.assertIn(rules.guests_text("rack2", ["incus:web1"], 5, approved=True, help_id=12), out)


# ------------------------------------------------------------------------------------------ fixed4#3

class DryRebootNote(tdrv.Stubbed):
    """The dry reboot note depends on whether the person allowed the reboot."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(drivers, "probe_guests", lambda manager: {"guests": [], "guests_unknown": []})
        p.start()
        self.addCleanup(p.stop)

    def rebooting(self):
        d = self.driver("rack2", "dnf", dry_run=True)
        d._store_list({"count": 3, "reboot_required": False, "boot": self.boot, "listed_at": time.time()})
        d._cache["guests"] = (time.time(), {"guests": ["incus:web1"], "guests_unknown": []})
        d.apply_updates()
        return d

    def test_an_allowed_dry_reboot_does_not_ask_again(self):
        out = self.rebooting().reboot(allowed=True, version=7)
        self.assertTrue(out["ok"])
        self.assertEqual(out["note"], "dry run: the reboot with guests running (incus:web1) was allowed; for real, "
                                      "relay-priv also needs the guests stopped or its allow-reboot file.")
        self.assertNotIn("allow it with", out["note"])

    def test_a_dry_reboot_not_allowed_reads_the_t1_dry_text(self):
        out = self.rebooting().reboot(allowed=False, version=7)
        self.assertEqual(out["note"], rules.guests_text("rack2", ["incus:web1"], 7, dry=True)
                         + " For real, relay-priv would refuse the reboot.")
        self.assertTrue(out["note"].startswith("Reboot blocked by running guests on rack2 (incus:web1); dry run:"))
        self.assertNotIn(" N ", out["note"])
        self.assertNotIn("touch", out["note"])

    def test_the_doc_says_what_relay_approve_prints_in_a_dry_run(self):
        text = doc("docs/RELAY-PRIV.md")
        self.assertNotIn("and `relay approve`) says instead", text)
        self.assertIn("dry run: do not stop any guest and do not create the allow-reboot file in a dry run.", text)


class AgentPassesTheAllowance(taf.Base):
    """fixed4#3, agent side: the reboot gets the person's allowance and the approved version."""

    class Driver(taf.FakeDriver):
        reboot_takes_allowance = True

        def reboot(self, allowed=None, version="N"):
            self.kw = (allowed, version)
            return super().reboot()

    def test_the_agent_passes_allowed_and_version(self):
        for allow, want in ((["rack2"], True), (None, False)):
            with self.subTest(allow=allow):
                self.setUp()
                drv = self.Driver(manager="dnf", dry_run=True)
                a = self.agent("rack2", drv)
                self.approve(allow_reboot=allow)
                self.s.ok("rack2", "going_down")
                self.turn(a, taf.answer("reboot"))
                self.assertEqual(drv.kw, (want, self.ch.state()["approved"]))


# ------------------------------------------------------------------------------------------ new4#0

class ClosedByPerson(unittest.TestCase):
    """A failed rollback that the person finished: the agent's relay-priv done closed the change afterwards."""

    def rolled(self, close):
        clock = Clock()
        ch = channel(clock=clock)
        s = Script(ch)
        s.scheduled_and_approved()

        def check(m, ok):
            out = s.ok(m, "back")
            req = [x for x in out["derived"] if x["type"] == "check_request"][0]
            s.ok(s.checker(m), "check_result", re=req["id"],
                 data={"machine": m, "pass": ok, "evidence": {"http": 200 if ok else "failed"}})
        log(ch, "rack2", "apply_updates", {"ok": True, "applied": 3})
        s.ok("rack2", "going_down")
        clock.advance(600)
        check("rack2", False)
        s.ok("rack2", "rollback")
        log(ch, "rack2", "rollback", {"ok": False, "error": "rollback_incomplete", "restored": 2})
        clock.advance(300)
        check("rack2", True)
        for res in close:
            log(ch, "rack2", "close_change", res)
        d = collect(ch.cfg, ch.store, ch.run, mode="real")
        return d, [x for x in d["machines"] if x["name"] == "rack2"][0], render(ch.cfg, ch.store, ch.run, mode="real")

    def test_a_close_after_the_failed_rollback_is_closed_by_person(self):
        d, r2, page = self.rolled([{"ok": False, "error": "nothing_to_close"}, {"ok": True}])
        self.assertEqual((r2["rollback_state"], r2["outcome"]), ("closed_by_person", "closed by the person"))
        self.assertEqual((d["rollback_failed"], d["old_packages"], d["closed_by_person"]), ([], [], ["rack2"]))
        self.assertIn("the person finished it", r2["result"])
        self.assertNotIn("still open", r2["result"] + r2["updates_text"])
        self.assertNotIn("CHANGE STILL OPEN", page)
        self.assertNotIn("rollback failed on rack2 (change still open)", summary_line(d))
        self.assertIn("rollback failed and the person finished it on rack2", summary_line(d))
        self.assertIn("rack2's rollback failed and the person finished it", " ".join(c["ended"] for c in d["conflicts"]))

    def test_without_a_successful_close_it_stays_failed(self):
        d, r2, page = self.rolled([{"ok": False, "error": "nothing_to_close"}])
        self.assertEqual((r2["rollback_state"], d["rollback_failed"]), ("failed", ["rack2"]))
        self.assertIn("CHANGE STILL OPEN", page)


# ------------------------------------------------------------------------------------------ new4#1

class HostNames(unittest.TestCase):
    """The host check compares every name this host has: on ms1 gethostname() is the router's "Mac.lan"."""

    def cfg(self, hostname):
        cfg = loads(helpers.FIVE)
        cfg.machine("ms1").hostname = hostname
        return cfg

    MS1 = [("socket.gethostname()", "Mac.lan"), ("scutil --get LocalHostName", "Owners-Mac-Studio")]

    def test_the_localhostname_matches(self):
        self.assertEqual(cli.host_check(self.cfg("Owners-Mac-Studio"), "ms1", names=self.MS1), (None, None))
        self.assertEqual(cli.host_check(self.cfg("owners-mac-studio.local"), "ms1", names=self.MS1), (None, None))

    def test_a_refusal_names_what_it_compared(self):
        why, warn = cli.host_check(self.cfg("ms1"), "ms1", names=self.MS1)
        self.assertIsNone(warn)
        self.assertIn("this host is Mac.lan (socket.gethostname()), Owners-Mac-Studio (scutil --get "
                      "LocalHostName), but the config says ms1 runs on ms1", why)

    def test_host_names_on_macos_reads_scutil(self):
        runs = []

        def run(argv, **kw):
            runs.append((argv, kw.get("timeout")))
            if argv[-1] == "LocalHostName":
                return subprocess.CompletedProcess(argv, 0, "Owners-Mac-Studio\n", "")
            return subprocess.CompletedProcess(argv, 1, "", "HostName: not set\n")
        with mock.patch("platform.system", lambda: "Darwin"), mock.patch("socket.gethostname", lambda: "Mac.lan"), \
                mock.patch("subprocess.run", run):
            self.assertEqual(cli.host_names(), self.MS1)
            self.assertEqual(cli.host_check(self.cfg("Owners-Mac-Studio"), "ms1"), (None, None))
        self.assertIn((["scutil", "--get", "LocalHostName"], 5), runs)
        self.assertIn((["scutil", "--get", "HostName"], 5), runs)

    def test_host_names_on_linux_is_gethostname_only(self):
        with mock.patch("platform.system", lambda: "Linux"), mock.patch("socket.gethostname", lambda: "rack2"), \
                mock.patch("subprocess.run", side_effect=AssertionError("no scutil on Linux")):
            self.assertEqual(cli.host_names(), [("socket.gethostname()", "rack2")])

    def test_the_docs_say_ms1_uses_its_localhostname(self):
        for path in ("relay.example.toml", "docs/DESIGN.md"):
            with self.subTest(path=path):
                self.assertIn("scutil --get LocalHostName", doc(path))


if __name__ == "__main__":
    unittest.main()
