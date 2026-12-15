"""`relay sim`: a whole patch day on simulated machines, with the real channel and the real agent loop.

Everything runs in one process on a simulated clock, one agent turn at a time in a fixed order, so a run
with the scripted model is exactly repeatable. With an LLM, only the model's answers vary. An automatic
person approves the schedule and answers Help, and every such intervention is counted.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from .agent import Agent, Model
from .channel import Channel
from .config import Config, loads
from .protocol import PERSON
from .sim import SCENARIOS, SimDriver, SimWorld, homelab, scenario_faults
from .store import Store

# 2026-12-19 05:30 UTC: early enough that rack1's 06:15 backup pull matters.
SIM_START = 1797658200.0

DEFAULT_CONFIG = """
[rules]
max_rounds = 3
message_budget = 80
check_within_s = 900
back_within_s = 2700
approve_within_s = 3600

[[machine]]
name = "rack1"
production = true
checked_by = "vps1"
depends_on = ["vps1", "ms1"]

[[machine]]
name = "vps1"
production = true
checked_by = "rack1"
depends_on = ["ms1"]

[[machine]]
name = "rack2"
checked_by = "rack-laptop"
depends_on = ["ms1"]

[[machine]]
name = "rack-laptop"
checked_by = "rack2"
depends_on = ["ms1"]

[[machine]]
name = "ms1"
checked_by = "rack1"
"""

HUB_MACHINE = "ms1"  # when it is down, the channel and the model are down for everyone


class SimClock:
    def __init__(self, t: float = SIM_START) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += max(0.0, s)

    def advance_to(self, t: float) -> None:
        self.t = max(self.t, t)


class LocalClient:
    """The agent's hub client, in process: same calls as HubClient, no HTTP."""

    def __init__(self, channel: Channel, world: SimWorld, who: str) -> None:
        self.channel = channel
        self.world = world
        self.who = who

    def post(self, message: Dict[str, Any]) -> Dict[str, Any]:
        return self.channel.post(message, self.who)

    def messages(self, after: int = 0, wait: float = 0.0) -> Dict[str, Any]:
        msgs = self.channel.read(self.who, after=after, wait=0.0, limit=100000)
        return {"messages": [_public(m) for m in msgs], "last_id": self.channel.last_id}

    def state(self) -> Dict[str, Any]:
        return self.channel.state()

    def facts(self, machine: str) -> Dict[str, Any]:
        return self.world.facts(machine)

    def log_action(self, record: Dict[str, Any]) -> Dict[str, Any]:
        return self.channel.log_action(self.who, record)

    def actions(self) -> Dict[str, Any]:
        return {"actions": self.channel.actions(self.who)}


def _public(m: Dict[str, Any]) -> Dict[str, Any]:
    return {k: m[k] for k in ("id", "run", "at", "from", "to", "type", "re", "body", "data", "why", "expects")}


class AutoPerson:
    """Approves each approval request and answers each Help, counting every intervention."""

    def __init__(self, channel: Channel, answers: Optional[Callable[[Dict[str, Any]], str]] = None) -> None:
        self.channel = channel
        self.last_id = 0
        self.interventions: List[Dict[str, Any]] = []
        self.answers = answers or (lambda h: "Settle it by the rules: the earlier claim keeps the slot; take the next free one.")

    def act(self) -> bool:
        acted = False
        for m in self.channel.read(PERSON, after=self.last_id, wait=0.0, limit=100000):
            self.last_id = m["id"]
            if m["type"] == "approve_request":
                out = self.channel.post({"type": "approved", "to": ["all"], "data": {"version": m["data"]["version"]},
                                         "body": "Approved."}, PERSON)
                self.interventions.append({"kind": "approve", "id": m["id"], "accepted": out["accepted"]})
                acted = True
            elif m["type"] == "help" and PERSON in m["to"]:
                out = self.channel.post({"type": "answer", "to": ["all"], "re": m["id"], "body": self.answers(m)}, PERSON)
                self.interventions.append({"kind": "answer", "id": m["id"], "accepted": out["accepted"]})
                acted = True
        return acted


