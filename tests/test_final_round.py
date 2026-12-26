"""The last fix round's integration items: every relay command form the docs give the person parses with the CLI
(item 3), the `resumed` message behaves as docs/DESIGN.md says (item 4), and no dry-run text tells the person to
create relay-priv's allow-reboot file nor compares relay-priv with a checkout file (item 5). Items 1 and 2 are in
test_agent_facts.py (GuestsRule, RealBackCounts) and test_review_a2.py (ApprovalBrief)."""

import contextlib
import glob
import io
import json
import os
import re
import shlex
import tempfile
import unittest
from unittest import mock

from helpers import FIVE, ORDER, Clock, Script, config
from test_integration_a2 import DNF_THREE, Slot

from relay import cli, drivers
from relay.channel import Channel
from relay.store import Store

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SUBCOMMANDS = ("serve", "tokens", "status", "approve", "answer", "stop", "post", "sim", "agent", "report", "practice", "app-config", "router", "debate")
PLACEHOLDERS = {"HELP_ID": "42", "HELP": "42", "N": "3", "NAME": "rack2"}


def doc_forms():
    """(file, form) for every relay command in README.md and docs/*.md: `relay ...` code spans and the
    `python3 -m relay ...` lines of code blocks."""
    out = []
    for path in [os.path.join(ROOT, "README.md")] + sorted(glob.glob(os.path.join(ROOT, "docs", "*.md"))):
        with open(path, encoding="utf-8") as f:
            text = f.read()
        name = os.path.relpath(path, ROOT)
        out += [(name, " ".join(m.group(1).split())) for m in re.finditer(r"`((?:python3 -m )?relay [^`]+)`", text)]
        out += [(name, m.group(1).strip()) for m in re.finditer(r"^(python3 -m relay [^#\n]*)", text, re.M)]
    return out


class DocCommandForms(unittest.TestCase):
    """Item 3: each command form the person types from the docs is one the CLI takes."""

    def parse(self, argv):
        """cli.main on argv with every command stubbed: (exit code, the parsed args or None, stderr)."""
        seen = {}

        def stub(args):
            seen["args"] = args
            return 0

        cmds = [n for n in dir(cli) if n.startswith("cmd_")]
        err = io.StringIO()
        with contextlib.ExitStack() as stack:
            for n in cmds:
                stack.enter_context(mock.patch.object(cli, n, stub))
            stack.enter_context(contextlib.redirect_stderr(err))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            try:
                rc = cli.main(argv)
            except SystemExit as e:
                rc = e.code
        return rc, seen.get("args"), err.getvalue()

    def check(self, where, form):
        words = shlex.split(form)
        if words[:3] == ["python3", "-m", "relay"]:
            words = words[3:]
        else:
            self.assertEqual(words[0], "relay", (where, form))
            words = words[1:]
        i = 0
        while i < len(words) and words[i] in ("--config", "--hub"):
            i += 2
        sub = words[i]
        self.assertIn(sub, SUBCOMMANDS, (where, form))
        if len(words) == i + 1 and sub in ("approve", "answer", "agent", "report", "post"):
            return  # the command's name only, in prose
        argv = [PLACEHOLDERS.get(w, w) for w in words]
        if sub == "agent" and "--machine" not in argv:
            argv += ["--machine", "rack2"]  # a flag named on its own (`relay agent --dry-person-step`)
        rc, args, err = self.parse(argv)
        if rc != 0 and "expected one argument" in err and argv[-1].startswith("--"):
            return  # an option named on its own (`relay report --mode`); it exists
        self.assertEqual(rc, 0, f"{where}: `{form}` does not parse: {err.strip()}")
        if sub == "answer":  # cmd_answer refuses an answer with neither a text nor --allow-reboot
            self.assertTrue(args.text is not None or args.allow_reboot, (where, form))

    def test_every_documented_form_parses(self):
        forms = doc_forms()
        self.assertGreater(len(forms), 20)
        for where, form in forms:
            with self.subTest(where=where, form=form):
                self.check(where, form)

    def test_the_forms_the_code_gives_the_person(self):
        # T1: the guests texts (rules.guests_text, the one source the brief, relay status, the console and the agent
        # use) give forms the CLI takes: the dry text names both (approve before approval, answer after it), the
        # real texts one each.
        from relay.rules import DRY_ALLOW_TEXT, guests_text
        from relay import agent
        pattern = r"relay (?:approve \S+ --allow-reboot (?:M|rack2)|answer HELP_ID --allow-reboot)"
        dry = re.findall(pattern, DRY_ALLOW_TEXT)
        self.assertEqual(dry, ["relay approve N --allow-reboot M", "relay answer HELP_ID --allow-reboot"])
        forms = list(dry)
        for text in (guests_text(), guests_text(approved=True)):
            found = re.findall(pattern, text)
            self.assertEqual(len(found), 1, text)
            forms += found
        texts = [agent.DRY_ALLOW_REBOOT.format(version=3, machine="rack2"),
                 agent.guests_allow_text("rack2", ["incus:web1"], dry=False, approved=False, version=3),
                 agent.guests_allow_text("rack2", ["incus:web1"], dry=False, approved=True, version=3)]
        agent_forms = [f for t in texts for f in re.findall(pattern, t)]
        self.assertEqual(sorted(set(agent_forms)), ["relay answer HELP_ID --allow-reboot",
                                                    "relay approve 3 --allow-reboot rack2"])
        for form in forms + agent_forms:
            self.check("guests texts", form)
        self.check("cli.ANSWER_ALLOW_TEXT", "relay answer HELP --allow-reboot")
        self.check("relay status", 'relay answer 42 "..." --decision wait')

    def test_sim_findings_answer_form(self):
        # The line the reviewer named (docs/SIM-FINDINGS.md, R-guests): the text is optional now.
        with open(os.path.join(ROOT, "docs", "SIM-FINDINGS.md"), encoding="utf-8") as f:
            text = " ".join(f.read().split())
        self.assertIn("`relay answer HELP --allow-reboot`, its text optional", text)
        rc, args, _ = self.parse(["answer", "42", "--allow-reboot"])
        self.assertEqual((rc, args.text, args.allow_reboot), (0, None, True))

    def test_a_wrong_form_is_caught(self):
        self.assertRaises(AssertionError, self.check, "test", "relay answer HELP --allow-reboots")
        self.assertRaises(AssertionError, self.check, "test", "relay approve --allow-reboot m1,m2")
        self.assertRaises(AssertionError, self.check, "test", "relay agent --machine NAME --dry-run")
        self.assertRaises(AssertionError, self.check, "test", "relay answer HELP")


