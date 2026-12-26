"""The debate (relay/debate.py): five agents, one for each machine, decide how an upgrade should go."""

import json
import os
import tempfile
import threading
import unittest

import helpers  # noqa: F401  (sets sys.path)

from relay.debate import Debate, Refused, run_debate
from relay.debate_page import page
from relay.store import Store

NAMES = ("a", "b", "c", "d", "e")
MACHINES = {
    "a": {"facts": ["SECRET-A"], "restart_minutes": 2, "services": [{"name": "web", "public": True, "can_go": ["b"]}, {"name": "db", "can_go": [], "update_minutes": 1}]},
    "b": {"facts": ["SECRET-B"], "restart_minutes": 3, "services": [{"name": "wiki"}]},
    "c": {"facts": ["SECRET-C"], "restart_minutes": 1}, "d": {"facts": ["SECRET-D"]}, "e": {"facts": ["SECRET-E"], "restart_minutes": 20},
}


def plan(first="a", web="to:b", **more):
    order = [first] + [n for n in NAMES if n != first]
    do = {"a": ("update_restart", {"web": web, "db": "down"}), "b": ("update_restart", {"wiki": "down"}), "c": ("update_restart", {}), "d": ("wait", {}), "e": ("update", {})}
    return {"steps": [{"machine": n, "do": do[n][0], "when": "tonight 23:00", "services": do[n][1], "why": "because"} for n in order], "safeguards": ["a backup"], **more}


def opened(max_rounds=3, store=None):
    return Debate.open(store or Store(":memory:"), "d1", "How?", MACHINES, "Everyone knows this.", max_rounds)


def all_say(d, **by):
    """Every agent that must speak says by[name], or by["rest"]."""
    for w in list(d.must_speak()):
        d.say(w, by.get(w, by.get("rest")))


def told(d):
    for w in NAMES:
        d.say(w, {"say": f"I am {w}", "facts": [f"fact of {w}", "another"]})


def proposed(d):
    told(d)
    for w in NAMES:
        d.say(w, {"say": "mine", "plan": plan(first=w), "cites": [f"{w}.1"]})


NONE = {"say": "fine", "points": []}


class Rounds(unittest.TestCase):
    def test_nobody_sees_a_phase_before_all_have_spoken_or_anothers_private_facts(self):
        d = opened()
        self.assertIn("SECRET-A", d.ask("a"))
        self.assertNotIn("SECRET-B", d.ask("a"))
        d.say("a", {"say": "hello from a", "facts": ["told by a"]})
        self.assertNotIn("told by a", d.ask("b"))
        self.assertIsNone(d.ask("a"))
        with self.assertRaisesRegex(Refused, "not your turn"):
            d.say("a", {"say": "more", "facts": ["x"]})
        for w in NAMES[1:]:
            d.say(w, {"say": "hi", "facts": ["x"]})
        self.assertEqual((d.phase, d.round), ("propose", 0))
        text = d.ask("b", d.seen_by("b"))
        self.assertIn("a.1: told by a", text)
        self.assertNotIn("SECRET", text)  # an agent that remembers is told only what is new
        self.assertIn("SECRET-B", d.ask("b"))
        self.assertNotIn("SECRET-A", d.ask("b"))

    def test_a_challenge_changes_a_plan_and_all_agree(self):
        d = opened()
        proposed(d)
        self.assertEqual(d.phase, "challenge")
        all_say(d, b={"say": "the web can stay up", "points": [{"plan": "a", "problem": "too late", "change": "go last", "cites": ["b.1", "a.2"]}]}, rest=NONE)
        self.assertEqual([p["id"] for p in d.open_points("a")], ["b-r1.1"])
        with self.assertRaisesRegex(Refused, "take up each"):
            d.say("a", {"say": "no", "answers": []})
        with self.assertRaisesRegex(Refused, "whole revised plan"):
            d.say("a", {"say": "ok", "answers": [{"to": "b-r1.1", "accept": True, "because": "right"}]})
        d.say("a", {"say": "ok", "answers": [{"to": "b-r1.1", "accept": True, "because": "right"}], "plan": plan(first="c")})
        d.say("b", {"say": "yours is better", "answers": [], "withdraw_for": "a"})
        all_say(d, rest={"say": "I keep mine", "answers": []})
        self.assertEqual((d.phase, d.live(), d.plans["a"]["version"]), ("vote", ["a", "c", "d", "e"], 2))
        all_say(d, e={"say": "mine", "vote": "e"}, rest={"say": "best", "vote": "a"})
        self.assertEqual((d.outcome["agreed"], d.outcome["plan"], d.outcome["votes"]), (True, "a", {"a": ["a", "b", "c", "d"], "e": ["e"]}))
        self.assertEqual(d.must_speak(), [])
        again = Debate(d.store, "d1")
        self.assertEqual((again.outcome, again.plans, again.points), (d.outcome, d.plans, d.points))

    def test_a_block_holds_a_plan_that_has_the_votes_and_only_for_ones_own_machine(self):
        d = opened(max_rounds=2)
        proposed(d)
        for rnd in (1, 2):
            all_say(d, rest=NONE)
            self.assertEqual((d.phase, d.round), ("vote", rnd))  # nobody raised a point: straight to the vote
            for bad, why in (({"plan": "a", "because": "x", "cites": ["a.1"]}, "your own machine"), ({"plan": "b", "because": "x", "cites": ["e.1"]}, "vote for a plan and block")):
                with self.assertRaisesRegex(Refused, why):
                    d.say("e", {"say": "no", "vote": "b", "block": bad})
            all_say(d, e={"say": "no", "vote": "b", "block": {"plan": "a", "because": "it breaks e", "cites": ["e.1"]}}, rest={"say": "yes", "vote": "a"})
        self.assertEqual((d.outcome["agreed"], d.outcome["rounds"], d.outcome["blocks"][0]["by"]), (False, 2, "e"))
        self.assertEqual(d.live(), ["a", "b"])  # the others had no vote and dropped out
        self.assertIn("you decide", page(d))

    def test_the_hub_refuses_what_cannot_be_done_or_was_never_told(self):
        d = opened()
        told(d)

        def refused(why, p=None, cites=("a.1",)):
            with self.assertRaisesRegex(Refused, why):
                d.say("a", {"say": "x", "plan": p or plan(), "cites": list(cites)})
        refused("nobody told", cites=["a.9"])
        refused("at least one fact", cites=[])
        refused("exactly one step", {"steps": plan()["steps"][:4]})
        refused("cannot move to c", plan(web="to:c"))
        refused("cannot stay up", plan(web="up"))
        p = plan()
        del p["steps"][0]["services"]["db"]
        refused("db missing", p)
        with self.assertRaisesRegex(Refused, "not one JSON object"):
            d.say("a", "I think we should")
        self.assertEqual((len(d.store.rejects("d1")), d.spoken), (7, {}))
        long = {"say": "x" * 1501, "plan": {**plan(), "safeguards": ["y" * 801]}, "cites": ["a.1"]}
        with self.assertRaisesRegex(Refused, r"say is 1501 .*plan.safeguards\[1\] is 801"):  # all of it at once
            d.say("a", long)
        d.say("a", json.dumps({"say": "x" * 1500, "plan": plan(), "cites": ["a.1"]}) + "}")  # one bracket too many

    def test_every_question_says_how_long_and_what_a_plan_looks_like(self):
        d = opened()
        self.assertIn("say 1500 characters", d.ask("a"))
        proposed(d)
        all_say(d, b={"say": "c", "points": [{"plan": "a", "problem": "p", "change": "c", "cites": ["a.1"]}]}, rest=NONE)
        self.assertIn("update_restart | update | wait", d.ask("a"))  # an agent without a memory has not seen the form before

    def test_the_hubs_sums(self):
        d = opened()
        self.assertEqual(d.estimate(d.check_plan(plan())), {"down": {"web": 0.1, "db": 2.0, "wiki": 3.0}, "total": 5.1, "public": 0.1, "waiting": ["d"]})
        self.assertEqual(d.estimate(d.check_plan(plan(web="down")))["public"], 2.0)
        p = plan()
        p["steps"][0].update(do="update", services={})
        self.assertEqual(d.estimate(d.check_plan(p))["down"], {"db": 1.0, "wiki": 3.0})

    def test_agents_without_a_memory_and_a_wrong_answer_first(self):
        d = opened()
        asked = []

        def agent(w):
            def answer(text):
                asked.append(text)
                if "NOW: facts" in text:
                    return "nonsense" if w == "c" and "NOT ACCEPTED" not in text else json.dumps({"say": "s", "facts": ["f"]})
                if "NOW: propose" in text:
                    return "```json\n" + json.dumps({"say": "s", "plan": plan(first=w), "cites": [w + ".1"]}) + "\n```"
                return json.dumps(NONE if "NOW: challenge" in text else {"say": "s", "vote": "b"})
            return answer
        out = run_debate(d, {w: agent(w) for w in NAMES})
        self.assertEqual((out["agreed"], out["plan"], len(asked)), (True, "b", 21))


