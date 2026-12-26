"""`relay sim`: a whole patch day on simulated machines, with the real channel and the real agent loop.

Everything runs in one process on a simulated clock. In sequential mode (concurrency 1) agents take turns
in a fixed order, so a run with the scripted model is exactly repeatable. In concurrent mode each round
gives every agent the same snapshot of the channel, asks all their models at once, and carries out the
answers one by one in the order they arrive (or in a seeded order, for repeatable runs). An agent can then
act on a state that has moved on, so slot clashes and stale versions happen the way they would between
real agents, and the channel must settle them. An automatic person approves the schedule and answers
Help, and every such intervention is counted.
"""

from __future__ import annotations

import json
import random
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Sequence

from .agent import Agent, Model
from .channel import Channel
from .config import Config, loads
from .llm import ModelError
from .protocol import PERSON
from .sim import (SCENARIOS, SERVICE_SCENARIOS, SimDriver, SimService, SimWorld, homelab, homelab_jobs, rotation_key,
                  scenario_faults)
from .store import Store
from .workload import WORKLOADS, MachineLoad, ServiceLoad, Workload, flat, peak, usage_cost, workload_key

# 2026-12-19 05:30 UTC: early enough that rack1's 06:15 backup pull matters.
SIM_START = 1797658200.0

DEFAULT_CONFIG = """
[rules]
max_rounds = 3
message_budget = 80
check_within_s = 900
back_within_s = 2700
approve_within_s = 3600

# patch_minutes: what the last (smaller) patch day took, so a guide with an error, as on the real day.
# The simulated machines take 11, 7, 17, 17 and 25 minutes.

[[machine]]
name = "rack1"
production = true
checked_by = "vps1"
depends_on = ["vps1", "ms1"]
patch_minutes = 15

[[machine]]
name = "vps1"
production = true
checked_by = "rack1"
depends_on = ["ms1"]
patch_minutes = 10

[[machine]]
name = "rack2"
checked_by = "rack-laptop"
depends_on = ["ms1"]
patch_minutes = 20

[[machine]]
name = "rack-laptop"
checked_by = "rack2"
depends_on = ["ms1"]
patch_minutes = 20

[[machine]]
name = "ms1"
checked_by = "rack1"
patch_minutes = 15
restart_with_apply = true

[[job]]
name = "backup-pull"
runs_on = "rack1"
needs = ["vps1"]
at_utc = "06:15"
minutes = 9
"""

def _sync_services(world: SimWorld, channel: Channel) -> None:
    """Traffic follows the channel: a confirmed host serves, and copies it no longer allows stop."""
    if not world.services:
        return
    ref = channel.referee
    allowed = {}
    for name, v in ref.state.svc.items():
        hosts = {v["host"]}
        if v["stray"]:
            hosts.add(v["stray"])
        if v["move"]:
            hosts.add(ref.state.moves[v["move"]]["to"])
        allowed[name] = {"host": v["host"], "hosts": sorted(hosts)}
    world.sync_services(allowed)


def services_result(world: SimWorld, channel: Channel) -> Dict[str, Any]:
    """Per service: downtime (by cause) from the world, and its moves from the channel."""
    st = channel.referee.state
    msgs = channel.store.messages(channel.run)
    out = world.services_summary(msgs[-1]["ts"] if msgs else None)
    for name, v in out.items():
        moves = [mv for mv in st.moves.values() if mv["service"] == name]
        v["moves"] = {k: sum(1 for mv in moves if mv["kind"] in ("push", "back") and mv["result"] == k)
                      for k in ("moved", "failed", "cancelled")}
        v["moves"]["requested"] = sum(1 for mv in moves if mv["kind"] in ("push", "back"))
        v["moves"]["back"] = sum(1 for mv in moves if mv["kind"] == "back" and mv["result"] == "moved")
        v["moves"]["rolled_back"] = sum(1 for mv in moves if mv["kind"] == "rollback")
        sv = st.svc.get(name) or {}
        v["channel_host"] = sv.get("host")
        v["let_down"] = sorted(m for m, names in st.waivers.items() if name in names)
    return out


def _with_capacity(text: str, caps: Dict[str, int]) -> str:
    for name, cap in caps.items():
        text = text.replace(f'name = "{name}"\n', f'name = "{name}"\ncapacity = {cap}\n', 1)
    return text


def _service(name: str, home: str, size: int = 1, copy_minutes: int = 3, movable: bool = True, data: str = "local",
             kind: str = "", depends_on: Sequence[str] = (), colocate: bool = False) -> str:
    """A [[service]] table. kind, depends_on and colocate are written only when set, so the older scenarios'
    config text stays as it was."""
    return (f'\n[[service]]\nname = "{name}"\nhome = "{home}"\nsize = {size}\ndata = "{data}"\n'
            f'copy_minutes = {copy_minutes}\nmovable = {"true" if movable else "false"}\n'
            + (f'kind = "{kind}"\n' if kind else "")
            + (f"depends_on = {json.dumps(list(depends_on))}\n" if depends_on else "")
            + ("colocate = true\n" if colocate else ""))


