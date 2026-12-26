"""Holds invented debates on the Python hub and on j8 at once, over HTTP, and compares everything an agent could see:

    python3 hubs/j8/test/fuzz_debate.py DEBATES [SEED]

Agents answer at random: mostly what fits the phase, some of it wrong in one place, some malformed. After every answer both hubs
must have taken or refused it with the same words, and must ask every machine the same thing; at the end both logs must be the same.
The words after "is not one JSON object:" may differ: they are the JSON parser's own.
"""

import json
import os
import random
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, ROOT)

from relay.client import HubClient, HubError  # noqa: E402
from relay.config import loads  # noqa: E402
from relay.debate import Debate, plan_lines  # noqa: E402,F401
from relay.debate_j8 import J8DebateHub  # noqa: E402
from relay.debate_live import DebateHub  # noqa: E402
from relay.hub import Tokens  # noqa: E402
from relay.store import Store  # noqa: E402

TEXTS = ["ok", "Übergrößen € \u2028 \U0001f600", " spaces ", "line\nbreak", 'quote " and \' and \\', "x" * 790]
CLOCKS = ["tonight 23:00 PST", "7:05", "at 24:10", "22:155", "122:15", "at 9:30h", "21:00_", "later", "Übung22:15", "22:15 ", "", None, 5]


class Broken:
    def __call__(self, *_):
        raise RuntimeError("no model in this comparison")


def plain(v):
    if isinstance(v, dict):
        return {k: plain(x) for k, x in v.items()}
    if isinstance(v, list):
        return [plain(x) for x in v]
    return int(v) if isinstance(v, float) and v.is_integer() else v


