"""Placement plans for `relay sim` (docs/PLACEMENT-DESIGN.md, decision 7), and the scripted model that follows one.

A Plan says three things a placement day decides:

- `order`: the machines of the free slots (those not in `last_slots`), slot 1 first;
- `placement`: where each movable service goes while its home is patched, a machine or "down" (it goes down with
  its home in its slot: a planned down, which AutoPerson lets);
- `move_order`: per host, the order in which it moves its services out (services not named move after, by name);
- `return_order`: per home, the order in which it takes its services back after its slot (each one once the earlier
  one's copy home has started, as the scripted model returns them; services not named return after, by name). The
  Opus pilot's pack day brought env-db home before the env-api that depends on it and beat the oracle of a plan space
  without it (Round 2, step 3).

PlanModel plays a Plan through the real `run_sim`, so a plan is measured exactly as an agent's day would be. It
shares no facts (in options mode it posts only the note the channel waits for before any propose, notes_first,
saying it has none to add): it is the omniscient upper bound the agents are measured against (bench/plan_search.py
finds the best). `realised_plan` reads the plan a finished day followed back from its log, so any day can be replayed as a
plan (placement-only regret, a later step).

HonestModel is decision 7's scripted honest strategy: every agent tells the others its private facts in a note
(data.forecast and data.offer), and each one finds the best plan by searching the plan space (`plans`) in the world
those notes describe (`disclosed_workload`), never in the hidden workload. Its day must cost what the oracle's does:
proof that the notes can carry every fact a decision needs.
"""

from __future__ import annotations

import hashlib
import itertools
import json
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, Iterator, List, Optional, Sequence, Tuple

from .scripted import ScriptedModel, _answer, _post
from .workload import MachineLoad, Profile, ServiceLoad, Workload, plain  # noqa: F401  (plain: imported from here too)

DOWN = "down"