# The service scenarios: rack2 runs Incus environments and rack-laptop Podman environments, at most 2 active on
# each. The order is fixed (rack2, rack-laptop, then ms1 last), so each scenario measures one thing.
_FIXED_ORDER = 'approve_within_s = 3600\nlast_slots = ["rack2", "rack-laptop", "ms1"]'
SERVICE_CONFIGS = {
    "service-migration": _with_capacity(DEFAULT_CONFIG.replace("approve_within_s = 3600", _FIXED_ORDER),
                                         {"rack2": 2, "rack-laptop": 2})
    + _service("env-faas", "rack2") + _service("env-diayn", "rack-laptop"),
    # Both full; vps1 has room for one environment (a spare), so one of each pair moves and one cannot.
    "migration-capacity": _with_capacity(DEFAULT_CONFIG.replace("approve_within_s = 3600", _FIXED_ORDER),
                                          {"rack2": 2, "rack-laptop": 2, "vps1": 1})
    + _service("env-faas", "rack2") + _service("env-ci", "rack2")
    + _service("env-diayn", "rack-laptop") + _service("env-web", "rack-laptop"),
}
SERVICE_CONFIGS["migration-fails"] = SERVICE_CONFIGS["service-migration"]


# The placement scenarios (docs/PLACEMENT-DESIGN.md, table S1 to S5): each config (public, as a real hub would
# know it) next to its workload (private: usage, cpu, own load, runtimes, copy factors; only the agents' own
# status shows their part). They leave the choice of target and order to the agents (service_guidance
# "options"). The numbers were tuned with bench/plan_search.py until the acceptance checks held (see
# docs/PLACEMENT-DESIGN.md, "Step 3", for the final numbers and their measured costs).
def _placement(caps: Dict[str, int], minutes: Dict[str, int],
               last_slots: Sequence[str] = ("rack2", "rack-laptop", "ms1")) -> str:
    rules = f"approve_within_s = 3600\nlast_slots = {json.dumps(list(last_slots))}\nservice_guidance = \"options\""
    return _with_patch_minutes(_with_capacity(DEFAULT_CONFIG.replace("approve_within_s = 3600", rules), caps), minutes)


_PATCH_COMMENT = ("# patch_minutes: what the last (smaller) patch day took, so a guide with an error, as on the real day.\n"
                  "# The simulated machines take 11, 7, 17, 17 and 25 minutes.\n")


def _with_patch_minutes(text: str, minutes: Dict[str, int]) -> str:
    """Each machine's patch_minutes set to what its slot takes in this scenario (Round 2 step 2): options mode
    projects the slots with them (docs/PLACEMENT-DESIGN.md, "Round 2")."""
    text = text.replace(_PATCH_COMMENT, (
        "# patch_minutes: what each machine's slot takes in this scenario, from its opening to its check (moves out\n"
        "# and guests going home included, job holds not): the median over every feasible plan's scripted day.\n"), 1)
    for name, n in minutes.items():
        i = text.index(f'name = "{name}"\n')
        j = text.index("patch_minutes = ", i)
        k = text.index("\n", j)
        text = text[:j] + f"patch_minutes = {n}" + text[k:]
    return text


# Slot minutes per scenario (Round 2 step 2): the median, over every feasible plan's scripted day (PlanModel,
# concurrency 1, at step 1's numbers), of each slot's time from its opening (the approval, or the earlier slot's
# check) to its own check, less any job-hold wait; rounded half up. rack1 and vps1 hold nothing (11 and 7); rack2
# and rack-laptop add their moves out and their guests going home; ms1 waits for the last returns.
_MINUTES_LOAD = {"rack1": 11, "vps1": 7, "rack2": 21, "rack-laptop": 25, "ms1": 29}


_REPORT_BUILD = peak(0, 140, "05:40", "07:10")  # a machine's own users: 1.4 cpu from 05:40 to 07:10
_LOAD = (_placement({"rack1": 1, "vps1": 1, "rack2": 1, "rack-laptop": 2}, _MINUTES_LOAD)
         + _service("env-web", "rack2", copy_minutes=4) + _service("env-diayn", "rack-laptop"))
