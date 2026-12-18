"""The real driver in dry-run mode, outside checks, and `relay agent` against a live hub."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest import mock

from helpers import ORDER, FIVE, config

from relay import drivers
from relay.drivers import RealDriver, run_check

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _OK(BaseHTTPRequestHandler):
    flaky = [0]  # GETs of /flaky so far: the first one answers 503 (a service still starting), later ones 200

    def do_GET(self):
        if self.path == "/flaky":
            _OK.flaky[0] += 1
            self.send_response(503 if _OK.flaky[0] == 1 else 200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_response(200 if self.path == "/ok" else 503)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


class Checks(unittest.TestCase):
    def setUp(self):
        self.srv = HTTPServer(("127.0.0.1", 0), _OK)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.port = self.srv.server_address[1]
        _OK.flaky[0] = 0
        # A failing check is retried check_retry_s apart: never sleep for real in a test.
        self.slept = []
        p = mock.patch.object(RealDriver, "_sleep", lambda drv, s: self.slept.append(s))
        p.start()
        self.addCleanup(p.stop)

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()

    def test_kinds(self):
        self.assertTrue(run_check(f"tcp:127.0.0.1:{self.port}")[2])
        self.assertTrue(run_check(f"http://127.0.0.1:{self.port}/ok")[2])
        name, result, ok = run_check(f"http://127.0.0.1:{self.port}/down")
        self.assertEqual((result, ok), ("HTTP 503", False))
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        closed = s.getsockname()[1]
        s.close()
        self.assertFalse(run_check(f"tcp:127.0.0.1:{closed}", timeout=2)[2])
        self.assertTrue(run_check("cmd:true")[2])
        self.assertFalse(run_check("cmd:false")[2])
        self.assertFalse(run_check("ftp:nope")[2])

    def test_driver_check_uses_the_targets_checks(self):
        cfg = config()
        cfg.machine("rack2").checks = [f"tcp:127.0.0.1:{self.port}", f"http://127.0.0.1:{self.port}/ok"]
        out = RealDriver("rack-laptop", cfg).check("rack2")
        self.assertTrue(out["pass"])
        self.assertEqual(len(out["evidence"]), 3)
        self.assertIs(out["evidence"]["reachable"], True)
        self.assertFalse(RealDriver("rack-laptop", cfg).check("vps1")["pass"])  # nothing configured
        self.assertNotIn("reachable", RealDriver("rack-laptop", cfg).check("vps1")["evidence"])

    def test_a_refused_connection_means_the_host_is_up(self):
        cfg = config()
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        dead = s.getsockname()[1]
        s.close()  # nothing listens there now: the host refuses, so it answered
        cfg.machine("rack2").checks = [f"tcp:127.0.0.1:{dead}", f"http://127.0.0.1:{dead}/"]
        out = RealDriver("rack-laptop", cfg).check("rack2")
        self.assertEqual((out["pass"], out["evidence"]["reachable"]), (False, True))
        self.assertIn("ConnectionRefusedError", out["evidence"][f"http://127.0.0.1:{dead}/"])

    def test_a_machine_that_answers_no_network_check_is_unreachable(self):
        cfg = config()
        cfg.machine("rack2").checks = ["tcp:relay-test-host.invalid:22"]  # never resolves
        out = RealDriver("rack-laptop", cfg).check("rack2")
        self.assertEqual((out["pass"], out["evidence"]["reachable"]), (False, False))

    # T6 (realday#3): a check that fails once right after boot no longer fails the machine (and forces a rollback):
    # a failing check is tried again check_retries times, check_retry_s apart, and the evidence names every attempt.

    def test_a_failing_check_is_retried_before_it_fails(self):
        slept = []
        name, result, ok = run_check("cmd:false", retries=2, retry_s=30, sleep=slept.append)
        self.assertFalse(ok)
        self.assertEqual(slept, [30, 30])
        self.assertEqual(result, "exit 1 (attempt 3 of 3; earlier: exit 1, exit 1)")
        # No retries: one attempt, the plain result, no pause; a passing check is never retried.
        slept.clear()
        self.assertEqual(run_check("cmd:false", sleep=slept.append)[1:], ("exit 1", False))
        self.assertEqual(run_check("cmd:true", retries=2, sleep=slept.append)[1:], ("exit 0", True))
        self.assertEqual(slept, [])

    def test_a_check_that_passes_on_a_retry_passes_and_says_so(self):
        slept = []
        name, result, ok = run_check(f"http://127.0.0.1:{self.port}/flaky", retries=2, retry_s=5, sleep=slept.append)
        self.assertTrue(ok)
        self.assertEqual(slept, [5])
        self.assertEqual(result, "HTTP 200 (attempt 2 of 2; earlier: HTTP 503)")

    def test_driver_check_reads_the_retry_rules_with_defaults(self):
        cfg = config()
        cfg.machine("rack2").checks = [f"http://127.0.0.1:{self.port}/flaky", f"http://127.0.0.1:{self.port}/down"]
        for k in ("check_retries", "check_retry_s"):
            if hasattr(cfg.rules, k):
                delattr(cfg.rules, k)
        out = RealDriver("rack-laptop", cfg).check("rack2")
        self.assertFalse(out["pass"])  # /down never recovers
        self.assertEqual(self.slept, [30.0, 30.0])  # defaults: 2 retry rounds 30 s apart (/flaky passed in the first)
        self.assertEqual(out["evidence"][f"http://127.0.0.1:{self.port}/flaky"],
                         "HTTP 200 (attempt 2 of 2; earlier: HTTP 503)")
        self.assertEqual(out["evidence"][f"http://127.0.0.1:{self.port}/down"],
                         "HTTP 503 (attempt 3 of 3; earlier: HTTP 503, HTTP 503)")
        self.assertIs(out["evidence"]["reachable"], True)
        self.slept.clear()
        cfg.rules.check_retries, cfg.rules.check_retry_s = 1, 7
        _OK.flaky[0] = 0
        out = RealDriver("rack-laptop", cfg).check("rack2")
        self.assertEqual(self.slept, [7])  # one retry round for both failing checks
        self.assertEqual(out["evidence"][f"http://127.0.0.1:{self.port}/down"], "HTTP 503 (attempt 2 of 2; earlier: HTTP 503)")
        self.slept.clear()
        cfg.rules.check_retries = 0
        self.assertEqual(RealDriver("rack-laptop", cfg).check("rack2")["evidence"][f"http://127.0.0.1:{self.port}/down"],
                         "HTTP 503")
        self.assertEqual(self.slept, [])

    def test_a_retried_check_counts_as_answered_if_any_attempt_answered(self):
        self.assertTrue(drivers._answered("failed: timeout (attempt 3 of 3; earlier: failed: ConnectionRefusedError, "
                                          "failed: timeout)"))
        self.assertTrue(drivers._answered("HTTP 200 (attempt 2 of 2; earlier: failed: timeout)"))
        self.assertFalse(drivers._answered("failed: timeout (attempt 2 of 2; earlier: failed: gaierror)"))
        self.assertFalse(drivers._answered("failed: timeout"))
        self.assertTrue(drivers._answered("HTTP 503"))



class CheckRounds(unittest.TestCase):
    """m7, T6 vs check_within_s: RealDriver.check retries in rounds (every check once, then only the failing ones,
    check_retry_s apart) and the whole request stays within CHECK_TIME_SHARE of check_within_s. No real sleeps:
    the clock, the pause and the attempts are injected."""

    def setUp(self):
        self.now = [0.0]
        self.slept = []
        self.calls = []  # (spec, net timeout, cmd timeout, time started)
        self.cost = {}  # spec -> seconds an attempt takes (fails, unless in self.passes_from)
        self.passes_from = {}  # spec -> the attempt number (1-based) from which it passes
        test = self

        def sleep(drv, s):
            test.slept.append(s)
            test.now[0] += s

        def once(spec, timeout, cmd_timeout=drivers.CHECK_CMD_TIMEOUT_S):
            n = sum(1 for c in test.calls if c[0] == spec) + 1
            test.calls.append((spec, timeout, cmd_timeout, test.now[0]))
            limit = cmd_timeout if spec.startswith("cmd:") else timeout
            passed = n >= test.passes_from.get(spec, 10 ** 6)
            test.now[0] += min(test.cost.get(spec, 0.5), limit)
            return drivers._check_name(spec), ("ok" if passed else f"failed: try {n}"), passed

        for target, value in ((RealDriver, "_sleep"), (RealDriver, "_clock"), (drivers, "_check_once")):
            new = {"_sleep": sleep, "_clock": lambda drv: test.now[0], "_check_once": once}[value]
            p = mock.patch.object(target, value, new)
            p.start()
            self.addCleanup(p.stop)
        self.cfg = config()

    def check(self, checks, **rules):
        self.cfg.machine("rack2").checks = checks
        for k, v in rules.items():
            setattr(self.cfg.rules, k, v)
        return RealDriver("rack-laptop", self.cfg).check("rack2")

    def test_every_check_runs_once_then_only_the_failing_ones(self):
        a, b, c = "tcp:a:1", "tcp:b:1", "cmd:c"
        self.passes_from = {a: 1, b: 2}  # c never passes
        out = self.check([a, b, c], check_retries=2, check_retry_s=30)
        self.assertEqual([x[0] for x in self.calls], [a, b, c, b, c, c])
        self.assertEqual(self.slept, [30, 30])  # one pause per round, not per check
        self.assertFalse(out["pass"])
        self.assertEqual(out["evidence"]["tcp:a:1"], "ok")
        self.assertEqual(out["evidence"]["tcp:b:1"], "ok (attempt 2 of 2; earlier: failed: try 1)")
        self.assertEqual(out["evidence"]["c"], "failed: try 3 (attempt 3 of 3; earlier: failed: try 1, failed: try 2)")
        self.assertNotIn("time_limit", out["evidence"])
        self.passes_from[c] = 2
        self.calls.clear()
        self.slept.clear()
        self.assertTrue(self.check([a, b, c])["pass"])
        self.assertEqual(self.slept, [30])

    def test_the_rounds_stay_within_the_share_of_check_within_s(self):
        # Many slow failing cmd checks: before, each took up to 3 x 300 s plus 2 x 30 s, one after another, far
        # past check_within_s (900 s). Now the request ends by half of it, and says why the retries stopped.
        checks = [f"cmd:slow{i}" for i in range(4)]
        self.cost = {x: 300.0 for x in checks}
        out = self.check(checks, check_within_s=900, check_retries=5, check_retry_s=300)
        budget = 900 * drivers.CHECK_TIME_SHARE
        self.assertLess(budget, 900)
        self.assertLessEqual(self.now[0], budget)
        self.assertFalse(out["pass"])
        self.assertIn("retries stopped", out["evidence"]["time_limit"])
        # every attempt's timeout was cut to the time left; the first two ran whole, the third got what was left
        self.assertEqual([c[2] for c in self.calls], [300.0, 150.0])
        self.assertEqual(out["evidence"]["slow2"], "not run: the checks used up their 450 s")
        self.assertEqual(out["evidence"]["slow3"], "not run: the checks used up their 450 s")
        self.assertEqual(self.slept, [])  # no time left for a pause and an attempt

    def test_a_pause_that_would_not_leave_time_for_an_attempt_is_not_taken(self):
        out = self.check(["tcp:x:1"], check_within_s=100, check_retries=2, check_retry_s=30)
        # 50 s in all: the first attempt (0.5 s), one pause (30 s), the second attempt; a second pause would end
        # past 50 s less the minimum attempt, so the retries stop there
        self.assertEqual(self.slept, [30])
        self.assertEqual(len(self.calls), 2)
        self.assertLessEqual(self.now[0], 50)
        self.assertIn("time_limit", out["evidence"])
        self.assertEqual(out["evidence"]["reachable"], False)

    def test_default_rules_fit_the_default_deadline(self):
        # The defaults (2 retries 30 s apart, 10 s network timeouts) never hit the limit for a few failing checks.
        self.cost = {f"tcp:h{i}:1": 10.0 for i in range(5)}
        from relay.config import Rules
        out = self.check(list(self.cost), check_within_s=Rules().check_within_s)
        self.assertEqual(self.slept, [30.0, 30.0])
        self.assertEqual(len(self.calls), 15)
        self.assertNotIn("time_limit", out["evidence"])
        self.assertLessEqual(self.now[0], self.cfg.rules.check_within_s * drivers.CHECK_TIME_SHARE)

    def test_run_check_alone_keeps_its_retries(self):
        self.passes_from = {"tcp:z:1": 3}
        slept = []
        self.assertEqual(run_check("tcp:z:1", retries=2, retry_s=4, sleep=slept.append),
                         ("tcp:z:1", "ok (attempt 3 of 3; earlier: failed: try 1, failed: try 2)", True))
        self.assertEqual(slept, [4, 4])


SU_TWO = ("Software Update Tool\n\nFinding available software\nSoftware Update found the following new or updated "
          "software:\n* Label: Command Line Tools for Xcode 27.3-27.3\n\tTitle: Command Line Tools for Xcode 27.3, "
          "Version: 27.3, Size: 525423KiB, Recommended: YES, \n* Label: macOS 27.3-26C62\n\tTitle: macOS 27.3, "
          "Version: 27.3, Size: 6294149KiB, Recommended: YES, Action: restart, \n")
SU_FOUR = SU_TWO + ("* Label: Safari 27.3-1\n\tTitle: Safari, Version: 27.3, Size: 1KiB, Recommended: YES, \n"
                    "* Label: XProtect-1\n\tTitle: XProtect, Version: 1, Size: 1KiB, Recommended: YES, \n")
SU_NONE = "Software Update Tool\n\nFinding available software\nNo new software available.\n"


class Stubbed(unittest.TestCase):
    """The driver with every outside command scripted: rules map an argv substring to (rc, stdout, stderr)."""

    def setUp(self):
        self.calls = []
        self.rules = []  # (substring of the joined argv, answer or list of answers)
        self.boot = 1000.0
        self.tools = set()  # names shutil.which finds
        for p in (mock.patch.object(drivers, "_run", self.fake_run),
                  mock.patch.object(drivers, "boot_time", lambda: self.boot),
                  mock.patch.object(drivers.shutil, "which", self.which)):
            p.start()
            self.addCleanup(p.stop)

    def which(self, name):
        return "/usr/bin/" + name if name in self.tools else None

    def fake_run(self, argv, timeout=120.0):
        self.calls.append(list(argv))
        line = " ".join(argv)
        for sub, ans in self.rules:
            if sub in line:
                if isinstance(ans, list):
                    ans = ans.pop(0) if len(ans) > 1 else ans[0]
                return subprocess.CompletedProcess(argv, *ans)
        return subprocess.CompletedProcess(argv, 1, "", "")

    def ran(self, tool):
        return len([c for c in self.calls if c[0] == tool])

    def driver(self, machine="ms1", manager="macos", dry_run=False, cfg=None, **kw):
        d = RealDriver(machine, cfg or config(), dry_run=dry_run, **kw)
        d.manager = manager
        return d


class MacStatus(Stubbed):
    """After the person's restart a new driver lists before it reports pending (REVIEW item 1)."""

    def test_a_new_driver_lists_before_it_reports_pending(self):
        self.rules = [("softwareupdate", (0, SU_TWO, ""))]
        d = self.driver()
        st = d.status()
        self.assertEqual((st["pending"], st["reboot_required"], st["update_needs_restart"], st["person_step"]),
                         (2, False, True, True))
        self.assertEqual((st["booted_at"], st["system_pending"]), (1000.0, 2))
        self.assertEqual(st["pending_names"], ["Command Line Tools for Xcode 27.3-27.3", "macOS 27.3-26C62"])
        self.assertNotIn("listed_at", st)  # it would wake waiting agents
        self.assertEqual(self.ran("softwareupdate"), 1)
        d.status()
        self.assertEqual(self.ran("softwareupdate"), 1)
        out = d.list_updates()  # the model's first list_updates reuses the status listing
        self.assertEqual((out["count"], out["reused"], self.ran("softwareupdate")), (2, True, 1))
        self.assertEqual(d.last_list["count"], 2)
        self.assertNotIn("reused", d.last_list)

    def test_a_failed_listing_is_not_zero(self):
        self.rules = [("softwareupdate", [(0, SU_FOUR, ""), (1, "", "")])]
        d = self.driver()
        self.assertEqual(d.status()["pending"], 4)
        d.invalidate()
        st = d.status()
        self.assertEqual((st["pending"], st["list_error"], st["system_pending"]), (4, "softwareupdate -l exited 1", 4))
        self.assertEqual(d.last_list["list_error"], "softwareupdate -l exited 1")

    def test_a_failed_listing_after_the_install_keeps_the_last_good_system_pending(self):
        # driver#0: the person installed, the machine restarted, and softwareupdate -l then fails. The listing must
        # not say system_pending 0 (the report would count the machine as updated).
        self.rules = [("softwareupdate", [(0, SU_FOUR, ""), (1, "", "")])]
        d = self.driver()
        self.assertEqual(d.list_updates()["system_pending"], 4)
        d.invalidate()
        out = d.list_updates()
        self.assertEqual((out["list_error"], out["system_pending"]), ("softwareupdate -l exited 1", 4))
        self.assertEqual(d.status()["system_pending"], 4)

    def test_a_failed_listing_with_no_good_one_has_no_system_pending(self):
        self.rules = [("softwareupdate", (1, "", ""))]
        self.assertIsNone(drivers.list_updates_native("macos")["system_pending"])
        d = self.driver()
        out = d.list_updates()
        self.assertEqual((out["list_error"], out["system_pending"]), ("softwareupdate -l exited 1", None))
        self.assertIsNone(d.status()["system_pending"])  # unknown, never 0

    def test_a_failed_first_listing_says_so(self):
        self.rules = [("softwareupdate", (124, "", "timed out after 300 s"))]
        st = self.driver().status()
        self.assertEqual((st["pending"], st["list_error"]), (0, "softwareupdate -l timed out"))

    def test_no_new_software_is_not_an_error(self):
        self.rules = [("softwareupdate", (1, "", SU_NONE))]
        out = self.driver().list_updates()
        self.assertEqual((out["count"], out["system_pending"], out["restart_expected"]), (0, 0, False))
        self.assertNotIn("list_error", out)

    def test_a_new_boot_lists_again(self):
        self.rules = [("softwareupdate", (0, SU_TWO, ""))]
        d = self.driver()
        d.status()
        self.boot = 2000.0
        self.assertEqual(d.status()["booted_at"], 2000.0)
        self.assertEqual(self.ran("softwareupdate"), 2)

    def test_invalidate_lists_again(self):
        self.rules = [("softwareupdate", [(0, SU_FOUR, ""), (0, SU_TWO, "")])]
        d = self.driver()
        self.assertEqual(d.status()["pending"], 4)
        d.invalidate()
        self.assertEqual(d.status()["pending"], 2)
        self.assertEqual(self.ran("softwareupdate"), 2)

    def test_brew_counts_in_pending_but_not_in_system_pending(self):
        self.tools = {"brew"}
        self.rules = [("softwareupdate", (0, SU_TWO, "")),
                      ("brew outdated", (0, json.dumps({"formulae": [{"name": "jq", "current_version": "1.8"}]}), ""))]
        st = self.driver().status()
        self.assertEqual((st["pending"], st["system_pending"]), (3, 2))

    def test_a_brew_listing_without_json_is_a_brew_error(self):
        self.tools = {"brew"}
        self.rules = [("softwareupdate", (0, SU_TWO, "")), ("brew outdated", (1, "", "Error: no network"))]
        out = self.driver().list_updates()
        self.assertEqual((out["count"], out["brew_error"]), (2, "brew outdated exited 1"))
        self.assertNotIn("list_error", out)

    def test_dnf_error_exit_is_a_list_error(self):
        self.rules = [("check-upgrade", (1, "", "Error: Failed to download metadata"))]
        out = drivers.list_updates_native("dnf")
        self.assertEqual((out["count"], out["list_error"]), (0, "dnf check-upgrade exited 1"))
        self.rules = [("check-upgrade", (100, "glibc.x86_64  2.44-3.fc45  updates\n", ""))]
        self.assertNotIn("list_error", drivers.list_updates_native("dnf"))

    def test_apt_error_exit_is_a_list_error(self):
        self.rules = [("apt-get", (100, "", "E: Could not open lock file"))]
        self.assertEqual(drivers.list_updates_native("apt")["list_error"], "apt-get -s exited 100")


