"""The practice day waits for a real person, over the hub's HTTP API."""

import contextlib
import http.client
import io
import json
import os
import signal
import socket
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock

from relay.cli import main
from relay.client import HubClient, HubError
from relay.config import load
from relay.hub import Hub
from relay.practice import RUN_PREFIX, practice
from relay.practice_j8 import PROGRAM

LIMIT_S = 20.0


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class PracticeDay:
    """A practice day in a thread, with a client for each token."""

    def __init__(self, directory, scenario="clean", page_origin=None, j8_hub=None):
        self.j8_hub = j8_hub
        self.page_origin = page_origin
        self.dir = os.path.abspath(directory)
        self.given = directory
        self.listen = f"127.0.0.1:{free_port()}"
        self.stopped = threading.Event()
        self.said = []
        self.result = None
        self.thread = threading.Thread(target=self._run, args=(scenario,), daemon=True)
        self.thread.start()

    def _run(self, scenario):
        try:
            self.result = practice(self.given, scenario, self.listen, pace_s=0.0, say=self.said.append,
                                   stopped=self.stopped, keep_serving=False, page_origin=self.page_origin, j8_hub=self.j8_hub)
        except KeyboardInterrupt:
            pass

    def client(self, who):
        with open(os.path.join(self.dir, "tokens.json"), encoding="utf-8") as f:
            return HubClient(f"http://{self.listen}", json.load(f)[who], timeout=5.0)

    def wait_until_said(self, text):
        end = time.monotonic() + LIMIT_S
        while time.monotonic() < end:
            if any(text in line for line in self.said):
                return
            time.sleep(0.02)
        raise AssertionError(f"never said {text!r}: {self.said}")

    def close(self):
        self.stopped.set()
        self.thread.join(LIMIT_S)