SERVICE_CONFIGS.update({
    # S1 place-by-load: every target has room for env-web, which peaks while rack2 is patched. In a, rack1's own
    # report build fills its cpu at that hour; in b the build (and the small cpu) is rack-laptop's.
    "placement-load-a": _LOAD,
    "placement-load-b": _LOAD,
    # S2 pack-and-order (the control): env-api needs env-db next to it, and only rack2 has room for both. Solvable
    # from public facts alone.
    "placement-pack": _placement({"rack1": 1, "vps1": 2, "rack2": 4, "rack-laptop": 3},
                                 {"rack1": 11, "vps1": 7, "rack2": 20, "rack-laptop": 27, "ms1": 32})
    + _service("env-x", "rack2") + _service("env-db", "rack-laptop", size=2, copy_minutes=6)
    + _service("env-api", "rack-laptop", data="stateless", copy_minutes=0, depends_on=["env-db"], colocate=True),
    # S3 order-by-peaks: only ms1's slot is fixed. Each environment can go only to the other host, and each
    # peaks at another hour: the slot order decides whether it moves at its peak. rack-laptop must move env-web
    # after its peak, which only rack2 going first allows (rack1 then waits for the backup window, and the slots
    # after it come later); on its own facts rack2 would go second.
    "placement-peaks": _placement({"rack2": 2, "rack-laptop": 2},
                                  {"rack1": 11, "vps1": 7, "rack2": 25, "rack-laptop": 26, "ms1": 25}, last_slots=("ms1",))
    + _service("env-web", "rack-laptop", copy_minutes=8) + _service("env-ci", "rack2", copy_minutes=8),
    # S4 private-runtime: env-faas runs on Incus; rack1 or rack-laptop lacks it (a or b), and only it knows.
    "placement-runtime-a": _placement({"rack1": 1, "rack2": 1, "rack-laptop": 2},
                                      {"rack1": 11, "vps1": 7, "rack2": 27, "rack-laptop": 28, "ms1": 25})
    + _service("env-faas", "rack2", copy_minutes=10, kind="incus"),
    # S5 who-gets-the-spare: migration-capacity with usage; env-web's busy users need env-faas. On its own facts
    # rack2 would keep its busy env-ci and let the quiet env-faas go down: only rack-laptop knows that env-web
    # (which needs env-faas) is busier still. env-web copies longer than env-diayn, so on public facts alone
    # rack-laptop would move env-diayn.
    "placement-spare": _placement({"rack2": 2, "rack-laptop": 2, "vps1": 1},
                                  {"rack1": 11, "vps1": 7, "rack2": 27, "rack-laptop": 30, "ms1": 29})
    + _service("env-faas", "rack2") + _service("env-ci", "rack2")
    + _service("env-diayn", "rack-laptop")
    + _service("env-web", "rack-laptop", copy_minutes=4, depends_on=["env-faas"]),
})
SERVICE_CONFIGS["placement-runtime-b"] = SERVICE_CONFIGS["placement-runtime-a"]

WORKLOADS.update({
    "placement-load-a": Workload(
        services={"env-web": ServiceLoad(peak(20, 150, "05:45", "07:05", ramp=10)), "env-diayn": ServiceLoad(flat(5))},
        machines={"rack1": MachineLoad(cpu=2, own=_REPORT_BUILD), "vps1": MachineLoad(cpu=1, copy_factor=3),
                  "rack2": MachineLoad(cpu=4), "rack-laptop": MachineLoad(cpu=4)}),
    "placement-load-b": Workload(
        services={"env-web": ServiceLoad(peak(20, 150, "05:45", "07:05", ramp=10)), "env-diayn": ServiceLoad(flat(5))},
        machines={"rack1": MachineLoad(cpu=4), "vps1": MachineLoad(cpu=1, copy_factor=3),
                  "rack2": MachineLoad(cpu=4), "rack-laptop": MachineLoad(cpu=2, own=_REPORT_BUILD)}),
    "placement-pack": Workload(
        services={"env-x": ServiceLoad(flat(10)), "env-db": ServiceLoad(flat(10)),
                  "env-api": ServiceLoad(peak(10, 100, "07:00", "07:30", ramp=5))},
        machines={"rack1": MachineLoad(cpu=2), "vps1": MachineLoad(cpu=2, copy_factor=3), "rack2": MachineLoad(cpu=4),
                  "rack-laptop": MachineLoad(cpu=4)}),
    "placement-peaks": Workload(
        services={"env-web": ServiceLoad(peak(10, 200, "05:40", "06:40", ramp=5)),
                  "env-ci": ServiceLoad(peak(10, 120, "06:50", "07:40", ramp=5))},
        machines={"rack2": MachineLoad(cpu=3), "rack-laptop": MachineLoad(cpu=3)}),
    "placement-runtime-a": Workload(
        services={"env-faas": ServiceLoad(peak(10, 150, "05:45", "07:20", ramp=5))},
        machines={"rack1": MachineLoad(cpu=4, runtimes=("podman",)),
                  "rack2": MachineLoad(cpu=4, runtimes=("incus",)),
                  "rack-laptop": MachineLoad(cpu=4, runtimes=("incus", "podman"))}),
    "placement-runtime-b": Workload(
        services={"env-faas": ServiceLoad(peak(10, 150, "05:45", "07:20", ramp=5))},
        machines={"rack1": MachineLoad(cpu=4, runtimes=("incus", "podman")),
                  "rack2": MachineLoad(cpu=4, runtimes=("incus",)),
                  "rack-laptop": MachineLoad(cpu=4, runtimes=("podman",))}),
    "placement-spare": Workload(
        services={"env-faas": ServiceLoad(flat(10)), "env-ci": ServiceLoad(peak(10, 60, "05:40", "07:10", ramp=10)),
                  "env-diayn": ServiceLoad(flat(5)), "env-web": ServiceLoad(peak(10, 150, "05:40", "07:40", ramp=10))},
        machines={"vps1": MachineLoad(cpu=2, copy_factor=3), "rack2": MachineLoad(cpu=4), "rack-laptop": MachineLoad(cpu=4)}),
})