class Guests(Stubbed):
    """The unprivileged guest probe, in relay-priv's running_guests strings (REVIEW item 2)."""

    def test_incus_lists_running_instances(self):
        self.tools = {"incus"}
        self.rules = [("incus list", (0, "c1,RUNNING\nc2,STOPPED\n", ""))]
        self.assertEqual(drivers.probe_guests("dnf"), {"guests": ["incus:c1"], "guests_unknown": []})

    def test_a_refused_incus_list_counts_from_processes(self):
        self.tools = {"incus"}
        self.rules = [("incus list", (1, "", "Error: not authorized")),
                      ("lxc monitor", (0, "123 [lxc monitor] /var/lib/incus/containers web\n", "")),
                      ("qemu-system-", (0, "2\n", ""))]
        out = drivers.probe_guests("apt")
        self.assertEqual(out["guests"], ["incus:web", "incus VMs (process count): 2"])
        self.assertTrue(out["guests_unknown"])

    def test_podman_counts_only_numbers(self):
        self.rules = [("conmon", (0, "3\n", ""))]
        self.assertEqual(drivers.probe_guests("dnf")["guests"], ["podman containers: 3"])
        self.rules = [("conmon", (0, "{}\n", ""))]
        out = drivers.probe_guests("dnf")
        self.assertEqual(out["guests"], [])
        self.assertTrue(out["guests_unknown"])
        self.rules = [("conmon", (1, "0\n", ""))]
        self.assertEqual(drivers.probe_guests("dnf"), {"guests": [], "guests_unknown": []})

    def test_a_refused_docker_ps_counts_from_processes(self):
        self.tools = {"docker"}
        self.rules = [("docker ps", (1, "", "permission denied")), ("containerd-shim", (0, "4\n", ""))]
        out = drivers.probe_guests("apt")
        self.assertEqual(out["guests"], ["docker containers (process count): 4"])
        self.assertTrue(out["guests_unknown"])

    def test_macos_runs_nothing(self):
        self.tools = {"incus", "docker"}
        self.assertEqual(drivers.probe_guests("macos"), {"guests": [], "guests_unknown": []})
        self.assertEqual(self.calls, [])

    def test_the_probe_says_what_relay_priv_says(self):
        rp = _load_relay_priv()
        self.tools = {"incus", "docker"}
        self.rules = [("incus list", (0, "c1,RUNNING\nc2,STOPPED\nweb,RUNNING\n", "")), ("conmon", (0, "3\n", "")),
                      ("docker ps", (0, "abc\ndef\n", ""))]

        test = self

        class Host:
            def which(self, name):
                return test.which(name)

            def run(self, argv, timeout=600, stdout_path=""):
                p = test.fake_run(argv, timeout)
                return rp.Result(p.returncode, p.stdout, p.stderr)

        theirs = rp.running_guests(Host())
        self.assertEqual(theirs, ["incus:c1", "incus:web", "podman containers: 3", "docker containers: 2"])
        self.assertEqual(drivers.probe_guests("dnf")["guests"], theirs)

    def test_status_and_list_carry_the_guests_and_the_probe_is_cached(self):
        self.rules = [("conmon", (0, "3\n", "")), ("check-upgrade", (100, "glibc.x86_64  2.44-3.fc45  updates\n", ""))]
        d = self.driver("rack-laptop", "dnf", dry_run=True)
        self.assertEqual(d.list_updates()["guests"], ["podman containers: 3"])
        self.assertEqual(d.status()["guests"], ["podman containers: 3"])
        self.assertEqual(self.ran("pgrep"), 1)  # one probe within GUESTS_CACHE_S
        self.assertEqual(self.driver("ms1", "macos", dry_run=True).last_list, {})

    def test_relay_privs_list_counts_even_when_the_probe_answers_empty(self):
        # driver#2: incus list exits 0 with an empty list (an account that sees only its own project), while
        # relay-priv's root list has the guests. Status must carry relay-priv's guests.
        self.tools = {"incus"}
        self.rules = [("incus list", (0, "", ""))]
        d = self.driver("rack1", "apt", dry_run=False)
        self.assertEqual(drivers.probe_guests("apt"), {"guests": [], "guests_unknown": []})
        answers = {"list": {"ok": True, "count": 3, "packages": [], "manager": "apt", "running_guests": ["incus:db", "incus:web"]},
                   "status": {"ok": True, "pending": 3, "txn": {"state": "none"}}}
        d._priv = lambda sub, timeout: dict(answers[sub])
        with mock.patch.object(drivers.os.path, "exists", lambda path: True):
            d.list_updates()
        st = d.status()
        self.assertEqual(st["guests"], ["incus:db", "incus:web"])
        self.assertEqual(st["guests_source"], "relay-priv list")
        self.assertNotIn("guests_unknown", st)
        answers["list"]["running_guests"] = []  # the person stopped the guests: a newer relay-priv list says so
        with mock.patch.object(drivers.os.path, "exists", lambda path: True):
            d.list_updates()
        self.assertEqual(d.status()["guests"], [])

    def test_a_real_guests_refusal_reads_the_after_approval_text(self):
        # T1 (round3#0): relay-priv's guests_running detail offers "stop them"; the agent reads the shared text,
        # with the only command that still allows the reboot after the approval.
        d = self.driver("rack1", "apt", dry_run=False)
        d._priv = lambda sub, timeout: {"ok": False, "error": "guests_running", "guests": ["incus:db", "incus:web"],
                                        "detail": "containers or VMs are running here: ask the person (help) to stop "
                                                  "them, or to allow this reboot (as root: touch /x)"}
        out = d.reboot()
        self.assertEqual(out["detail"], "Reboot blocked by running guests on rack1 (incus:db, incus:web). Allow it "
                         "with: relay answer HELP_ID --allow-reboot (approve is no longer possible). Either stop the "
                         "guests before its slot (then no file is needed), or keep them running and, as root on rack1, "
                         "run touch /var/lib/relay-priv/allow-reboot before its slot. Remove it after the day if it "
                         "was not used: sudo rm -f /var/lib/relay-priv/allow-reboot.")
        self.assertNotIn("stop them", out["detail"])
        self.assertIn("stop them", out["priv_detail"])  # relay-priv's own words stay in the record
        self.assertEqual((out["ok"], out["error"]), (False, "guests_running"))

    def test_a_person_answer_keeps_relay_privs_guest_list(self):
        # driver_report#0: the person answered the machine's help without --allow-reboot ("later"), and the agent
        # called invalidate(). relay-priv's root list of this boot must still count: a real Linux status never
        # lists again, so the probe alone (empty, without saying so) would let the guests gate pass.
        from relay.rules import guests_block_reboot
        self.tools = {"incus"}
        self.rules = [("incus list", (0, "", ""))]
        d = self.driver("rack1", "apt", dry_run=False)
        answers = {"list": {"ok": True, "count": 3, "packages": [], "manager": "apt", "running_guests": ["incus:db", "incus:web"]},
                   "status": {"ok": True, "pending": 3, "txn": {"state": "none"}}}
        d._priv = lambda sub, timeout: dict(answers[sub])
        with mock.patch.object(drivers.os.path, "exists", lambda path: True):
            d.list_updates()
        d.invalidate()
        st = d.status()
        self.assertEqual((st["guests"], st.get("guests_source")), (["incus:db", "incus:web"], "relay-priv list"))
        self.assertTrue(guests_block_reboot({**st, "manager": "apt"}, allowed=False))
        self.assertEqual(d.last_list, {})  # the pending listing itself is dropped
        self.boot = 2000.0  # a new boot: that list is from before it
        self.assertEqual(d.status()["guests"], [])

    def test_a_slow_probe_is_cached_from_its_end(self):
        # driver#4: a probe that takes 70 s was stamped with its start time, so it ran again on every status.
        clock = [5000.0]
        probes = []

        def slow_probe(manager):
            probes.append(manager)
            clock[0] += 70.0
            return {"guests": [], "guests_unknown": []}

        with mock.patch.object(drivers, "probe_guests", slow_probe), \
                mock.patch.object(drivers.time, "time", lambda: clock[0]):
            d = self.driver("rack2", "dnf", dry_run=True)
            for _ in range(3):
                d._guests()
                clock[0] += 1.0
        self.assertEqual(len(probes), 1)

    def test_the_probe_stops_at_its_budget(self):
        # driver#4: every command hangs until its timeout; the slow listings stop at their budget, the process
        # counts each get their own GUESTS_COUNT_TIMEOUT_S (driver_report#1).
        self.tools = {"incus", "docker"}
        clock = [100.0]
        given = []

        def hanging(argv, timeout=120.0):
            given.append(timeout)
            clock[0] += timeout
            self.calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 124, "", f"timed out after {int(timeout)} s")

        with mock.patch.object(drivers, "_run", hanging), mock.patch.object(drivers.time, "monotonic", lambda: clock[0]):
            out = drivers.probe_guests("apt", budget=20)
        c = drivers.GUESTS_COUNT_TIMEOUT_S
        # incus list (15), its two process counts, conmon, docker ps (the 5 s left), the containerd-shim count
        self.assertEqual(given, [15, c, c, c, 5, c])
        self.assertEqual(clock[0] - 100.0, 20 + 4 * c)  # the listings' budget, plus the counts' own timeouts
        self.assertEqual(out["guests"], [])
        self.assertIn("incus list timed out; not counted: the process count gave no answer", out["guests_unknown"])
        self.assertIn("docker ps timed out; not counted: pgrep -c -f containerd-shim gave no count", out["guests_unknown"])
        clock[0], given[:] = 100.0, []
        with mock.patch.object(drivers, "_run", hanging), mock.patch.object(drivers.time, "monotonic", lambda: clock[0]):
            out = drivers.probe_guests("apt", budget=15)
        self.assertEqual(given, [15, c, c, c, c])  # docker ps is not run, its process count still is
        self.assertIn("docker ps not run (the guest probe's 15 s were used); not counted: pgrep -c -f containerd-shim "
                      "gave no count", out["guests_unknown"])
        self.assertTrue(any("listings stopped after 15 s" in u and "docker ps" in u for u in out["guests_unknown"]))

    def test_wedged_daemons_cannot_hide_containers_from_the_process_counts(self):
        # driver_report#1: incus list and docker ps both hang and use up the budget; the containerd-shim count
        # (quick) must still run, so the 4 docker containers block the gate.
        self.tools = {"incus", "docker"}
        clock = [100.0]

        def run(argv, timeout=120.0):
            self.calls.append(list(argv))
            line = " ".join(argv)
            if line.startswith(("incus list", "docker ps")):
                clock[0] += timeout
                return subprocess.CompletedProcess(argv, 124, "", f"timed out after {int(timeout)} s")
            clock[0] += 0.05
            return subprocess.CompletedProcess(argv, 0, "4\n", "") if "containerd-shim" in line \
                else subprocess.CompletedProcess(argv, 1, "0\n" if "-c" in argv else "", "")

        with mock.patch.object(drivers, "_run", run), mock.patch.object(drivers.time, "monotonic", lambda: clock[0]):
            out = drivers.probe_guests("apt")
        self.assertEqual(out["guests"], ["docker containers (process count): 4"])
        self.assertIn("docker ps timed out; counted from processes", out["guests_unknown"])
        self.assertIn("incus list timed out; counted from processes", out["guests_unknown"])
        from relay.rules import guests_block_reboot
        self.assertTrue(guests_block_reboot({**out, "manager": "apt", "pending": 12}, allowed=False))

    def test_relay_privs_list_fills_what_the_probe_cannot_see(self):
        self.tools = {"incus"}
        self.rules = [("incus list", (1, "", "Error: not authorized"))]
        d = self.driver("rack1", "apt", dry_run=False)
        d._priv = lambda sub, timeout: {"ok": True, "pending": 0, "txn": {"state": "none"}}
        d._store_list({"count": 0, "running_guests": ["incus:db"], "boot": self.boot})
        st = d.status()
        self.assertEqual((st["guests"], st["guests_source"]), (["incus:db"], "relay-priv list"))
        self.assertTrue(st["guests_unknown"])


