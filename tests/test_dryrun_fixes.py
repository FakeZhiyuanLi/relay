"""Fixes found while planning the dry run on the real machines (2026-12-17)."""

import argparse
import io
import os
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from helpers import FIVE, ORDER

from relay import cli, drivers
from relay.channel import Channel
from relay.config import load, loads
from relay.hub import Hub, LabMonFacts, Tokens
from relay.store import Store

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
AGENT_TOKENS = {m: f"token-for-{m}-0123456789" for m in ORDER}
PERSON_TOKEN = "token-for-the-person-0123"

RACK2_CACHE_ERROR = 'Cache-only enabled but no cache for repository "fedora"\n'
RACK_LAPTOP_REBOOT = ("Core libraries or services have been updated since boot-up:\n  * kernel\n  * systemd\n\n"
                      "Reboot is required to fully utilize these updates.\n")


def done(rc, out="", err=""):
    return subprocess.CompletedProcess([], rc, out, err)


class Dnf5Reboot(unittest.TestCase):
    """`dnf5 needs-restarting` exits 1 both when a reboot is needed and on an error."""

    def test_the_answers(self):
        self.assertIs(drivers._dnf5_reboot(done(0)), False)
        self.assertIs(drivers._dnf5_reboot(done(1, RACK_LAPTOP_REBOOT)), True)
        self.assertIs(drivers._dnf5_reboot(done(1, "", RACK_LAPTOP_REBOOT)), True)
        self.assertIsNone(drivers._dnf5_reboot(done(1, "", RACK2_CACHE_ERROR)))  # rack2 without a user cache
        self.assertIsNone(drivers._dnf5_reboot(done(124, "", "timed out after 120 s")))
        self.assertIsNone(drivers._dnf5_reboot(done(2, "", "error")))

    def _listing(self, needs):
        answers = [done(100, "glibc.x86_64  2.44-3.fc45  updates\n"), needs]
        with mock.patch.object(drivers, "_run", side_effect=lambda argv, t=120: answers.pop(0)), \
                mock.patch.object(drivers.shutil, "which", lambda n: "/usr/bin/dnf5" if n == "dnf5" else None):
            return drivers.list_updates_native("dnf")

    def test_a_cache_error_is_not_a_reboot(self):
        self.assertEqual(self._listing(done(1, "", RACK2_CACHE_ERROR))["reboot_required"], False)

    def test_a_real_reboot_is_still_seen(self):
        out = self._listing(done(1, RACK_LAPTOP_REBOOT))
        self.assertEqual((out["count"], out["reboot_required"]), (1, True))


class Timeouts(unittest.TestCase):
    def test_partial_output_before_a_timeout_is_text(self):
        p = drivers._run(["sh", "-c", "echo partial; sleep 5"], 1)
        self.assertEqual((p.returncode, p.stdout.strip()), (124, "partial"))
        self.assertIsNone(drivers._dnf5_reboot(p))


class NoTerminalInput(unittest.TestCase):
    """Child processes never read the hub's or the agent's terminal."""

    def test_the_labmon_read_gets_no_stdin(self):
        with mock.patch.object(subprocess, "run", return_value=done(0, "{}")) as run:
            LabMonFacts._run(["ssh", "rack1", "labmon", "node", "rack2"])
        self.assertIs(run.call_args.kwargs.get("stdin"), subprocess.DEVNULL)

    def test_the_drivers_commands_get_no_stdin(self):
        with mock.patch.object(subprocess, "run", return_value=done(0)) as run:
            drivers._run(["true"])
        self.assertIs(run.call_args.kwargs.get("stdin"), subprocess.DEVNULL)