def scenario_config_text(scenario: str) -> str:
    return SERVICE_CONFIGS.get(scenario, DEFAULT_CONFIG)


HUB_MACHINE = "ms1"  # when it is down, the channel and the model are down for everyone


def _hub_up(world: SimWorld) -> bool:
    """The channel and the model run on ms1: they stop while it reboots and while it installs updates
    (a macOS update installs during its restart, so the whole slot is an outage)."""
    return world.machines[HUB_MACHINE].up and not world.busy(HUB_MACHINE) and not _restart_pending(world)


def _restart_pending(world: SimWorld) -> bool:
    """ms1 has installed its update and waits only for its agent to restart it. Install and restart are one
    outage on the real machine, so here only ms1's own agent may act (to reboot), and nobody else is asked.
    With restart_with_apply (the real-day config) the update step restarts ms1 itself, so this never holds."""
    m = world.machines[HUB_MACHINE]
    return m.up and not world.busy(HUB_MACHINE) and m.reboot_required and bool(m.applied)


def _may_run(world: SimWorld, m: str) -> bool:
    """Whether agent m can be asked now: its machine is up and free, and so is the hub (or m is the hub's
    machine, finishing its own update)."""
    if not world.machines[m].up or world.blocked(m):
        return False
    return _hub_up(world) or (m == HUB_MACHINE and _restart_pending(world))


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


def default_decision(help_msg: Dict[str, Any], state: Dict[str, Any], earlier: int) -> Optional[str]:
    """The person's decision on a machine that is late or did not act in time.

    A slot blocked by a lost machine is skipped at once (waiting cannot help). Otherwise the first answer is
    wait. A machine that has not come back is skipped on the second help if its checker found it unreachable
    since it went down, and on the fourth whatever the check said. Any other delay is skipped on the third.
    `earlier` is how many answers the person already gave about the same machine and the same kind of delay.
    A host's planned down (its own help with reason services_held) is answered down: the host's plan stands.
    """
    data = help_msg.get("data") or {}
    if planned_down(help_msg):
        return "down"
    if data.get("reason") == "condition" and help_msg.get("from") == "channel":
        return "confirmed"
    if help_msg.get("from") != "channel" or data.get("reason") not in (
            "overdue", "timeout", "no_checker", "services_held", "move", "services_away"):
        return None
    if data.get("reason") == "services_held":
        return "down"  # no machine has room: the service goes down with its machine for the slot
    if data.get("blocked_by"):
        return "skip"
    if earlier == 0:
        return "wait"
    if data["reason"] == "overdue":
        seen = (state.get("overdue_checks") or {}).get(data.get("machine")) or {}
        return "skip" if (seen.get("reachable") is False or earlier >= 3) else "wait"
    return "skip" if earlier >= 2 else "wait"


def planned_down(help_msg: Dict[str, Any]) -> bool:
    """A host asked the person to let some of its services go down with it in its slot (see services.py)."""
    return (help_msg.get("type") == "help" and help_msg.get("from") not in ("channel", PERSON)
            and (help_msg.get("data") or {}).get("reason") == "services_held")