@dataclass
class SimResult:
    scenario: str
    run: str
    outcome: str
    steps: int
    sim_seconds: float
    phases: Dict[str, str]
    messages: int
    by_type: Dict[str, int]
    refused: Dict[str, int]
    helps: int
    timeouts: int
    rollbacks: int
    interventions: List[Dict[str, Any]]
    agent_turns: int
    invalid_answers: int
    restarts: List[str]
    order: List[str]
    events: List[Dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


def run_sim(
    scenario: str,
    model_factory: Callable[[str], Model],
    cfg: Optional[Config] = None,
    store: Optional[Store] = None,
    run: Optional[str] = None,
    max_steps: int = 3000,
    turn_s: float = 5.0,
    idle_s: float = 60.0,
    on_step: Optional[Callable[[int, Dict[str, Any]], None]] = None,
) -> SimResult:
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario}; choose from {', '.join(SCENARIOS)}")
    cfg = cfg or loads(DEFAULT_CONFIG)
    clock = SimClock()
    world = SimWorld(homelab(clock), clock, scenario_faults(scenario))
    store = store or Store(":memory:")
    run = run or f"sim-{scenario}"
    channel = Channel(cfg, store, run, clock=clock, config_text=DEFAULT_CONFIG)
    person = AutoPerson(channel)
    restarts: List[str] = []

    def make(m: str) -> Agent:
        return Agent(m, cfg, LocalClient(channel, world, m), SimDriver(world, m), model_factory(m), clock=clock)

    agents = {m: make(m) for m in cfg.names}
    turns = 0
    invalid = 0
    steps = 0
    for steps in range(1, max_steps + 1):
        world.tick()
        channel.tick()
        progressed = False
        hub_up = world.machines[HUB_MACHINE].up
        for m in cfg.names:
            machine = world.machines[m]
            if not hub_up or not machine.up:
                continue
            if not machine.agent_alive:
                machine.agent_alive = True
                invalid += agents[m].invalid
                agents[m] = make(m)  # a fresh process: it rebuilds what it knows from the hub
                restarts.append(m)
            before = channel.last_id
            rec = agents[m].step()
            turns += 1
            if on_step:
                on_step(steps, rec)
            if rec["action"] != "wait" or channel.last_id != before:
                progressed = True
        if hub_up and person.act():
            progressed = True
        st = channel.referee.state
        if st.stopped or all(p == "done" for p in st.phase.values()):
            break
        if progressed:
            clock.advance(turn_s)
        else:
            targets = [t for t in (world.next_event_at(), _next_deadline(channel)) if t is not None]
            clock.advance_to(min(targets) if targets else clock() + idle_s)
    invalid += sum(a.invalid for a in agents.values())
    return summarize(scenario, run, channel, store, steps, turns, invalid, restarts, person, world)


def _next_deadline(channel: Channel) -> Optional[float]:
    ds = [e.deadline for e in channel.referee.state.expectations.values() if not e.closed]
    return min(ds) + 0.001 if ds else None


def summarize(scenario: str, run: str, channel: Channel, store: Store, steps: int, turns: int, invalid: int,
              restarts: List[str], person: AutoPerson, world: SimWorld) -> SimResult:
    msgs = store.messages(run)
    st = channel.referee.state
    by_type = Counter(m["type"] for m in msgs)
    refused = Counter(m["data"].get("rule") for m in msgs if m["type"] == "refused")
    done = all(p == "done" for p in st.phase.values())
    outcome = "done" if done else ("stopped" if st.stopped else "incomplete")
    span = (msgs[-1]["ts"] - SIM_START) if msgs else 0.0
    order = [m["from"] for m in msgs if m["type"] == "going_down"]
    return SimResult(
        scenario=scenario,
        run=run,
        outcome=outcome,
        steps=steps,
        sim_seconds=round(span, 1),
        phases=dict(st.phase),
        messages=len(msgs),
        by_type=dict(sorted(by_type.items())),
        refused=dict(sorted(refused.items())),
        helps=by_type.get("help", 0),
        timeouts=by_type.get("timeout", 0),
        rollbacks=by_type.get("rollback", 0),
        interventions=person.interventions,
        agent_turns=turns,
        invalid_answers=invalid,
        restarts=restarts,
        order=order,
        events=world.events,
    )


def log_signature(store: Store, run: str) -> List[str]:
    """The run's messages without ids and times, to compare runs."""
    return [json.dumps([m["from"], m["to"], m["type"], m["body"], m["data"]], sort_keys=True) for m in store.messages(run)]
