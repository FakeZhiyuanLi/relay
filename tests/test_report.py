"""The report page: built from a run's log, escaped, self-contained."""

import re
import unittest

import helpers  # noqa: F401
from helpers import Script, channel

from relay.config import loads
from relay.report import collect, render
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
        page = render(cfg, store, res.run, reasoning="full")
        self.assertIn("Pass after rollback", page)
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