class Pair:
    """One question, on both hubs."""

    def __init__(self, r, folder):
        self.r = r
        self.names = r.sample(["rack1", "rack-2", "pi", "ms1", "Büro"], r.choice([2, 3, 4, 5]))
        machines, n = {}, 0
        for m in self.names:
            services = []
            for _ in range(r.choice([0, 0, 1, 2, 3])):
                n += 1
                services.append({"name": f"svc{n}", "public": r.random() < .5, "can_go": r.sample([x for x in self.names if x != m], r.randint(0, len(self.names) - 1)),
                                 "update_minutes": r.choice([0, 0.25, 0.75, 1.05, 3, 12.35])})
            machines[m] = {"facts": [r.choice(TEXTS) for _ in range(r.randint(0, 3))], "services": services, "restart_minutes": r.choice([1, 2.25, 2.75, 0.15, 7, 1234567])}
            if r.random() < .1:
                del machines[m]["services"]
        self.question = {"question": "How?\nReally?", "public": r.choice(["", "All know this. é"]), "max_rounds": r.choice([1, 2, 3]), "machines": machines}
        cfg = loads("[model]\nprovider = \"anthropic\"\nname = \"claude-opus-5-6\"\nmax_tokens = 8000\nbudget_usd = 1.0\n" + "".join(
            f'\n[[machine]]\nname = {json.dumps(m, ensure_ascii=False)}\nchecked_by = {json.dumps(self.names[i - 1], ensure_ascii=False)}\n' for i, m in enumerate(self.names)))
        tokens = {m: f"token-of-machine-{i}-" + "x" * 8 for i, m in enumerate(self.names)}
        self.paths = [os.path.join(folder, x) for x in ("python.sqlite3", "j8.sqlite3")]
        self.store = Store(self.paths[0])
        self.hubs = [DebateHub(cfg, self.store, "d", Tokens(tokens, "p" * 20, "c" * 20), self.question, claude=Broken()),
                     J8DebateHub(cfg, self.paths[1], "d", {"agents": tokens, "person": "p" * 20, "console": "c" * 20}, self.question, helper=["/usr/bin/true"])]
        urls = ["http://%s:%d" % h.serve("127.0.0.1", 0) for h in self.hubs]
        self.clients = {m: [HubClient(u, tokens[m], timeout=20) for u in urls] for m in self.names}
        self.counts = {"taken": 0, "refused": 0}

    def both(self, who, method, path, body=None):
        out = []
        for c in self.clients[who]:
            try:
                out.append(c._request(method, path, body))
            except HubError as e:
                out.append({"status": e.status, "message": e.message})
        a, b = map(plain, out)
        for x in (a, b):
            if "is not one JSON object:" in str(x.get("why")) and "more text" not in x["why"]:
                x["why"] = x["why"].split("object:")[0]
        if a != b:
            raise AssertionError(f"{who} {method} {path}\n{json.dumps(body)[:1500]}\npython: {json.dumps(a)[:3000]}\nj8:     {json.dumps(b)[:3000]}")
        return a

    def plan(self):
        r, d = self.r, self.debate
        steps = []
        for m in r.sample(self.names, len(self.names)):
            do = r.choice(["update_restart", "update_restart", "update", "wait"])
            fate = {}
            for s in d.machines[m].get("services", ()):
                options = ["down"] + ([] if do == "update_restart" else ["up"]) + ([] if do == "wait" else [f"to:{x}" for x in s["can_go"]])
                if do == "update_restart" or r.random() < .5:
                    fate[s["name"]] = r.choice(options)
            steps.append({"machine": m, "do": do, "when": "" if do == "wait" else r.choice(CLOCKS[:2]), "services": fate, "why": r.choice(TEXTS)})
        busy = [s["machine"] for s in steps if s["do"] != "wait"]
        guards = [r.choice(["check it", {"before": None, "what": "w"}, {"before": r.choice(busy or [None]), "what": r.choice(TEXTS)}]) for _ in range(r.randint(0, 3))]
        return {"steps": steps, **({"safeguards": guards} if r.random() < .9 else {})}

    def answer(self, who):
        r, d = self.r, self.debate
        cite = lambda: r.sample(list(d.facts), min(len(d.facts), r.randint(1, 3)))  # noqa: E731
        others = [w for w in d.live() if w != who]
        a = {"say": r.choice(TEXTS)}
        if d.phase == "facts":
            a["facts"] = [r.choice(TEXTS) for _ in range(r.randint(1, 5))]
        elif d.phase == "propose":
            a.update(plan=self.plan(), cites=cite())
        elif d.phase == "challenge":
            a["points"] = [{"plan": r.choice(others), "problem": r.choice(TEXTS), "change": "c", "cites": cite()} for _ in range(r.randint(0, 4))] if others and r.random() < .8 else []
        elif d.phase == "answer":
            a["answers"] = [{"to": p["id"], "accept": r.random() < .4, "because": r.choice(TEXTS)} for p in d.open_points(who)]
            if others and r.random() < .2:
                a["withdraw_for"] = r.choice(others)
            elif any(x["accept"] for x in a["answers"]) or r.random() < .2:
                a["plan"] = self.plan()
        else:
            favourite = d.live()[0]
            a["vote"] = favourite if r.random() < .75 else r.choice(d.live())
            if a["vote"] != favourite and r.random() < .6:
                a["block"] = {"plan": favourite, "because": "b", "cites": cite() + ([f"{who}.1"] if r.random() < .8 else [])}
            elif others and r.random() < .1:
                a["block"] = {"plan": r.choice(others), "because": "b", "cites": cite() + [f"{who}.1"]}
        return a

    def near_miss(self, a):
        """A mistake an agent could really make in a plan, or several texts that are too long; None when the answer has no plan."""
        r, plan = self.r, a.get("plan")
        if r.random() < .25 or not isinstance(plan, dict):
            if self.debate.phase == "facts":
                a["facts"] = ["y" * r.choice([800, 801, 900]) for _ in range(r.randint(1, 13))]
                return a
            return None
        s = r.choice(plan["steps"])
        x = r.random()
        if x < .3 and s["services"]:
            s["services"][r.choice(list(s["services"]))] = "up"
        elif x < .4:
            s["services"]["ghost"] = "down"
        elif x < .7:
            plan["safeguards"] = [{"before": s["machine"], "what": "w"}]
        else:
            s["when"] = r.choice(CLOCKS)
        return a

    def spoil(self, a):
        """One thing wrong, anywhere in the answer."""
        r = self.r
        if r.random() < .5:
            near = self.near_miss(a)
            if near is not None:
                return near
        at, spots = a, []
        for _ in range(r.randint(1, 5)):
            keys = list(at) if isinstance(at, dict) else list(range(len(at)))
            if not keys:
                break
            k = r.choice(keys)
            spots.append((at, k))
            if not isinstance(at[k], (dict, list)):
                break
            at = at[k]
        if not spots:
            return a
        place, k = spots[-1]
        x = r.random()
        if x < .25:
            del place[k]
        elif x < .35 and isinstance(place, list):
            place.append(place[k])
        elif isinstance(place, dict) and k == "when":
            place[k] = r.choice(CLOCKS)
        else:
            place[k] = r.choice([None, True, 0, 2.5, "", " ", "x" * 1600, "no-such", "to:pi", [], {}, ["x"], {"x": 1}, [["deep"]], *self.names])
        return a

    def text(self, a):
        r = self.r
        t = json.dumps(a, ensure_ascii=r.random() < .5)
        x = r.random()
        return (t if x < .5 else f"```json\n{t}\n```" if x < .7 else t + "}" if x < .75 else "Here it is: " + t if x < .8 else t + " and more" if x < .85
                else t[:-r.randint(1, 30)] if x < .9 else r.choice(["", "[]", "7", "null", '"x"', "{}", "```", "[1", "{'a': 1}", "\u00a0" + t]))

    def hold(self):
        r = self.r
        for m in r.sample(self.names, len(self.names)):
            if r.random() < .2:
                self.both(m, "POST", "/debate/join", {"facts": r.choice([None, "x", [""], ["x" * 1201], [1], ["x"] * 41])})
            self.both(m, "GET", "/debate/turn?wait=0")
            self.both(m, "POST", "/debate/say", {"answer": "{}"})
            self.both(m, "POST", "/debate/join", {"facts": [r.choice(TEXTS) for _ in range(r.randint(0, 3))]})
        self.debate = Debate(self.store, "d")
        fit = r.choice([.55, .8, .95])
        clocks = False
        for _ in range(400):
            self.debate.load()
            for m in self.names:
                self.both(m, "GET", "/debate/turn?wait=0")
            if self.debate.outcome is not None:
                break
            if self.debate.phase == "propose" and not clocks:  # every kind of time; no cites, so none is ever taken
                clocks = True
                for when in CLOCKS:
                    plan = self.plan()
                    plan["steps"][0].update(do="update", when=when)
                    self.both(self.names[0], "POST", "/debate/say", {"answer": {"say": "s", "plan": plan, "cites": []}})
            who = r.choice(self.debate.must_speak()) if r.random() < .95 else r.choice(self.names)
            a = self.answer(who) if self.debate.phase != "over" else {}
            if r.random() > fit:
                a = self.spoil(a)
            out = self.both(who, "POST", "/debate/say", {"answer": a if r.random() < .5 else self.text(a)} if r.random() < .99 else {})
            self.counts["taken" if out.get("accepted") else "refused"] += 1
        rows = [[{**{k: v for k, v in m.items() if k not in ("at", "ts")}} for m in Store(p).messages("d")] for p in self.paths]
        if plain(rows[0]) != plain(rows[1]):
            raise AssertionError("the logs differ")
        Debate(Store(self.paths[1]), "d")  # and the Python can read what j8 wrote
        return self.debate.outcome

    def close(self):
        for h in self.hubs:
            h.shutdown()
        self.store.close()


def main():
    debates, seed = int(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else 1
    counts, ends, bad, began = {"taken": 0, "refused": 0}, {}, 0, time.time()
    for i in range(debates):
        with tempfile.TemporaryDirectory() as folder:
            pair = Pair(random.Random(seed * 1_000_003 + i), folder)
            try:
                o = pair.hold()
                end = "unfinished" if o is None else ("agreed" if o["agreed"] else "not agreed") + f" in round {o['rounds']}"
                ends[end] = ends.get(end, 0) + 1
            except AssertionError as e:
                bad += 1
                print(f"differs: seed {seed} debate {i}: {e}", flush=True)
            finally:
                pair.close()
            for k in counts:
                counts[k] += pair.counts[k]
    print(f"{debates} debates on both hubs in {time.time() - began:.0f} s: {f'{bad} differ' if bad else 'all the same'}; answers {counts}; {dict(sorted(ends.items()))}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