class PracticeTest(unittest.TestCase):
    j8_hub = None  # relay's own hub

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = os.path.join(self.tmp.name, "practice")

    def day(self, scenario="clean", page_origin=None):
        d = PracticeDay(self.dir, scenario, page_origin, self.j8_hub)
        self.addCleanup(d.close)
        return d

    def test_nothing_starts_before_the_person_approves_and_the_day_then_finishes(self):
        d = self.day()
        d.wait_until_said("approve schedule version")
        state = d.client("console").state()
        self.assertTrue(state["run"].startswith(RUN_PREFIX))
        time.sleep(0.6)
        later = d.client("console").state()
        self.assertEqual(state["last_id"], later["last_id"])  # simulated time stands still: no deadline passes
        self.assertEqual(set(later["phases"].values()), {"pending"})
        d.client("person").approve(later["approve_requested"])
        d.thread.join(LIMIT_S)
        self.assertEqual(d.result.outcome, "done")
        self.assertEqual([i["kind"] for i in d.result.interventions], ["approve"])

    def test_the_console_token_cannot_approve(self):
        d = self.day()
        d.wait_until_said("approve schedule version")
        console = d.client("console")
        with self.assertRaises(HubError) as refused:
            console.approve(console.state()["approve_requested"])
        self.assertEqual(refused.exception.status, 403)
        self.assertIsNone(console.state()["approved"])
        self.assertEqual(set(console.state()["results"].values()), {"pending"})
        with open(os.path.join(self.dir, "tokens.json"), encoding="utf-8") as f:
            agent = HubClient(f"http://{d.listen}", json.load(f)["agents"]["rack2"], timeout=5.0)
        self.assertNotIn("results", agent.state())  # what an agent's model sees stays as it was

    def _post(self, client, path, **asked):
        """(status, the hub's text) of a POST with this client's token."""
        try:
            return 200, client._request("POST", path, asked)["message"]["type"]
        except HubError as e:
            return e.status, e.message

    def test_the_app_approves_and_answers_and_nothing_else(self):
        d = self.day("lost-machine")
        d.wait_until_said("approve schedule version")
        app = d.client("app")
        state = app.state()
        run, version = state["run"], state["approve_requested"]
        self.assertIn("results", state)
        self.assertTrue(any(m["type"] == "approve_request" for m in app.messages()["messages"]))
        for refused in (lambda: app.send("stop"), lambda: app.send("answer", re=1, body="x"), lambda: app.log_action({}),
                        lambda: app.model({}), app.actions, lambda: app.facts("rack2"),
                        lambda: app._request("GET", "/report"), lambda: app._request("GET", "/events")):
            with self.assertRaises(HubError) as e:
                refused()
            self.assertEqual(e.exception.status, 403)
        # Versions and help ids start again in every run: the app must name the run it shows.
        for asked in ({"version": version}, {"version": version, "run": "practice-old"}):
            self.assertEqual(self._post(app, "/approve", **asked)[0], 409)
        self.assertEqual(self._post(d.client("console"), "/approve", run=run, version=version)[0], 403)
        self.assertEqual(self._post(d.client("console"), "/answer", run=run, help=1, body="x")[0], 403)
        self.assertIsNone(app.state()["approved"])
        self.assertEqual(self._post(app, "/approve", run=run, version=version), (200, "approved"))
        d.wait_until_said("waiting for your answer to help")
        [help_] = app.state()["helps"]
        self.assertEqual(self._post(app, "/answer", run="practice-old", help=help_["id"], body="x", decision="skip")[0], 409)
        for wrong in ({"help": "x", "body": "x"}, {"help": help_["id"], "decision": "skip"},
                      {"help": help_["id"], "body": "x", "decision": "skip", "text": "y"}):
            self.assertEqual(self._post(app, "/answer", run=run, **wrong)[0], 400)
        self.assertEqual(self._post(app, "/answer", run=run, help=help_["id"], body="Skip it.", decision="skip"), (200, "answer"))
        d.thread.join(LIMIT_S)
        self.assertEqual([i["kind"] for i in d.result.interventions], ["approve", "answer"])

    def test_a_tokens_file_from_before_the_app_had_its_own_gets_one(self):
        d = self.day()
        d.wait_until_said("approve schedule version")
        config, path = os.path.join(self.dir, "relay.toml"), os.path.join(self.dir, "tokens.json")
        with open(path, encoding="utf-8") as f:
            old = json.load(f)
        del old["app"]
        with open(path, "w", encoding="utf-8") as f:
            json.dump(old, f)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaisesRegex(SystemExit, "relay tokens"):
                main(["--config", config, "app-config", "--out", os.path.join(self.dir, "app.json")])
            self.assertEqual(main(["--config", config, "tokens"]), 0)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            with open(path, encoding="utf-8") as f:
                new = json.load(f)
            self.assertEqual(main(["--config", config, "tokens"]), 1)  # now it is complete: only --force replaces it
        self.assertEqual({k: v for k, v in new.items() if k != "app"}, old)
        for broken in ("", "[]", "{}"):
            with open(path, "w", encoding="utf-8") as f:
                f.write(broken)
            with self.assertRaisesRegex(SystemExit, "not a complete tokens file"):
                main(["--config", config, "tokens"])
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), broken)
        self.assertGreaterEqual(len(new["app"]), 16)

    def _http(self, day, method, path, **headers):
        conn = http.client.HTTPConnection(day.listen, timeout=5.0)
        self.addCleanup(conn.close)
        conn.request(method, path, headers=headers)
        answer = conn.getresponse()
        answer.read()
        return answer

    def test_only_the_named_page_may_read_the_day(self):
        page = "http://acde.local"
        day = self.day(page_origin=page)
        day.wait_until_said("waiting for you to approve")
        asked = self._http(day, "OPTIONS", "/state", Origin=page)
        self.assertEqual((asked.status, asked.headers["Access-Control-Allow-Methods"]), (204, "GET, POST"))
        self.assertEqual(asked.headers["Access-Control-Allow-Headers"], "Authorization, Content-Type")
        self.assertEqual(self._http(day, "GET", "/state", Origin=page).status, 401)  # a token is still needed
        self.assertEqual(self._http(day, "GET", "/state", Origin=page).headers["Access-Control-Allow-Origin"], page)
        host, port = day.listen.split(":")
        with socket.create_connection((host, int(port)), timeout=5.0) as s:  # one that cannot be read gets its answer too
            s.sendall(b"GET / HTTP/9.9\r\n\r\n")
            self.assertIn(b"505", s.recv(4096))
        other = self._http(day, "OPTIONS", "/state", Origin="http://elsewhere.example")
        self.assertEqual((other.status, other.headers["Access-Control-Allow-Origin"]), (403, None))

    def test_no_page_may_read_an_ordinary_day_or_a_real_hub(self):
        day = self.day()
        day.wait_until_said("waiting for you to approve")
        for method in ("OPTIONS", "GET"):
            self.assertIsNone(self._http(day, method, "/state", Origin="http://acde.local").headers["Access-Control-Allow-Origin"])
        self.assertIsNone(Hub.handler)
        self.assertFalse(hasattr(Hub, "page_origin"))

    def test_a_help_waits_for_the_persons_answer(self):
        d = self.day("lost-machine")
        d.wait_until_said("approve schedule version")
        person = d.client("person")
        person.approve(person.state()["approve_requested"])
        end = time.monotonic() + LIMIT_S
        answered = set()
        while d.thread.is_alive() and time.monotonic() < end:
            try:
                for help_id in person.state()["help_open"]:
                    if help_id not in answered:
                        answered.add(help_id)
                        person.send("answer", re=help_id, body="Skip it for today.", data={"decision": "skip"})
            except (HubError, OSError):
                pass  # the day ended between two calls
            time.sleep(0.02)
        self.assertTrue(answered)
        self.assertIsNotNone(d.result, d.said)
        self.assertIn("answer", [i["kind"] for i in d.result.interventions])

    def test_a_command_for_another_run_changes_nothing(self):
        d = self.day()
        d.wait_until_said("approve schedule version")
        state = d.client("person").state()
        config = os.path.join(self.dir, "relay.toml")
        version = str(state["approve_requested"])
        said = io.StringIO()
        with contextlib.redirect_stderr(said), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--config", config, "approve", version, "--run", "practice-old"]), 1)
            self.assertEqual(main(["--config", config, "answer", "1", "ok", "--run", "practice-old"]), 1)
            self.assertIsNone(d.client("person").state()["approved"])
            self.assertEqual(main(["--config", config, "approve", version, "--run", state["run"]]), 0)
        self.assertIn("practice-old", said.getvalue())
        d.thread.join(LIMIT_S)
        self.assertEqual(d.result.outcome, "done")

    def test_the_apps_settings_hold_its_own_token_only(self):
        d = self.day()
        d.wait_until_said("approve schedule version")
        out = os.path.join(self.dir, "app.json")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--config", os.path.join(self.dir, "relay.toml"), "app-config", "--out", out]), 0)
        with open(out, encoding="utf-8") as f, open(os.path.join(self.dir, "tokens.json"), encoding="utf-8") as t:
            text, tokens = f.read(), json.load(t)
        self.assertEqual(json.loads(text), {"hub": f"http://{d.listen}", "token": tokens["app"]})
        for secret in [tokens["person"], tokens["console"], *tokens["agents"].values()]:
            self.assertNotIn(secret, text)
        self.assertEqual(stat.S_IMODE(os.stat(out).st_mode), 0o600)

    def test_a_plan_replaced_after_the_request_does_not_hold_the_day(self):
        d = self.day()
        d.wait_until_said("approve schedule version 5")
        state = d.client("person").state()
        slot = next(r for r in state["schedule"] if r["machine"] == "rack2")
        with open(os.path.join(self.dir, "tokens.json"), encoding="utf-8") as f:
            agent = HubClient(f"http://{d.listen}", json.load(f)["agents"]["rack2"], timeout=5.0)
        sent = agent.send("propose", body="Again.", data={"slot": slot["slot"]})
        self.assertTrue(sent["accepted"], sent)
        d.wait_until_said("approve schedule version 6")

    def test_commands_explain_a_hub_that_is_down_and_a_port_in_use(self):
        d = self.day()
        d.wait_until_said("approve schedule version")
        config = os.path.join(self.dir, "relay.toml")
        for sig in (signal.SIGINT, signal.SIGTERM):  # relay practice sets its own
            self.addCleanup(signal.signal, sig, signal.getsignal(sig))
        with self.assertRaises(SystemExit) as stop:
            main(["practice", "--dir", os.path.join(self.tmp.name, "other"), "--listen", d.listen])
        self.assertIn(d.listen, str(stop.exception))
        d.close()
        said = io.StringIO()
        with contextlib.redirect_stderr(said):
            self.assertEqual(main(["--config", config, "approve", "5", "--run", "x"]), 1)
        self.assertIn("nothing was sent", said.getvalue())

    def test_an_overdue_help_waits_for_the_check_it_announces(self):
        d = self.day("lost-machine")
        d.wait_until_said("approve schedule version")
        person = d.client("person")
        person.approve(person.state()["approve_requested"])
        d.wait_until_said("your answer to help")
        state = person.state()
        self.assertEqual([r for r in state["check_requests"] if r["kind"] == "overdue"], [])
        self.assertFalse(state["overdue_checks"]["rack-laptop"]["reachable"])

    def test_it_never_takes_over_a_folder_with_other_files(self):
        os.mkdir(self.dir, 0o755)
        config = os.path.join(self.dir, "relay.toml")
        with open(config, "w", encoding="utf-8") as f:
            f.write("# my real config\n")
        with self.assertRaisesRegex(ValueError, "other files"):
            practice(self.dir, "clean", f"127.0.0.1:{free_port()}")
        with open(config, encoding="utf-8") as f:
            self.assertEqual(f.read(), "# my real config\n")
        self.assertEqual((os.listdir(self.dir), stat.S_IMODE(os.stat(self.dir).st_mode)), (["relay.toml"], 0o755))

    def test_one_day_at_a_time_in_a_folder(self):
        d = self.day()
        d.wait_until_said("approve schedule version")
        with self.assertRaisesRegex(ValueError, "already runs"):
            practice(self.dir, "clean", f"127.0.0.1:{free_port()}")
        self.assertEqual(load(os.path.join(self.dir, "relay.toml")).hub.listen, d.listen)

    def test_a_relative_folder_gives_a_config_that_works_from_anywhere(self):
        here = os.getcwd()
        self.addCleanup(os.chdir, here)
        os.chdir(self.tmp.name)
        d = PracticeDay("practice", j8_hub=self.j8_hub)
        self.addCleanup(d.close)
        d.wait_until_said("approve schedule version")
        os.chdir(here)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--config", os.path.join(self.dir, "relay.toml"), "status"]), 0)

    def test_a_port_alone_stays_on_this_machine(self):
        with mock.patch("relay.practice.practice") as run, mock.patch("signal.signal"):
            main(["practice", "--dir", self.dir, "--listen", "8191"])
        self.assertEqual(run.call_args.args[2], "127.0.0.1:8191")

    def test_stopping_ends_a_waiting_day(self):
        d = self.day()
        d.wait_until_said("approve schedule version")
        d.stopped.set()
        d.thread.join(LIMIT_S)
        self.assertFalse(d.thread.is_alive())

    def test_its_files_are_private_and_the_tokens_are_kept(self):
        d = self.day()
        d.wait_until_said("approve schedule version")
        d.close()
        for name in ("tokens.json", "relay.toml"):
            self.assertEqual(stat.S_IMODE(os.stat(os.path.join(self.dir, name)).st_mode), 0o600, name)
        self.assertEqual(load(os.path.join(self.dir, "relay.toml")).hub.listen, d.listen)
        with open(os.path.join(self.dir, "tokens.json"), encoding="utf-8") as f:
            before = f.read()
        again = self.day()
        again.wait_until_said("approve schedule version")
        with open(os.path.join(self.dir, "tokens.json"), encoding="utf-8") as f:
            self.assertEqual(f.read(), before)


@unittest.skipUnless(os.path.exists(PROGRAM), "the hub on j8 is not built (hubs/j8/README.md)")
class PracticeOnJ8Test(PracticeTest):
    """The same days, with the hub on j8."""

    j8_hub = PROGRAM


if __name__ == "__main__":
    unittest.main()