class GuestsTextsOneSource(unittest.TestCase):
    """m7, T1: one source for the guests texts. rules.guests_text writes them; agent.py, cli.py and drivers.py
    import it (no copy of the wording), and the console's JS copies are compared in test_dryrun_fixes."""

    WORDING = ("Reboot blocked by running guests on", "dry run: allow it with", "Allow it at approval",
               "Allow it with: relay answer", "Either stop the guests before its slot")

    def test_no_module_but_rules_spells_the_wording(self):
        for mod in ("agent", "cli", "drivers"):
            with open(os.path.join(ROOT, "relay", mod + ".py"), encoding="utf-8") as f:
                text = f.read()
            for w in self.WORDING:
                with self.subTest(mod=mod, w=w):
                    self.assertNotIn(w, text)

    def test_every_module_says_the_same_for_the_same_mode_and_moment(self):
        from relay import agent, rules
        g = ["incus:web1", "incus:db"]
        for dry in (False, True):
            for approved in (False, True):
                want = rules.guests_text("rack2", g, 3, dry=dry, approved=approved)
                with self.subTest(dry=dry, approved=approved):
                    self.assertEqual(agent.guests_allow_text("rack2", g, dry, approved, 3), want)
                    st = {"survey_facts": {"rack2": {"dry_run": dry, "guests": g}}, "helps": [],
                          "approve_requested": 3, "approved": 3 if approved else None}
                    self.assertEqual(cli.guests_text(st, "rack2"), want)
        self.assertEqual(agent.DRY_ALLOW_REBOOT.format(version=3, machine="rack2"), rules.dry_allow_text(3, "rack2"))
        self.assertEqual(drivers.DRY_ALLOW_REBOOT.format(machine="rack2"), rules.dry_allow_text("N", "rack2"))
        self.assertEqual(rules.DRY_ALLOW_TEXT, rules.dry_allow_text())
        # relay status fills in the agent's open help
        st = {"survey_facts": {"rack2": {"dry_run": False, "guests": g}}, "approved": 3,
              "helps": [{"id": 17, "reason": "agent", "machine": "rack2"}]}
        self.assertEqual(cli.guests_text(st, "rack2"), rules.guests_text("rack2", g, 3, approved=True, help_id=17))

    def test_the_driver_reads_relay_prives_refusal_as_the_after_approval_text(self):
        from relay import rules
        cfg = config(FIVE)
        d = drivers.RealDriver("rack2", cfg, dry_run=False)
        d.manager = "dnf"
        d._priv = lambda sub, timeout: {"ok": False, "error": "guests_running", "guests": ["incus:web1"],
                                        "detail": "stop them"}
        self.assertEqual(d.reboot()["detail"], rules.guests_text("rack2", ["incus:web1"], approved=True))