def _load_relay_priv():
    import importlib.machinery
    import importlib.util
    loader = importlib.machinery.SourceFileLoader("relay_priv_for_drivers", os.path.join(ROOT, "tools", "relay-priv"))
    spec = importlib.util.spec_from_loader("relay_priv_for_drivers", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class DryRun(Stubbed):
    """A dry run answers as relay-priv would (REVIEW items 12 and 7), and never calls sudo or relay-priv."""

    def setUp(self):
        super().setUp()
        p = mock.patch.object(drivers, "probe_guests", lambda manager: {"guests": [], "guests_unknown": []})
        p.start()
        self.addCleanup(p.stop)

    def listed(self, d, count, reboot=False):
        d._store_list({"count": count, "reboot_required": reboot, "boot": self.boot, "listed_at": time.time()})
        return d

    def test_dry_run_changes_nothing_but_moves_through_the_slot(self):
        d = self.listed(self.driver("ms1", "macos", dry_run=True), 3)
        self.assertEqual(d.status()["pending"], 3)
        out = d.apply_updates()
        self.assertEqual((out["ok"], out["dry_run"], out["applied"], out["would_apply"]), (True, True, 0, 3))
        st = d.status()
        self.assertEqual((st["pending"], st["changed"], st["change"], st["would_apply"]), (3, True, "applied", 3))
        self.assertFalse(st["reboot_required"])  # macOS: the listing asked for no restart
        self.assertEqual(d.reboot()["error"], "no_reboot_needed")
        self.assertTrue(d.rollback()["would_roll_back"])
        self.assertEqual(self.calls, [])

    def test_dry_apply_mirrors_relay_priv_on_linux(self):
        d = self.listed(self.driver("rack2", "dnf", dry_run=True), 495)
        out = d.apply_updates()
        self.assertEqual((out["ok"], out["applied"], out["would_apply"], out["reboot_required"]), (True, 0, 495, True))
        self.assertNotIn("would_restart", out)
        st = d.status()
        self.assertEqual((st["pending"], st["would_apply"], st["changed"], st["change"], st["reboot_required"]),
                         (495, 495, True, "applied", True))
        again = d.apply_updates()
        self.assertEqual((again["ok"], again["error"], again["txn"]), (False, "transaction_open", {"state": "applied"}))
        self.assertIn("reboot if required and post back", again["detail"])
        out = d.reboot()
        self.assertEqual((out["ok"], out["would_reboot"]), (True, True))
        self.assertNotIn("wait_down_s", out)  # nothing goes down: the agent keeps running
        self.assertFalse(d.status()["reboot_required"])
        self.assertEqual(d.reboot()["error"], "no_reboot_needed")
        out = d.rollback()
        self.assertEqual((out["ok"], out["restored"], out["reboot_required"]), (True, 0, True))
        st = d.status()
        self.assertEqual((st["change"], st["changed"], st["reboot_required"]), ("rolled_back", False, True))
        self.assertNotIn("would_apply", st)
        fresh = self.listed(self.driver("rack2", "dnf", dry_run=True), 495)
        self.assertEqual(fresh.rollback()["error"], "nothing_to_roll_back")
        self.assertEqual(self.calls, [])

    def test_the_systems_own_reboot_flag_asks_for_a_reboot_on_linux(self):
        d = self.listed(self.driver("rack-laptop", "dnf", dry_run=True), 3, reboot=True)
        self.assertTrue(d.status()["reboot_required"])
        self.assertTrue(d.reboot()["ok"])
        self.assertFalse(d.status()["reboot_required"])

    def test_a_dry_reboot_with_guests_says_relay_priv_would_refuse(self):
        d = self.listed(self.driver("rack-laptop", "dnf", dry_run=True), 3)
        d._cache["guests"] = (time.time(), {"guests": ["podman containers: 3"], "guests_unknown": []})
        d.apply_updates()
        out = d.reboot()
        self.assertEqual(out["running_guests"], ["podman containers: 3"])
        # R-dry-allow: a dry run never tells anyone to create the allow-reboot file. T1 (round3#0, safety#2): nor to
        # stop a guest (only an allowance lifts a guests block); it names both ways to allow the reboot.
        self.assertIn("dry run: allow it with relay approve N --allow-reboot rack-laptop (before approval) or relay "
                      "answer HELP_ID --allow-reboot (after approval). Do not stop any guest and do not create the "
                      "allow-reboot file in a dry run.", out["note"])
        self.assertNotIn("touch", out["note"])
        self.assertNotIn("stop them", out["note"])
        self.assertNotIn("or approve --allow-reboot", out["note"])

    def test_dry_macos_keeps_the_survey_value(self):
        d = self.listed(self.driver("rack2", "macos", dry_run=True), 2, reboot=True)
        self.assertEqual(d.apply_updates()["reboot_required"], True)
        st = d.status()
        self.assertEqual((st["reboot_required"], st["update_needs_restart"]), (True, False))
        self.assertTrue(d.reboot()["ok"])
        d = self.listed(self.driver("rack2", "macos", dry_run=True), 2, reboot=False)
        self.assertEqual(d.apply_updates()["reboot_required"], False)
        from relay.config import loads
        from relay.simrun import DEFAULT_CONFIG
        d = self.listed(self.driver("ms1", "macos", dry_run=True, cfg=loads(DEFAULT_CONFIG)), 2, reboot=True)
        out = d.apply_updates()  # restart_with_apply: the would-be restart is part of the apply
        self.assertEqual((out["would_restart"], out["reboot_required"]), (True, False))
        self.assertFalse(d.status()["reboot_required"])

    def test_nothing_to_apply(self):
        d = self.listed(self.driver("rack2", "dnf", dry_run=True), 0)
        out = d.apply_updates()
        self.assertEqual((out["ok"], out["nothing_to_apply"], out["applied"]), (True, True, 0))
        self.assertNotIn("would_apply", out)
        self.assertEqual((d.status()["change"], d.status()["changed"]), ("none", False))

    def test_a_missing_list_is_unknown_not_nothing(self):
        d = self.driver("rack2", "dnf", dry_run=True)
        out = d.apply_updates()
        self.assertEqual((out["ok"], out["would_apply"]), (True, None))
        self.assertEqual(d.apply_updates()["error"], "transaction_open")

    def test_restore_rebuilds_dry_state(self):
        recs = [{"action": "list_updates", "ok": True, "seen": 9, "result": {"count": 495}},
                {"action": "apply_updates", "ok": True, "seen": 3,  # an earlier span
                 "result": {"ok": True, "dry_run": True, "applied": 0, "would_apply": 7, "reboot_required": True}},
                {"action": "apply_updates", "ok": True, "seen": 12,
                 "result": {"ok": True, "dry_run": True, "applied": 0, "would_apply": 495, "reboot_required": True}},
                {"action": "reboot", "ok": True, "result": {"ok": True, "dry_run": True, "would_reboot": True}},  # no seen
                {"action": "reboot", "ok": True, "seen": 14, "result": {"ok": True, "would_reboot": True}},  # not dry
                ]
        d = self.listed(self.driver("rack2", "dnf", dry_run=True), 495)
        d._dry_state["rebooted"] = True  # left over from the agent object before: reset first
        d.restore(recs, 10)
        st = d.status()
        self.assertEqual((st["changed"], st["would_apply"], st["reboot_required"]), (True, 495, True))
        recs.append({"action": "reboot", "ok": True, "seen": 15,
                     "result": {"ok": True, "dry_run": True, "would_reboot": True}})
        d.restore(recs, 10)
        st = d.status()
        self.assertEqual((st["changed"], st["reboot_required"]), (True, False))
        self.assertEqual(d.apply_updates()["error"], "transaction_open")
        recs.append({"action": "rollback", "ok": True, "seen": 16,
                     "result": {"ok": True, "dry_run": True, "would_roll_back": True, "reboot_required": True}})
        d.restore(recs, 10)
        self.assertEqual((d.status()["change"], d.status()["reboot_required"]), ("rolled_back", True))
        d.restore(recs, 20)  # a later going_down: the run's change stays rolled back, no reboot of this span yet
        self.assertEqual((d.status()["change"], d.status()["reboot_required"]), ("rolled_back", False))
        d.restore(recs, None)
        self.assertEqual((d.status()["change"], d.status()["reboot_required"]), ("rolled_back", False))
        d.restore([], 10)
        self.assertEqual(d.status()["change"], "none")
        real = self.driver("rack2", "dnf", dry_run=False)
        real.restore(recs, 10)
        self.assertEqual(real._dry_state["txn"], "none")

    def test_restore_in_a_rollback_span_keeps_the_apply(self):
        # driver#3: going_down 10, apply (seen 12), reboot (seen 13), the check fails, the agent posts rollback
        # (message 30: the hub's down_msg) and restarts before it runs the rollback.
        recs = [{"action": "apply_updates", "ok": True, "seen": 12,
                 "result": {"ok": True, "dry_run": True, "applied": 0, "would_apply": 495, "reboot_required": True}},
                {"action": "reboot", "ok": True, "seen": 13, "result": {"ok": True, "dry_run": True, "would_reboot": True}}]
        d = self.listed(self.driver("rack2", "dnf", dry_run=True), 495)
        d.restore(recs, 30)
        st = d.status()
        self.assertEqual((st["change"], st["changed"], st["reboot_required"]), ("applied", True, False))
        self.assertEqual(st["would_apply"], 495)
        out = d.rollback()
        self.assertEqual((out["ok"], out["would_roll_back"], out["reboot_required"]), (True, True, True))
        recs.append({"action": "rollback", "ok": True, "seen": 31, "result": out})
        d.restore(recs, 30)  # restarted again after the rollback: it needs its reboot
        st = d.status()
        self.assertEqual((st["change"], st["reboot_required"]), ("rolled_back", True))

    def test_a_dry_run_never_calls_sudo_or_relay_priv(self):
        allowed = {"apt-get": "-s", "dnf": None, "dnf5": None, "needs-restarting": None, "softwareupdate": "-l",
                   "brew": "outdated", "incus": "list", "pgrep": None, "docker": "ps", "sysctl": None}
        self.tools = {"apt-get", "dnf", "dnf5", "needs-restarting", "brew", "incus", "docker", "sudo"}
        fd, fake_priv = tempfile.mkstemp()
        os.close(fd)
        self.addCleanup(os.unlink, fake_priv)
        real_boot = dict(drivers._BOOT)
        drivers._BOOT.clear()
        self.addCleanup(lambda: (drivers._BOOT.clear(), drivers._BOOT.update(real_boot)))
        for p in (mock.patch.object(drivers, "probe_guests", _real_probe),  # the real probe, scripted answers
                  mock.patch.object(drivers, "boot_time", _real_boot_time),
                  mock.patch.object(drivers, "PRIV_PATH", fake_priv)):  # installed: still never called
            p.start()
            self.addCleanup(p.stop)
        for variant in ((0, "c1,RUNNING\n", ""), (1, "", "Error: not authorized")):
            self.rules = [("softwareupdate", (0, SU_TWO, "")), ("sysctl", (0, "{ sec = 1000, usec = 0 }\n", "")),
                          ("incus list", variant), ("docker ps", variant), ("conmon", (0, "2\n", "")),
                          ("check-upgrade", (100, "glibc.x86_64  2.44-3.fc45  updates\n", "")),
                          ("apt-get", (0, "Inst sudo [1.0] (1.1 Ubuntu [amd64])\n", ""))]
            for manager in ("apt", "dnf", "macos"):
                for person_step in ((False, True) if manager == "macos" else (False,)):
                    d = self.driver("rack1", manager, dry_run=True, person_step=person_step)
                    d.list_updates()
                    d.status()
                    d.apply_updates()
                    d.status()
                    d.reboot()
                    d.rollback()
                    d.done()
                    d.preflight()
                    d.invalidate()
                    d.status()
                    d.restore([], 1)
        self.assertTrue(self.calls)
        for argv in self.calls:
            self.assertNotIn("sudo", argv)
            self.assertFalse(any(drivers.PRIV_PATH in a or "/usr/local/sbin/relay-priv" in a for a in argv), argv)
            self.assertIn(argv[0], allowed, argv)
            if allowed[argv[0]]:
                self.assertIn(allowed[argv[0]], argv, argv)


_real_probe = drivers.probe_guests
_real_boot_time = drivers.boot_time


class DryPersonStep(Stubbed):
    """`--dry-person-step` on macOS: the dry run rehearses the real day's person step (D5)."""

    def test_the_person_step_runs_nothing_and_changes_nothing(self):
        self.rules = [("softwareupdate", (0, SU_FOUR, ""))]
        d = self.driver("ms1", "macos", dry_run=True, person_step=True)
        self.assertTrue(d.person_step_apply)
        self.calls.clear()
        for out in (d.apply_updates(), d.reboot(), d.rollback()):
            self.assertEqual((out["ok"], out["person_step"], out["dry_run"]), (False, True, True))
            self.assertIn("Dry run: the person is asked", out["error"])
        self.assertEqual(self.calls, [])
        self.assertEqual(d._dry_state, drivers._fresh_dry_state())
        st = d.status()
        self.assertEqual((st["person_step"], st["pending"], st["reboot_required"], st["update_needs_restart"],
                          st["dry_run"], st["changed"]), (True, 4, False, True, True, False))
        self.assertIn("rollback", d.rollback()["error"])

    def test_the_person_step_is_only_for_macos_and_only_when_asked(self):
        self.assertFalse(self.driver("rack2", "dnf", dry_run=True, person_step=True).person_step_apply)
        self.assertFalse(self.driver("ms1", "macos", dry_run=True).person_step_apply)
        self.assertTrue(self.driver("ms1", "macos", dry_run=False).person_step_apply)


class AgentCommand(unittest.TestCase):
    """Five `relay agent` processes (scripted model, dry run) run a whole patch day through a real hub."""

    def test_patch_day_over_http_with_agent_processes(self):
        d = tempfile.mkdtemp()
        cfg_path = os.path.join(d, "relay.toml")
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        with open(cfg_path, "w") as f:
            f.write(f'[hub]\nlisten = "127.0.0.1:{port}"\ndb = "{d}/relay.sqlite3"\ntokens = "{d}/tokens.json"\n'
                    + FIVE.replace("message_budget = 40", "message_budget = 80")
                    # Each machine's outside check: the hub's port stands in for the machine.
                    .replace("\nchecked_by", f'\nchecks = ["tcp:127.0.0.1:{port}"]\nchecked_by'))
        env = dict(os.environ, PYTHONPATH=ROOT)
        py = sys.executable
        subprocess.run([py, "-m", "relay", "--config", cfg_path, "tokens"], check=True, env=env, capture_output=True)
        tokens = json.load(open(os.path.join(d, "tokens.json")))
        for m, t in tokens["agents"].items():
            with open(os.path.join(d, f"{m}.token"), "w") as f:
                f.write(t)
        hub = subprocess.Popen([py, "-m", "relay", "--config", cfg_path, "serve", "--run", "http-day"], env=env,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        agents = []
        try:
            time.sleep(1.0)
            for m in ORDER:
                agents.append(subprocess.Popen(
                    [py, "-m", "relay", "--config", cfg_path, "agent", "--machine", m, "--token-file",
                     os.path.join(d, f"{m}.token"), "--scripted", "clean", "--wait", "0.5"],
                    env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT))
            from relay.client import HubClient

            person = HubClient(f"http://127.0.0.1:{port}", tokens["person"])
            deadline = time.time() + 90
            approved = False
            while time.time() < deadline:
                st = person.state()
                if st["approve_requested"] and not approved:
                    # On a Linux host with containers or VMs running, the guests gate (D2) holds every slot
                    # until the person allows the reboot.
                    person.approve(st["approve_requested"], allow_reboot=ORDER)
                    approved = True
                if all(p == "done" for p in st["phases"].values()):
                    break
                time.sleep(0.3)
            st = person.state()
            self.assertEqual(set(st["phases"].values()), {"done"}, st["phases"])
            for a in agents:
                a.wait(30)
                self.assertEqual(a.returncode, 0)
            self.assertEqual(st["allow_reboot"], ORDER)
            acts = person._request("GET", "/actions")["actions"]
            self.assertTrue(all(r["result"].get("dry_run") for r in acts if r["action"] in ("apply_updates", "reboot")))
            # One apply per slot (R7, D4): exactly one ok apply_updates per machine whose listing had updates
            # (the scripted model applies nothing on a machine with none), and no refused second apply.
            for m in ORDER:
                mine = [r for r in acts if r["agent"] == m]
                lists = [r for r in mine if r["action"] == "list_updates" and r["ok"]]
                applies = [r for r in mine if r["action"] == "apply_updates"]
                self.assertTrue(lists, m)
                want = 1 if (lists[0]["result"].get("count") or 0) > 0 else 0
                self.assertEqual(len([r for r in applies if r["ok"]]), want, (m, applies))
                self.assertEqual([r for r in applies if not r["ok"]], [], m)
        finally:
            for a in agents:
                if a.poll() is None:
                    a.kill()
            hub.terminate()
            hub.wait(10)


if __name__ == "__main__":
    unittest.main()


class DocsMatchTheCode(unittest.TestCase):
    """round3#2, realday#5, realday#2: the docs describe the m6 guests gate and probe, the T1-T6 contracts, and how
    the person brings ms1's hub, model and agent back after its console restart."""

    def doc(self, name):
        with open(os.path.join(ROOT, name), encoding="utf-8") as f:
            return " ".join(f.read().split())

    def test_guests_section_describes_the_m6_gate_and_probe(self):
        design, plan, priv = self.doc("docs/DESIGN.md"), self.doc("docs/PLAN.md"), self.doc("docs/RELAY-PRIV.md")
        for old in ("at most 30 s for the whole probe", "its status count, else its survey count",
                    "the channel refuses `back`"):
            self.assertNotIn(old, design)
        self.assertNotIn("the probe is bounded (30 s)", plan)
        self.assertEqual((drivers.GUESTS_PROBE_BUDGET_S, drivers.GUESTS_COUNT_TIMEOUT_S), (30.0, 5.0))
        self.assertIn("at most 30 s plus 5 s per count", design)
        self.assertIn("blocks when EITHER answer blocks", design)
        self.assertIn("Only an allowance lifts a guests block", design)
        self.assertIn("That root list stays when the person answers", design)
        self.assertIn("the agent's own `back` gate (not the channel", design)
        for text in (design, plan, priv, self.doc("README.md")):
            for offer in ("ask them to stop", "stop them, or", "(or approve --allow-reboot)"):
                self.assertNotIn(offer, text)
        dry = drivers.DRY_ALLOW_REBOOT.format(machine="M")
        for text in (design, plan, priv):
            self.assertIn(dry, text)

    def test_contracts_are_documented(self):
        design = self.doc("docs/DESIGN.md")
        self.assertIn(f"`[rules] check_retries` times (default {drivers.CHECK_RETRIES})", design)
        self.assertIn(f"`check_retry_s` seconds apart (default {int(drivers.CHECK_RETRY_S)})", design)
        self.assertIn("*Mode lock.*", design)
        self.assertIn("*Host check.*", design)
        self.assertIn("`rollback_impossible`", design)
        self.assertIn("`rollback failed`", design)

    def test_ms1_restart_runbook(self):
        for name in ("docs/DESIGN.md", "README.md"):
            text = self.doc(name)
            self.assertIn("ms1 restart during its person step", text)
            self.assertIn("WITHOUT `--new-run`", text)
            self.assertIn("SAME mode", text)
            text = text[text.index("ms1 restart during its person step"):]
            i = [text.index(w) for w in ("Unlock ms1", "Tailscale", "oMLX", "WITHOUT `--new-run`", "SAME mode",
                                         "rack1's outside check")]
            self.assertEqual(i, sorted(i), name)  # in this order