class CommandLine(unittest.TestCase):
    def test_five_processes_debate_over_one_log(self):
        with tempfile.TemporaryDirectory() as tmp:
            db, q = os.path.join(tmp, "d.sqlite3"), os.path.join(tmp, "q.json")
            with open(q, "w") as f:
                json.dump({"question": "How <b>?", "machines": MACHINES}, f)

            def relay(*args, stdin=""):
                p = cli_run(args, stdin)
                return p
            run = relay("debate", "open", q, "--db", db).strip()
            self.assertTrue(run.startswith("debate-"))
            got = {}

            def agent(w):
                text = relay("debate", "next", w, "--db", db, "--wait", "20")
                while not text.startswith("END"):
                    phase = text.split("NOW: ")[1].split()[0]
                    a = {"facts": {"say": "s", "facts": ["f " + w]}, "propose": {"say": "s", "plan": plan(first=w), "cites": ["a.1"]}, "challenge": NONE,
                         "answer": {"say": "s", "answers": []}, "vote": {"say": "s", "vote": "c"}}[phase]
                    text = relay("debate", "say", w, "--db", db, "--wait", "20", stdin=json.dumps(a))
                got[w] = text
            ts = [threading.Thread(target=agent, args=(w,)) for w in NAMES]
            [t.start() for t in ts]
            [t.join(40) for t in ts]
            self.assertEqual({t.strip() for t in got.values()}, {"END. Agreed on c's plan. The debate is over."})
            self.assertEqual(len(got), 5)
            out = os.path.join(tmp, "p.html")
            relay("debate", "page", out, "--db", db)
            with open(out) as f:
                text = f.read()
            self.assertIn("Agreed: c&#x27;s plan, 5 of 5 votes, after 1 round<", text)
            self.assertNotIn("<b>?", text)
            self.assertNotIn("SECRET", text)
            self.assertIn("NOT ACCEPTED", relay("debate", "say", "a", "--db", db, stdin="{}") + "")


def cli_run(args, stdin):
    import subprocess
    import sys

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    r = subprocess.run([sys.executable, "-m", "relay", *args], input=stdin, capture_output=True, text=True, cwd=root, timeout=60)
    if r.returncode:
        raise AssertionError(r.stderr)
    return r.stdout


if __name__ == "__main__":
    unittest.main()