class NoLeftoverTexts(unittest.TestCase):
    """m7: no person-facing text or doc offers stopping the guests as a way round the block, gives approve after
    the approval, or the old answer form; the unit guidance names every exit that must not restart."""

    def files(self):
        out = glob.glob(os.path.join(ROOT, "relay", "*.py")) + glob.glob(os.path.join(ROOT, "docs", "*.md"))
        out += [os.path.join(ROOT, "README.md"), os.path.join(ROOT, "relay.example.toml")]
        return [(os.path.relpath(p, ROOT), open(p, encoding="utf-8").read()) for p in out]

    def test_no_stop_offers_or_old_forms(self):
        for where, text in self.files():
            flat = " ".join(text.split())
            for bad in ('answer HELP_ID "ok"', 'answer HELP "ok"', "(or approve --allow-reboot)", "ask them to stop",
                        "stop them, or", "stop the guests, or", "also if the guests are stopped now"):
                with self.subTest(where=where, bad=bad):
                    self.assertNotIn(bad, flat)
            # "stop them" only where a doc or comment quotes relay-priv's own detail (tools/relay-priv is not ours)
            for m in re.finditer(r"stop them", flat):
                around = flat[max(0, m.start() - 120):m.end() + 60]
                with self.subTest(where=where, around=around):
                    self.assertTrue(re.search(r"relay-priv|No text offers|no text offers|would stop them", around),
                                    around)

    def test_the_unit_guidance_names_exits_2_3_and_4(self):
        found = 0
        for where, text in self.files():
            for m in re.finditer(r"RestartPreventExitStatus=([0-9 ]+)", text):
                found += 1
                with self.subTest(where=where):
                    self.assertEqual(m.group(1).split(), ["2", "3", "4"])
        self.assertGreaterEqual(found, 3)

    def test_docs_name_hostname_retries_and_the_mode_lock(self):
        for name in ("README.md", os.path.join("docs", "DESIGN.md")):
            with open(os.path.join(ROOT, name), encoding="utf-8") as f:
                text = " ".join(f.read().split())
            for key in ("hostname", "check_retries", "check_retry_s", "mode lock", "check_within_s"):
                with self.subTest(doc=name, key=key):
                    self.assertIn(key, text)


