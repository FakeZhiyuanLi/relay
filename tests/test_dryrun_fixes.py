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


if __name__ == "__main__":
    unittest.main()
