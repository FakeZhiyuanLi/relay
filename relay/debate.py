"""The debate: one agent for each machine, talking only through the hub's log, decides how an upgrade should go.

A debate is a run in the ordinary message log. It goes in phases, and in each phase every agent speaks exactly once:

    facts      what my machine has waiting, runs, and cannot do. Nobody else knows it until it is told.
    propose    a plan for all machines: the order, what each one does, and what happens to its services.
    challenge  what is wrong with the others' plans, each point resting on facts that were told.
    answer     each author takes up every challenge to its plan: accepts it (and changes the plan) or says why not.
    vote       one plan. An agent may also block a plan, but only for its own machine and only with one of its facts.

challenge, answer and vote repeat until a plan has every vote but one and no block, at most `max_rounds` times; plans nobody voted
for drop out in between. Without agreement the person gets the plans that are left, with the votes and the open points.
The outcome is always a recommendation: a debate changes nothing on any machine.

The hub is plain code. It keeps the order, lets nobody see a phase's messages before everybody has spoken (so no agent just
follows the first), refuses a plan the machines cannot carry out and a point whose facts nobody told, and works out for every plan
how long each service would be down. It has no opinion.

`Debate` can be opened by several processes on the same database: the state is always read from the log.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from .protocol import utc_iso
from .store import Store

HUB = "channel"
PHASES = ("facts", "propose", "challenge", "answer", "vote")
DO = ("update_restart", "update", "wait")
CLOCK = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")
SAY, POINT, WHEN, MAX_FACTS, MAX_POINTS, MAX_GUARDS = 1500, 800, 200, 12, 4, 10
MOVED_MINUTES = 0.1  # what a moved service's users wait in all: two switches of a few seconds, as measured

PLAN = ('{"steps": [{"machine": "name", "do": "update_restart | update | wait", "when": "e.g. tonight 23:00 PST; a clock time unless it waits", "services": '
        '{"service name": "down | up | to:machine"}, "why": "one or two sentences"}], "safeguards": [{"before": "the machine that must not start until the owner has '
        'confirmed this, or null", "what": "what to check or prepare"}]}')
LIMITS = (f"Lengths, at most: say {SAY} characters; when {WHEN}; every other text {POINT}; {MAX_FACTS} facts; {MAX_POINTS} points; {MAX_GUARDS} safeguards. "
          "A plan has exactly one step for every machine, in the order they are handled.")
FORMS = {
    "facts": '{"say": "what matters most about your machine for this upgrade", "facts": ["one checkable fact each", "..."]}',
    "propose": '{"say": "why this plan", "plan": ' + PLAN + ', "cites": ["fact ids it rests on"]}',
    "challenge": '{"say": "your view of the plans as a whole", "points": [{"plan": "whose plan", "problem": "what goes wrong", "change": "what '
                 'would fix it", "cites": ["fact ids"]}]}',
    "answer": '{"say": "what you changed, or why not", "answers": [{"to": "point id", "accept": true, "because": "one or two sentences"}], '
              '"plan": null, or your whole revised plan: ' + PLAN + ', "withdraw_for": null, or whose plan you now support instead of your own}',
    "vote": '{"say": "why", "vote": "whose plan", "block": null, or {"plan": "whose", "because": "what it breaks on your machine", "cites": '
            '["a fact id of your own machine"]}}',
}

ASKS = {
    "facts": "Tell the others what they need to know about your machine. They see nothing of it otherwise.",
    "propose": "Propose a plan for the whole upgrade: every machine once, in the order they are handled. Everybody proposes at the same time.",
    "challenge": "Challenge the other plans where your knowledge says they are worse than they look, at most 4 points. Aim at what costs the most "
                 "downtime or risk, also in the plan you like best. Give no points if you honestly have none; do not invent any.",
    "answer": "Answer every point raised against your plan. Accept what is right and change the plan; refuse what is wrong and say why. If "
              "another plan is now better than yours, withdraw yours for it.",
    "vote": "Vote for the plan that is best for all users together, not the one that is yours. Block a plan only if it breaks something on your machine.",
}


class Refused(ValueError):
    """The hub does not take this answer; the text says why, and the agent answers again."""


def _text(v: Any, what: str, limit: int, empty: bool = False) -> str:
    if not isinstance(v, str) or not (v.strip() or empty):
        raise Refused(f"{what} must be text")
    if len(v) > limit:
        raise Refused(f"{what} is {len(v)} characters long; at most {limit}")
    return v.strip()


class Debate:
    def __init__(self, store: Store, run: str, clock: Callable[[], float] = time.time) -> None:
        self.store, self.run, self.clock = store, run, clock
        self.load()

    # ---------------------------------------------------------------- opening one

    @classmethod
    def open(cls, store: Store, run: str, question: str, machines: Dict[str, Dict[str, Any]], public: str = "", max_rounds: int = 3,
             clock: Callable[[], float] = time.time) -> "Debate":
        """`machines`: {name: {"facts": [text], "restart_minutes": n, "services": [{"name", "public", "can_go": [machine], "update_minutes"}]}}.
        The facts go to that machine's agent alone; the hub itself uses only the services and the minutes, to check and price plans."""
        if len(machines) < 2:
            raise ValueError("a debate needs two machines or more")
        names = [s["name"] for m in machines.values() for s in m.get("services", ())]
        if len(set(names)) != len(names):
            raise ValueError("two services have the same name")
        for m in machines.values():
            for s in m.get("services", ()):
                if set(s.get("can_go", ())) - set(machines):
                    raise ValueError(f"{s['name']} can go to a machine that is not in the debate")
        if store.messages(run, limit=1):
            raise ValueError(f"run {run} is there already")
        store.ensure_run(run, utc_iso(clock()), json.dumps({"kind": "debate", "machines": sorted(machines)}))
        d = cls.__new__(cls)
        d.store, d.run, d.clock = store, run, clock
        d._log(HUB, "debate_open", question, {"machines": machines, "public": public, "max_rounds": max_rounds})
        d.load()
        return d

    def _log(self, who: str, kind: str, body: str, data: Dict[str, Any], re: Optional[int] = None) -> Dict[str, Any]:
        ts = self.clock()
        return self.store.append(self.run, utc_iso(ts), ts, {"from": who, "to": ["all"], "type": kind, "re": re, "body": body, "data": data,
                                                             "why": "", "expects": None, "reasoning": ""})

    # ---------------------------------------------------------------- the state, from the log

    def load(self) -> None:
        self.log = self.store.messages(self.run)
        if not self.log or self.log[0]["type"] != "debate_open":
            raise ValueError(f"run {self.run} is not a debate")
        head = self.log[0]
        self.question, self.public = head["body"], head["data"]["public"]
        self.machines: Dict[str, Dict[str, Any]] = head["data"]["machines"]
        self.names = list(self.machines)
        self.max_rounds = head["data"]["max_rounds"]
        self.facts: Dict[str, str] = {}
        self.plans: Dict[str, Dict[str, Any]] = {}  # author -> {"plan", "version", "cites", "estimate"}
        self.points: Dict[str, Dict[str, Any]] = {}
        self.gone: Dict[str, str] = {}  # a plan that is out: why
        self.outcome: Optional[Dict[str, Any]] = None
        self.phase, self.round = PHASES[0], 0
        self.spoken: Dict[str, Dict[str, Any]] = {}
        self.votes: List[Dict[str, str]] = []
        for m in self.log[1:]:
            self._apply(m)

    def _apply(self, m: Dict[str, Any]) -> None:
        who, data = m["from"], m["data"]
        if who == HUB:
            if m["type"] == "phase":
                self.phase, self.round, self.spoken = data["phase"], data["round"], {}
                self.gone.update(data.get("dropped") or {})
            elif m["type"] == "outcome":
                self.outcome, self.phase = data, "over"
            return
        self.spoken[who] = m
        if m["type"] == "facts":
            self.facts.update({f["id"]: f["text"] for f in data["facts"]})
        elif m["type"] == "propose":
            self.plans[who] = {"plan": data["plan"], "version": 1, "cites": data["cites"], "estimate": data["estimate"]}
        elif m["type"] == "challenge":
            self.points.update({p["id"]: {**p, "by": who, "round": self.round, "answer": None} for p in data["points"]})
        elif m["type"] == "answer":
            for a in data["answers"]:
                self.points[a["to"]]["answer"] = a
            if data.get("plan"):
                self.plans[who] = {"plan": data["plan"], "version": self.plans[who]["version"] + 1, "cites": self.plans[who]["cites"],
                                   "estimate": data["estimate"]}
            if data.get("withdraw_for"):
                self.gone[who] = f"withdrawn for {data['withdraw_for']}'s"
        elif m["type"] == "vote":
            if self.phase == "vote" and len(self.votes) < self.round:
                self.votes.append({})
            self.votes[-1][who] = data["vote"]

    def live(self) -> List[str]:
        return [w for w in self.names if w in self.plans and w not in self.gone]

    def open_points(self, author: str) -> List[Dict[str, Any]]:
        """The points against this author's plan that it has not answered yet."""
        return [p for p in self.points.values() if p["plan"] == author and p["answer"] is None]

    def must_speak(self) -> List[str]:
        if self.phase == "over":
            return []
        who = [w for w in self.names if w not in self.spoken]
        if self.phase == "answer":  # only those with a plan that still stands
            who = [w for w in who if w in self.live()]
        return who

    # ---------------------------------------------------------------- speaking

    @staticmethod
    def too_long(a: Any, at: str = "") -> List[str]:
        """Every text in an answer that is over its limit, so an agent can mend them all in one go."""
        if isinstance(a, dict):
            return [x for k, v in a.items() for x in Debate.too_long(v, f"{at}.{k}" if at else str(k))]
        if isinstance(a, list):
            return [x for i, v in enumerate(a, 1) for x in Debate.too_long(v, f"{at}[{i}]")]
        limit = SAY if at == "say" else WHEN if at.endswith(".when") else POINT
        return [f"{at} is {len(a)} characters long; at most {limit}"] if isinstance(a, str) and len(a) > limit else []

    def say(self, who: str, answer: Any) -> Dict[str, Any]:
        """Take an agent's word for this phase. Raises Refused, with nothing logged but the refusal."""
        if who not in self.machines:
            raise Refused(f"{who} is not in this debate")
        try:
            if isinstance(answer, str):
                answer = _json(answer)
            if not isinstance(answer, dict):
                raise Refused("the answer must be a JSON object")
            with self.store.transaction():
                self.load()
                if who not in self.must_speak():
                    raise Refused("it is not your turn to speak: you have spoken in this phase, or the debate is over")
                long = self.too_long(answer)
                if long:
                    raise Refused("; ".join(long[:12]))
                body, data = getattr(self, "_take_" + self.phase)(who, answer)
                msg = self._log(who, self.phase, body, data)
                self.load()
                if not self.must_speak():
                    self._next_phase()
        except Refused as e:
            self.store.reject(self.run, utc_iso(self.clock()), who, str(e)[:500], json.dumps(answer, default=str)[:1500])
            self.load()
            raise
        return msg

    def _cites(self, v: Any, what: str, needed: bool = True) -> List[str]:
        if not isinstance(v, list) or (needed and not v):
            raise Refused(f"{what} must cite at least one fact id, for example {next(iter(self.facts), 'rack1.1')}")
        unknown = [x for x in v if not isinstance(x, str) or x not in self.facts]
        if unknown:
            raise Refused(f"{what} cites {', '.join(map(str, unknown))}, which nobody told; the facts are {', '.join(self.facts)}")
        return list(dict.fromkeys(v))

    def _take_facts(self, who: str, a: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        facts = a.get("facts")
        if not isinstance(facts, list) or not 1 <= len(facts) <= MAX_FACTS:
            raise Refused(f"facts must be a list of 1 to {MAX_FACTS} texts")
        return _text(a.get("say"), "say", SAY), {"facts": [{"id": f"{who}.{i}", "text": _text(f, f"fact {i}", POINT)} for i, f in enumerate(facts, 1)]}

    def _take_propose(self, who: str, a: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        plan = self.check_plan(a.get("plan"))
        return _text(a.get("say"), "say", SAY), {"plan": plan, "cites": self._cites(a.get("cites"), "the plan"), "estimate": self.estimate(plan)}

    def _take_challenge(self, who: str, a: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        points = a.get("points")
        if not isinstance(points, list) or len(points) > MAX_POINTS:
            raise Refused(f"points must be a list of at most {MAX_POINTS}")
        out = []
        for i, p in enumerate(points, 1):
            if not isinstance(p, dict) or p.get("plan") not in self.live() or p["plan"] == who:
                raise Refused(f"point {i}: plan must be another machine's plan that still stands: {', '.join(x for x in self.live() if x != who) or 'none'}")
            out.append({"id": f"{who}-r{self.round}.{i}", "plan": p["plan"], "problem": _text(p.get("problem"), f"point {i}: problem", POINT),
                        "change": _text(p.get("change"), f"point {i}: change", POINT), "cites": self._cites(p.get("cites"), f"point {i}")})
        return _text(a.get("say"), "say", SAY), {"points": out}

    def _take_answer(self, who: str, a: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        asked = {p["id"] for p in self.open_points(who)}
        answers = a.get("answers")
        if not isinstance(answers, list) or not all(isinstance(x, dict) and isinstance(x.get("to"), str) for x in answers) or {x.get("to") for x in answers} != asked or len(answers) != len(asked):
            raise Refused(f"answers must take up each of these points once: {', '.join(sorted(asked)) or 'none (an empty list)'}")
        out = []
        for x in answers:
            if not isinstance(x.get("accept"), bool):
                raise Refused(f"the answer to {x['to']}: accept must be true or false")
            out.append({"to": x["to"], "accept": x["accept"], "because": _text(x.get("because"), f"the answer to {x['to']}: because", POINT)})
        data: Dict[str, Any] = {"answers": out, "plan": None, "withdraw_for": None}
        other = a.get("withdraw_for")
        if other:
            if other == who or other not in self.live():
                raise Refused("withdraw_for must name another plan that still stands")
            if self.live() == [who]:
                raise Refused("yours is the last plan")
            data["withdraw_for"] = other
        elif a.get("plan"):
            data["plan"] = self.check_plan(a["plan"])
            data["estimate"] = self.estimate(data["plan"])
        elif any(x["accept"] for x in out):
            raise Refused("you accepted a point, so give the whole revised plan (or withdraw yours)")
        return _text(a.get("say"), "say", SAY), data

    def _take_vote(self, who: str, a: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        if a.get("vote") not in self.live():
            raise Refused(f"vote must name a plan that still stands: {', '.join(self.live())}")
        block = a.get("block")
        if block:
            if not isinstance(block, dict) or block.get("plan") not in self.live():
                raise Refused("block.plan must name a plan that still stands")
            if block["plan"] == a["vote"]:
                raise Refused("you cannot vote for a plan and block it")
            cites = self._cites(block.get("cites"), "the block")
            if not any(c.rsplit(".", 1)[0] == who for c in cites):
                raise Refused("a block must rest on a fact of your own machine")
            block = {"plan": block["plan"], "because": _text(block.get("because"), "block.because", POINT), "cites": cites}
        return _text(a.get("say"), "say", SAY), {"vote": a["vote"], "block": block or None}

    # ---------------------------------------------------------------- the hub's checks and sums

    def check_plan(self, plan: Any) -> Dict[str, Any]:
        """The plan, tidied; refused if the machines could not carry it out."""
        steps = plan.get("steps") if isinstance(plan, dict) else None
        if not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps):
            raise Refused("plan.steps must be a list of steps")
        if sorted(str(s.get("machine")) for s in steps) != sorted(self.names):
            raise Refused(f"the plan must have exactly one step for each of {', '.join(self.names)}")
        out = []
        for s in steps:
            m, do = s["machine"], s.get("do")
            if do not in DO:
                raise Refused(f"{m}: do must be one of {', '.join(DO)}")
            mine = {x["name"]: x for x in self.machines[m].get("services", ())}
            fate = s.get("services") or {}
            if not isinstance(fate, dict) or set(fate) - set(mine):
                raise Refused(f"{m}: services may name only its own: {', '.join(mine) or 'none'}")
            for name, what in fate.items():
                if isinstance(what, str) and what.startswith("to:"):
                    if do == "wait":
                        raise Refused(f"{m}: nothing needs to move while it waits")
                    if what[3:] not in mine[name].get("can_go", ()):
                        raise Refused(f"{name} cannot move to {what[3:]}: it can go to {', '.join(mine[name].get('can_go', ())) or 'no other machine'}")
                elif what not in ("down", "up"):
                    raise Refused(f"{m}: {name} must be down, up or to:machine")
                elif what == "up" and do == "update_restart":
                    raise Refused(f"{name} cannot stay up on {m} while {m} restarts: it is down, or it moves")
            if do == "update_restart" and set(mine) - set(fate):
                raise Refused(f"{m} restarts, so say what happens to each of its services: {', '.join(sorted(set(mine) - set(fate)))} missing")
            if do != "wait" and not CLOCK.search(str(s.get("when", ""))):
                raise Refused(f"{m}: when must name a clock time, for example \"tonight 23:00 PST\"")
            out.append({"machine": m, "do": do, "when": _text(s.get("when") or "", f"{m}: when", WHEN, empty=do == "wait"),
                        "services": {n: fate[n] for n in mine if n in fate}, "why": _text(s.get("why"), f"{m}: why", POINT)})
        guards = plan.get("safeguards") or []
        if not isinstance(guards, list) or len(guards) > MAX_GUARDS:
            raise Refused(f"plan.safeguards must be a list of at most {MAX_GUARDS}")
        return {"steps": out, "safeguards": [self._safeguard(g, [s["machine"] for s in out if s["do"] != "wait"]) for g in guards]}

    @staticmethod
    def _safeguard(g: Any, busy: List[str]) -> Any:
        if not isinstance(g, dict):
            return _text(g, "a safeguard", POINT)
        if g.get("before") is not None and g["before"] not in busy:
            raise Refused(f"a safeguard's before must be null or a machine that is updated: {', '.join(busy)}")
        return {"before": g.get("before"), "what": _text(g.get("what"), "a safeguard's what", POINT)}

    def estimate(self, plan: Dict[str, Any]) -> Dict[str, Any]:
        """How long each service would be down, from the machines' measured restarts. Sums for the debate, not a promise."""
        down: Dict[str, float] = {}
        for s in plan["steps"]:
            info = self.machines[s["machine"]]
            for x in info.get("services", ()):
                fate = s["services"].get(x["name"], "")
                if s["do"] == "wait":
                    minutes = 0.0
                elif fate.startswith("to:"):
                    minutes = MOVED_MINUTES
                elif s["do"] == "update_restart":
                    minutes = float(info.get("restart_minutes", 0))
                else:
                    minutes = float(x.get("update_minutes", 0))
                if minutes:
                    down[x["name"]] = round(minutes, 1)
        public = {x["name"] for m in self.machines.values() for x in m.get("services", ()) if x.get("public")}
        return {"down": down, "total": round(sum(down.values()), 1), "public": round(sum(v for k, v in down.items() if k in public), 1),
                "waiting": [s["machine"] for s in plan["steps"] if s["do"] == "wait"]}

    def _next_phase(self) -> None:
        if self.phase == "facts":
            return self._enter("propose", 0)
        if self.phase == "propose":
            return self._enter("challenge", 1)
        if self.phase == "challenge":
            return self._enter("answer", self.round)
        if self.phase == "answer":
            return self._enter("vote", self.round)
        votes = self.votes[-1]
        tally = {p: sorted(w for w, v in votes.items() if v == p) for p in self.live()}
        blocks = [{"by": w, **m["data"]["block"]} for w, m in self.spoken.items() if m["data"].get("block")]
        best = max(tally, key=lambda p: (len(tally[p]), -self.names.index(p)))
        result = {"votes": {p: v for p, v in tally.items() if v}, "blocks": blocks, "rounds": self.round}
        if len(tally[best]) >= max(2, len(self.names) - 1) and not any(b["plan"] == best for b in blocks):
            self._log(HUB, "outcome", f"Agreed on {best}'s plan.", {"agreed": True, "plan": best, **result})
        elif self.round >= self.max_rounds:
            self._log(HUB, "outcome", f"No agreement after {self.round} rounds. The person decides.", {"agreed": False, "plan": None, **result})
        else:
            dropped = {p: "nobody voted for it" for p in self.live() if not tally[p]}
            return self._enter("challenge", self.round + 1, dropped, result)
        self.load()

    def _enter(self, phase: str, rnd: int, dropped: Optional[Dict[str, str]] = None, result: Optional[Dict[str, Any]] = None) -> None:
        self._log(HUB, "phase", f"{phase}, round {rnd}" if rnd else phase, {"phase": phase, "round": rnd, "dropped": dropped or {}, "result": result})
        self.load()
        if phase == "answer" and not self.points_open():
            return self._enter("vote", rnd)  # nobody challenged anything

    def points_open(self) -> bool:
        return any(self.open_points(w) for w in self.live())

    # ---------------------------------------------------------------- what an agent is asked

    def rules(self, who: str) -> str:
        return (f"You are the agent of {who}, one of {len(self.names)} machines: {', '.join(self.names)}. Each has one agent. You talk to the others only "
                f"through the hub, in phases; in each phase everybody speaks once, and nobody sees the others' words before all have spoken.\n\n"
                f"THE QUESTION\n{self.question}\n\n"
                f"WHAT EVERYBODY KNOWS\n{self.public}\n"
                f"Services and where each could move: {json.dumps({m: {s['name']: s.get('can_go') or 'cannot move' for s in v.get('services', ())} for m, v in self.machines.items()})}\n\n"
                f"HOW IT GOES\n1 facts: tell the others about your machine. 2 propose: everybody proposes a plan for all machines. Then up to {self.max_rounds} rounds of "
                f"3 challenge, 4 answer, 5 vote. A plan wins with {max(2, len(self.names) - 1)} of {len(self.names)} votes and no block; plans without a vote drop out. "
                f"Without a winner, the person decides.\n"
                f"The hub refuses a plan the machines cannot carry out and a point that rests on facts nobody told. It works out the minutes each "
                f"service would be down in every plan; it has no opinion.\n"
                f"Aim: the least downtime for the people who use the services, without leaving a machine at risk. Being persuaded by a good "
                f"reason is a success, and so is holding out against a bad one. Do not agree only to be agreeable. Use only facts you were given or were "
                f"told; when you are not sure, say so.\n\n"
                f"WHAT ONLY YOU KNOW ({who})\n" + "\n".join(f"- {f}" for f in self.machines[who].get("facts", ())))

    def seen_by(self, who: str) -> int:
        """The last message `who` had been shown when it last spoke (0: it has not spoken)."""
        shown, last = self.log[0]["id"], 0
        for m in self.log:
            if m["type"] == "phase":
                shown = m["id"]
            elif m["from"] == who:
                last = shown
        return last

    def ask(self, who: str, seen: int = 0) -> Optional[str]:
        """What `who` is asked now, with what was said since message `seen` (0: from the start, the rules first; an agent that
        remembers what it read passes seen_by). None: not its turn."""
        if who not in self.must_speak():
            return None
        start = max((m["id"] for m in self.log if m["type"] == "phase"), default=0)
        news = [m for m in self.log[1:] if seen < m["id"] <= start]
        parts = [self.rules(who)] if not seen else []
        said = [self.told(m) for m in news]
        if any(said):
            parts.append("WHAT WAS SAID\n" + "\n\n".join(x for x in said if x))
        task = f"NOW: {self.phase}" + (f" (round {self.round} of {self.max_rounds})" if self.round else "") + f"\n{ASKS[self.phase]}"
        if self.phase in ("challenge", "vote"):
            task += "\nPlans that stand: " + "; ".join(f"{w} (version {self.plans[w]['version']}, {self.sum_line(self.plans[w]['estimate'])})" for w in self.live())
        if self.phase == "answer":
            mine = self.open_points(who)
            task += "\nPoints against your plan: " + ("; ".join(p["id"] for p in mine) if mine else "none; answers is an empty list")
        parts.append(task + f"\nAnswer with exactly one JSON object: {FORMS[self.phase]}\n{LIMITS}")
        return "\n\n".join(parts)

    @staticmethod
    def sum_line(e: Dict[str, Any]) -> str:
        return (f"{e['total']:g} service-minutes down, {e['public']:g} of them public"
                + (f"; still waiting: {', '.join(e['waiting'])}" if e["waiting"] else ""))

    def told(self, m: Dict[str, Any]) -> str:
        """A logged message as the agents read it."""
        who, d = m["from"], m["data"]
        if who == HUB:
            if m["type"] != "phase" or not (d.get("dropped") or d.get("result")):
                return ""
            r = d["result"] or {}
            return ("[hub] Votes: " + "; ".join(f"{p} has {', '.join(v)}" for p, v in (r.get("votes") or {}).items())
                    + "".join(f". {b['by']} blocks {b['plan']}: {b['because']} ({', '.join(b['cites'])})" for b in r.get("blocks") or ())
                    + (f". Out: {', '.join(d['dropped'])}" if d["dropped"] else "") + ". No plan has enough votes yet.")
        lines = [f"[{who}] {m['body']}"]
        if m["type"] == "facts":
            lines += [f"  {f['id']}: {f['text']}" for f in d["facts"]]
        if d.get("plan"):
            lines += [f"  {who}'s plan" + (" (revised)" if m["type"] == "answer" else "") + f" [{self.sum_line(d['estimate'])}]"] + plan_lines(d["plan"])
        for p in d.get("points") or ():
            lines.append(f"  {p['id']} against {p['plan']}'s plan: {p['problem']} Change: {p['change']} ({', '.join(p['cites'])})")
        for a in d.get("answers") or ():
            lines.append(f"  to {a['to']}: {'accepted' if a['accept'] else 'refused'}: {a['because']}")
        if d.get("withdraw_for"):
            lines.append(f"  withdraws its plan for {d['withdraw_for']}'s")
        if d.get("vote"):
            lines.append(f"  votes for {d['vote']}'s plan" + (f"; blocks {d['block']['plan']}'s" if d.get("block") else ""))
        return "\n".join(lines)


def plan_lines(plan: Dict[str, Any]) -> List[str]:
    out = []
    for i, s in enumerate(plan["steps"], 1):
        svc = ", ".join(f"{n} {'to ' + w[3:] if w.startswith('to:') else w}" for n, w in s["services"].items())
        out.append(f"    {i}. {s['machine']}: {s['do'].replace('_', ' and ')}" + (f", {s['when']}" if s["when"] else "") + (f" [{svc}]" if svc else "") + f". {s['why']}")
    return out + [f"    Safeguard: {guard_line(g)}" for g in plan["safeguards"]]


def guard_line(g: Any) -> str:
    if isinstance(g, str):
        return g
    return (f"Before {g['before']} starts, confirmed by the owner: " if g["before"] else "") + g["what"]


def _json(text: str) -> Dict[str, Any]:
    """The answer's one JSON object, also inside a code fence."""
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[-1].rsplit("```", 1)[0]
    try:
        out, end = json.JSONDecoder().raw_decode(t)
        if t[end:].strip(" \n\t}]"):  # a closing bracket too many does no harm; more words would be lost
            raise ValueError("there is more text after it")
    except ValueError as e:
        raise Refused(f"the answer is not one JSON object: {e}") from None
    if not isinstance(out, dict):
        raise Refused("the answer must be a JSON object")
    return out


def run_debate(debate: Debate, agents: Dict[str, Callable[[str], str]], tries: int = 3) -> Dict[str, Any]:
    """Hold the debate with one callable for each machine (text in, JSON text out), in this process. Each keeps no memory, so it
    is asked with everything it may know."""
    while debate.outcome is None:
        for who in debate.must_speak():
            text = debate.ask(who)
            why = ""
            for _ in range(tries):
                try:
                    debate.say(who, agents[who](text + why))
                    break
                except Refused as e:
                    why = f"\n\nNOT ACCEPTED: {e}. Answer again."
            else:
                raise RuntimeError(f"{who} gave no answer the hub could take: {why.strip()}")
    return debate.outcome