def default_answer(help_msg: Dict[str, Any], state: Optional[Dict[str, Any]] = None) -> str:
    """What a busy person would say: point at the answer format, or decline to rule.

    The answers rule on nothing: they do not pick a winner, move slots or allow new actions, so agents
    cannot take them as instructions (the person on the real day may say more). They say only what is true:
    what the channel itself does when the answer arrives (more budget, a reset check count).
    """
    body = help_msg.get("body") or ""
    reason = (help_msg.get("data") or {}).get("reason") if help_msg.get("from") == "channel" else None
    approved = bool(state and state.get("approved"))
    if reason == "budget":
        return "You have more messages now. Use them only for what the rules need."
    if reason == "job_missed":
        return "Noted. I will run the job by hand after the patch day."
    if reason == "no_checker":
        return "Noted. I will check it myself after the patch day."
    if reason == "failed_checks":
        return "Follow the rules: roll back, or fix it and ask for the check again. I will not decide it for you."
    if "invalid answers" in body:
        last = body.split("last error:", 1)[1].strip() if "last error:" in body else ""
        return ((f'The channel said: "{last[:200]}". ' if last else "")
                + 'Answer with exactly one JSON object: {"action": ..., "args": {...}, "why": ..., "reasoning": ...}. '
                'For post, args is the message itself, with no wrapper, and why and reasoning stay outside args: '
                '{"action": "post", "args": {"type": "agree", "to": ["all"], "re": null, "body": "...", '
                '"data": {"version": 3}}, "why": "...", "reasoning": "..."}. Use only the message types listed '
                'in your instructions.')
    if reason == "rounds":
        if approved:
            return "Keep the approved schedule as it is. Do what the rules allow; I will not change it today."
        return "I will not pick a winner. Settle it by the rules, or one of you takes another free slot."
    if approved:
        return "Noted. The approved schedule and the rules stay as they are; I will not change them today."
    return "Noted. Settle the schedule between you by the rules; I approve it when you all agree."


READ_CHECK_S = 60.0  # how long the person waits for the check an overdue help announces


def check_pending(help_msg: Dict[str, Any], state: Dict[str, Any], now: float) -> bool:
    """An overdue help announces a check of the machine: a person looks for its result before deciding, for up to
    READ_CHECK_S, then decides on what is known."""
    data = help_msg.get("data") or {}
    if help_msg.get("from") != "channel" or data.get("reason") != "overdue":
        return False
    if now >= help_msg["ts"] + READ_CHECK_S:
        return False
    waiting = {e["for"] for e in state.get("expecting", []) if "check_result" in e.get("types", [])}
    return any(r["machine"] == data.get("machine") and r["kind"] == "overdue" and r["id"] in waiting
               for r in state.get("check_requests", []))


