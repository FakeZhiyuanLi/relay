"""From an agreed debate (relay/debate.py) to a patch day: the run's config that carries the plan out.

The hub then enforces it as rules, so no agent can drift from what was agreed and approved: the slots in the plan's order,
each machine's start, where its services go, and what the person must confirm before a machine may start. Everything else is the
patch day as it always was: the person approves first, one machine at a time, a check from outside after each, a rollback if it fails.

`carry` stops where relay could not keep the plan's word, and says plainly what it leaves to the person.
"""

from __future__ import annotations

import json
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from .config import _loads, loads
from .debate import CLOCK, Debate, guard_line, plan_lines

LATER = re.compile(r"\b(tomorrow|next|mon|tues|wednes|thurs|fri|satur|sun)(day)?\b|\b(january|february|march|april|may|june|july|august|september|october|"
                   r"november|december)\b", re.I)
BEFORE = re.compile(r"^before ([\w-]+)(?: starts?)?\s*[:,]\s*", re.I)


def utc_of(when: str, offset_h: Optional[float]) -> str:
    """The plan's clock time as "HH:MM" UTC."""
    h, m = map(int, CLOCK.search(when).groups())  # type: ignore[union-attr]
    offset = offset_h * 60 if offset_h is not None else -(time.altzone if time.localtime().tm_isdst > 0 else time.timezone) / 60
    minutes = int(h * 60 + m - offset) % 1440
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def carry(d: Debate, base: str, chosen: Optional[str] = None, utc_offset: Optional[float] = None) -> Tuple[str, List[str]]:
    """The run's config text, and what the person should know, line by line. `base`: the config of these machines (hub, checks,
    jobs, services). `chosen`: whose plan the person picks when the agents did not agree."""
    if d.outcome is None:
        raise ValueError("the debate is not over")
    whose = d.outcome["plan"] if d.outcome["agreed"] else chosen
    if d.outcome["agreed"] and chosen not in (None, whose):
        raise ValueError(f"the agents agreed on {whose}'s plan; open a new debate for another one")
    if whose not in d.live():
        raise ValueError(f"the agents did not agree: choose one with --plan ({', '.join(d.live())})")
    plan = d.plans[whose]["plan"]
    raw: Dict[str, Any] = _loads(base)
    machines = {m["name"]: m for m in raw.get("machine", ())}
    if set(machines) != set(d.names):
        raise ValueError(f"the config must have the debate's machines: {', '.join(d.names)}")
    services = {s["name"]: s for s in raw.get("service", ())}
    told, order, last = [f"{whose}'s plan, from {d.run}:"], [], None
    for s in plan["steps"]:
        m, do = s["machine"], s["do"]
        if do != "update_restart":
            machines[m]["patched"] = False
            for k in ("start", "restart_with_apply"):
                machines[m].pop(k, None)
            told.append(f"- {m}: waits; it only checks the others." if do == "wait" else
                        f"- {m}: NOT carried out. relay restarts a machine after every update, and the plan says it must not restart. "
                        f"Update it by hand ({s['when']}).")
            continue
        if LATER.search(s["when"]) and not re.search(r"\b(today|tonight|this (afternoon|evening))\b", s["when"], re.I):
            raise ValueError(f"{m} starts \"{s['when']}\": relay carries out one evening at a time (12 hours from the approval)")
        start = utc_of(s["when"], utc_offset)
        minutes = int(start[:2]) * 60 + int(start[3:])
        if last is not None and not 0 < (minutes - last) % 1440 < 720:
            raise ValueError(f"{m} starts at {start} UTC, before the machine that comes first")
        last = minutes
        machines[m].update(patched=True, start=start)
        told.append(f"- {m}: updates and restarts, not before {start} UTC ({s['when']})" + (f", and only when {order[-1]} has passed its check." if order else "."))
        order.append(m)
        for name, fate in s["services"].items():
            if name in services:
                services[name]["move_to"] = fate[3:] if fate.startswith("to:") else "down"
                told.append(f"    {name}: {'moves to ' + fate[3:] + ' and back' if fate.startswith('to:') else 'down meanwhile'}")
            elif fate.startswith("to:"):
                raise ValueError(f"the plan moves {name} to {fate[3:]}, but the config has no [[service]] {name}: relay cannot move it")
    if not order:
        raise ValueError("no machine is updated and restarted in this plan: there is nothing to carry out")
    conditions, notes = [], []
    for g in plan["safeguards"]:
        hit = BEFORE.match(g) if isinstance(g, str) else None
        before, what = (hit.group(1), g[hit.end():]) if hit else (None, guard_line(g)) if isinstance(g, str) else (g["before"], g["what"])
        if before in order:
            conditions.append({"before": before, "text": what})
        else:
            notes.append(guard_line(g))
    rules = raw.setdefault("rules", {})
    rules.update(last_slots=order, service_guidance="guided")
    rules["pin_starts"] = []
    rules["agreed_plan"] = "\n".join(x.strip() for x in plan_lines(plan))
    raw["condition"] = conditions
    if conditions:
        told.append("The hub asks you to confirm, right after your approval, and holds the machine until you do:")
        told += [f"- before {c['before']}: {c['text']}" for c in conditions]
    if notes:
        told.append("relay does not enforce these; keep them in mind yourself:")
        told += [f"- {n}" for n in notes]
    head = f"# Written by `relay debate carry` from {d.run}: {whose}'s plan. The hub enforces its order, starts and conditions.\n"
    text = head + dump(raw)
    loads(text)  # refuses what the hub would refuse
    return text, told


def dump(raw: Dict[str, Any]) -> str:
    """The config as TOML (tables of plain values, and lists of such tables: all that relay's config has)."""
    def rows(t: Dict[str, Any]) -> str:
        return "".join(f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in t.items())
    out = []
    for name, v in raw.items():
        if isinstance(v, list):
            out += [f"\n[[{name}]]\n" + rows(t) for t in v]
        else:
            out.append(f"\n[{name}]\n" + rows(v))
    return "".join(out)