class ResumedAsDocumented(unittest.TestCase):
    """Item 4: docs/DESIGN.md (Deadlines, Hub restarts) against the code fixer B wrote."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.clock = Clock()
        self.cfg = config(FIVE, back_within_s=2700)
        self.store = Store(os.path.join(self.tmp, "relay.sqlite3"))
        self.ch = Channel(self.cfg, self.store, "day", clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved()
        for m in ORDER[:-1]:
            self.s.patch(m)
        self.s.ok("ms1", "going_down")
        self.clock.advance(60)
        self.help = self.s.ok("ms1", "help", to=["person"], body="please install the macOS update at the console")
        self.clock.advance(50 * 60)

    def test_every_open_deadline_moves_by_the_outage_and_keeps_its_anchor(self):
        before = {k: (e.deadline, e.anchor) for k, e in self.ch.referee.state.expectations.items() if not e.closed}
        self.assertTrue(before)
        res = self.ch.resume()
        gap = res["data"]["gap_s"]
        self.assertEqual(gap, 50 * 60)  # no heartbeat in this log: counted from its last message, the help
        after = {k: (e.deadline, e.anchor) for k, e in self.ch.referee.state.expectations.items() if not e.closed}
        self.assertEqual(after, {k: (d + gap, a) for k, (d, a) in before.items()})
        down = [k for k in before if k[1] == "down"]
        self.assertEqual(after[down[0]][0], res["ts"] + 2700)

    def test_it_goes_to_the_person_only_and_agents_never_see_it(self):
        res = self.ch.resume()
        self.assertEqual((res["from"], res["to"]), ("channel", ["person"]))
        self.assertEqual(set(res["data"]), {"at", "previous_last_ts", "gap_s", "deadlines", "would_have_passed"})
        for m in self.cfg.names:
            self.assertNotIn("resumed", [x["type"] for x in self.ch.read(m, 0)])
        self.assertIn("resumed", [x["type"] for x in self.ch.read("person", 0)])
        self.assertEqual(self.ch.state()["resumed"], [res["ts"]])

    def test_a_short_restart_moves_nothing(self):
        first = self.ch.resume()
        self.clock.advance(5)
        self.assertIsNone(self.ch.resume())
        down = [e for e in self.ch.state()["expecting"] if e["kind"] == "down"]
        self.assertEqual(down[0]["deadline"], first["ts"] + 2700)
        self.assertEqual(self.ch.state()["resumed"], [first["ts"]])

    def test_the_simulator_does_not_post_it(self):
        from relay import simrun
        with open(simrun.__file__, encoding="utf-8") as f:
            self.assertNotIn(".resume(", f.read())


class DryRunNeverTouches(Slot):
    """Item 5: a dry dnf slot whose guests block its reboot (an unknown count: its listing failed) runs to its end
    with the person's --allow-reboot answer, and no text it produces tells the person to create
    /var/lib/relay-priv/allow-reboot (the agent's refusal, its help, the brief, relay status, the reboot answer)."""

    me = "rack2"
    order = ORDER

    def test_no_dry_text_says_touch(self):
        self.rules = [("check-upgrade", (1, "", "Error: Failed to download metadata"))]  # the count is unknown
        self.guests = ["incus: web1"]
        a = self.agent(self.driver("dnf"))
        self.survey_and_approve(a)
        survey = self.messages("survey", "rack2")[-1]["data"]
        self.assertTrue(survey["list_error"])
        req = self.messages("approve_request")[-1]
        self.assertEqual(req["data"]["reboot_blocked"], ["rack2"])  # item 1: unknown blocks in the brief ...
        self.assertIn("update count unknown", req["body"])
        self.forced = [json.dumps({"action": "post", "args": {"type": "going_down", "to": ["all"], "body": "x"},
                                   "why": "t"})] * 3
        d = a.decide(a.prepare())
        self.forced = []
        self.assertIsNone(d.act)  # ... and at the gate
        texts = [d.error]
        self.assertEqual(self.step(a), "help")
        help_msg = self.messages("help", "rack2")[-1]
        texts.append(cli.reboot_blocked_line(self.ch.state()))
        self.s.ok("person", "answer", re=help_msg["id"], body=cli.ANSWER_ALLOW_TEXT, data={"allow_reboot": True})
        self.rules = [("check-upgrade", (100, DNF_THREE, ""))]
        self.until(a, lambda t: "back" in t)
        texts += [json.dumps(m) for m in self.ch.store.messages("test")]
        texts += [json.dumps(r) for r in self.ch.actions("rack2")]
        self.assertTrue(any("do not create the allow-reboot file in a dry run" in t for t in texts))
        for t in texts:
            self.assertNotIn("touch", t)
            self.assertNotIn("/var/lib/relay-priv/allow-reboot", t)
        # safety#2 (T1): no text of the agent's asks the person to stop a guest in a dry run.
        system = a.prompt(a.prepare().ctx, None)[0]["content"]
        for t in [d.error, help_msg["body"], system]:
            for offer in ("stop the guests", "stop them", "ask the person to stop"):
                self.assertNotIn(offer, t)

    def test_nothing_compares_relay_priv_with_a_checkout_file(self):
        # The preflight and the survey's matches_checkout compare with RELAY_PRIV_SHA256; the checkout copy is read
        # only by the test that keeps the constant current, and no text says "this checkout's".
        for name in sorted(glob.glob(os.path.join(ROOT, "relay", "*.py"))):
            with open(name, encoding="utf-8") as f:
                src = f.read()
            if os.path.basename(name) != "drivers.py":
                self.assertNotIn("checkout_sha256", src, name)
                self.assertNotIn("CHECKOUT_PRIV", src, name)
            else:
                body = src.split("def checkout_sha256", 1)[1].split("\ndef ", 1)[1]
                self.assertNotIn("checkout_sha256(", body)
                self.assertNotIn("CHECKOUT_PRIV", body)
            self.assertNotIn("this checkout's (", src, name)
            self.assertNotIn("differs from this checkout", src, name)
        with mock.patch.object(drivers, "CHECKOUT_PRIV", os.path.join(tempfile.mkdtemp(), "missing", "relay-priv")):
            self.assertIsNone(drivers.checkout_sha256())
            with mock.patch.object(drivers, "PRIV_PATH", os.path.join(ROOT, "tools", "relay-priv")):
                self.assertIs(drivers.priv_file_facts()["matches_checkout"], True)


if __name__ == "__main__":
    unittest.main()
