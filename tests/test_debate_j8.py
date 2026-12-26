"""The live debate with its hub on j8 (relay/debate_j8.py, hubs/j8/): the tests of the Python hub, and what only this one can do wrong."""

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest

import helpers  # noqa: F401  (sets sys.path)
import test_debate_live as live
from test_debate_live import CONFIG, NAMES, QUESTION, TOKENS

from relay import model_helper
from relay.claude import ClaudeError
from relay.client import HubClient, HubError
from relay.config import loads
from relay.debate import Debate
from relay.debate_j8 import J8DebateHub
from relay.debate_live import GaveUp
from relay.hub import Tokens
from relay.practice_j8 import PROGRAM
from relay.store import Store

HERE = os.path.dirname(os.path.abspath(__file__))


def stand_in(folder, cost, first):
    """The helper's command, with a stand-in for Claude. It writes every prompt to seen.jsonl."""
    return [sys.executable, os.path.abspath(__file__), "--helper", folder, str(cost), json.dumps(first)]


@unittest.skipUnless(os.path.exists(PROGRAM), "the j8 hub is not built (hubs/j8)")
class LiveOnJ8(unittest.TestCase):
    everyone = live.Live.everyone

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name
        self.db = os.path.join(self.folder, "d.sqlite3")

    def hub(self, cost=0.01, first=None, config=CONFIG, helper=None):
        h = J8DebateHub(loads(config), self.db, "d", {"agents": TOKENS, "person": "p" * 20, "console": "c" * 20}, QUESTION,
                        helper or stand_in(self.folder, cost, first or {}))
        host, port = h.serve("127.0.0.1", 0)
        self.addCleanup(h.shutdown)
        return h, f"http://{host}:{port}"

    def seen(self):
        with open(os.path.join(self.folder, "seen.jsonl"), encoding="utf-8") as f:
            return [json.loads(line) for line in f]

    def test_agents_agree_and_each_knows_only_its_own(self):
        _, url = self.hub(first={"rack2": "not json"})
        out, lines = self.everyone(url)
        self.assertEqual(out, {m: "Agreed on vps1's plan." for m in NAMES})
        self.assertTrue(any("not accepted" in x for x in lines))
        seen = self.seen()
        for me, messages in seen:
            text = json.dumps(messages)
            self.assertIn(f"MEASURED-ON-{me}", text)
            self.assertIn(f"OWNER-SAYS-{me}", text)
            for other in set(NAMES) - {me}:
                self.assertNotIn(f"MEASURED-ON-{other}", text)
                self.assertNotIn(f"OWNER-SAYS-{other}", text)
        self.assertEqual(len({m[0]["content"] for me, m in seen if me == "vps1"}), 1)
        store = Store(self.db)
        self.addCleanup(store.close)
        calls = store.model_calls("d")
        self.assertAlmostEqual(store.model_cost_usd("d"), 0.13)
        self.assertEqual({(c["status"], c["priority"], c["prompt_tokens"], c["model"]) for c in calls}, {("ok", 1, 7, "stand-in")})
        self.assertTrue(all(c["queued"] <= c["started"] <= c["ended"] for c in calls))
        d = Debate(store, "d")
        self.assertEqual((d.outcome["plan"], d.machines["rack1"]["measured"]), ("vps1", 1))

    def test_served_again_after_a_stop_by_either_hub(self):
        h, url = self.hub()
        for m in NAMES:
            HubClient(url, TOKENS[m], timeout=10)._request("POST", "/debate/join", {"facts": ["x"]})
        a = HubClient(url, TOKENS["rack1"], timeout=10)
        a._request("POST", "/debate/say", {"answer": {"say": "s", "facts": ["f"]}})
        h.shutdown()
        store = Store(self.db)
        self.addCleanup(store.close)
        py = live.DebateHub(loads(CONFIG), store, "d", Tokens(TOKENS, "p" * 20, "c" * 20), QUESTION, claude=live.Claude())
        host, port = py.serve("127.0.0.1", 0)  # the Python hub goes on with it
        HubClient(f"http://{host}:{port}", TOKENS["vps1"], timeout=10)._request("POST", "/debate/say", {"answer": {"say": "s", "facts": ["f"]}})
        py.shutdown()
        out, _ = self.everyone(self.hub()[1])  # and j8 with what the Python hub did
        self.assertEqual(set(out.values()), {"Agreed on vps1's plan."})
        self.assertEqual([m["from"] for m in store.messages("d") if m["type"] == "facts"], ["rack1", "vps1", "rack2"])

    def test_the_budget_ends_it_also_after_a_restart_and_strangers_are_refused(self):
        h, url = self.hub(cost=0.4)
        out, _ = self.everyone(url)
        self.assertTrue(all(isinstance(x, GaveUp) and "budget ($1.00) is spent" in str(x) for x in out.values()), out)
        for token, status in (("x" * 20, 401), ("p" * 20, 403)):
            with self.assertRaises(HubError) as e:
                HubClient(url, token, timeout=5)._request("GET", "/debate/turn")
            self.assertEqual(e.exception.status, status)
        h.shutdown()
        spent = len(self.seen())
        _, url = self.hub(cost=0.4)
        with self.assertRaises(HubError) as e:
            HubClient(url, TOKENS["rack1"], timeout=5)._request("POST", "/model", {"messages": [{"role": "user", "content": "x"}]})
        self.assertEqual((e.exception.status, len(self.seen())), (503, spent))

    def ask(self, url, m, out):
        try:
            out[m] = HubClient(url, TOKENS[m], timeout=20)._request("POST", "/model", {"messages": [{"role": "user", "content": f"SLOW {m}"}]})
        except HubError as e:
            out[m] = (e.status, e.message)

    def test_one_call_at_a_time_for_an_agent_and_places_in_order(self):
        _, url = self.hub(config=CONFIG.replace("concurrency = 3", "concurrency = 1"))
        out, again = {}, {}
        ts = [threading.Thread(target=self.ask, args=(url, m, out)) for m in NAMES]
        for t in ts:
            t.start()
            time.sleep(0.15)
        self.ask(url, NAMES[0], again)
        self.assertEqual(again[NAMES[0]], (429, "you already have a model call queued or running"))
        [t.join(20) for t in ts]
        self.assertEqual([o["response"]["choices"][0]["message"]["content"] for o in map(out.get, NAMES)], ["slow"] * 3)
        self.assertEqual([x[0] for x in self.seen()], list(NAMES))  # in the order they came
        store = Store(self.db)
        self.addCleanup(store.close)
        rows = store.model_calls("d")
        self.assertTrue(all(a["ended"] <= b["started"] for a, b in zip(rows, rows[1:])), rows)

    def test_a_failed_call_is_billed_and_a_lost_helper_ends_only_the_calls(self):
        _, url = self.hub(first={"rack1": "REFUSE", "vps1": "DIE"})
        out = {}
        self.ask(url, "rack1", out)
        self.assertEqual(out["rack1"], (502, "Claude: the model declined"))
        self.ask(url, "vps1", out)
        self.ask(url, "rack2", out)
        self.assertEqual([out[m] for m in ("vps1", "rack2")], [(502, "Claude: the model helper has ended")] * 2)
        self.assertEqual(HubClient(url, TOKENS["rack1"], timeout=5)._request("GET", "/debate/turn")["waiting_for"], list(NAMES))
        store = Store(self.db)
        self.addCleanup(store.close)
        self.assertEqual([(c["status"], c["cost_usd"]) for c in store.model_calls("d")], [("error", 0.25), ("error", None), ("error", None)])

    def test_wrong_requests(self):
        _, url = self.hub()
        c = HubClient(url, TOKENS["rack1"], timeout=10)
        for path, body, status, text in (("/model", {"messages": []}, 400, "non-empty"), ("/model", {"messages": [1], "x": 1}, 400, "'x'"), ("/debate/say", [], 400, "object"),
                                         ("/debate/say", {"answer": "x" * 600_000}, 400, "524288"), ("/nothing", {}, 404, "not found"), ("/messages", {}, 404, "not found")):
            with self.assertRaises(HubError) as e:
                c._request("POST", path, body)
            self.assertEqual(e.exception.status, status)
            self.assertIn(text, e.exception.message)
        self.assertEqual(c._request("POST", "/debate/say", {"answer": "x" * 400_000}), {"accepted": False, "why": "the debate has not begun"})
        for m in NAMES:
            HubClient(url, TOKENS[m], timeout=10)._request("POST", "/debate/join", {"facts": ["x"]})
        for deep in ("[" * 200_000, '{"say": "s", "facts": ' + "[" * 5000 + "]" * 5000 + "}"):
            self.assertFalse(c._request("POST", "/debate/say", {"answer": deep})["accepted"])