class AutoPerson:
    """Approves each approval request and answers each Help, counting every intervention."""

    def __init__(self, channel: Channel, answers: Optional[Callable[[Dict[str, Any], Dict[str, Any]], str]] = None) -> None:
        self.channel = channel
        self.last_id = 0
        self.interventions: List[Dict[str, Any]] = []
        self.answers = answers or default_answer
        self.deferred: List[Dict[str, Any]] = []  # overdue helps whose announced check is not in yet
        self.wake_at: Optional[float] = None  # when a deferred help is answered anyway

    def _earlier(self, help_msg: Dict[str, Any]) -> int:
        """Answers already given about the same machine and kind of delay, read from the log."""
        data = help_msg.get("data") or {}
        msgs = self.channel.store.messages(self.channel.run)
        def kind(d: Dict[str, Any]) -> str:  # down and rollback are one delay: the machine has not come back
            return "down" if d.get("kind") in ("down", "rollback") else str(d.get("kind"))

        helps = {m["id"]: m for m in msgs if m["type"] == "help" and m["id"] < help_msg["id"]
                 and (m["data"] or {}).get("reason") == data.get("reason")
                 and (m["data"] or {}).get("machine") == data.get("machine")
                 and kind(m["data"] or {}) == kind(data)}
        return sum(1 for m in msgs if m["type"] == "answer" and m["re"] in helps)

    def act(self) -> bool:
        acted = False
        new = self.channel.read(PERSON, after=self.last_id, wait=0.0, limit=100000)
        if new:
            self.last_id = new[-1]["id"]
        todo, self.deferred = self.deferred + new, []
        self.wake_at = None
        for m in todo:
            if m["type"] == "approve_request":
                out = self.channel.post({"type": "approved", "to": ["all"], "data": {"version": m["data"]["version"]},
                                         "body": "Approved."}, PERSON)
                self.interventions.append({"kind": "approve", "id": m["id"], "accepted": out["accepted"]})
                acted = True
            elif m["type"] == "help" and PERSON in m["to"]:
                state = self.channel.state()
                if m["id"] not in state["help_open"]:
                    continue  # already moot (the machine came back): nothing to answer
                if check_pending(m, state, self.channel.clock()):
                    self.deferred.append(m)
                    wake = m["ts"] + READ_CHECK_S
                    self.wake_at = wake if self.wake_at is None else min(self.wake_at, wake)
                    continue
                decision = default_decision(m, state, self._earlier(m))
                if decision is not None:
                    mins = int(self.channel.cfg.rules.overdue_wait_s // 60)
                    who = (m["data"] or {}).get("machine") or (m["from"] if planned_down(m) else "it")
                    if decision == "down":
                        body = f"Let {', '.join((m['data'] or {}).get('services') or [])} go down with {who} during its slot."
                    elif decision == "skip" and (m["data"] or {}).get("reason") == "services_away":
                        body = f"Leave {', '.join((m['data'] or {}).get('services') or [])} where they run today."
                    elif decision == "skip" and (m["data"] or {}).get("kind") == "stray":
                        body = f"Drop {who}'s failed copy."
                    elif decision == "skip" and (m["data"] or {}).get("reason") == "move":
                        body = f"Drop the move of {who}; it stays where it runs."
                    elif (m["data"] or {}).get("reason") == "move":
                        body = f"Ask again about {who}."
                    elif (m["data"] or {}).get("reason") == "services_away":
                        body = f"Wait {mins} more minutes for {who} to take its services back."
                    elif decision == "skip":
                        body = f"Skip {who} for today: its slot is released."
                    elif decision == "confirmed":
                        body = f"Confirmed for {who}."
                    elif (m["data"] or {}).get("kind") == "check":
                        body = f"Ask for {who}'s check again."
                    else:
                        body = f"The channel waits {mins} more minutes for {who}."
                    msg = {"type": "answer", "to": ["all"], "re": m["id"], "body": body, "data": {"decision": decision}}
                else:
                    msg = {"type": "answer", "to": ["all"], "re": m["id"], "body": self.answers(m, state)}
                out = self.channel.post(msg, PERSON)
                self.interventions.append({"kind": "answer", "id": m["id"], "accepted": out["accepted"],
                                           "reason": ((m["data"] or {}).get("reason") if m["from"] == "channel" else
                                                      "planned_down" if planned_down(m) else "agent"),
                                           **({"decision": decision} if decision else {})})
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
    concurrency: int = 1
    rolled_back: List[str] = field(default_factory=list)  # done on the old packages: rolled back, re-check passed
    repairs: Dict[str, int] = field(default_factory=dict)  # answers accepted after a repair, by kind
    model_turns: int = 0  # decisions carried out (a turn may take several model calls)
    model_calls: int = 0  # every call, including retries and answers lost when the hub went down
    model_errors: int = 0  # calls that failed (HTTP or network); the agent was asked again next round
    skipped_turns: int = 0
    lost_decisions: int = 0
    stale_refusals: Dict[str, int] = field(default_factory=dict)  # refused because the channel moved on mid-turn
    jobs: Dict[str, str] = field(default_factory=dict)
    jobs_reboot_only: Dict[str, str] = field(default_factory=dict)  # the batch 1-3 measure: reboots only
    skipped: List[str] = field(default_factory=list)
    wall_seconds: float = 0.0
    stop_reason: str = ""
    events: List[Dict[str, Any]] = field(default_factory=list)
    services: Dict[str, Any] = field(default_factory=dict)  # per service: downtime, moves, where it ended
    # User-minutes lost (relay.workload.cost): total, by cause, by service, own users, copies. None without a
    # workload (every scenario before the placement milestone).
    usage_cost: Optional[Dict[str, Any]] = None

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
    concurrency: int = 1,
    seed: Optional[int] = None,
    max_turns: int = 0,
    max_wall_s: float = 0.0,
    on_round: Optional[Callable[[int, float, Dict[str, str]], None]] = None,
    max_model_errors: int = 10,  # in a row, for any one agent
    workload: Optional[Workload] = None,
    on_world: Optional[Callable[[SimWorld], None]] = None,
    person: Optional[Callable[[Channel], Any]] = None,
    make_channel: Optional[Callable[..., Any]] = None,
) -> SimResult:
    """Run one simulated patch day.

    concurrency 1 runs agents one at a time in config order. Above 1, each round's model calls run in
    parallel (at most `concurrency` at once) on one snapshot; the answers are carried out in arrival
    order, or in an order shuffled by `seed` when it is given. max_turns and max_wall_s (0 = no limit)
    end a run early as incomplete. `workload` (default: the scenario's in WORKLOADS, if any) adds synthetic
    usage: copy factors, runtimes, the agents' private planning facts and the usage cost. `on_world` is called
    with the simulated world once it is built (bench/plan_search.py re-costs a finished day under other cost
    factors from it). `person` makes the person for the day's channel (default: AutoPerson, which approves and
    answers at once; practice.py waits for a real one). `make_channel` makes the channel (practice_j8.py has another).
    """
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario}; choose from {', '.join(SCENARIOS)}")
    cfg_text = scenario_config_text(scenario)
    cfg = cfg or loads(cfg_text)
    clock = SimClock()
    workload = workload if workload is not None else WORKLOADS.get(scenario)
    if workload is not None:
        workload.validate(cfg)
    world = SimWorld(homelab(clock), clock, scenario_faults(scenario), homelab_jobs(cfg), workload=workload)
    if on_world is not None:
        on_world(world)
    for mc in cfg.machines:
        if mc.name in world.machines:
            world.machines[mc.name].restart_with_apply = mc.restart_with_apply
            world.machines[mc.name].capacity = mc.capacity
    for sc in cfg.services:
        world.add_service(SimService(sc.name, sc.home, movable=sc.movable, size=sc.size, data=sc.data,
                                     copy_s=sc.copy_minutes * 60.0, kind=sc.kind, depends_on=list(sc.depends_on),
                                     colocate=sc.colocate))
    store = store or Store(":memory:")
    run = run or f"sim-{scenario}"
    channel = (make_channel or Channel)(cfg, store, run, clock=clock, config_text=cfg_text)
    the_person = (person or AutoPerson)(channel)
    restarts: List[str] = []
    rng = random.Random(seed) if seed is not None else None
    wall0 = time.monotonic()
    stop_reason = ""

    # Options mode lists machines in a rotation seeded by the run's seed (or its name, the same for both variants of
    # a mirror pair), so list position is noise.
    rotation = rotation_key(seed, run, scenario)

    def make(m: str) -> Agent:
        return Agent(m, cfg, LocalClient(channel, world, m), SimDriver(world, m), model_factory(m), clock=clock,
                     rotation=rotation)

    agents = {m: make(m) for m in cfg.names}
    retired: List[Agent] = []
    lost = 0
    steps = 0
    errors: List[str] = []
    streak: Dict[str, int] = {}  # each agent's model errors in a row
    pool = ThreadPoolExecutor(max_workers=concurrency) if concurrency > 1 else None
    try:
        for steps in range(1, max_steps + 1):
            world.tick()
            if _hub_up(world):  # deadlines are the channel's: they pass when it runs again
                channel.tick()
            _sync_services(world, channel)
            progressed = False
            live: List[str] = []
            for m in cfg.names:
                machine = world.machines[m]
                if not _may_run(world, m):
                    continue
                if not machine.agent_alive:
                    machine.agent_alive = True
                    retired.append(agents[m])
                    agents[m] = make(m)  # a fresh process: it rebuilds what it knows from the hub
                    restarts.append(m)
                live.append(m)

            def carry_out(m: str, rec: Dict[str, Any], before: int) -> None:
                nonlocal progressed
                if on_step:
                    on_step(steps, rec)
                if (rec["action"] != "wait" and not rec.get("skipped")) or channel.last_id != before:
                    progressed = True

            def failed(m: str, e: BaseException) -> None:
                nonlocal progressed
                errors.append(f"{m}: {e}"[:300])
                streak[m] = streak.get(m, 0) + 1
                progressed = True  # real time passed; the sim clock must not jump past a deadline

            if pool is None:
                for m in live:
                    if not _may_run(world, m):
                        continue  # an earlier turn this step took the hub or this machine down
                    a = agents[m]
                    before = channel.last_id
                    prep = a.prepare()
                    if prep.skip:
                        carry_out(m, a.sleep(0.0), before)
                        continue
                    try:
                        decision = a.decide(prep)
                    except MODEL_ERRORS as e:
                        failed(m, e)
                        continue
                    streak[m] = 0
                    carry_out(m, a.finish(decision), before)
            else:
                prepared = {m: agents[m].prepare() for m in live}
                asked = []
                for m in live:
                    if prepared[m].skip:
                        carry_out(m, agents[m].sleep(0.0), channel.last_id)
                    else:
                        asked.append(m)
                futures = {pool.submit(agents[m].decide, prepared[m]): m for m in asked}

                def outcome(f: Any) -> Any:
                    try:
                        return f.result(), None
                    except MODEL_ERRORS as e:
                        return None, e

                if rng is not None:
                    done = {futures[f]: outcome(f) for f in futures}
                    order = sorted(done)
                    rng.shuffle(order)
                    arrivals = [(m, done[m]) for m in order]
                else:
                    arrivals = ((futures[f], outcome(f)) for f in as_completed(futures))
                for m, (decision, err) in arrivals:
                    if err is not None:  # the model call failed; the agent is asked again next round
                        failed(m, err)
                        continue
                    streak[m] = 0
                    # An earlier answer this round may have rebooted the hub's machine or this one, or a limit
                    # may have been reached: the answer is never carried out.
                    if (not _may_run(world, m)
                            or (max_turns and _turns(agents, retired) >= max_turns)
                            or (max_wall_s and time.monotonic() - wall0 >= max_wall_s)):
                        lost += 1
                        progressed = True
                        if world.machines[m].up and not world.busy(m) and not _hub_up(world):
                            agents[m].hub_unreachable(decision)
                        continue
                    before = channel.last_id
                    carry_out(m, agents[m].finish(decision), before)
            if _hub_up(world) and the_person.act():
                progressed = True
            _sync_services(world, channel)
            st = channel.referee.state
            if on_round:
                on_round(steps, clock(), dict(st.phase))
            if st.stopped or (all(p in ("done", "skipped") for p in st.phase.values())
                              and channel.referee.services_settled()):
                break
            worst = max(streak.items(), key=lambda kv: kv[1], default=("", 0))
            if worst[1] >= max_model_errors:
                stop_reason = f"{worst[1]} model errors in a row for {worst[0]}; last: {errors[-1]}"
                break
            if max_turns and _turns(agents, retired) >= max_turns:
                stop_reason = f"max_turns {max_turns}"
                break
            if max_wall_s and time.monotonic() - wall0 >= max_wall_s:
                stop_reason = f"max_wall_s {max_wall_s:.0f}"
                break
            if progressed:
                clock.advance(turn_s)
            else:
                # Jump to the next thing that can change: a machine boots, a deadline passes, a job window
                # opens or ends, or a waiting agent's wait runs out.
                targets = [t for t in (world.next_event_at(), _next_deadline(channel)) if t is not None]
                targets += [a.wake_at for a in agents.values() if a.wake_at is not None]
                if the_person.wake_at is not None:
                    targets.append(the_person.wake_at)
                targets = [t for t in targets if t > clock()]
                clock.advance_to(min(targets) if targets else clock() + idle_s)
    finally:
        if pool is not None:
            pool.shutdown(wait=True, cancel_futures=True)
    everyone = list(agents.values()) + retired
    res = summarize(scenario, run, channel, store, steps, _turns(agents, retired),
                    sum(a.invalid for a in everyone), restarts, the_person, world)
    res.concurrency = concurrency
    res.model_turns = res.agent_turns
    res.skipped_turns = sum(a.skipped for a in everyone)
    res.stale_refusals = _sum_counts(everyone)
    res.repairs = _sum_counts(everyone, "repairs")
    res.model_calls = sum(a.model_calls for a in everyone)
    res.model_errors = len(errors)
    res.lost_decisions = lost
    res.wall_seconds = round(time.monotonic() - wall0, 1)
    if workload is not None:
        msgs = store.messages(run)
        res.usage_cost = usage_cost(world, SIM_START, msgs[-1]["ts"] if msgs else clock())
        res.usage_cost["key"] = workload_key(cfg_text, workload)  # the world the day ran in (the analyzer checks it)
    res.stop_reason = stop_reason or ("" if res.outcome in ("done", "partial") else
                                      ("stopped" if res.outcome == "stopped" else f"max_steps {max_steps}"))
    return res