def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class AgentStartup(unittest.TestCase):
    """`relay agent` started before the hub (handoff next step 4), and with a bad token."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg_path = os.path.join(self.tmp, "relay.toml")
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write(FIVE)
        self.port = _free_port()
        self.hub = None
        self.store = None

    def tearDown(self):
        if self.hub:
            self.hub.shutdown()
        if self.store:
            self.store.close()

    def _token(self, token):
        path = os.path.join(self.tmp, "agent.token")
        with open(path, "w", encoding="utf-8") as f:
            f.write(token + "\n")
        return path

    def _args(self, token_file, config=None):
        return argparse.Namespace(config=config or self.cfg_path, machine="rack2", token_file=token_file,
                                  hub=f"http://127.0.0.1:{self.port}", for_real=False, scripted="clean",
                                  wait=0.0, verbose=False)

    def _start_hub(self, stop=True):
        cfg = loads(FIVE)
        self.store = Store(":memory:")
        ch = Channel(cfg, self.store, "startup")
        if stop:  # a stopped run: the agent ends at its first state read, before any driver call
            ch.post({"type": "stop", "to": ["all"], "body": "test"}, "person")
        self.hub = Hub(cfg, ch, Tokens(AGENT_TOKENS, PERSON_TOKEN), facts=lambda m: {}, transport=None)
        self.hub.serve("127.0.0.1", self.port)

    def _run_agent(self, args):
        out, err = io.StringIO(), io.StringIO()
        sleeps = []

        def fake_sleep(s):
            sleeps.append(s)
            if self.hub is None:
                self._start_hub()  # the hub comes up while the agent backs off

        with mock.patch("time.sleep", fake_sleep), redirect_stdout(out), redirect_stderr(err):
            rc = cli.cmd_agent(args)
        return rc, out.getvalue(), err.getvalue(), sleeps

    def test_an_agent_started_before_the_hub_waits_for_it(self):
        rc, out, err, sleeps = self._run_agent(self._args(self._token(AGENT_TOKENS["rack2"])))
        self.assertEqual(rc, 0)
        self.assertIn("retrying", err)
        self.assertEqual(len(sleeps), 1)
        self.assertIn("relay agent rack2 (dry run): ", out)
        self.assertIn("run stopped", out)

    def test_a_bad_token_ends_the_agent_with_exit_3(self):
        self._start_hub()
        rc, out, err, sleeps = self._run_agent(self._args(self._token("not-a-token-0123456789")))
        self.assertEqual((rc, sleeps), (3, []))
        self.assertIn("refused this token", err)

    def test_a_closed_stderr_does_not_end_the_agent(self):
        broken = mock.Mock()
        broken.write.side_effect = BrokenPipeError
        with mock.patch.object(cli.sys, "stderr", broken):
            cli._say("x")  # no exception

    def test_a_broken_stdout_still_ends_the_run(self):
        self._start_hub()
        broken = mock.Mock()
        broken.write.side_effect = BrokenPipeError
        broken.flush.side_effect = BrokenPipeError
        err = io.StringIO()
        with mock.patch("time.sleep", side_effect=AssertionError("retried")), \
                mock.patch.object(cli.sys, "stdout", broken), mock.patch.object(cli.sys, "stderr", err):
            rc = cli.cmd_agent(self._args(self._token(AGENT_TOKENS["rack2"])))
        self.assertEqual(rc, 0)

    def test_services_in_the_config_are_refused(self):
        path = os.path.join(self.tmp, "services.toml")
        text = FIVE + '\n[[service]]\nname = "env-ci"\nhome = "rack2"\nmovable = false\n'
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        try:
            load(path)
        except Exception as e:  # the helper config may not give rack2 room: then the loader already refuses
            self.skipTest(f"config not loadable with a service: {e}")
        err = io.StringIO()
        with redirect_stderr(err):
            rc = cli.cmd_agent(self._args(self._token(AGENT_TOKENS["rack2"]), config=path))
        self.assertEqual(rc, 2)
        self.assertIn("simulation only", err.getvalue())


class ExampleConfig(unittest.TestCase):
    def setUp(self):
        self.cfg = load(os.path.join(ROOT, "relay.example.toml"))

    def test_the_labmon_read_cannot_prompt(self):
        cmd = self.cfg.labmon.command
        self.assertEqual(cmd[:2], ["ssh", "-n"])
        self.assertIn("BatchMode=yes", cmd)

    def test_the_backup_window_covers_the_timers_delay(self):
        job = {j.name: j for j in self.cfg.jobs}["backup-pull"]
        self.assertGreaterEqual(job.minutes, 20)

    def test_ms1s_check_includes_the_hub(self):
        ms1 = {m.name: m for m in self.cfg.machines}["ms1"]
        self.assertTrue(any(c.endswith(":8190/healthz") for c in ms1.checks))

    def test_no_services_and_no_command_checks(self):
        self.assertEqual(self.cfg.services, [])
        self.assertFalse(any(c.startswith("cmd:") for m in self.cfg.machines for c in m.checks))


class HubResume(unittest.TestCase):
    """rules#1: ms1 hosts the hub, so the hub is down during ms1's person-step install. A hub that serves the run
    again posts `resumed` (to the person only) and every open deadline counts again from it: nothing goes overdue
    for the time the hub was not running."""

    def setUp(self):
        from helpers import Clock, Script, config
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "relay.sqlite3")
        self.clock = Clock()
        self.cfg = config(FIVE, back_within_s=2700)
        self.store = Store(self.db)
        self.ch = Channel(self.cfg, self.store, "day", clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved()
        for m in ORDER[:-1]:
            self.s.patch(m)
        self.t = self.clock.t
        self.s.ok("ms1", "going_down")
        self.clock.advance(60)
        self.help = self.s.ok("ms1", "help", to=["person"], body="please install the macOS update at the console")
        self.clock.advance(50 * 60)  # install, restart and unlock: the hub (on ms1) was not running

    def types(self, out):
        return [(m["type"], m["data"].get("kind"), m["data"].get("reason")) for m in out]

    def test_the_resumed_deadline_does_not_fire_for_the_outage(self):
        res = self.ch.resume()
        self.assertEqual((res["type"], res["from"], res["to"]), ("resumed", "channel", ["person"]))
        self.assertEqual(res["data"]["previous_last_ts"], self.t + 60)
        self.assertEqual(res["data"]["would_have_passed"], 1)
        self.assertIn({"for": res["data"]["deadlines"][0]["for"], "kind": "down", "machine": "ms1"},
                      res["data"]["deadlines"])
        self.assertEqual(self.ch.tick(), [])  # before: the down timeout, an overdue check and an overdue help
        down = [e for e in self.ch.state()["expecting"] if e["kind"] == "down"]
        self.assertEqual(down[0]["deadline"], self.clock.t + 2700)  # back_within_s again from the resume
        self.clock.advance(60)
        self.s.ok("person", "answer", re=self.help["message"]["id"], body="installed")
        self.assertEqual(self.ch.state()["overdue"], {})
        self.assertEqual([e["deadline"] for e in self.ch.state()["expecting"] if e["kind"] == "down"],
                         [self.clock.t + 2700])  # and again from the answer
        self.clock.advance(2700 + 1)
        self.assertIn(("timeout", "down", None), self.types(self.ch.tick()))  # a real overdue still fires
        self.assertIn("ms1", self.ch.state()["overdue"])

    def test_without_the_resume_it_fires(self):
        self.assertIn(("timeout", "down", None), self.types(self.ch.tick()))  # what the resume prevents

    def test_replay_gives_the_same_state(self):
        from relay.channel import replay_state
        from relay.rules import Referee, snapshot
        self.ch.resume()
        self.clock.advance(30)
        self.s.ok("person", "answer", re=self.help["message"]["id"], body="installed")
        msgs = self.store.messages("day")
        live = self.ch.state()
        live.pop("run")
        live.pop("tool")
        self.assertEqual(replay_state(self.cfg, msgs), live)
        ref = Referee(self.cfg)
        for m in msgs:
            ref.apply(m)
        self.assertEqual(snapshot(ref), snapshot(self.ch.referee))
        self.assertEqual(live["resumed"], [msgs[-2]["ts"]])
        again = Channel(self.cfg, self.store, "day", clock=self.clock)  # a second restart replays it too
        self.assertEqual(snapshot(again.referee), snapshot(self.ch.referee))

    def test_nothing_to_resume(self):
        from helpers import channel
        self.assertIsNone(channel(self.cfg, clock=self.clock).resume())  # no messages
        self.s.ok("person", "stop", body="halt")
        self.assertIsNone(self.ch.resume())  # stopped

    def test_only_the_channel_may_post_it(self):
        out = self.s.send("rack2", "resumed", body="x")
        self.assertEqual((out["accepted"], out["message"]["data"]["rule"]), (False, "sender"))
        out = self.s.send("person", "resumed", body="x")
        self.assertEqual((out["accepted"], out["message"]["data"]["rule"]), (False, "sender"))

    def test_a_restarted_hub_resumes_before_its_first_tick(self):
        hub = Hub(self.cfg, Channel(self.cfg, self.store, "day", clock=self.clock), Tokens(AGENT_TOKENS, PERSON_TOKEN),
                  facts=lambda m: {})
        host, port = hub.serve("127.0.0.1", 0)
        try:
            time.sleep(2.5)  # two or three ticks
            msgs = self.store.messages("day")
            self.assertEqual(msgs[-1]["type"], "resumed")
            self.assertEqual(hub.resumed["id"], msgs[-1]["id"])
            self.assertFalse([m for m in msgs if m["type"] == "timeout"])
            from relay.client import HubClient
            # Agents do not see it, so no waiting agent is woken or asked again; the person and console do.
            seen = HubClient(f"http://{host}:{port}", AGENT_TOKENS["rack1"]).messages(after=msgs[-2]["id"])
            self.assertEqual(seen["messages"], [])
            person = HubClient(f"http://{host}:{port}", PERSON_TOKEN).messages(after=msgs[-2]["id"])
            self.assertEqual([m["type"] for m in person["messages"]], ["resumed"])
        finally:
            hub.shutdown()

    def test_relay_status_shows_it(self):
        st = {"run": "day", "version": 1, "approved": 1, "open_slot": 5, "schedule": [], "phases": {}, "sent": {},
              "helps": [], "help_open": [], "stopped": False, "resumed": [self.clock.t]}
        client = mock.Mock()
        client.state.return_value = st
        out = io.StringIO()
        with mock.patch.object(cli, "_client", return_value=client), redirect_stdout(out):
            self.assertEqual(cli.cmd_status(argparse.Namespace(json=False)), 0)
        self.assertIn("hub resumed this run 1 time(s), last at ", out.getvalue())

    def test_the_report_and_console_show_it(self):
        from relay import report
        from relay.console import CONSOLE_JS
        self.ch.resume()
        html = report.render(self.cfg, self.store, "day")
        self.assertIn("resumed", html)
        self.assertIn("The hub resumed this run at", html)
        for needle in ("resumed: WARN", "'hub resumed'", "Deadlines restarted at "):
            self.assertIn(needle, CONSOLE_JS)


class DryAllowAndAnswerCli(unittest.TestCase):
    """cli_hub_report#1 (R-dry-allow) and realday#5: `relay approve` never tells a dry run to create relay-priv's
    allow-reboot file; `relay answer HELP --allow-reboot` needs no text; `relay status` lists the blocked reboots."""

    def setUp(self):
        import json as _json
        from helpers import Clock
        self.json = _json
        self.tmp = tempfile.mkdtemp()
        self.store = Store(":memory:")
        self.ch = Channel(loads(FIVE), self.store, "cli", clock=Clock(time.time()))
        self.hub = Hub(self.ch.cfg, self.ch, Tokens(AGENT_TOKENS, PERSON_TOKEN), facts=lambda m: {})
        host, port = self.hub.serve("127.0.0.1", 0)
        self.url = f"http://{host}:{port}"
        tokens = os.path.join(self.tmp, "tokens.json")
        with open(tokens, "w", encoding="utf-8") as f:
            _json.dump({"agents": AGENT_TOKENS, "person": PERSON_TOKEN}, f)
        self.path = os.path.join(self.tmp, "relay.toml")
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(f'[hub]\ntokens = "{tokens}"\n' + FIVE)

    def tearDown(self):
        self.hub.shutdown()

    def cli(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli.main(["--config", self.path, "--hub", self.url, *argv])
        return rc, out.getvalue(), err.getvalue()

    def post(self, who, mtype, **kw):
        out = self.ch.post({"type": mtype, "to": kw.pop("to", ["all"]), **kw}, who)
        self.assertTrue(out["accepted"], out)
        return out

    def scheduled(self, surveys):
        for m, data in surveys.items():
            self.post(m, "survey", data=data)
        for i, m in enumerate(ORDER, 1):
            self.post(m, "propose", data={"slot": i})
        v = self.ch.state()["version"]
        for m in ORDER:
            self.post(m, "agree", data={"version": v})
        return v

    def test_relay_approve_in_a_dry_run(self):
        from relay.rules import DRY_ALLOW_TEXT
        g = ["podman containers: 3"]
        v = self.scheduled({"rack2": {"updates": 4, "manager": "dnf", "dry_run": True, "guests": g},
                            "rack1": {"updates": 4, "manager": "apt", "dry_run": False, "guests": g}})
        rc, out, err = self.cli("approve", str(v), "--allow-reboot", "rack2,rack1,vps1")
        self.assertEqual(rc, 0, err)
        lines = out.splitlines()
        self.assertIn("  rack2: dry run: do not stop any guest and do not create the allow-reboot file in a dry run.",
                      lines)
        self.assertIn("  rack1: Either stop the guests before its slot (then no file is needed), or keep them running "
                      "and, as root on rack1, run touch /var/lib/relay-priv/allow-reboot before its slot. Remove it "
                      "after the day if it was not used: sudo rm -f /var/lib/relay-priv/allow-reboot. (Only a reboot "
                      "that finds guests running uses the file up.)", lines)
        self.assertNotIn("stop them", out)
        self.assertTrue(DRY_ALLOW_TEXT)
        self.assertFalse([x for x in lines if "rack2" in x and "touch" in x])
        unknown = [x for x in lines if x.startswith("  vps1:")]  # no survey: both, said plainly
        self.assertIn("do not create the allow-reboot file in a dry run", unknown[0])

    def test_relay_approve_for_a_dry_machine_only(self):
        v = self.scheduled({"rack2": {"updates": 4, "manager": "dnf", "dry_run": True, "guests": ["incus:a"]}})
        rc, out, err = self.cli("approve", str(v), "--allow-reboot", "rack2")
        self.assertEqual(rc, 0, err)
        self.assertNotIn("touch", out)  # before: "(relay-priv still needs /var/lib/relay-priv/allow-reboot on each"
        self.assertNotIn("/var/lib/relay-priv/allow-reboot", out)

    def test_relay_answer_allow_reboot_needs_no_text(self):
        from relay.cli import ANSWER_ALLOW_TEXT
        self.post("person", "approved", data={"version": self.scheduled({})})
        h = self.post("rack2", "help", to=["person"], body="containers run on rack2; allow the reboot?")
        rc, out, err = self.cli("answer", str(h["message"]["id"]), "--allow-reboot")
        self.assertEqual(rc, 0, err)
        msg = self.json.loads(out)
        self.assertEqual((msg["body"], msg["data"]), (ANSWER_ALLOW_TEXT, {"allow_reboot": True}))
        self.assertEqual(ANSWER_ALLOW_TEXT, "reboot allowed")
        self.assertEqual(self.ch.state()["allow_reboot"], ["rack2"])

    def test_relay_answer_still_takes_a_text(self):
        self.post("person", "approved", data={"version": self.scheduled({})})
        h = self.post("rack2", "help", to=["person"], body="question")
        rc, out, err = self.cli("answer", str(h["message"]["id"]), "fine")
        self.assertEqual((rc, self.json.loads(out)["body"]), (0, "fine"))
        h2 = self.post("vps1", "help", to=["person"], body="question")
        rc, out, err = self.cli("answer", str(h2["message"]["id"]))  # neither a text nor --allow-reboot
        self.assertEqual(rc, 2)
        self.assertIn("only --allow-reboot may leave it out", err)
        self.assertIn(h2["message"]["id"], self.ch.state()["help_open"])

    def test_relay_status_lists_the_blocked_reboots(self):
        from relay.rules import DRY_ALLOW_TEXT
        g = ["podman containers: 3"]
        v = self.scheduled({"rack2": {"updates": 4, "manager": "dnf", "dry_run": True, "guests": g},
                            "rack1": {"updates": 4, "manager": "apt", "dry_run": False, "guests": g}})
        rc, out, _ = self.cli("status")
        line = [x for x in out.splitlines() if "reboot blocked" in x]
        self.assertEqual(len(line), 1, out)
        self.assertIn(f"reboot blocked by containers or VMs (approval request v{v}): rack2, rack1", line[0])
        self.assertIn("rack2: Reboot blocked by running guests on rack2 (podman containers: 3); "
                      + DRY_ALLOW_TEXT.replace(" N ", f" {v} ").replace(" M ", " rack2 "), line[0])
        self.assertIn(f"rack1: Reboot blocked by running guests on rack1 (podman containers: 3). Allow it at "
                      f"approval: relay approve {v} --allow-reboot rack1. Either stop the guests", line[0])
        self.assertNotIn("stop them", line[0])
        self.post("person", "approved", data={"version": v, "allow_reboot": ["rack2", "rack1"]})
        rc, out, _ = self.cli("status")
        line = [x for x in out.splitlines() if "reboot blocked" in x][0]
        self.assertTrue(line.endswith("rack2 (allowed), rack1 (allowed)"), line)

    def test_m6_t1_relay_status_after_approval_names_the_answer_not_approve(self):
        # realday#4: once a version is approved the hub refuses approve, so relay status offers the answer to the
        # agent's help (its id when one is open), and a dry machine still gets the dry text (no stop, no file).
        g = ["incus:web1"]
        v = self.scheduled({"rack2": {"updates": 4, "manager": "dnf", "dry_run": True, "guests": g},
                            "rack1": {"updates": 4, "manager": "apt", "dry_run": False, "guests": g}})
        self.post("person", "approved", data={"version": v})
        h = self.post("rack1", "help", to=["person"], body="containers or VMs run on rack1; allow the reboot?")
        hid = h["message"]["id"]
        self.assertIn({"id": hid, "reason": "agent", "machine": "rack1"}, self.ch.state()["helps"])
        rc, out, _ = self.cli("status")
        line = [x for x in out.splitlines() if "reboot blocked" in x][0]
        self.assertIn(f"rack1: Reboot blocked by running guests on rack1 (incus:web1). Allow it with: relay answer "
                      f"{hid} --allow-reboot (approve is no longer possible). Either stop the guests before its slot "
                      "(then no file is needed), or keep them running and, as root on rack1, run touch "
                      "/var/lib/relay-priv/allow-reboot before its slot.", line)
        self.assertIn(f"rack2: Reboot blocked by running guests on rack2 (incus:web1); dry run: allow it with relay approve {v} --allow-reboot rack2 (before approval) or "
                      "relay answer HELP_ID --allow-reboot (after approval). Do not stop any guest and do not create "
                      "the allow-reboot file in a dry run.", line)
        self.assertNotIn("Allow it at approval", line)
        self.assertNotIn("(or approve --allow-reboot)", line)
        self.assertNotIn("stop them", line)

    def test_m6_t1_the_console_uses_the_same_texts(self):
        from relay.console import CONSOLE_JS
        from relay.rules import guests_text, one_approval_text
        for name, text in (("REAL_BEFORE", guests_text()), ("REAL_AFTER", guests_text(approved=True)),
                           ("DRY_ALLOW", guests_text(dry=True)), ("ONE_APPROVAL", one_approval_text())):
            self.assertIn(f"const {name} =\n    '{text}';", CONSOLE_JS)
        self.assertNotIn("stop them", CONSOLE_JS)
        self.assertNotIn("or approve --allow-reboot", CONSOLE_JS)
        # after approval a guests help gets the answer text (with its id), before approval the approve text
        self.assertIn("guestsText(asked.from, state.approved || state.approve_requested, !!state.approved, h.id)",
                      CONSOLE_JS)
        self.assertIn("if (state.approved) (state.reboot_blocked || [])", CONSOLE_JS)
        self.assertIn("items.push(fillGuests(ONE_APPROVAL, {N: v, M: blocked.join(',')}))", CONSOLE_JS)

    def test_m7_t1_the_console_fills_in_what_rules_says(self):
        # T1, one source: the console's JS fills the rules templates in (fillGuests, guestNames); done here in
        # Python with the same regex and naming, its sentences equal rules.guests_text for every mode and moment.
        import re
        from relay.console import CONSOLE_JS
        from relay.rules import guests_text, one_approval_text

        def const(name):
            return re.search(r"const %s =\n    '([^']*)';" % name, CONSOLE_JS).group(1)

        self.assertIn(r"t.replace(/\b(M|G|N|HELP_ID)\b/g", CONSOLE_JS)
        self.assertIn("g.slice(0, 3).map(shortName).join(', ') + (g.length > 3 ? ', +' + (g.length - 3) + ' more' : '')"
                      " : 'guests unknown'", CONSOLE_JS)
        self.assertIn("t.length <= 60 ? t : t.slice(0, 57) + '...'", CONSOLE_JS)

        def fill(t, vals):
            return re.sub(r"\b(M|G|N|HELP_ID)\b", lambda k: str(vals.get(k.group(0), k.group(0))), t)

        def js_names(g):
            short = [x if len(x) <= 60 else x[:57] + "..." for x in (" ".join(str(y).split()) for y in g)]
            return (", ".join(short[:3]) + (f", +{len(g) - 3} more" if len(g) > 3 else "")) if g else "guests unknown"

        long_name = "incus:" + "x" * 80
        for guests in (["incus:web1"], ["a", "b", "c", "d", "e"], [long_name], []):
            vals = {"M": "rack2", "G": js_names(guests), "N": 7, "HELP_ID": 42}
            for dry, approved, name in ((False, False, "REAL_BEFORE"), (False, True, "REAL_AFTER"),
                                        (True, False, "DRY_ALLOW"), (True, True, "DRY_ALLOW")):
                with self.subTest(guests=guests, dry=dry, approved=approved):
                    self.assertEqual(fill(const(name), vals),
                                     guests_text("rack2", guests, 7, dry=dry, approved=approved, help_id=42))
        self.assertEqual(fill(const("ONE_APPROVAL"), {"N": 7, "M": "rack1,rack2"}),
                         one_approval_text(7, ["rack1", "rack2"]))

    def test_relay_status_without_a_blocked_reboot(self):
        self.scheduled({})
        rc, out, _ = self.cli("status")
        self.assertEqual(rc, 0)
        self.assertNotIn("reboot blocked", out)

    def test_the_console_never_tells_a_dry_run_to_create_the_file(self):
        from relay.console import CONSOLE_JS
        from relay.rules import guests_text
        self.assertIn(f"const DRY_ALLOW =\n    '{guests_text(dry=True)}';", CONSOLE_JS)
        self.assertNotIn("touch", guests_text(dry=True))
        # T1: the only texts that name the file are the real ones, chosen when the machine's survey is not dry.
        touch = [x for x in CONSOLE_JS.splitlines() if "touch /var/lib/relay-priv/allow-reboot" in x]
        self.assertEqual(touch, [f"    '{guests_text()}';", f"    '{guests_text(approved=True)}';"])
        self.assertIn("isDry(m) ? DRY_ALLOW : (approved ? REAL_AFTER : REAL_BEFORE)", CONSOLE_JS)


if __name__ == "__main__":
    unittest.main()


class RealHubTiming(unittest.TestCase):
    """Found in the dry run's first pass on the real hub (2026-12-17), where agents are not in lockstep."""

    def setUp(self):
        import json as _json
        from helpers import Script, channel
        from relay.agent import Agent
        from relay.sim import SimDriver, SimWorld, homelab
        from relay.simrun import DEFAULT_CONFIG, LocalClient, SimClock
        self.json = _json
        self.clock = SimClock()
        self.cfg = loads(DEFAULT_CONFIG)
        self.world = SimWorld(homelab(self.clock), self.clock, [], [])
        self.ch = channel(self.cfg, clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved(["rack1", "vps1", "rack2", "rack-laptop", "ms1"])
        self.answers = {}
        self.agents = {m: Agent(m, self.cfg, LocalClient(self.ch, self.world, m), SimDriver(self.world, m),
                                lambda msgs, c, m=m: self.answers[m].pop(0), clock=self.clock) for m in self.cfg.names}

    def say(self, m, **act):
        act.setdefault("why", "test")
        self.answers[m] = [self.json.dumps(act)] * 3
        return self.agents[m].step()

    def test_a_check_answers_the_request_the_state_showed_before_the_inbox(self):
        checker = self.s.checker("rack1")
        agent = self.agents[checker]
        agent.read()  # up to date before rack1's slot
        self.s.ok("rack1", "going_down")
        req = [d for d in self.s.ok("rack1", "back")["derived"] if d["type"] == "check_request"][0]
        real_read = agent.read
        agent.read = lambda wait=0.0: []  # the long poll has not delivered the request yet; the state has it
        try:
            self.say(checker, action="check", args={"target": "rack1"})
        finally:
            agent.read = real_read
        rec = [r for r in agent.records if r.get("action") == "check"][-1]
        self.assertGreaterEqual(rec["seen"], req["id"])
        out = self.say(checker, action="post", args={"type": "check_result", "to": ["all"], "re": req["id"],
                                                     "data": {"machine": "rack1"}, "body": "rack1 passes"})
        self.assertTrue(out.get("accepted"), out)

    def test_an_unanswered_help_is_not_asked_again_and_again(self):
        bad = {"action": "post", "args": {"type": "nonsense", "to": ["all"], "body": "x"}}
        first = self.say("rack2", **bad)
        self.assertEqual(first["action"], "help")
        self.assertTrue(first["posted"]["accepted"])
        n = len(self.ch.store.messages(self.ch.run))
        for _ in range(20):  # the model would answer the same; nothing new arrives but our own refusals
            self.answers["rack2"] = [self.json.dumps({**bad, "why": "test"})] * 3
            self.assertEqual(self.agents["rack2"].step()["action"], "wait")
        self.assertEqual(len(self.ch.store.messages(self.ch.run)), n)
        out = self.s.send("person", "answer", re=first["posted"]["message"]["id"], body="look again")
        self.assertTrue(out["accepted"], out)  # the person's answer is news: the agent is asked again
        self.answers["rack2"] = [self.json.dumps({"action": "wait", "args": {"seconds": 60}, "why": "test"})]
        self.assertNotEqual(self.agents["rack2"].step().get("skipped"), True)

    def test_the_hold_ends_by_itself(self):
        bad = {"action": "post", "args": {"type": "nonsense", "to": ["all"], "body": "x"}, "why": "test"}
        self.say("rack2", **bad)
        self.clock.advance(301)
        self.answers["rack2"] = [self.json.dumps({"action": "wait", "args": {"seconds": 60}, "why": "test"})]
        self.assertNotEqual(self.agents["rack2"].step().get("skipped"), True)


class HelpHoldAndSlots(unittest.TestCase):
    """The Help hold must not make an agent miss its own agreed start (review of the hold, 2026-12-17)."""

    def test_the_agreed_start_ends_the_hold(self):
        import json as _json
        from helpers import Script, channel
        from relay.agent import Agent
        from relay.sim import SimDriver, SimWorld, homelab
        from relay.simrun import DEFAULT_CONFIG, LocalClient, SimClock
        clock = SimClock()
        cfg = loads(DEFAULT_CONFIG)
        cfg.rules.job_guard_minutes = 10  # the guard is a floor: vps1's patch_minutes (10) decides here
        world = SimWorld(homelab(clock), clock, [], [])
        ch = channel(cfg, clock=clock)
        s = Script(ch)
        names = ["vps1", "rack1", "rack2", "rack-laptop", "ms1"]
        for i, m in enumerate(names, 1):
            s.ok(m, "propose", data={"slot": i, **({"start": "05:58"} if m == "vps1" else {})})
        v = ch.state()["version"]
        for m in names:
            s.ok(m, "agree", data={"version": v})
        s.approve(v)
        answers = []
        a = Agent("vps1", cfg, LocalClient(ch, world, "vps1"), SimDriver(world, "vps1"),
                  lambda msgs, c: answers.pop(0), clock=clock)
        t0 = clock() + 26 * 60  # 05:56, two minutes before the agreed start; backup-pull at 06:15 needs vps1
        clock.advance_to(t0)
        answers[:] = [_json.dumps({"action": "post", "args": {"type": "nonsense", "to": ["all"], "body": "x"},
                                   "why": "t"})] * 3
        self.assertEqual(a.step()["action"], "help")
        self.assertLessEqual(a.wake_at, t0 + 120)  # the hold ends by the agreed start, as a wait would
        down = _json.dumps({"action": "post", "args": {"type": "going_down", "to": ["all"], "body": "down"}, "why": "t"})
        accepted_at = None
        while clock() < t0 + 6 * 60 and accepted_at is None:
            clock.advance(30)
            answers[:] = [down] * 3
            if a.step().get("accepted"):
                accepted_at = clock()
        self.assertIsNotNone(accepted_at)
        self.assertLessEqual(accepted_at, t0 + 90)  # asked as soon as the slot opened (05:57), not after the hold


class AgentFlags(unittest.TestCase):
    """`relay agent --preflight-only`, the --for-real preflight (exit 4) and --dry-person-step (D3 f-g, D5 e-f)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg_path = os.path.join(self.tmp, "relay.toml")
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write(FIVE)
        self.priv = os.path.join(self.tmp, "relay-priv")  # stands in for an installed /usr/local/sbin/relay-priv
        with open(self.priv, "w", encoding="utf-8") as f:
            f.write("#!/bin/sh\n")
        self.calls = []
        self.answers = []
        self.port = _free_port()
        self.hub = None
        self.store = None

    def tearDown(self):
        if self.hub:
            self.hub.shutdown()
        if self.store:
            self.store.close()

    def args(self, **kw):
        base = dict(config=self.cfg_path, machine="rack2", token_file=None, hub=f"http://127.0.0.1:{self.port}",
                    for_real=False, scripted="clean", wait=0.0, verbose=False, preflight_only=False,
                    dry_person_step=False)
        base.update(kw)
        return argparse.Namespace(**base)

    def fake_run(self, argv, timeout=120):
        self.calls.append(list(argv))
        return self.answers.pop(0) if self.answers else done(1, "", "sudo: a password is required\n")

    def run_agent(self, args, manager="dnf"):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(drivers, "detect_manager", lambda: manager), \
                mock.patch.object(drivers, "PRIV_PATH", self.priv), \
                mock.patch.object(drivers, "PRIV", ["sudo", "-n", self.priv]), \
                mock.patch.object(drivers, "_run", self.fake_run), \
                mock.patch.object(drivers, "boot_time", lambda: 1_800_000_000.0), \
                mock.patch.object(drivers, "probe_guests", lambda m: {"guests": [], "guests_unknown": []}), \
                mock.patch.object(drivers.time, "sleep", lambda s: None), \
                redirect_stdout(out), redirect_stderr(err):
            rc = cli.cmd_agent(args)
        return rc, out.getvalue(), err.getvalue()

    def sudo_calls(self):
        return [c for c in self.calls if "sudo" in c or self.priv in c or drivers.CHECKOUT_PRIV in c]

    def start_stopped_hub(self):
        cfg = loads(FIVE)
        self.store = Store(":memory:")
        ch = Channel(cfg, self.store, "flags")
        ch.post({"type": "stop", "to": ["all"], "body": "test"}, "person")
        self.hub = Hub(cfg, ch, Tokens(AGENT_TOKENS, PERSON_TOKEN), facts=lambda m: {}, transport=None)
        self.hub.serve("127.0.0.1", self.port)
        path = os.path.join(self.tmp, "rack2.token")
        with open(path, "w", encoding="utf-8") as f:
            f.write(AGENT_TOKENS["rack2"])
        return path

    def test_a_dry_preflight_needs_no_token_and_never_calls_sudo(self):
        rc, out, err = self.run_agent(self.args(preflight_only=True))
        self.assertEqual(rc, 0, err)
        self.assertEqual(self.calls, [])
        self.assertIn("relay agent rack2: preflight ok (dry run, no sudo call): relay-priv installed", out)
        self.assertIn("NOT the expected one, RELAY_PRIV_SHA256", out)  # the stand-in file is not tools/relay-priv
        self.assertNotIn("checkout", out)  # it is compared with the constant, not with a checkout file

    def test_a_dry_preflight_says_when_relay_priv_is_missing(self):
        os.unlink(self.priv)
        rc, out, err = self.run_agent(self.args(preflight_only=True))
        self.assertEqual((rc, self.calls), (0, []))
        self.assertIn("relay-priv is not installed (a --for-real start would be refused)", out)

    def test_a_refused_for_real_preflight_exits_4(self):
        rc, out, err = self.run_agent(self.args(for_real=True, preflight_only=True))
        self.assertEqual(rc, 4)
        self.assertIn("relay: --for-real refused on rack2: relay-priv is not allowed through sudo", err)
        self.assertEqual(self.calls, [["sudo", "-n", self.priv, "status"]] * drivers.PREFLIGHT_TRIES)

    def test_a_refused_start_reads_no_token_and_never_contacts_the_hub(self):
        rc, out, err = self.run_agent(self.args(for_real=True, token_file="/nonexistent/token"))
        self.assertEqual(rc, 4)
        self.assertNotIn("retrying", err)
        self.assertNotIn("messages replayed", out)

    def test_relay_priv_missing_refuses_without_sudo(self):
        os.unlink(self.priv)
        rc, out, err = self.run_agent(self.args(for_real=True, preflight_only=True))
        self.assertEqual((rc, self.calls), (4, []))
        self.assertIn("not installed", err)

    def test_another_relay_priv_refuses(self):
        self.answers = [done(0, '{"ok": true, "sha256": "00ff", "txn": null}')]
        rc, out, err = self.run_agent(self.args(for_real=True, preflight_only=True))
        self.assertEqual(rc, 4)
        self.assertIn("differs from the one this code expects", err)
        self.assertNotIn("checkout", err)

    def _status(self, **extra):
        st = {"ok": True, "sha256": drivers.checkout_sha256(), "txn": {"state": "applied"}, **extra}
        return done(0, __import__("json").dumps(st))

    def test_a_passing_preflight_only_exits_0_without_the_hub(self):
        self.answers = [self._status()]
        rc, out, err = self.run_agent(self.args(for_real=True, preflight_only=True))
        self.assertEqual(rc, 0, err)
        self.assertIn(f"relay agent rack2: relay-priv ok, sha256 {drivers.checkout_sha256()[:8]}, change applied", out)

    def test_a_passing_preflight_starts_the_agent_with_its_warnings(self):
        token = self.start_stopped_hub()
        self.answers = [self._status(interrupted=True)]
        rc, out, err = self.run_agent(self.args(for_real=True, token_file=token))
        self.assertEqual(rc, 0, err)
        self.assertIn("relay-priv ok", out)
        self.assertIn("warning: relay-priv reports interrupted; the agent starts so it can roll back", err)
        self.assertIn("relay agent rack2 (FOR REAL): ", out)
        self.assertIn("run stopped", out)

    def test_without_preflight_only_the_token_file_is_required(self):
        rc, out, err = self.run_agent(self.args())
        self.assertEqual(rc, 2)
        self.assertIn("--token-file is required", err)
        with redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["--config", self.cfg_path, "agent", "--machine", "rack2"]), 2)

    def test_the_dry_person_step_checks(self):
        self.assertEqual(cli._dry_person_step_error("macos", True), "--dry-person-step is for dry runs")
        self.assertIn("only for a macOS machine", cli._dry_person_step_error("dnf", False))
        self.assertIsNone(cli._dry_person_step_error("macos", False))
        rc, out, err = self.run_agent(self.args(dry_person_step=True, for_real=True, preflight_only=True), "macos")
        self.assertEqual(rc, 2)
        self.assertIn("is for dry runs", err)
        rc, out, err = self.run_agent(self.args(dry_person_step=True, preflight_only=True), "apt")
        self.assertEqual(rc, 2)
        self.assertIn("only for a macOS machine", err)
        self.assertEqual(self.calls, [])

    def test_a_dry_person_step_reaches_the_driver(self):
        made = []
        real = drivers.RealDriver

        def capture(*a, **kw):
            made.append(real(*a, **kw))
            return made[-1]

        token = self.start_stopped_hub()
        with mock.patch.object(drivers, "RealDriver", capture):
            rc, out, err = self.run_agent(self.args(dry_person_step=True, token_file=token), "macos")
        self.assertEqual(rc, 0, err)
        self.assertIn("relay agent rack2 (dry run, person step): ", out)
        self.assertTrue(made[0].dry_run and made[0].person_step_apply)
        self.assertFalse(self.sudo_calls())

    def test_a_macos_dry_person_step_preflight(self):
        rc, out, err = self.run_agent(self.args(dry_person_step=True, preflight_only=True), "macos")
        self.assertEqual((rc, self.calls), (0, []))
        self.assertIn("the person's step is rehearsed and nothing is installed", out)

    # m6 sweep, T2 (safety#0, realday#2): a machine keeps one mode for the whole run.
    def stopped_hub_with_survey(self, dry_run):
        cfg = loads(FIVE)
        self.store = Store(":memory:")
        ch = Channel(cfg, self.store, "mode")
        ch.post({"type": "survey", "to": ["all"], "body": "s",
                 "data": {"updates": 5, "manager": "dnf", "dry_run": dry_run, "guests": ["incus:web1"]}}, "rack2")
        ch.post({"type": "stop", "to": ["all"], "body": "test"}, "person")
        self.assertIs(ch.state()["survey_facts"]["rack2"]["dry_run"], dry_run)
        self.hub = Hub(cfg, ch, Tokens(AGENT_TOKENS, PERSON_TOKEN), facts=lambda m: {}, transport=None)
        self.hub.serve("127.0.0.1", self.port)
        path = os.path.join(self.tmp, "rack2.token")
        with open(path, "w", encoding="utf-8") as f:
            f.write(AGENT_TOKENS["rack2"])
        return path

    def test_m6_t2_a_real_agent_in_a_dry_run_exits_2(self):
        token = self.stopped_hub_with_survey(True)
        self.answers = [self._status()]
        rc, out, err = self.run_agent(self.args(for_real=True, token_file=token))
        self.assertEqual(rc, 2, out + err)
        self.assertIn("relay agent rack2: this run is a DRY run for rack2 (its survey says so); start a new run with "
                      "relay serve --new-run, or start the agent in the same mode", err)
        self.assertEqual([c[-1] for c in self.sudo_calls()], ["status"])  # the preflight only: no done, no apply
        self.assertNotIn("run stopped", out)

    def test_m6_t2_a_dry_agent_in_a_real_run_exits_2(self):
        token = self.stopped_hub_with_survey(False)
        rc, out, err = self.run_agent(self.args(token_file=token))
        self.assertEqual(rc, 2, out + err)
        self.assertIn("this run is a REAL run for rack2 (its survey says so)", err)
        self.assertFalse(self.sudo_calls())

    def test_m6_t2_the_same_mode_runs(self):
        token = self.stopped_hub_with_survey(True)
        rc, out, err = self.run_agent(self.args(token_file=token))
        self.assertEqual(rc, 0, err)
        self.assertIn("run stopped", out)
        self.assertIsNone(cli.mode_conflict({"survey_facts": {}}, "rack2", False))
        self.assertIsNone(cli.mode_conflict({"survey_facts": {"rack2": {"dry_run": None}}}, "rack2", False))

    def test_m6_t2_the_help_documents_the_mode_lock(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["agent", "--help"])
        text = " ".join(out.getvalue().split())
        self.assertIn("a machine keeps one mode for a whole run", text)
        self.assertIn("this run is a DRY|REAL run for MACHINE (its survey says so)", text)
        self.assertIn("relay serve --new-run", text)

    # m6 sweep, T5 (safety#3): the --for-real preflight checks it runs on the machine's own host.
    def with_hostname(self, name):
        text = FIVE.replace('name = "rack2"\n', f'name = "rack2"\nhostname = "{name}"\n', 1)
        self.assertNotEqual(text, FIVE)
        with open(self.cfg_path, "w", encoding="utf-8") as f:
            f.write(text)

    def test_m6_t5_another_host_refuses_with_exit_4_before_sudo(self):
        self.with_hostname("rack2")
        self.answers = [self._status()]
        with mock.patch("socket.gethostname", lambda: "rack1.example.ts.net"), \
                mock.patch("relay.cli._scutil", lambda key: None):  # new4#1: no macOS names on any test host
            rc, out, err = self.run_agent(self.args(for_real=True, preflight_only=True))
            self.assertEqual(rc, 4, out + err)
            self.assertIn("relay: --for-real refused on rack2: this host is rack1.example.ts.net "
                          "(socket.gethostname()), but the config says rack2 runs on rack2 ([[machine]] hostname)", err)
            self.assertEqual(self.calls, [])  # refused before any sudo call
            rc, out, err = self.run_agent(self.args(for_real=True, token_file="/nonexistent/token"))
            self.assertEqual(rc, 4)
            rc, out, err = self.run_agent(self.args(preflight_only=True))  # a dry preflight checks it too
            self.assertEqual(rc, 4)
            self.assertIn("relay: the preflight refused on rack2: this host is", err)

    def test_m6_t5_the_right_host_passes_short_and_case_insensitive(self):
        self.with_hostname("Rack2")
        self.answers = [self._status()]
        with mock.patch("socket.gethostname", lambda: "RACK2.local"):
            rc, out, err = self.run_agent(self.args(for_real=True, preflight_only=True))
        self.assertEqual(rc, 0, err)
        self.assertNotIn("hostname not configured", err)
        self.assertIn("relay-priv ok", out)

    def test_m6_t5_no_hostname_warns(self):
        self.answers = [self._status()]
        rc, out, err = self.run_agent(self.args(for_real=True, preflight_only=True))
        self.assertEqual(rc, 0, err)
        self.assertIn("relay agent rack2: warning: hostname not configured for rack2: cannot check the agent runs on "
                      "the right machine", err)
        cfg = loads(FIVE)
        self.assertEqual(cli.host_check(cfg, "rack2", "x")[0], None)
        cfg.machine("rack2").hostname = "rack2.example.ts.net"
        self.assertEqual(cli.host_check(cfg, "rack2", "RACK2"), (None, None))
        self.assertIn("this host is ms1", cli.host_check(cfg, "rack2", "ms1")[0])

    def test_the_agent_help_documents_exit_4(self):
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["agent", "--help"])
        text = out.getvalue()
        for needle in ("--preflight-only", "--dry-person-step", "4  --for-real refused", "RestartPreventExitStatus=2 3 4"):
            self.assertIn(needle, text)

    def _subprocess(self, *flags):
        """`relay agent` in its own process, as a Linux node with relay-priv installed and a sudo that refuses."""
        import sys

        bin_dir = os.path.join(self.tmp, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        marker = os.path.join(self.tmp, "sudo-called")
        with open(os.path.join(bin_dir, "sudo"), "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\necho "$@" >> "{marker}"\necho "sudo: a password is required" >&2\nexit 1\n')
        os.chmod(os.path.join(bin_dir, "sudo"), 0o755)
        wrapper = ("import sys\nimport relay.drivers as d\nd.detect_manager = lambda: 'dnf'\n"
                   "d.PRIV_PATH = sys.argv[1]\nd.PRIV = ['sudo', '-n', sys.argv[1]]\nd.PREFLIGHT_PAUSE_S = 0\n"
                   "from relay.cli import main\nsys.exit(main(sys.argv[2:]))\n")
        env = dict(os.environ, PATH=bin_dir + os.pathsep + os.environ.get("PATH", ""), PYTHONPATH=ROOT)
        p = subprocess.run([sys.executable, "-c", wrapper, self.priv, "--config", self.cfg_path, "agent",
                            "--machine", "rack2", "--token-file", "/nonexistent", *flags],
                           env=env, cwd=self.tmp, capture_output=True, text=True, timeout=60)
        return p, marker

    def test_for_real_refused_by_sudo_exits_4_in_a_process(self):
        p, marker = self._subprocess("--for-real", "--preflight-only")
        self.assertEqual(p.returncode, 4, p.stderr)
        self.assertIn("refused", p.stderr)
        with open(marker, encoding="utf-8") as f:
            self.assertEqual(f.read().split("\n")[0], f"-n {self.priv} status")

    def test_a_dry_preflight_process_never_runs_sudo(self):
        p, marker = self._subprocess("--preflight-only")
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertFalse(os.path.exists(marker))


class ReportModes(unittest.TestCase):
    """Who passes the report's mode: `relay report` (inferred unless --mode), `relay sim --report` (sim)."""

    def test_relay_report_infers_unless_told(self):
        tmp = tempfile.mkdtemp()
        cfg_path = os.path.join(tmp, "relay.toml")
        db = os.path.join(tmp, "relay.sqlite3")
        with open(cfg_path, "w", encoding="utf-8") as f:
            f.write(FIVE)
        st = Store(db)
        Channel(loads(FIVE), st, "r1").post({"type": "survey", "to": ["all"], "body": "x"}, "rack2")
        st.close()
        seen = []
        with mock.patch("relay.report.render", lambda *a, **kw: seen.append(kw.get("mode")) or "<html>"), \
                redirect_stdout(io.StringIO()):
            out = os.path.join(tmp, "r.html")
            self.assertEqual(cli.main(["--config", cfg_path, "report", "--db", db, "--out", out]), 0)
            self.assertEqual(cli.main(["--config", cfg_path, "report", "--db", db, "--out", out, "--mode", "dry"]), 0)
        self.assertEqual(seen, [None, "dry"])

    def test_the_sim_report_is_a_sim(self):
        from relay import report

        tmp = tempfile.mkdtemp()
        seen = []
        real = report.render
        with mock.patch("relay.report.render", lambda *a, **kw: seen.append(kw.get("mode")) or real(*a, **kw)), \
                redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(["sim", "--scenario", "clean", "--report", tmp]), 0)
        self.assertEqual(seen, ["sim"])
        with open(os.path.join(tmp, "sim-clean-scripted-1.html"), encoding="utf-8") as f:
            self.assertNotIn("DRY RUN", f.read())


