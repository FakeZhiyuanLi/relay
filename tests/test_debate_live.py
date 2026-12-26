"""Agents on their own machines debate through a hub (relay/debate_live.py, relay/local_facts.py)."""

import json
import re
import threading
import unittest

import helpers  # noqa: F401  (sets sys.path)

from relay import local_facts
from relay.client import HubClient, HubError
from relay.config import loads
from relay.debate import Debate
from relay.debate_live import DebateHub, GaveUp, take_part
from relay.hub import Tokens
from relay.llm import HubModel
from relay.store import Store

NAMES = ("rack1", "vps1", "rack2")
CONFIG = "[model]\nprovider = \"anthropic\"\nname = \"claude-opus-5-6\"\nbudget_usd = 1.0\nmax_tokens = 8000\nconcurrency = 3\n" + "".join(
    f'\n[[machine]]\nname = "{m}"\nchecked_by = "{NAMES[i - 1]}"\n' for i, m in enumerate(NAMES))
QUESTION = {"question": "How?", "public": "All know this.", "max_rounds": 2,
            "machines": {m: {"facts": [f"OWNER-SAYS-{m}"], "restart_minutes": 2, "services": []} for m in NAMES}}
TOKENS = {m: m[0] * 8 + m + "-" * 12 for m in NAMES}


class Claude:
    """In place of the API: answers from what the prompt asks, and remembers every prompt."""

    def __init__(self, cost=0.01, first=None):
        self.seen, self.cost, self.first, self.lock = [], cost, dict(first or {}), threading.Lock()

    def __call__(self, messages, max_tokens):
        system, last = messages[0]["content"], messages[-1]["content"]
        me = re.search(r"You are the agent of ([\w-]+)", system).group(1)
        with self.lock:
            self.seen.append((me, messages))
            text = self.first.pop(me, None)
        phase = re.search(r"NOW: (\w+)", messages[1]["content"]).group(1)
        steps = [{"machine": m, "do": "update_restart" if m == me else "wait", "when": "tonight 22:00", "services": {}, "why": "w"} for m in NAMES]
        out = {"facts": {"say": f"hello from {me}", "facts": [f"told by {me}"]}, "propose": {"say": "p", "plan": {"steps": steps}, "cites": [f"{me}.1"]},
               "challenge": {"say": "c", "points": []}, "vote": {"say": "v", "vote": "vps1"}}[phase]
        assert last
        return {"choices": [{"message": {"content": text or json.dumps(out)}}], "usage": {"claude": {"input_tokens": 100, "output_tokens": 10}}}, self.cost


class Live(unittest.TestCase):
    def hub(self, claude, store=None, run="d"):
        h = DebateHub(loads(CONFIG), store or Store(":memory:"), run, Tokens(TOKENS, "p" * 20, "c" * 20), QUESTION, claude=claude)
        host, port = h.serve("127.0.0.1", 0)
        self.addCleanup(h.shutdown)
        return h, f"http://{host}:{port}"

    def everyone(self, url, names=NAMES):
        out, lines = {}, []

        def run(m):
            c = HubClient(url, TOKENS[m], timeout=20)
            try:
                out[m] = take_part(c, HubModel(c), [f"MEASURED-ON-{m}"], lines.append, lambda s: None)
            except GaveUp as e:
                out[m] = e
        ts = [threading.Thread(target=run, args=(m,)) for m in names]
        [t.start() for t in ts]
        [t.join(30) for t in ts]
        return out, lines

    def test_agents_on_their_machines_agree_and_each_knows_only_its_own(self):
        claude = Claude(first={"rack2": "not json"})
        hub, url = self.hub(claude)
        out, lines = self.everyone(url)
        self.assertEqual(out, {m: "Agreed on vps1's plan." for m in NAMES})
        self.assertTrue(any("not accepted" in x for x in lines))
        for me, messages in claude.seen:
            text = json.dumps(messages)
            self.assertIn(f"MEASURED-ON-{me}", text)
            self.assertIn(f"OWNER-SAYS-{me}", text)
            for other in set(NAMES) - {me}:
                self.assertNotIn(f"MEASURED-ON-{other}", text)
                self.assertNotIn(f"OWNER-SAYS-{other}", text)
        self.assertEqual(len({m[0]["content"] for me, m in claude.seen if me == "vps1"}), 1)  # the part that is cached never changes
        self.assertEqual(hub.store.model_cost_usd("d"), 0.13)  # 3 agents x 4 phases, and one answer again
        d = Debate(hub.store, "d")
        self.assertEqual((d.outcome["plan"], d.machines["rack1"]["measured"]), ("vps1", 1))

    def test_the_debate_waits_for_every_machine_and_can_be_served_again(self):
        store = Store(":memory:")
        hub, url = self.hub(Claude(), store)
        a = HubClient(url, TOKENS["rack1"], timeout=10)
        a._request("POST", "/debate/join", {"facts": ["x"]})
        self.assertEqual(a._request("GET", "/debate/turn?wait=0"), {"over": False, "text": None, "waiting_for": ["vps1", "rack2"]})
        for m in ("vps1", "rack2"):
            HubClient(url, TOKENS[m], timeout=10)._request("POST", "/debate/join", {"facts": ["x"]})
        a._request("POST", "/debate/say", {"answer": {"say": "s", "facts": ["f"]}})
        hub.shutdown()
        _, url = self.hub(Claude(), store)  # the same debate, after a stop
        out, _ = self.everyone(url)
        self.assertEqual(set(out.values()), {"Agreed on vps1's plan."})
        self.assertEqual(sum(m["type"] == "facts" and m["from"] == "rack1" for m in store.messages("d")), 1)

    def test_the_budget_ends_it_and_strangers_are_refused(self):
        _, url = self.hub(Claude(cost=0.4))
        out, _ = self.everyone(url)
        self.assertTrue(all(isinstance(x, GaveUp) and "budget" in str(x) for x in out.values()), out)
        for token, status in (("x" * 20, 401), ("p" * 20, 403)):
            with self.assertRaises(HubError) as e:
                HubClient(url, token, timeout=5)._request("GET", "/debate/turn")
            self.assertEqual(e.exception.status, status)


class Facts(unittest.TestCase):
    def test_what_this_machine_measures_is_short_and_says_what_waits(self):
        facts = local_facts.measure()
        self.assertTrue(any(f.startswith("Updates") for f in facts) and any(f.startswith("System: ") for f in facts))
        self.assertTrue(all(isinstance(f, str) and 0 < len(f) <= 1200 for f in facts))
        self.assertEqual([local_facts._span(s) for s in (60 * 5, 3600 * 5, 86400 * 3)], ["5 minutes", "5 hours", "3 days"])


if __name__ == "__main__":
    unittest.main()