class Helper(unittest.TestCase):
    def test_answers_carry_the_price_and_never_a_foreign_error_text(self):
        def claude(messages, max_tokens):
            if messages == 1:
                raise ClaudeError("declined", 0.5, {"model": "m", "input_tokens": 3})
            if messages == 2:
                raise RuntimeError("SECRET")
            return {"usage": {"claude": {"model": "m", "cache_read_input_tokens": 9}}}, 0.1234567
        a, b, c = (model_helper.answer(claude, {"messages": i, "max_tokens": 5}) for i in range(3))
        self.assertEqual((a["cost"], a["record"]["cost_usd"], a["record"]["cache_read_tokens"], a["record"]["model"]), (0.1234567, 0.123457, 9, "m"))
        self.assertEqual((b["error"], b["cost"], b["record"]["cost_usd"]), ("declined", 0.5, 0.5))
        self.assertEqual(c, {"error": "the call failed: RuntimeError", "cost": 0.0, "record": {}})

    def test_it_answers_by_number_until_its_input_ends(self):
        out = io.StringIO()
        model_helper.serve(lambda m, n: ({"n": n}, 0.0), io.StringIO('7 {"messages": [], "max_tokens": 1}\n8 {"messages": [], "max_tokens": 2}\n'), out)
        end = time.time() + 5
        while out.getvalue().count("\n") < 2 and time.time() < end:
            time.sleep(0.01)
        self.assertEqual({(x.split(" ", 1)[0], json.loads(x.split(" ", 1)[1])["data"]["n"]) for x in out.getvalue().splitlines()}, {("7", 1), ("8", 2)})


def helper_main(folder, cost, first):
    inner, lock = live.Claude(float(cost), json.loads(first)), threading.Lock()

    def claude(messages, max_tokens):
        text = messages[-1]["content"]
        me = text.split()[-1] if text.startswith("SLOW ") else None
        if me:
            what = inner.first.get(me)
            if what == "DIE":
                os._exit(3)
            if what == "REFUSE":
                raise ClaudeError("the model declined", 0.25, {"model": "stand-in"})
            time.sleep(0.5)
            seen, out = [me, messages], ({"choices": [{"message": {"content": "slow"}}], "usage": {}}, 0.0)
        else:
            data, price = inner(messages, max_tokens)
            data["usage"].update(prompt_tokens=7, claude={"model": "stand-in"})
            seen, out = [next(m for m, p in reversed(inner.seen) if p is messages), messages], (data, price)
        with lock, open(os.path.join(folder, "seen.jsonl"), "a", encoding="utf-8") as f:
            f.write(json.dumps(seen) + "\n")
        return out

    model_helper.serve(claude, sys.stdin, sys.stdout)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--helper"]:
        helper_main(*sys.argv[2:])
    else:
        unittest.main()
