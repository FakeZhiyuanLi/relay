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

from helpers import ORDER, FIVE, config

from relay.drivers import RealDriver, run_check

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _OK(BaseHTTPRequestHandler):
    def do_GET(self):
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


class DryRun(unittest.TestCase):
    def test_dry_run_changes_nothing_but_moves_through_the_slot(self):
        d = RealDriver("ms1", config(), dry_run=True)
        d._cache["last_list"] = {"count": 3}
        self.assertEqual(d.status()["pending"], 3)
        out = d.apply_updates()
        self.assertTrue(out["ok"] and out["dry_run"])
        self.assertEqual(d.status()["pending"], 0)
        self.assertFalse(d.status()["reboot_required"])
        self.assertTrue(d.reboot()["dry_run"])
        self.assertTrue(d.rollback()["dry_run"])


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
                    person.approve(st["approve_requested"])
                    approved = True
                if all(p == "done" for p in st["phases"].values()):
                    break
                time.sleep(0.3)
            st = person.state()
            self.assertEqual(set(st["phases"].values()), {"done"}, st["phases"])
            for a in agents:
                a.wait(30)
                self.assertEqual(a.returncode, 0)
            acts = person._request("GET", "/actions")["actions"]
            self.assertTrue(all(r["result"].get("dry_run") for r in acts if r["action"] in ("apply_updates", "reboot")))
        finally:
            for a in agents:
                if a.poll() is None:
                    a.kill()
            hub.terminate()
            hub.wait(10)


if __name__ == "__main__":
    unittest.main()