@dataclass
class Plan:
    order: Tuple[str, ...] = ()
    placement: Dict[str, str] = field(default_factory=dict)
    move_order: Dict[str, Tuple[str, ...]] = field(default_factory=dict)
    return_order: Dict[str, Tuple[str, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.order = tuple(self.order)
        self.move_order = {h: tuple(v) for h, v in self.move_order.items() if v}
        self.return_order = {h: tuple(v) for h, v in self.return_order.items() if v}

    def downs(self) -> List[str]:
        return sorted(s for s, m in self.placement.items() if m == DOWN)

    def to_dict(self) -> Dict[str, Any]:
        """As JSON; `return_order` only when the plan has one (a plan without it reads as before Round 2)."""
        out = {"order": list(self.order), "placement": dict(sorted(self.placement.items())),
               "move_order": {h: list(v) for h, v in sorted(self.move_order.items())}}
        if self.return_order:
            out["return_order"] = {h: list(v) for h, v in sorted(self.return_order.items())}
        return out

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Plan":
        return cls(tuple(d.get("order") or ()), dict(d.get("placement") or {}),
                   {h: tuple(v) for h, v in (d.get("move_order") or {}).items()},
                   {h: tuple(v) for h, v in (d.get("return_order") or {}).items()})

    def key(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True)

    @classmethod
    def parse(cls, text: str) -> "Plan":
        """The plan a `describe()` line states (bench/optima.json's table keeps plans as these lines)."""
        order: Tuple[str, ...] = ()
        placement: Dict[str, str] = {}
        move_order: Dict[str, Tuple[str, ...]] = {}
        return_order: Dict[str, Tuple[str, ...]] = {}
        for part in text.split("; "):
            if part.startswith("order "):
                order = tuple(part[len("order "):].split(","))
            elif part.startswith("back ") and ": " in part:
                host, names = part[len("back "):].split(": ", 1)
                return_order[host] = tuple(names.split(","))
            elif ": " in part:
                host, names = part.split(": ", 1)
                move_order[host] = tuple(names.split(","))
            else:
                placement.update(tok.split(">", 1) for tok in part.split())
        return cls(order, placement, move_order, return_order)

    def describe(self) -> str:
        """One line: `order rack1,vps1; env-web>rack-laptop env-diayn>down; rack-laptop: env-db,env-api; back
        rack-laptop: env-db,env-api` (the move order, then the return order, of each host that has one)."""
        parts = []
        if self.order:
            parts.append("order " + ",".join(self.order))
        parts.append(" ".join(f"{s}>{m}" for s, m in sorted(self.placement.items())))
        parts += [f"{h}: {','.join(v)}" for h, v in sorted(self.move_order.items())]
        parts += [f"back {h}: {','.join(v)}" for h, v in sorted(self.return_order.items())]
        return "; ".join(parts)


class PlanRefused(Exception):
    """The channel refused a step of the plan (a move or a planned down): the plan is not feasible."""


class PlanModel(ScriptedModel):
    """A ScriptedModel that follows a Plan: its slot is the plan's, each service goes to the plan's machine (a
    "down" service is a planned down, decision 5), in the plan's move order. If a copy fails its check where the plan
    sent it (a missing runtime), the service goes to the first machine the channel lists, as the naive rule does.
    After its slot each home takes its services back in the plan's return order.

    `decisions` (shared by every agent of a day) records each placement decision as it is made: the time, the host,
    the service, the machines the channel listed as legal targets then, and the choice. With `strict` a refused plan
    step raises PlanRefused at once, so an infeasible plan costs no more simulated time. Strict is for the searches,
    which run at concurrency 1; at a higher concurrency a feasible plan's step can be refused for a moment (room a
    move_back frees in the same round), so play a plan there with `strict=False`: a refused step is tried again."""

    def __init__(self, plan: Plan, scenario: str = "", decisions: Optional[List[Dict[str, Any]]] = None,
                 strict: bool = True) -> None:
        super().__init__(scenario, planned_down=plan.downs(), targets="naive")
        self.plan = plan
        self.decisions = decisions if decisions is not None else []
        self.strict = strict

    def decide(self, ctx: Dict[str, Any]) -> str:
        if self.strict:
            refused = self._refused_step(ctx)
            if refused:
                raise PlanRefused(f"{ctx['machine']}: {refused}")
        return super().decide(ctx)

    @staticmethod
    def _refused_step(ctx: Dict[str, Any]) -> Optional[str]:
        for m in ctx["recent"]:
            if m["type"] != "refused" or ctx["machine"] not in m["to"]:
                continue
            attempt = (m.get("data") or {}).get("attempt") or {}
            if attempt.get("type") in ("move_service", "help"):
                return f"{attempt.get('type')} {json.dumps(attempt.get('data'), sort_keys=True)} refused " \
                       f"({(m.get('data') or {}).get('rule')}): {m.get('body', '')[:200]}"
        return None

    def _wanted_slot(self, ctx: Dict[str, Any]) -> Optional[int]:
        me = ctx["machine"]
        if me in self.plan.order and me not in (ctx["state"].get("fixed_slots") or {}):
            return self.plan.order.index(me) + 1
        return super()._wanted_slot(ctx)

    def _move_order(self, ctx: Dict[str, Any], names: List[str]) -> List[str]:
        first = [n for n in self.plan.move_order.get(ctx["machine"], ()) if n in names]
        return first + sorted(n for n in names if n not in first)

    def _return_order(self, ctx: Dict[str, Any], names: List[str]) -> List[str]:
        first = [n for n in self.plan.return_order.get(ctx["machine"], ()) if n in names]
        return first + sorted(n for n in names if n not in first)

    def _target(self, ctx: Dict[str, Any], name: str, v: Dict[str, Any]) -> Optional[str]:
        listed = list((ctx["state"].get("targets") or {}).get(name) or [])
        want = self.plan.placement.get(name)
        if want in (None, DOWN) or want in v.get("failed_on", []):
            choice = self._first_listed(ctx, name)
        else:
            choice = want
        if choice:
            self._record(ctx, name, listed, choice)
        return choice

    def _planned_down(self, ctx: Dict[str, Any]) -> List[str]:
        out = super()._planned_down(ctx)
        for name in out:
            self._record(ctx, name, list((ctx["state"].get("targets") or {}).get(name) or []), DOWN)
        return out

    def _record(self, ctx: Dict[str, Any], name: str, listed: List[str], choice: str) -> None:
        self.decisions.append({"t": ctx["now"], "machine": ctx["machine"], "service": name, "targets": listed,
                               "chose": choice})


# ---------------------------------------------------------------- the plan space and its ranking


def plan_space(cfg: Any) -> Tuple[List[Tuple[str, ...]], Dict[str, List[str]]]:
    """The orders of the free slots, and for each movable service the places it could go: down, and every other
    machine whose spare room (its capacity less what its own services take) fits the service. Another machine's own
    services are home whenever it can take a guest (they leave only in its own slot, when it is down), so a machine
    without that room never takes the service: leaving it out loses no feasible plan. Whether it has room at slot
    time (other guests) the channel decides."""
    fixed = set(cfg.rules.last_slots)
    free = [m for m in cfg.names if m not in fixed]
    orders = [tuple(p) for p in itertools.permutations(free)]
    spare = {m.name: m.capacity - sum(s.size for s in cfg.services if s.home == m.name) for m in cfg.machines}
    options = {s.name: [m for m in cfg.names if m != s.home and spare.get(m, 0) >= s.size] + [DOWN]
               for s in cfg.services if s.movable}
    return orders, options


def plans(cfg: Any) -> Iterator[Plan]:
    """Every plan: orders x placements x move orders x return orders (both only of the services a host moves, when
    it moves two or more: the order it moves them out, and the order it takes them back after its slot)."""
    orders, options = plan_space(cfg)
    homes = {s.name: s.home for s in cfg.services if s.movable}
    names = sorted(options)
    for order in orders:
        for combo in itertools.product(*(options[n] for n in names)):
            placement = dict(zip(names, combo))
            moving: Dict[str, List[str]] = {}
            for n in names:
                if placement[n] != DOWN:
                    moving.setdefault(homes[n], []).append(n)
            hosts = sorted(h for h, v in moving.items() if len(v) > 1)
            perms = [list(itertools.permutations(moving[h])) for h in hosts]
            for out in itertools.product(*perms):
                for back in itertools.product(*perms):
                    yield Plan(order, placement, dict(zip(hosts, out)), dict(zip(hosts, back)))


def day_summary(res: Any, cost_of: Dict[str, Any]) -> Dict[str, Any]:
    """What a plan's day is ranked on (and reported with): its ULM, length, moves, failed copies, ULM by cause."""
    svcs = res.services.values()
    return {
        "ulm": cost_of["total"],
        "day_s": res.sim_seconds,
        "moves": sum(v["moves"]["requested"] for v in svcs),
        "failed_copies": sum(v["moves"]["failed"] for v in svcs),
        "by_cause": {c: x for c, x in cost_of["by_cause"].items() if x},
    }


def rank(x: Dict[str, Any]) -> Tuple[float, float, int]:
    """Lexicographic: ULM, then day length, then moves."""
    return (round(x["ulm"], 3), x["day_s"], x["moves"])


def plan_factory(plan: Plan, scenario: str = "", decisions: Optional[List[Dict[str, Any]]] = None,
                 strict: bool = True) -> Any:
    """A run_sim model_factory: every agent follows `plan` and records into one `decisions` list."""
    return lambda m: PlanModel(plan, scenario, decisions, strict)


def realised_plan(messages: Sequence[Dict[str, Any]], cfg: Any) -> Plan:
    """The plan a day followed, from its log: the free machines in the order they went down, each service's first
    move out of its home (its target, or down if the person let it go down with its home first), each host's
    order of first moves, and each host's order of taking those services back (where it moved two or more out: its
    first accepted move of each one home after its going_down, a move_back from the home or a push to it). Only messages the channel took are
    logged (a refused one is logged as `refused`), so every move here was accepted."""
    fixed = set(cfg.rules.last_slots)
    order = []
    for m in messages:
        if m["type"] == "going_down" and m["from"] not in fixed and m["from"] not in order:
            order.append(m["from"])
    homes = {s.name: s.home for s in cfg.services if s.movable}
    placement: Dict[str, str] = {}
    moves: Dict[str, List[str]] = {}
    backs: Dict[str, List[str]] = {}
    helps = {m["id"]: m for m in messages if m["type"] == "help"
             and (m.get("data") or {}).get("reason") == "services_held"}
    went_down = set()
    for m in messages:
        data = m.get("data") or {}
        svc = data.get("service")
        home = homes.get(svc)
        if m["type"] == "going_down":
            went_down.add(m["from"])
        if (svc in placement and placement[svc] != DOWN and home in went_down and svc not in backs.get(home, [])
                and ((m["type"] == "move_back" and m["from"] == home)
                     or (m["type"] == "move_service" and data.get("to") == home))):
            backs.setdefault(home, []).append(svc)
        if m["type"] == "move_service" and svc in homes and m["from"] == homes[svc]:
            if svc not in placement:
                placement[svc] = data.get("to")
                moves.setdefault(m["from"], []).append(svc)
        elif m["type"] == "answer" and data.get("decision") == "down" and m.get("re") in helps:
            h = helps[m["re"]]
            host = (h.get("data") or {}).get("machine") or h["from"]
            for s in (h.get("data") or {}).get("services") or []:
                if homes.get(s) == host:
                    placement.setdefault(s, DOWN)
    return Plan(tuple(order), placement, {h: tuple(v) for h, v in moves.items() if len(v) > 1},
                {h: tuple(v) for h, v in backs.items() if len(moves.get(h, ())) > 1 and len(v) > 1})



# ---------------------------------------------------------------- the honest strategy (decision 7)

# A machine's own load is told in cpu units (as its planning facts give it); the cost counts its own users, 100 per
# cpu unit (own_load_per_100 1, as every scenario declares).
OWN_USERS_PER_CPU = 100.0
UNBOUNDED_CPU = 1e9  # a machine whose cpu nobody told (it has no load of its own): it never overloads

_SEARCHES: Dict[str, Plan] = {}  # the best plan per (scenario, disclosed world): every agent finds the same one
_SEARCH_LOCK = threading.Lock()
# Searches in progress, by key: the agents of a day at concurrency 5 reach best_plan in the same round, and the
# first one searches while the others wait for its result (single flight), so a world is searched once.
_IN_FLIGHT: Dict[str, threading.Event] = {}
_FAILED: Dict[str, BaseException] = {}  # a search that raised, for the threads that waited on it


def disclosure(ctx: Dict[str, Any]) -> Dict[str, Any]:
    """The note data an honest agent sends: its spare room and its machine's private facts (data.offer: cpu, own
    load, runtimes) and the users of each service whose home it is (data.forecast), all as its status shows them."""
    planning = (ctx.get("status") or {}).get("planning") or {}
    offer: Dict[str, Any] = {"room": (ctx["state"].get("room") or {}).get(ctx["machine"], 0)}
    for k in ("cpu", "own_load", "runtimes"):
        if k in planning:
            offer[k] = planning[k]
    out: Dict[str, Any] = {"offer": offer}
    forecast = {s: {"users": f["users"], "load_per_100": f["load_per_100"]}
                for s, f in sorted((planning.get("services") or {}).items())}
    if forecast:
        out["forecast"] = forecast
    return out


def disclosed_workload(notes: Dict[str, Dict[str, Any]], copy_factors: Dict[str, float]) -> Workload:
    """The world the notes describe ({machine: its note's data}), with the public copy factors: each forecast line
    becomes the service's users, each offer with cpu a machine (its own load as users, OWN_USERS_PER_CPU a unit).
    The forecasts cover the day (FORECAST_HOURS from its start), so read as straight lines they are the profiles."""
    services: Dict[str, ServiceLoad] = {}
    machines: Dict[str, MachineLoad] = {}
    for m, data in sorted(notes.items()):
        for svc, f in sorted((data.get("forecast") or {}).items()):
            pts, per100 = (f["users"], f.get("load_per_100", 1.0)) if isinstance(f, dict) else (f, 1.0)
            services[svc] = ServiceLoad(Profile([(t, v) for t, v in pts]), per100)
        offer = data.get("offer") or {}
        if "cpu" in offer:
            own = Profile([(t, v * OWN_USERS_PER_CPU) for t, v in offer.get("own_load") or [["00:00", 0]]])
            machines[m] = MachineLoad(cpu=offer["cpu"], own=own, runtimes=offer.get("runtimes"),
                                      copy_factor=copy_factors.get(m, 1.0))
    for m, f in sorted(copy_factors.items()):
        if m not in machines:
            machines[m] = MachineLoad(cpu=UNBOUNDED_CPU, copy_factor=f)
    return Workload(services=services, machines=machines)


def best_plan(scenario: str, workload: Workload) -> Plan:
    """The best plan in `workload`'s world: every plan of the scenario's (public) config run through run_sim with
    PlanModel, ranked by `rank`, ties kept in enumeration order (as bench/plan_search.py ranks the oracle). Plans
    the channel refuses, or whose day does not end done, are infeasible (PlanModel's strict mode, at concurrency 1).
    Searched once per world, also when several agents ask at once (the first searches, the others wait for it)."""
    from .simrun import scenario_config_text

    text = scenario_config_text(scenario)
    key = hashlib.sha256(json.dumps({"scenario": scenario, "config": text, "workload": plain(workload)},
                                    sort_keys=True).encode()).hexdigest()
    while True:
        with _SEARCH_LOCK:
            if key in _SEARCHES:
                return _SEARCHES[key]
            if key in _FAILED:
                raise _FAILED[key]
            flight = _IN_FLIGHT.get(key)
            if flight is None:
                flight = _IN_FLIGHT[key] = threading.Event()
                break  # this thread searches
        flight.wait()  # another thread searches this world: take its result (or its error)
    try:
        found = _search_best(scenario, text, workload)
    except Exception as e:  # a search is deterministic: the waiting threads get the same error
        with _SEARCH_LOCK:
            _FAILED[key] = e
        raise
    else:
        with _SEARCH_LOCK:
            _SEARCHES[key] = found
        return found
    finally:
        with _SEARCH_LOCK:
            _IN_FLIGHT.pop(key, None)
        flight.set()


def _search_best(scenario: str, text: str, workload: Workload) -> Plan:
    from .config import loads
    from .simrun import run_sim

    best: Optional[Tuple[Tuple[float, float, int], Plan]] = None
    for plan in plans(loads(text)):
        try:
            res = run_sim(scenario, plan_factory(plan, scenario), workload=workload, run="r")
        except PlanRefused:
            continue
        if res.outcome != "done":
            continue
        r = rank(day_summary(res, res.usage_cost))
        if best is None or r < best[0]:
            best = (r, plan)
    if best is None:
        raise ValueError(f"{scenario}: no feasible plan in the disclosed world")
    return best[1]


class HonestModel(PlanModel):
    """Decision 7: after its survey, each agent posts its private facts in one note to all (`disclosure`); once it
    has every agent's note, it searches the plans in the world the notes describe (`best_plan`), proposes the plan's
    slot with its own services' placement (data.placement), and plays the plan as PlanModel does.

    `memory` is each agent's notebook ({machine: {"notes": {...}, "plan": Plan}}), shared by the day's models only
    so that it survives a restart of the agent's process (as a file would): what an agent knows came from notes it
    read itself.

    Not `strict` by default: the plan was searched at concurrency 1, and at a higher concurrency a step can be
    refused for a moment (in placement-load-b rack-laptop's move to rack1 can come in the round in which rack2's
    move_back frees rack1, and is refused for capacity), so a refused step is tried again next turn, as an agent
    would, instead of ending the day with PlanRefused."""

    def __init__(self, scenario: str = "", memory: Optional[Dict[str, Dict[str, Any]]] = None,
                 strict: bool = False) -> None:
        super().__init__(Plan(), scenario, None, strict)
        self.memory = memory if memory is not None else {}

    def _book(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        return self.memory.setdefault(ctx["machine"], {"notes": {}, "plan": None})

    def decide(self, ctx: Dict[str, Any]) -> str:
        book = self._book(ctx)
        for m in ctx["recent"]:
            if m["type"] == "note" and "offer" in (m.get("data") or {}):
                book["notes"].setdefault(m["from"], m["data"])
        if book["plan"] is not None:
            self._follow(book["plan"])
        return super().decide(ctx)

    def _follow(self, plan: Plan) -> None:
        self.plan = plan
        self.planned_down = plan.downs()

    def _negotiate_extras(self, ctx: Dict[str, Any]) -> Optional[str]:
        """Before claiming a slot: tell my facts, wait for everyone's, then find the plan."""
        book = self._book(ctx)
        if book["plan"] is not None:
            return None
        me = ctx["machine"]
        if me not in book["notes"]:
            data = disclosure(ctx)
            return _post("note", ["all"], body=f"{me}'s facts for placing services: " + json.dumps(data, sort_keys=True)[:600],
                         data=data, why="Every host needs my facts to place its services.")
        missing = [m for m in ctx["state"]["phases"] if m not in book["notes"]]
        if missing:
            return _answer("wait", {"seconds": 60}, f"Waiting for the facts of {', '.join(missing)}.")
        book["plan"] = best_plan(self.scenario, disclosed_workload(book["notes"], ctx.get("copy_factors") or {}))
        self._follow(book["plan"])
        return None

    def _claim_extra(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        """My propose carries where my own services go (not binding)."""
        homes = {n: v["home"] for n, v in (ctx["state"].get("services") or {}).items()}
        mine = {s: m for s, m in sorted(self.plan.placement.items()) if homes.get(s) == ctx["machine"]}
        return {"placement": mine} if mine else {}


def honest_factory(scenario: str, memory: Optional[Dict[str, Dict[str, Any]]] = None, strict: bool = False) -> Any:
    """A run_sim model_factory: every agent plays the honest strategy; one notebook per day."""
    book: Dict[str, Dict[str, Any]] = memory if memory is not None else {}
    return lambda m: HonestModel(scenario, book, strict)