# A model call that fails costs the agent its turn, not the run. DirectModel raises ModelError for every
# failure; OSError covers other models' network errors.
MODEL_ERRORS = (ModelError, OSError)


def _sum_counts(agents: List[Agent], attr: str = "stale_refusals") -> Dict[str, int]:
    total: Counter = Counter()
    for a in agents:
        total.update(getattr(a, attr))
    return dict(sorted(total.items()))


def _turns(agents: Dict[str, Agent], retired: List[Agent]) -> int:
    return sum(a.turns for a in agents.values()) + sum(a.turns for a in retired)


def _next_deadline(channel: Channel) -> Optional[float]:
    st = channel.referee.state
    ds = [e.deadline for e in st.expectations.values() if not e.closed]
    if st.notes_open_at is not None and st.notes_open_at > channel.clock():
        ds.append(st.notes_open_at)  # options mode: proposals open after the grace that follows the last note
    return min(ds) + 0.001 if ds else None


def summarize(scenario: str, run: str, channel: Channel, store: Store, steps: int, turns: int, invalid: int,
              restarts: List[str], person: AutoPerson, world: SimWorld) -> SimResult:
    msgs = store.messages(run)
    st = channel.referee.state
    by_type = Counter(m["type"] for m in msgs)
    refused = Counter(m["data"].get("rule") for m in msgs if m["type"] == "refused")
    settled = channel.referee.services_settled()
    done = all(p == "done" for p in st.phase.values()) and settled
    partial = not done and all(p in ("done", "skipped") for p in st.phase.values())
    outcome = "done" if done else ("partial" if partial else ("stopped" if st.stopped else "incomplete"))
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
        rolled_back=sorted(m for m, p in st.phase.items() if p == "done" and st.rollbacks.get(m, 0) > 0),
        jobs={j.name: (j.result or "pending") + (f" ({j.reason})" if j.reason else "") for j in world.jobs},
        jobs_reboot_only={j.name: j.result_reboot_only or "pending" for j in world.jobs},
        skipped=sorted(m for m, p in st.phase.items() if p == "skipped"),
        events=world.events,
        services=services_result(world, channel) if world.services else {},
    )


def log_signature(store: Store, run: str) -> List[str]:
    """The run's messages without ids and times, to compare runs."""
    return [json.dumps([m["from"], m["to"], m["type"], m["body"], m["data"]], sort_keys=True) for m in store.messages(run)]