# ---- The second review of the fix milestone (m5): resumed#0, resumed#1, fixed#3, fixed#2 + agent#1 (fixer B)

from helpers import Clock, Script, channel, config  # noqa: E402
from relay.protocol import InvalidMessage  # noqa: E402

DAY0 = 1_800_000_000.0 - (1_800_000_000 % 86400)  # a UTC midnight


def _open(ch):
    return {k: (e.deadline, e.anchor) for k, e in ch.referee.state.expectations.items() if not e.closed}


class ResumeMovesByTheOutage(unittest.TestCase):
    """resumed#0 (K3): a resume moves each open deadline by the hub's measured outage (from its heartbeat), never
    by the whole span since its anchor, so a slot with an agreed start hours away keeps that start."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = Store(os.path.join(self.tmp, "relay.sqlite3"))
        self.clock = Clock(DAY0 + 20 * 3600)  # the person approves at 20:00 UTC
        self.cfg = config(FIVE)
        self.ch = Channel(self.cfg, self.store, "day", clock=self.clock)
        self.s = Script(self.ch)
        for i, m in enumerate(ORDER, start=1):
            self.s.ok(m, "propose", data={"slot": i, **({"start": "02:00"} if m == "rack2" else {})})
        v = self.ch.state()["version"]
        for m in ORDER:
            self.s.ok(m, "agree", data={"version": v})
        self.s.approve(v)
        self.slot_deadline = DAY0 + 86400 + 2 * 3600 + 1800  # 02:30: the agreed start plus slot_within_s

    def slot(self, ch):
        return [(e.deadline, e.anchor) for e in ch.referee.state.expectations.values()
                if not e.closed and e.key[1] == "slot"]

    def restart(self, outage):
        """The hub ticks (its heartbeat) at the current time, stops for `outage` seconds and serves the run again."""
        self.assertEqual(self.ch.tick(), [])
        self.ch.close()
        self.clock.advance(outage)
        self.ch = Channel(self.cfg, self.store, "day", clock=self.clock)
        self.s = Script(self.ch)
        return self.ch.resume()

    def test_a_restart_before_an_agreed_start_moves_the_slot_by_the_outage_only(self):
        [(deadline, anchor)] = self.slot(self.ch)
        self.assertEqual(deadline, self.slot_deadline)
        self.clock.advance(5 * 3600)  # 01:00
        res = self.restart(600)  # a 10-minute outage
        self.assertEqual(res["data"]["gap_s"], 600)
        self.assertEqual(self.slot(self.ch), [(self.slot_deadline + 600, anchor)])  # before: 07:40
        self.assertIn("not running for 10 min", res["body"])
        fired = None
        while self.clock.t < self.slot_deadline + 12 * 3600 and fired is None:
            self.clock.advance(60)
            if any(m["type"] == "timeout" for m in self.ch.tick()):
                fired = self.clock.t
        self.assertEqual(fired, self.slot_deadline + 600)  # 02:40, not hours later

    def test_every_open_deadline_moves_by_exactly_gap_s_and_keeps_its_anchor(self):
        self.s.ok("rack-laptop", "help", to=["person"], body="a question")  # more open deadlines
        self.clock.advance(3 * 3600)
        self.assertEqual(self.ch.tick(), [])
        before = _open(self.ch)
        self.assertGreaterEqual(len(before), 1)
        self.ch.close()
        self.clock.advance(1234)
        self.ch = Channel(self.cfg, self.store, "day", clock=self.clock)
        res = self.ch.resume()
        self.assertEqual(res["data"]["gap_s"], 1234)
        self.assertEqual(_open(self.ch), {k: (d + 1234, a) for k, (d, a) in before.items()})

    def test_replay_gives_the_same_state(self):
        from relay.channel import replay_state
        from relay.rules import Referee, snapshot
        self.clock.advance(5 * 3600)
        self.restart(900)
        self.clock.advance(30)
        self.s.ok("rack2", "note", body="starting at 02:00 as agreed")
        msgs = self.store.messages("day")
        live = self.ch.state()
        live.pop("run")
        live.pop("tool")
        self.assertEqual(replay_state(self.cfg, msgs), live)
        ref = Referee(self.cfg)
        for m in msgs:
            ref.apply(m)
        self.assertEqual(snapshot(ref), snapshot(self.ch.referee))
        again = Channel(self.cfg, self.store, "day", clock=self.clock)
        self.assertEqual(snapshot(again.referee), snapshot(self.ch.referee))
        self.assertEqual(self.slot(again), [(self.slot_deadline + 900, DAY0 + 20 * 3600)])


class QuickRestartsMoveNothing(unittest.TestCase):
    """resumed#1 (K3): a restart shorter than a minute posts no `resumed` and moves no deadline, so repeated
    restarts never keep a lost machine from going overdue."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "relay.sqlite3")
        self.store = Store(self.db)
        self.clock = Clock()
        self.cfg = config(FIVE, back_within_s=1200)
        self.ch = Channel(self.cfg, self.store, "day", clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved()

    def again(self, outage):
        """The hub stops (a clean stop records a heartbeat), is not running for `outage` s and serves the run."""
        self.ch.close()
        self.clock.advance(outage)
        self.ch = Channel(self.cfg, self.store, "day", clock=self.clock)
        self.s = Script(self.ch)

    def test_repeated_short_restarts_do_not_keep_a_lost_machine_from_going_overdue(self):
        self.s.ok("rack2", "going_down")  # rack2 never comes back
        t0 = self.clock.t
        timeouts, resumed = [], []
        for _ in range(8):  # the hub restarts every 15 minutes; each restart takes 5 s
            for _ in range(15):
                self.clock.advance(60)
                timeouts += [m for m in self.ch.tick() if m["type"] == "timeout"]
            self.again(5)
            r = self.ch.resume()
            if r is not None:
                resumed.append(r)
        self.assertEqual(resumed, [])
        self.assertEqual([(m["data"]["kind"], m["data"]["machine"]) for m in timeouts][:1], [("down", "rack2")])
        self.assertLessEqual(timeouts[0]["ts"] - t0, 1200 + 60 + 5)  # before: no timeout in two hours

    def test_the_minute_threshold(self):
        self.s.ok("rack2", "going_down")
        self.again(59)
        self.assertIsNone(self.ch.resume())  # 59 s: nothing; the resume records a heartbeat
        self.again(60)
        res = self.ch.resume()
        self.assertEqual((res["type"], res["data"]["gap_s"]), ("resumed", 60))

    def test_the_heartbeat_is_written_at_most_every_30_s(self):
        self.assertIsNone(self.store.alive_at("day"))
        t = self.clock.t
        self.ch.tick()
        self.assertEqual(self.store.alive_at("day"), t)
        self.clock.advance(29)
        self.ch.tick()
        self.assertEqual(self.store.alive_at("day"), t)
        self.clock.advance(1)
        self.ch.tick()
        self.assertEqual(self.store.alive_at("day"), t + 30)
        self.clock.advance(7)
        self.ch.close()  # a clean stop records one last heartbeat
        self.assertEqual(self.store.alive_at("day"), t + 37)
        self.assertEqual([m["type"] for m in self.store.messages("day")].count("resumed"), 0)  # not a message

    def test_a_message_after_the_heartbeat_counts_as_running(self):
        self.s.ok("rack2", "going_down")
        self.ch.tick()
        self.clock.advance(25)
        self.s.ok("rack-laptop", "note", body="watching")  # the hub logged it, so it ran at this time
        self.ch.closed = True  # it crashed: no heartbeat at the stop
        self.clock.advance(50)
        self.ch = Channel(self.cfg, self.store, "day", clock=self.clock)
        self.assertIsNone(self.ch.resume())  # 50 s since that message, though 75 s since the heartbeat

    def test_an_old_log_without_the_alive_table_opens_and_resumes_from_its_last_message(self):
        import sqlite3
        self.s.ok("rack2", "going_down")
        last = self.clock.t
        self.ch.close()
        self.store.close()
        db = sqlite3.connect(self.db)
        db.execute("DROP TABLE alive")  # a log written before heartbeats
        db.commit()
        db.close()
        self.clock.advance(600)
        store = Store(self.db)  # opens, and gains the table
        self.assertIsNone(store.alive_at("day"))
        ch = Channel(self.cfg, store, "day", clock=self.clock)
        res = ch.resume()
        self.assertEqual(res["data"]["gap_s"], 600)
        self.assertEqual([e["deadline"] for e in ch.state()["expecting"] if e["kind"] == "down"], [last + 1200 + 600])
        self.assertEqual(store.alive_at("day"), self.clock.t)

    def test_the_hub_tick_loop_writes_the_heartbeat(self):
        self.ch.tick()
        self.ch.closed = True  # it crashed an hour ago
        self.clock.advance(3600)
        self.ch = Channel(self.cfg, self.store, "day", clock=self.clock)
        hub = Hub(self.cfg, self.ch, Tokens(AGENT_TOKENS, PERSON_TOKEN), facts=lambda m: {})
        hub.serve("127.0.0.1", 0)
        try:
            self.assertEqual(hub.resumed["data"]["gap_s"], 3600)  # an hour since the heartbeat
            self.clock.advance(40)
            time.sleep(1.6)
            self.assertEqual(self.store.alive_at("day"), self.clock.t)
        finally:
            hub.shutdown()


MS1_OWN_BACK = FIVE + "back_within_s = 5400\n"


class PerMachineBackDeadline(unittest.TestCase):
    """fixed#3 (K4): ms1's console install can prepare for longer than 45 minutes before it restarts; its own
    [[machine]] back_within_s keeps a healthy ms1 from going overdue meanwhile, without a hub restart."""

    def setUp(self):
        self.clock = Clock()
        self.cfg = config(MS1_OWN_BACK, back_within_s=2700)
        self.ch = Channel(self.cfg, Store(":memory:"), "day", clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved()

    def down(self, m):
        return [e["deadline"] for e in self.ch.state()["expecting"] if e["kind"] == "down" and m in e["from"]]

    def test_a_long_install_before_its_restart_does_not_go_overdue(self):
        for m in ORDER[:-1]:
            self.s.patch(m)
        t = self.clock.t
        self.s.ok("ms1", "going_down")
        self.assertEqual(self.down("ms1"), [t + 5400])
        self.clock.advance(60)
        self.s.ok("ms1", "help", to=["person"], body="please install the macOS update at the console")
        self.assertEqual(self.down("ms1"), [t + 60 + 5400])
        self.clock.advance(46 * 60)  # still preparing; the hub stayed up
        self.assertEqual(self.ch.tick(), [])  # before: a down timeout, an overdue check and an overdue Help
        self.clock.advance(5400 - 46 * 60 + 1)
        self.assertIn("down", [m["data"].get("kind") for m in self.ch.tick() if m["type"] == "timeout"])

    def test_other_machines_keep_the_rules_value(self):
        t = self.clock.t
        self.s.ok("rack2", "going_down")
        self.assertEqual(self.down("rack2"), [t + 2700])
        self.assertEqual((self.cfg.back_within_s("rack2"), self.cfg.back_within_s("ms1")), (2700, 5400))

    def test_the_example_gives_ms1_90_minutes(self):
        cfg = load(os.path.join(ROOT, "relay.example.toml"))
        own = {m.name: m.back_within_s for m in cfg.machines}
        self.assertEqual(own, {"rack1": None, "vps1": None, "rack2": None, "rack-laptop": None, "ms1": 5400})
        self.assertEqual((cfg.back_within_s("ms1"), cfg.back_within_s("rack2")), (5400, cfg.rules.back_within_s))

    def test_bad_values_are_refused(self):
        from relay.config import ConfigError
        for bad in ('"90m"', "4", "0", "true", "86401", "5400.0"):
            with self.assertRaises(ConfigError, msg=bad):
                loads(FIVE + f"back_within_s = {bad}\n")


MS1_RESTARTS = FIVE + "restart_with_apply = true\n"


class BriefCountsSystemUpdatesApart(unittest.TestCase):
    """fixed#2 + agent#1 (K2): ms1's survey carries system_pending (softwareupdate labels; its updates count has
    brew too), and the approval brief says "N system updates + M brew"; only the system updates decide its reboot."""

    def brief(self, ms1_facts, text=MS1_RESTARTS):
        ch = channel(config(text))
        s = Script(ch)
        s.ok("ms1", "survey", data=ms1_facts)
        s.ok("rack2", "survey", data={"updates": 5, "manager": "dnf", "guests": []})
        s.schedule()
        req = [m for m in ch.store.messages("test") if m["type"] == "approve_request"][-1]
        line = {m: next(x for x in req["body"].splitlines() if f" {m}" in x and x.lstrip().startswith("Slot"))
                for m in ("ms1", "rack2")}
        return line, req["data"]["machines"], ch

    def test_ms1_counts_its_system_updates_and_brew_apart(self):
        line, rows, ch = self.brief({"updates": 7, "system_pending": 4, "manager": "macos", "restart_expected": True})
        self.assertIn("4 system updates + 3 brew, reboot expected", line["ms1"])  # before: "7 updates"
        self.assertNotIn("7 updates", line["ms1"])
        self.assertEqual((rows["ms1"]["updates"], rows["ms1"]["system_pending"], rows["ms1"]["brew"]), (7, 4, 3))
        self.assertEqual(ch.state()["survey_facts"]["ms1"]["system_pending"], 4)
        self.assertIn("5 updates, reboot expected", line["rack2"])  # Linux lines are as they were
        self.assertEqual((rows["rack2"]["system_pending"], rows["rack2"]["brew"]), (None, None))

    def test_brew_alone_is_not_a_reboot(self):
        line, rows, _ = self.brief({"updates": 3, "system_pending": 0, "manager": "macos", "restart_expected": False})
        self.assertIn("0 system updates + 3 brew, no reboot expected", line["ms1"])  # before: reboot expected
        self.assertIs(rows["ms1"]["reboot_expected"], False)

    def test_a_failed_listing_has_no_system_count(self):
        line, rows, _ = self.brief({"updates": None, "system_pending": None, "manager": "macos",
                                    "list_error": "softwareupdate failed"})
        self.assertIn("Unknown updates", line["ms1"])
        self.assertIsNone(rows["ms1"]["system_pending"])

    def test_a_wrong_shape_is_refused(self):
        with self.assertRaises(InvalidMessage):
            Script(channel()).send("ms1", "survey", data={"updates": 7, "system_pending": "4"})
