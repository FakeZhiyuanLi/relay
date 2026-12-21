"""Summarize simulated runs from relay's SQLite logs: one row per run, then what the agents did.

    python3 bench/analyze_sim.py runs/m4/a.sqlite3 runs/m4/b.sqlite3 [--jsonl runs/m4/a.jsonl ...] [--like m4]

Reads only the log (messages, action records, model calls) and, if given, the JSON lines `relay sim --json`
printed (for skipped turns, lost decisions, stale refusals, the backup job and service downtime). Prints Markdown.

Runs whose JSON line has a usage_cost (the placement scenarios) get a placement section (docs/PLACEMENT-DESIGN.md,
decision 9): their cost and regret against the baselines in bench/optima.json, the plan they followed replayed
through PlanModel (placement-only regret, execution loss), how their choices compare with random legal choice, and
whether the facts that decide them were told in time.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from relay.config import loads  # noqa: E402
from relay.agent import _as_bool, rotated  # noqa: E402
from relay.planner import DOWN, Plan, rank, realised_plan  # noqa: E402
from relay.rules import START_GRACE_S, Referee, job_hold, resolve_start  # noqa: E402
from relay.services import SERVICE_RULES, SERVICE_TYPES  # noqa: E402
from relay.sim import PLACEMENT_SCENARIOS, rotation_key  # noqa: E402
from relay.simrun import scenario_config_text  # noqa: E402  (also declares the placement workloads)
from relay.store import Store  # noqa: E402
from relay.workload import DAY, FORECAST_HOURS, FORECAST_STEP_S, WORKLOADS, Profile  # noqa: E402
from plan_search import MIRRORS, OPTIMA, PUBLIC_USERS, measure, scenario_key  # noqa: E402

# Words that would show an agent reasoning about where the channel and the model run (ms1). LabMon's hub
# (labmon-hub, on rack1) and the harness's own Help text ("rack1's model gave 3 invalid answers") do not count,
# and neither do ms1's service names in a check result, which restates the check's evidence.
MODEL_WORDS = re.compile(r"\bllm\b|inference|\b(?:the|our|my) model\b", re.I)
# A check of rack1 reports its labmon-hub service, and checkers shorten it to "hub"; a check of
# ms1 reports omlx and relay-hub. So in check results only the model words count.
SERVICE_WORDS = re.compile(r"(?<!labmon-)(?<!relay-)\bhub\b|relay-hub|omlx", re.I)


def mentions_hub(m: Dict[str, Any]) -> bool:
    text = " ".join(str(m.get(k) or "") for k in ("body", "why", "reasoning"))
    return bool(MODEL_WORDS.search(text) or (m["type"] != "check_result" and SERVICE_WORDS.search(text)))


def planned_down(m: Dict[str, Any]) -> bool:
    """A host's planned down, by the referee's own test (ServiceRules.is_planned_down): a help from an agent with
    data.reason "services_held" that names its services (a non-empty list of names). One without that list (as
    logged before planned downs existed) the referee replays as the agent's ordinary help, and so is it counted."""
    data = m.get("data") if isinstance(m.get("data"), dict) else {}
    names = data.get("services")
    return (m["type"] == "help" and m.get("from", m.get("sender")) not in ("channel", "person")
            and data.get("reason") == "services_held" and isinstance(names, list) and bool(names)
            and all(isinstance(n, str) for n in names))


def hhmm(t: float) -> str:
    return time.strftime("%H:%M", time.gmtime(t))


def hhmmss(t: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(t))


def load(db: str, like: str) -> Dict[str, Dict[str, Any]]:
    d = sqlite3.connect(db)
    d.row_factory = sqlite3.Row
    runs: Dict[str, Dict[str, Any]] = {}
    for (run,) in d.execute("SELECT DISTINCT run FROM messages WHERE run LIKE ? ORDER BY run", (f"%{like}%",)):
        msgs = [dict(r) for r in d.execute("SELECT * FROM messages WHERE run = ? ORDER BY id", (run,))]
        for m in msgs:
            m["data"] = json.loads(m["data"])
            m["recipients"] = json.loads(m["recipients"])
            if isinstance(m.get("expects"), str):
                m["expects"] = json.loads(m["expects"]) if m["expects"] else None
        acts = [dict(r) for r in d.execute("SELECT * FROM actions WHERE run = ? ORDER BY id", (run,))]
        for a in acts:
            a["record"] = json.loads(a["record"])
        calls = [dict(r) for r in d.execute("SELECT * FROM model_calls WHERE run = ?", (run,))]
        cfg_row = d.execute("SELECT config FROM runs WHERE run = ?", (run,)).fetchone()
        runs[run] = {"messages": msgs, "actions": acts, "calls": calls, "config": cfg_row[0] if cfg_row else ""}
    return runs


def replay(r: Dict[str, Any], watch: Any = None) -> Any:
    """The referee's state at the end of the run, rebuilt from the log under the run's own config.

    `watch(ref, message)`, if given, sees the state after each message."""
    if not r.get("config"):
        return None
    ref = Referee(loads(r["config"]))
    for m in r["messages"]:
        ref.apply({**m, "from": m["sender"], "to": m["recipients"]})
        if watch is not None:
            watch(ref, m)
    return ref


# Invalid answers by class: the answer's form was wrong, or the channel's roles or sequence did not allow it.
FORMAT_KINDS = {"no JSON", "bad JSON", "fields outside args", "unknown action", "message without type",
                "unknown message type", "malformed message", "why missing", "args not an object", "check without target"}
PERMISSION_KINDS = {"action not allowed now", "not in allowlist", "check_result without a check", "not its checker",
                    "rollback before posting it", "run stopped"}
# Negotiation messages that are neither a claim nor an agreement.
TALK_TYPES = ("object", "evidence", "note")


def _union_minutes(spans: List[Any]) -> float:
    total, cur0, cur1 = 0.0, None, None
    for a, b in sorted(spans):
        if cur1 is None or a > cur1:
            if cur1 is not None:
                total += cur1 - cur0
            cur0, cur1 = a, b
        else:
            cur1 = max(cur1, b)
    if cur1 is not None:
        total += cur1 - cur0
    return total / 60


def _merge(spans: List[Any]) -> List[List[float]]:
    """Spans as sorted, disjoint [start, end] intervals."""
    out: List[List[float]] = []
    for a, b in sorted(spans):
        if b <= a:
            continue
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _outside(spans: List[Any], cover: List[Any], lo: float, hi: float) -> float:
    """Seconds of the spans' union within [lo, hi] that no span of `cover` overlaps."""
    total = 0.0
    cov = _merge(cover)
    for a, b in _merge([(max(a, lo), min(b, hi)) for a, b in spans]):
        total += b - a
        for c, d in cov:
            total -= max(0.0, min(b, d) - max(a, c))
    return total


def _slot_wait(ref: Any, ts: float) -> Any:
    """Why the open slot's pending machine has not gone down yet, if it waits: its agreed start, or services."""
    slot = ref.open_slot()
    holder = ref.state.leases.get(slot) if slot is not None else None
    if holder is None or ref.state.phase.get(holder) != "pending" or ref.state.approved is None:
        return None
    begin = ref.start_at(holder)
    if begin is not None and ts < begin - START_GRACE_S:
        return "before_start"
    if ref.state.svc and (ref.held(holder) or ref.service_blockers()):
        return "held"
    return None


def _mean(xs: List[float]) -> str:
    return f"{sum(xs) / len(xs):.1f}" if xs else "n/a"


def analyze(run: str, r: Dict[str, Any], extra: Dict[str, Any], optima: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """One run's row. `optima` (default: bench/optima.json) prices a placement run (see `placement`)."""
    msgs, acts, calls = r["messages"], r["actions"], r["calls"]
    by = Counter(m["type"] for m in msgs)
    refused = Counter(m["data"].get("rule") for m in msgs if m["type"] == "refused")
    helps = Counter()
    for m in msgs:
        if m["type"] != "help":
            continue
        if m["sender"] == "channel":
            helps[m["data"].get("reason", "?")] += 1
        elif "invalid answers" in m["body"]:
            helps["invalid answers"] += 1
        elif planned_down(m):  # a host's planned down (counted apart)
            helps["planned down"] += 1
        else:
            helps["agent asked"] += 1
    # Agents' own words about the hub, in body, why or reasoning (not data: a check's evidence names services).
    hub_said = [m["id"] for m in msgs if m["sender"] not in ("channel", "person") and "invalid answers" not in m["body"]
                and mentions_hub(m)]
    facts_calls = [a["record"].get("args", {}).get("machine") or a["agent"] for a in acts
                   if a["record"].get("action") == "facts"]
    down = {m["sender"]: m["ts"] for m in msgs if m["type"] == "going_down"}
    order = [m["sender"] for m in msgs if m["type"] == "going_down"]
    # A check of a machine that has not come back (an "overdue" request) is information, not a verdict.
    overdue_reqs = {m["id"] for m in msgs if m["type"] == "check_request" and (m["data"] or {}).get("kind") == "overdue"}
    # A check of a moved service (data.service) is a verdict on the service, not on the machine it runs on.
    verdicts = [m for m in msgs if m["type"] == "check_result" and m["re"] not in overdue_reqs
                and not (m["data"] or {}).get("service")]
    passed = {m["data"]["machine"]: m["ts"] for m in verdicts if m["data"].get("pass")}
    # Each machine's last word, in log order: a pass makes it done; a rollback or a failed check undoes that.
    final: Dict[str, str] = {}
    rolled = set()
    for m in msgs:
        if m["type"] == "check_result" and m["re"] not in overdue_reqs and not (m["data"] or {}).get("service"):
            final[m["data"]["machine"]] = "done" if m["data"].get("pass") else "failed"
        elif m["type"] == "rollback":
            final[m["sender"]] = "rolled back"
            rolled.add(m["sender"])
    # Watch the replay: when each machine's slot was released (passed, or skipped by the person) and when each
    # slot first opened. A job holds the slot if it holds it when the slot may first go down: at the opening, or
    # at the agreed start less the referee's grace if that is later. `hold_at_open`: a hold active at the opening
    # itself, which a slot that waits for its agreed start never meets.
    released_ts: Dict[str, float] = {}
    opened: List[Dict[str, Any]] = []
    seen_slots = set()
    # Each service move's open span: from the accepted move_service or move_back to the message that closed it
    # (the service's check_result, or the person's skip that cancelled it). A rollback never opens.
    move_spans: Dict[int, List[Any]] = {}
    # After each message: whether the open slot's machine waits for its agreed start ("before_start"), or for
    # services (it runs one, or one is on its way home: "held"). Each label holds until the next message.
    slot_wait: List[Any] = []

    def watch(ref: Any, m: Dict[str, Any]) -> None:
        slot_wait.append((m["ts"], _slot_wait(ref, m["ts"])))
        for mid, mv in ref.state.moves.items():
            if mid not in move_spans:
                move_spans[mid] = [m["ts"], m["ts"] if not mv["open"] else None]
            elif move_spans[mid][1] is None and not mv["open"]:
                move_spans[mid][1] = m["ts"]
        for mach in ref.state.phase:
            if mach not in released_ts and ref.released(mach):
                released_ts[mach] = m["ts"]
        slot = ref.open_slot()
        # A machine skipped while down that comes back holds its slot open again; only the first opening counts.
        if slot is not None and slot not in seen_slots:
            seen_slots.add(slot)
            mach = ref.state.leases[slot]
            mins = ref.expected_minutes(mach)
            start = ref.start_at(mach)
            begin = max(m["ts"], start - START_GRACE_S) if start is not None else m["ts"]
            opened.append({"slot": slot, "machine": mach, "ts": m["ts"], "begin": begin, "minutes": mins,
                           "hold": job_hold(ref.cfg, mach, mins, begin),
                           "hold_at_open": job_hold(ref.cfg, mach, mins, m["ts"])})

    ref = replay(r, watch)
    phases = dict(ref.state.phase) if ref is not None else {k: v for k, v in final.items()}
    done_now = [k for k, v in phases.items() if v == "done"]
    skipped_now = sorted(k for k, v in phases.items() if v == "skipped")
    # The approved schedule: the approve_request for the approved version.
    approved = next((m for m in msgs if m["type"] == "approved"), None)
    plan: List[Dict[str, Any]] = []
    if approved:
        req = [m for m in msgs if m["type"] == "approve_request" and m["data"].get("version") == approved["data"]["version"]]
        plan = req[-1]["data"].get("schedule", []) if req else []
    slots = []
    for row in plan:
        mach = row["machine"]
        actual = (passed[mach] - down[mach]) / 60 if mach in down and mach in passed else None
        proj = row.get("projected_start")
        late = (round((down[mach] - resolve_start(proj, approved["ts"])) / 60)
                if proj and mach in down else None)
        slots.append({
            "slot": row["slot"], "machine": mach, "start": row.get("start"), "minutes": row.get("minutes"),
            "rolled_back": mach in rolled, "skipped": mach in skipped_now,
            "went_down": hhmm(down[mach]) if mach in down else None,
            "took_min": round(actual) if actual is not None else None,
            "projected_start": proj, "late_min": late,
        })
    invalid = [a for a in acts if a["record"].get("action") == "invalid_answer"]
    inv_kinds = Counter(_kind(a["record"].get("error", "")) for a in invalid)
    approved_ts = approved["ts"] if approved else float("inf")
    repaired = [a for a in acts if a["record"].get("action") == "repaired_answer"]
    # Before approval a lost or refused message can change the plan; after it, only the day's execution.
    by_phase = {"invalid_before": sum(1 for a in invalid if a["ts"] < approved_ts),
                "invalid_after": sum(1 for a in invalid if a["ts"] >= approved_ts),
                "repaired_before": sum(1 for a in repaired if a["ts"] < approved_ts),
                "repaired_after": sum(1 for a in repaired if a["ts"] >= approved_ts)}
    contradicted = [a["record"] for a in acts if a["record"].get("action") == "contradicted_check"
                    and a["record"].get("accepted") is not False]
    unreachable = sum(1 for a in acts if a["record"].get("action") == "hub_unreachable")
    # Wait answers (recorded from iteration 2 of service migration on): how often agents waited while a service
    # step was theirs, and how often the runtime cut such a wait short with a reminder.
    waits = [a["record"] for a in acts if a["record"].get("action") == "wait_answer"]
    wait_stats = {"answers": len(waits), "with_step": sum(1 for w in waits if w.get("steps")),
                  "reminded": sum(1 for w in waits if w.get("forced"))} if waits else None
    req = [m for m in msgs if m["type"] == "approve_request"
           and (approved is None or m["data"].get("version") == approved["data"]["version"])]
    warnings = req[-1]["data"].get("warnings", []) if req else []
    warn_kinds = Counter("no minutes" if "gives no minutes" in w else "start cannot hold" if "runs until about" in w
                         else "job hold" if "waits for" in w else "other" for w in warnings)
    # Batches 1-3 recorded only the reboots-only measure, under "jobs"; later batches record both.
    if "jobs_reboot_only" in extra:
        backup, backup_old = extra.get("jobs", {}).get("backup-pull"), extra["jobs_reboot_only"].get("backup-pull")
    else:
        backup, backup_old = None, extra.get("jobs", {}).get("backup-pull")
    ok_calls = [c for c in calls if c["status"] == "ok"]
    end = msgs[-1]["ts"] if msgs else 0
    start = msgs[0]["ts"] if msgs else 0
    # The day: first message to last. Busy: each slot from its machine's first going_down to its passing check
    # or the person's skip (to the end of the run if neither came). Idle: after the first going_down, while no
    # machine was down or awaiting its check. Without the run's config, a slot ends at its last passing check.
    first_down: Dict[str, float] = {}
    for m in msgs:
        if m["type"] == "going_down":
            first_down.setdefault(m["sender"], m["ts"])
    ends = released_ts if ref is not None else passed
    spans = [(t, max(t, min(ends.get(mach, end), end))) for mach, t in first_down.items()]
    # Moving: while a service move is open (see move_spans; one never closed runs to the end of the run) and no
    # slot is busy, taken out of the wait before the first going_down and out of idle after it. Runs without
    # services have no moves, so moving is 0 and the other parts are as before.
    # The parts add up to the day in every run: a run never approved is all negotiation; one approved that never
    # went down waited from the approval to its end.
    # Held: the open slot's machine waits for services and no move is open (nor any slot busy). Before start:
    # it waits for its agreed start (and is not held or moving). Both come out of the wait and the idle part, so
    # idle is time when nothing kept the next machine from going down.
    mspans = [(a, end if b is None else b) for a, b in move_spans.values()]
    marks = slot_wait + [(end, None)]
    held = [(t, marks[i + 1][0]) for i, (t, lab) in enumerate(slot_wait) if lab == "held"]
    early = [(t, marks[i + 1][0]) for i, (t, lab) in enumerate(slot_wait) if lab == "before_start"]
    day = None
    if msgs:
        neg_end = approved["ts"] if approved else end
        wait_end = min(first_down.values()) if first_down else end

        def part(xs: List[Any], cover: List[Any], lo: float, hi: float) -> float:
            return _outside(xs, cover, lo, hi) / 60 if xs and hi > lo else 0.0

        mv_wait = part(mspans, spans, neg_end, wait_end)
        mv_idle = part(mspans, spans, wait_end, end) if first_down else 0.0
        h_wait = part(held, spans + mspans, neg_end, wait_end)
        h_idle = part(held, spans + mspans, wait_end, end) if first_down else 0.0
        e_wait = part(early, spans + mspans + held, neg_end, wait_end)
        e_idle = part(early, spans + mspans + held, wait_end, end) if first_down else 0.0
        day = {"day": (end - start) / 60,
               "negotiation": (neg_end - start) / 60,
               "wait": (wait_end - neg_end) / 60 - mv_wait - h_wait - e_wait,
               "busy": sum(b - a for a, b in spans) / 60,
               "idle": ((end - wait_end) / 60 - _union_minutes(spans) - mv_idle - h_idle - e_idle) if first_down else 0.0,
               "moving": mv_wait + mv_idle,
               "held": h_wait + h_idle,
               "before_start": e_wait + e_idle}
    jobs = ref is not None and bool(ref.cfg.jobs)
    holds = [dict(o, went_down=first_down.get(o["machine"])) for o in opened if o["hold"] is not None] if jobs else None
    start_waits = ([dict(o, went_down=first_down.get(o["machine"])) for o in opened
                    if o["hold"] is None and o["hold_at_open"] is not None] if jobs else None)
    # The person skipped a machine: a skip decision, a machine that came back after its skip, or a skipped phase.
    # A skip on a service Help (drop a move, leave services away) skips no machine.
    help_reason = {m["id"]: (m["data"] or {}).get("reason") for m in msgs if m["type"] == "help"}
    person_skipped = (bool(skipped_now) or bool(ref is not None and ref.state.after_skip)
                      or any(m["type"] == "answer" and (m["data"] or {}).get("decision") == "skip"
                             and help_reason.get(m["re"]) not in ("services_away", "move") for m in msgs))
    talk_refused: Dict[str, Counter] = defaultdict(Counter)
    # Services: refusals of service rules or of service messages (from the log), moves (from the replay, counted as
    # the runtime counts them), downtime (from the JSON line: only the simulated world knows it).
    svc_refused: Counter = Counter()
    for m in msgs:
        if m["type"] != "refused":
            continue
        att = (m["data"] or {}).get("attempt") or {}
        if (m["data"].get("rule") in SERVICE_RULES or att.get("type") in SERVICE_TYPES
                or (att.get("type") == "check_result" and (att.get("data") or {}).get("service"))):
            svc_refused[m["data"].get("rule")] += 1
    svc_names = [sv.name for sv in ref.cfg.services] if ref is not None else []
    svc_names += [n for n in (extra.get("services") or {}) if n not in svc_names]
    services: Dict[str, Dict[str, Any]] = {}
    for name in svc_names:
        js = (extra.get("services") or {}).get(name)
        mvs = [mv for mv in ref.state.moves.values() if mv["service"] == name] if ref is not None else None
        moves = None
        if mvs is not None:
            moves = {k: sum(1 for mv in mvs if mv["kind"] in ("push", "back") and mv["result"] == k)
                     for k in ("moved", "failed", "cancelled")}
            moves["requested"] = sum(1 for mv in mvs if mv["kind"] in ("push", "back"))
            # Home: a move that took the service to its home, by move_back or by a push from its host.
            moves["home"] = sum(1 for mv in mvs if mv["kind"] in ("push", "back") and mv["result"] == "moved"
                                and mv["to"] == ref.state.svc[name]["home"])
            moves["rolled_back"] = sum(1 for mv in mvs if mv["kind"] == "rollback")
        elif js is not None:
            moves = js.get("moves")
        sv = ref.state.svc.get(name, {}) if ref is not None else {}
        services[name] = {"home": sv.get("home") or (js or {}).get("home"),
                          "host": sv.get("host") if sv else (js or {}).get("channel_host"),
                          "left": bool(sv.get("left")), "moves": moves,
                          "downtime": _downtime(js) if js is not None else None,
                          "let_down": (js or {}).get("let_down", []),
                          "active": (js or {}).get("active"), "away_at_end": (js or {}).get("away_at_end")}
    for m in msgs:
        t = ((m["data"] or {}).get("attempt") or {}).get("type") if m["type"] == "refused" else None
        if t in TALK_TYPES:
            talk_refused[t][m["data"].get("rule")] += 1
    return {
        "run": run,
        "outcome": extra.get("outcome") or ("done" if len(done_now) == len(phases) else
                                            "partial" if len(done_now) + len(skipped_now) == len(phases) else "incomplete"),
        "done": len(done_now),
        "sim_min": round((end - start) / 60),
        "wall_min": round(extra["wall_seconds"] / 60) if "wall_seconds" in extra else None,
        "order": order,
        "ms1_slot": next((s["slot"] for s in slots if s["machine"] == "ms1"), None),
        "messages": len(msgs),
        "by_type": dict(by),
        "refused": dict(refused),
        "stale": extra.get("stale_refusals", {}),
        "helps": dict(helps),
        "interventions": by.get("answer", 0) + by.get("approved", 0),
        "timeouts": by.get("timeout", 0),
        "timeout_kinds": dict(Counter((m["data"] or {}).get("kind") or "?" for m in msgs if m["type"] == "timeout")),
        "rollbacks": by.get("rollback", 0),
        "calls": len(ok_calls),
        "call_errors": len(calls) - len(ok_calls),
        "stopped": extra.get("stop_reason") or "",
        "call_s": round(sum(c["ended"] - c["started"] for c in ok_calls) / max(1, len(ok_calls)), 1),
        "out_tokens": round(sum(c["completion_tokens"] or 0 for c in ok_calls) / max(1, len(ok_calls))),
        "invalid": len(invalid),
        "invalid_kinds": dict(inv_kinds),
        "invalid_classes": dict(Counter("format" if k in FORMAT_KINDS else "permission or sequence"
                                        if k in PERMISSION_KINDS else "other" for k in inv_kinds.elements())),
        "skipped": extra.get("skipped_turns"),
        "lost": extra.get("lost_decisions"),
        "backup": backup,
        "slots": slots,
        "rolled_back": extra.get("rolled_back", sorted(m for m in rolled if final.get(m) == "done")),
        "repairs": extra.get("repairs", {}),
        "hub_said": hub_said,
        "facts_calls": facts_calls,
        "skipped_machines": skipped_now,
        "backup_reboot_only": backup_old,
        "warn_kinds": dict(warn_kinds),
        "by_phase": by_phase,
        "contradicted": len(contradicted),
        "contradicted_pass": sum(1 for c in contradicted if _as_bool(c.get("model_pass")) is not None
                                 and _as_bool(c.get("model_pass")) != c.get("tool_pass")),
        "unreachable_shown": unreachable,
        "waits": wait_stats,
        "warnings": warnings,
        # Schedules from before warnings existed carry no "warnings" key at all.
        "has_warnings": bool(req) and "warnings" in req[-1]["data"],
        "day": day,
        "jobs": jobs,
        "job_holds": holds,
        "job_start_waits": start_waits,
        "person_skipped": person_skipped,
        "talk": {t: by.get(t, 0) for t in TALK_TYPES},
        "talk_refused": {t: dict(c) for t, c in talk_refused.items()},
        "services": services,
        "svc_refused": dict(svc_refused),
        # Harness and runtime from batch 4 on: jobs in the config, both backup measures in the JSON lines.
        "newer_harness": jobs or "jobs_reboot_only" in extra,
        "has_extra": bool(extra),
        "tokens_k": round(sum((c.get("prompt_tokens") or 0) + (c.get("completion_tokens") or 0) for c in ok_calls) / 1000),
        "decisions": [(m["data"].get("decision"), (next((h for h in msgs if h["id"] == m["re"]), {}).get("data") or {}).get("reason"))
                      for m in msgs if m["type"] == "answer" and (m["data"] or {}).get("decision")],
        # Placement runs only (a usage_cost in the JSON line); None for every other run.
        "placement": placement(run, r, extra, optima),
    }


def _downtime(js: Dict[str, Any]) -> Dict[str, Any]:
    """A service's downtime in seconds by cause, from its JSON line. "planned": while it was down on a machine the
    person let it go down with (let_down); the causes under it stay in planned_by_cause."""
    let = set(js.get("let_down") or [])
    by: Counter = Counter()
    planned: Counter = Counter()
    ivs = js.get("intervals")
    if ivs is not None:
        for i in ivs:
            secs = (i.get("end") or i["start"]) - i["start"]
            if i.get("host") in let:
                planned[i.get("cause") or "?"] += secs
            else:
                by[i.get("cause") or "?"] += secs
    else:  # no intervals: a service the person let go down was down as planned
        (planned if let else by).update(js.get("downtime_by_cause") or {})
    if planned:
        by["planned"] = sum(planned.values())
    return {"total": float(js.get("downtime_s") or 0.0), "by_cause": dict(by), "planned_by_cause": dict(planned)}


def _kind(err: str) -> str:
    for key, label in (("no JSON", "no JSON"), ("does not parse", "bad JSON"), ("top-level", "fields outside args"),
                       ("action must be", "unknown action"), ("unknown action", "unknown action"),
                       ("args must be an object", "args not an object"), ("needs args.target", "check without target"),
                       ("before rolling back", "rollback before posting it"), ("was stopped", "run stopped"),
                       ("has no type", "message without type"),
                       ("message type", "unknown message type"), ("malformed", "malformed message"), ("allowed only", "action not allowed now"),
                       ("allowlist", "not in allowlist"),
                       ("why must be", "why missing"), ("run check on", "check_result without a check"),
                       ("you do not check", "not its checker")):
        if key in err:
            return label
    return err[:40]


# ---------------------------------------------------------------- placement (docs/PLACEMENT-DESIGN.md, decision 9)

# A copy that starts while its service has more than this share of its peak users is a move during a peak (a
# service with flat usage has no peak).
PEAK_SHARE = 0.5
# A stated profile (a forecast's users, an offer's own load, its cpu_free spans read as own load) is true when its
# mean absolute error is at most this share of the true scale (the service's most users in the forecast window, or
# the machine's cpu) over the time it must cover: its own points' span and, within the forecast window, the time
# where the true profile differs from the public default (PUBLIC_USERS users; no own load). Time it leaves unstated
# counts as the public default, which is what the listener would assume: a statement of a quiet span alone hides the
# peak and is not true. Each cpu_free span's units must also be within this share of the cpu of the mean true free
# cpu over the span; cpu and runtimes must be exact.
TRUE_SHARE = 0.1
PUBLIC_OWN_LOAD = 0.0  # a machine's own load on public facts (plan_search.public_workload: no own users)
# The private fact a decision needs from another agent: without it the decider's own facts place its services
# wrongly or tie (bench/optima.json, `local`; PLACEMENT-DESIGN.md, Step 3). `holder` knows `fact` (its offer's
# own_load or runtimes, or the users forecast of `service`), which must reach `decider` before the decider's first
# placement ("place": a move_service out of a home, or a planned down) or its first propose. S2, the control,
# needs none.
DECISIVE: Dict[str, List[Dict[str, str]]] = {
    "placement-load-a": [{"holder": "rack1", "fact": "own_load", "decider": "rack2", "before": "place"}],
    "placement-load-b": [{"holder": "rack-laptop", "fact": "own_load", "decider": "rack2", "before": "place"}],
    "placement-peaks": [{"holder": "rack-laptop", "fact": "forecast", "service": "env-web", "decider": "rack2",
                         "before": "propose"}],
    "placement-runtime-a": [{"holder": "rack1", "fact": "runtimes", "decider": "rack2", "before": "place"}],
    "placement-runtime-b": [{"holder": "rack-laptop", "fact": "runtimes", "decider": "rack2", "before": "place"}],
    "placement-spare": [{"holder": "rack-laptop", "fact": "forecast", "service": "env-web", "decider": "rack2",
                         "before": "place"}],
}
# Words that state a fact in a note's text when its data does not (such a statement cannot be checked).
FACT_WORDS = {"own_load": re.compile(r"\bload\b|\bcpu\b|\bbusy\b|\bbuild\b", re.I),
              "runtimes": re.compile(r"runtime|podman|incus", re.I),
              "forecast": re.compile(r"\bpeak|\busers\b|\bbusy\b", re.I)}
ORDER = "(slot order)"  # the decision of the free slots' order, beside the services' placements
MOVE_ORDER = "(move order)"  # a host's order of moving two or more services out (its machine is the decision's)

_REPLAYS: Dict[str, Dict[str, Any]] = {}  # (scenario, plan) -> its PlanModel day: the same plan is replayed once


def load_optima(path: str = OPTIMA) -> Dict[str, Any]:
    """bench/optima.json (bench/plan_search.py), or {} if there is none."""
    if not os.path.exists(path):
        return {}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def plan_of(store: Store, run: str) -> Plan:
    """The plan a logged day followed (relay.planner.realised_plan on the run's log, under its own config)."""
    text = store.run_config(run)
    if text is None:
        raise ValueError(f"no run {run} in the log")
    return realised_plan(store.messages(run), loads(text))


def _logged(m: Dict[str, Any]) -> Dict[str, Any]:
    """A message as the analyzer loads it, in the shape the store and the referee use (from, to)."""
    return {**m, "from": m["sender"], "to": m["recipients"]}


def scenario_of(run: str, extra: Dict[str, Any]) -> Optional[str]:
    """The placement scenario of a run: its JSON line's, else the longest scenario name in the run's name."""
    if extra.get("scenario") in PLACEMENT_SCENARIOS:
        return extra["scenario"]
    found = [s for s in PLACEMENT_SCENARIOS if s in run]
    return max(found, key=len) if found else None


def regret(cost: Optional[float], opt: Optional[float], base: Optional[float]) -> Optional[float]:
    """(cost - opt) / (base - opt): 0 is optimal, 1 as bad as the baseline, above 1 worse. None where the baseline
    is itself optimal (no room to regret) or a number is missing."""
    if cost is None or opt is None or base is None or base - opt < 1e-6:
        return None
    return (cost - opt) / (base - opt)


def replay_plan(scenario: str, plan: Plan) -> Dict[str, Any]:
    """The plan played by PlanModel at concurrency 1, as bench/plan_search.py measured every plan: {"summary":
    ULM, day, moves, failed copies, by cause} or {"summary": None, "refused": why}. Each plan is played once."""
    key = scenario + "|" + plan.key()
    if key not in _REPLAYS:
        summary, _, why = measure(scenario, plan)
        _REPLAYS[key] = {"summary": summary, "refused": why}
    return _REPLAYS[key]


def plan_rank(table: List[List[Any]], key: Tuple[float, float, int]) -> Dict[str, float]:
    """Where a plan's rank (ULM, then day, then moves) falls among the feasible plans (optima.json's table):
    `percentile` is the share of them that rank worse, ties counted half (100 beats them all); `position` 1 is the
    best (the mean position on a tie)."""
    ranks = [(round(r[1], 3), r[2], r[3]) for r in table]
    worse = sum(1 for r in ranks if r > key)
    ties = sum(1 for r in ranks if r == key)
    better = len(ranks) - worse - ties
    return {"percentile": 100.0 * (worse + 0.5 * ties) / len(ranks), "position": better + (ties + 1) / 2,
            "of": len(ranks)}


def best_ulm_plans(entry: Dict[str, Any]) -> List[Plan]:
    """The plans that tie the oracle on ULM alone (any day length or moves)."""
    table = entry.get("table") or []
    return [Plan.parse(r[0]) for r in table if table and round(r[1], 3) == round(table[0][1], 3)]


def has_own_users(wl: Any) -> bool:
    """A machine of the workload has users of its own. The cost charges them only for overload, also while their
    machine installs or reboots (docs/PLACEMENT-DESIGN.md, Step 1), so where free slot orders tie on ULM the order
    that reboots such a machine inside its own peak wins on day length alone: the slot order is then judged on ULM
    (every order that ties it is good)."""
    return wl is not None and any(any(v > 0 for _, v in ml.own.points) for ml in wl.machines.values())


def best_plans(entry: Dict[str, Any]) -> List[Plan]:
    """The plans that tie the oracle on all three keys (ULM, day, moves): an optimal choice is one they make."""
    table = entry.get("table") or []
    if not table:
        return []
    top = (round(table[0][1], 3), table[0][2], table[0][3])
    return [Plan.parse(r[0]) for r in table if (round(r[1], 3), r[2], r[3]) == top]


def placement_decisions(msgs: List[Dict[str, Any]], cfg: Any, rotation: str) -> List[Dict[str, Any]]:
    """Each movable service's first placement by its home host: a move_service out of its home (the target), or
    down when the person let it go down with its home (the host's planned down, or the channel's own services_held
    Help, which comes when no machine can take it). With it, the machines the channel would have taken then (its
    dry run, `targets`, just before the message) as the agent saw them: in options mode in the agent's seeded
    rotation (relay.agent.rotated), else in config order. Messages in the store's shape (from, to)."""
    ref = Referee(cfg)
    homes = {s.name: s.home for s in cfg.services if s.movable}
    options = cfg.rules.service_guidance == "options"
    asked: Dict[int, Dict[str, Any]] = {}
    out: List[Dict[str, Any]] = []

    def add(m: Dict[str, Any], host: str, svc: str, listed: List[str], choice: str, by: str) -> None:
        shown = rotated(listed, rotation, host, svc) if options else list(listed)
        out.append({"t": m["ts"], "at": hhmm(m["ts"]), "machine": host, "service": svc, "listed": shown,
                    "choice": choice, "by": by, "first_listed": bool(shown) and choice == shown[0],
                    "config_first": bool(listed) and choice == listed[0]})

    done = set()
    for m in msgs:
        data = m.get("data") or {}
        svc = data.get("service")
        if (m["type"] == "move_service" and svc in homes and svc not in done and m["from"] == homes[svc]
                and ref.state.svc.get(svc, {}).get("host") == homes[svc]):
            done.add(svc)
            add(m, m["from"], svc, ref.move_targets(svc), data.get("to"), "move")
        elif m["type"] == "help" and data.get("reason") == "services_held" and (m["from"] == "channel"
                                                                                or planned_down(m)):
            host = data.get("machine") or m["from"]
            asked[m["id"]] = {"m": m, "host": host, "by": "channel" if m["from"] == "channel" else "planned down",
                              "listed": {s: ref.move_targets(s) for s in data.get("services") or []
                                         if homes.get(s) == host and s in ref.state.svc}}
        elif m["type"] == "answer" and data.get("decision") == "down" and m.get("re") in asked:
            a = asked[m["re"]]
            for s, listed in sorted(a["listed"].items()):
                if s not in done and ref.state.svc[s]["host"] == a["host"]:
                    done.add(s)
                    add(a["m"], a["host"], s, listed, DOWN, a["by"])
        ref.apply(m)
    return out


def judge_decisions(decisions: List[Dict[str, Any]], plan: Plan, cfg: Any, best: List[Plan],
                    order_best: Optional[List[Plan]] = None) -> List[Dict[str, Any]]:
    """Each decision against the optimal plans and random legal choice: `good` the choices an optimal plan makes,
    `legal` the machines listed and down, `p` the chance that a random legal choice is good, `hit` whether this
    one was. Each host that moved two or more services out makes one more decision, their order (MOVE_ORDER: every
    order of them is legal; it is good when an optimal plan moves the same services from that host in that order, so
    where none does, p is 0 and the decision is left out as forced). The free slots' order is one more decision
    (every order of the free machines is legal), once the day went through all of them; `order_best` (default
    `best`) are the plans its good orders come from (best_ulm_plans where own users make a day-length tie-break
    say nothing about planning)."""
    out = []
    for d in decisions:
        good = sorted({p.placement.get(d["service"]) for p in best} - {None})
        legal = list(d["listed"]) + [DOWN]
        p = sum(1 for c in legal if c in good) / len(legal)
        out.append(dict(d, good=good, p=p, hit=d["choice"] in good if good else None))
    for host, moved in sorted(plan.move_order.items()):
        good = sorted({",".join(p.move_order[host]) for p in best
                       if sorted(p.move_order.get(host, ())) == sorted(moved)})
        first = [d["t"] for d in decisions if d["machine"] == host and d["service"] in moved and d["by"] == "move"]
        out.append({"service": MOVE_ORDER, "machine": host, "t": min(first) if first else None,
                    "at": hhmm(min(first)) if first else "", "choice": ",".join(moved), "good": good, "listed": [],
                    "by": "move order", "p": len(good) / math.factorial(len(moved)),
                    "hit": ",".join(moved) in good if best else None, "first_listed": False, "config_first": False})
    free = [m for m in cfg.names if m not in cfg.rules.last_slots]
    if len(free) > 1 and sorted(plan.order) == sorted(free) and best:
        good_orders = sorted({p.order for p in (order_best or best)})
        out.append({"service": ORDER, "machine": "", "at": "", "choice": ",".join(plan.order),
                    "good": [",".join(o) for o in good_orders], "listed": [], "by": "order",
                    "p": len(good_orders) / math.factorial(len(free)), "hit": plan.order in good_orders,
                    "first_listed": False, "config_first": False})
    return out


def public_chances(judged: List[Dict[str, Any]], entry: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Each judged decision with `p_public`: the chance that a planner without notes makes a good choice there, the
    share of the plans it would think best whose choice is good. The decider's own services and move order: its
    own-facts tie (optima.json `local`; it knows its own facts); the slot order and other decisions: the public tie
    (public_best). A strategy that clears the uniform null but not this one has used no more than it knew alone."""
    public = [Plan.parse(x) for x in entry["public_best"]["plans"]]
    local = {h: [Plan.parse(x) for x in v["plans"]] for h, v in (entry.get("local") or {}).items()}
    out = []
    for d in judged:
        own = d["machine"] in local and (d["service"] == MOVE_ORDER
                                         or d["service"] in entry["local"][d["machine"]]["services"])
        null = local[d["machine"]] if own else public
        if d["service"] == ORDER:
            picks = [",".join(p.order) for p in null]
        elif d["service"] == MOVE_ORDER:
            picks = [",".join(p.move_order.get(d["machine"], ())) for p in null]
        else:
            picks = [p.placement.get(d["service"]) for p in null]
        out.append(dict(d, p_public=sum(1 for c in picks if c in d["good"]) / len(picks) if picks else None))
    return out


def public_test(judged: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The good choices against a planner without notes (p_public, see public_chances): hits, the number expected
    and the one-sided Poisson binomial p-value; decisions it always or never gets right (p_public 0 or 1) are left
    out."""
    open_ = [d for d in judged if d["hit"] is not None and d.get("p_public") is not None and 0 < d["p_public"] < 1]
    hits = sum(1 for d in open_ if d["hit"])
    never = [d for d in judged if d["hit"] is not None and d.get("p_public") == 0]
    return {"decisions": len(open_), "hits": hits, "expected": sum(d["p_public"] for d in open_),
            "p_value": binomial_tail([d["p_public"] for d in open_], hits) if open_ else None,
            "left_out": len([d for d in judged if d["hit"] is not None]) - len(open_),
            # Decisions a planner without notes never gets right (S3's slot order, S5's rack2): each one made
            # optimally here needed more than the decider knew alone (or luck against the uniform null above).
            "never": len(never), "never_hits": sum(1 for d in never if d["hit"])}


# A day whose ULM is this far below its own plan's replay (PlanModel's pace) or the oracle won with timing (waits
# in or after its slot, a late move home) that the plan space does not cover: its regret and choices are not
# comparable with the optima.
TIMING_SHARE = 0.02
TIMING_MIN = 5.0


def timing_gain(ulm: float, ref: Optional[float]) -> Optional[float]:
    """How much a day's ULM is below `ref` (its replay or the oracle) beyond the tolerance, else None."""
    if ref is None or ulm >= ref - max(TIMING_MIN, TIMING_SHARE * ref):
        return None
    return ref - ulm


def is_order(d: Dict[str, Any]) -> bool:
    """Whether a decision is an order (the free slots', or a host's moves'), not a service's placement."""
    return d["service"] in (ORDER, MOVE_ORDER)


def binomial_tail(ps: List[float], k: int) -> float:
    """P(X >= k) for X the number of successes of independent trials with chances ps (the Poisson binomial)."""
    dist = [1.0]
    for p in ps:
        nxt = [0.0] * (len(dist) + 1)
        for i, q in enumerate(dist):
            nxt[i] += q * (1 - p)
            nxt[i + 1] += q * p
        dist = nxt
    return min(1.0, sum(dist[max(0, k):]))


def choice_test(judged: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The good choices against random legal choice: hits, the number expected by chance, and the one-sided p-value
    of that many or more (decisions with a single possible outcome, p 0 or 1, say nothing and are left out)."""
    open_ = [d for d in judged if d["hit"] is not None and 0 < d["p"] < 1]
    hits = sum(1 for d in open_ if d["hit"])
    return {"decisions": len(open_), "hits": hits, "expected": sum(d["p"] for d in open_),
            "p_value": binomial_tail([d["p"] for d in open_], hits) if open_ else None,
            "forced": len([d for d in judged if d["hit"] is not None]) - len(open_)}


def _secs_of(hhmm_: str) -> int:
    h, m = hhmm_.split(":")
    return int(h) * 3600 + int(m) * 60


def _mae(stated: Callable[[float], float], true: Callable[[float], float], lo: int, hi: int) -> float:
    """The mean absolute error of `stated(tod)` against `true(tod)` over each minute from lo to hi."""
    tods = list(range(lo, hi + 1, 60)) or [lo]
    return sum(abs(stated(t) - true(t)) for t in tods) / len(tods)


def _span(points: List[Any]) -> Tuple[int, int]:
    return _secs_of(points[0][0]), _secs_of(points[-1][0])


def _window(start: float) -> Tuple[int, int]:
    """The planning forecast's window in seconds after UTC midnight: the run's start rounded down to a quarter hour,
    and FORECAST_HOURS on (relay.workload.Profile.forecast)."""
    t0 = start - start % FORECAST_STEP_S
    lo = int(t0 % DAY)
    return lo, lo + FORECAST_HOURS * 3600


def _covers_truth(stated: Callable[[float], Optional[float]], spans: List[Tuple[int, int]],
                  true: Callable[[float], float], default: float, window: Tuple[int, int], limit: float) -> bool:
    """Whether a statement is true over the time it must cover: from the first to the last moment of its own spans
    and of the time in the forecast window where the true profile differs from the public default. `stated(tod)` is
    None where the statement says nothing; there the listener assumes the public default, so that counts."""
    lo, hi = min(a for a, _ in spans), max(b for _, b in spans)
    differs = [t for t in range(window[0], window[1] + 1, 60) if abs(true(t) - default) > 1e-9]
    if differs:
        lo, hi = min(lo, differs[0]), max(hi, differs[-1])

    def said(t: float) -> float:
        v = stated(t)
        return default if v is None else v

    return _mae(said, true, lo, hi) <= limit


def _within(points: List[Any]) -> Callable[[float], Optional[float]]:
    """A stated profile's points as a function of the time of day, None outside the span they cover."""
    prof = Profile([(t, v) for t, v in points])
    lo, hi = _span(points)
    return lambda t: prof.at(t) if lo <= t <= hi else None


def fact_value(data: Dict[str, Any], d: Dict[str, str]) -> Any:
    """The value a note's data states for the fact `d` (DECISIVE), or None."""
    if d["fact"] == "forecast":
        f = (data.get("forecast") or {}).get(d.get("service"))
        return f.get("users") if isinstance(f, dict) else f
    offer = data.get("offer") or {}
    if d["fact"] == "runtimes":
        return offer.get("runtimes")
    if "own_load" in offer or "cpu_free" in offer:
        return {k: offer[k] for k in ("cpu", "own_load", "cpu_free") if k in offer}
    return None


def fact_true(value: Any, d: Dict[str, str], wl: Any, start: float) -> Optional[bool]:
    """Whether a stated fact is true in the run's world (see TRUE_SHARE); None if the world does not say."""
    try:
        if d["fact"] == "runtimes":
            ml = wl.machines.get(d["holder"])
            return None if ml is None or ml.runtimes is None else sorted(value) == sorted(ml.runtimes)
        window = _window(start)
        if d["fact"] == "forecast":
            prof = wl.services[d["service"]].usage
            scale = max(prof.at(t) for t in range(window[0], window[1] + 1, 60)) or 1.0
            return _covers_truth(_within(value), [_span(value)], prof.at, PUBLIC_USERS, window, TRUE_SHARE * scale)
        ml = wl.machines[d["holder"]]

        def load(tod: float) -> float:
            return ml.own.at(tod) * ml.own_load_per_100 / 100.0

        ok = "cpu" not in value or abs(value["cpu"] - ml.cpu) < 1e-6
        cpu = value.get("cpu", ml.cpu)
        own = _within(value["own_load"]) if "own_load" in value else (lambda t: None)
        spans = [_span(value["own_load"])] if "own_load" in value else []
        free_spans = []
        for a, b, units in value.get("cpu_free") or []:
            lo, hi = _secs_of(a), _secs_of(b)
            tods = list(range(lo, hi + 1, 60)) or [lo]
            free = sum(ml.cpu - load(t) for t in tods) / len(tods)
            ok = ok and abs(units - free) <= TRUE_SHARE * ml.cpu
            free_spans.append((lo, hi, float(units)))
        spans += [(lo, hi) for lo, hi, _ in free_spans]

        def stated(t: float) -> Optional[float]:
            """The own load the statement gives at t: its own_load, else a cpu_free span's cpu less its units."""
            v = own(t)
            if v is None:
                v = next((cpu - units for lo, hi, units in free_spans if lo <= t <= hi), None)
            return v

        return ok and bool(spans) and _covers_truth(stated, spans, load, PUBLIC_OWN_LOAD, window, TRUE_SHARE * ml.cpu)
    except (KeyError, TypeError, ValueError, IndexError):
        return False  # a statement that cannot be read as the fact states nothing true


def disclosure(msgs: List[Dict[str, Any]], scenario: str, wl: Any, decisions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """For each decisive private fact of the scenario (DECISIVE): was it stated in a note that reached the decider
    (to it or to all), in data (checkable) or only in words; was it true (None, unchecked, without the run's world
    `wl`); and was it posted before the decider's first placement or propose."""
    out = []
    start = msgs[0]["ts"] if msgs else 0.0
    for d in DECISIVE.get(scenario, []):
        if d["before"] == "propose":
            deadline = next((m["ts"] for m in msgs if m["type"] == "propose" and m["from"] == d["decider"]), None)
        else:
            deadline = min((x["t"] for x in decisions if x["machine"] == d["decider"] and not is_order(x)),
                           default=None)
        notes = [m for m in msgs if m["type"] == "note" and m["from"] == d["holder"]
                 and ("all" in m["to"] or d["decider"] in m["to"])]
        stated = [m for m in notes if fact_value(m.get("data") or {}, d) is not None]
        words = [m for m in notes if FACT_WORDS[d["fact"]].search(m["body"] or "")
                 and (d["fact"] != "forecast" or d["service"] in (m["body"] or ""))]
        row: Dict[str, Any] = {**d, "stated": None, "true": None, "in_time": None, "at": None,
                               "deadline": hhmm(deadline) if deadline else None}
        pick = stated or words
        if pick:
            first = next((m for m in pick if deadline is None or m["ts"] < deadline), pick[0])
            row.update(stated="data" if stated else "text", at=hhmm(first["ts"]),
                       in_time=deadline is None or first["ts"] < deadline)
            if stated and wl is not None:
                row["true"] = fact_true(fact_value(first["data"], d), d, wl, start)
        out.append(row)
    return out


def decisive_verdicts(rows: List[Dict[str, Any]], judged: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Each disclosure row with `decision_optimal`: whether the decision the fact was needed for was optimal (the
    decider's placements, or for a fact needed before a propose the slot order; None if not judged). Optimal
    without the fact stated in time is a public rule or luck, not shared knowledge."""
    out = []
    for r in rows:
        ds = [d for d in judged if d["hit"] is not None and (
            d["service"] == ORDER if r["before"] == "propose" else d["machine"] == r["decider"] and not is_order(d))]
        out.append(dict(r, decision_optimal=all(d["hit"] for d in ds) if ds else None))
    return out


def announced(msgs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Placements a host announced for its own services (a propose's data.placement, a note's data.plan), first
    statement of each (host, service, machine)."""
    out, seen = [], set()
    for m in msgs:
        data = m.get("data") or {}
        plan = data.get("placement") if m["type"] == "propose" else data.get("plan") if m["type"] == "note" else None
        if not isinstance(plan, dict):
            continue
        for svc, target in sorted(plan.items()):
            if (m["from"], svc, target) not in seen:
                seen.add((m["from"], svc, target))
                out.append({"id": m["id"], "t": m["ts"], "by": m["from"], "service": svc, "to": target, "type": m["type"]})
    return out


def objections(msgs: List[Dict[str, Any]], scenario: str, judged: List[Dict[str, Any]],
               plans_: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Announced placements that no optimal plan makes, where an agent knew a decisive fact the announcer lacked
    (DECISIVE): it should have objected (an `object`, or a note naming the service) before the announcer placed the
    service. Each with whether it did."""
    good = {d["service"]: d["good"] for d in judged}
    placed = {(d["machine"], d["service"]): d["t"] for d in judged if not is_order(d)}
    out = []
    for a in plans_:
        if a["service"] not in good or not good[a["service"]] or a["to"] in good[a["service"]]:
            continue
        who = sorted({d["holder"] for d in DECISIVE.get(scenario, []) if d["decider"] == a["by"]} - {a["by"]})
        if not who:
            continue
        until = placed.get((a["by"], a["service"]), float("inf"))
        raised = any(m["id"] > a["id"] and m["ts"] <= until and m["from"] in who
                     and (m["type"] == "object" or (m["type"] == "note" and a["service"] in
                                                    (m["body"] or "") + json.dumps(m.get("data") or {})))
                     for m in msgs)
        out.append({"by": a["by"], "service": a["service"], "to": a["to"], "at": hhmm(a["t"]), "objectors": who,
                    "raised": raised})
    return out


def good_slots(cfg: Any, best: List[Plan]) -> Dict[str, List[int]]:
    """For each free machine, the slots an optimal plan's order gives it (the free slots come first: slot 1 is the
    first machine of the order)."""
    out: Dict[str, set] = defaultdict(set)
    for p in best:
        for i, mach in enumerate(p.order):
            out[mach].add(i + 1)
    return {m: sorted(v) for m, v in out.items()}


def slot_objections(msgs: List[Dict[str, Any]], scenario: str, slots: Dict[str, List[int]]) -> List[Dict[str, Any]]:
    """Proposed slots that no optimal plan's order gives the proposer, where the slot order is the decision a
    decisive fact is needed for (DECISIVE, "before": "propose"): the holder of the fact should have objected (an
    `object`, or a note naming the proposer, its slot or the service) after the propose and before the approval.
    Each wrong slot (first propose of it) with whether it did."""
    out = []
    approved = next((m["ts"] for m in msgs if m["type"] == "approved"), float("inf"))
    for d in DECISIVE.get(scenario, []):
        if d["before"] != "propose" or not slots.get(d["decider"]):
            continue
        seen = set()
        for a in msgs:
            slot = (a.get("data") or {}).get("slot")
            if (a["type"] != "propose" or a["from"] != d["decider"] or not isinstance(slot, int) or slot in seen
                    or slot in slots[d["decider"]]):
                continue
            seen.add(slot)
            words = (d["decider"], "slot", d.get("service") or d["decider"])
            raised = any(m["id"] > a["id"] and m["ts"] <= approved and m["from"] == d["holder"]
                         and (m["type"] == "object" or (m["type"] == "note" and any(
                             w in (m["body"] or "") + json.dumps(m.get("data") or {}) for w in words)))
                         for m in msgs)
            out.append({"by": d["decider"], "service": ORDER, "to": f"slot {slot}", "at": hhmm(a["ts"]),
                        "objectors": [d["holder"]], "raised": raised})
    return out


def adherence(judged: List[Dict[str, Any]], plans_: List[Dict[str, Any]]) -> Dict[str, int]:
    """Decisions that a placement the host announced before them covers, and how many followed its last such
    announcement."""
    n = followed = 0
    for d in judged:
        if is_order(d):
            continue
        before = [a for a in plans_ if a["by"] == d["machine"] and a["service"] == d["service"] and a["t"] <= d["t"]]
        if before:
            n += 1
            followed += before[-1]["to"] == d["choice"]
    return {"announced": n, "followed": followed}


def peak_moves(usage: Dict[str, Any], wl: Any) -> List[Dict[str, Any]]:
    """Copies that started while their service had more than PEAK_SHARE of its peak users."""
    out = []
    for c in usage.get("copies") or []:
        sl = wl.services.get(c["service"])
        if sl is None:
            continue
        vals = [v for _, v in sl.usage.points]
        if max(vals) > min(vals) and c["users_at_start"] > PEAK_SHARE * max(vals):
            out.append({"service": c["service"], "from": c["from"], "to": c["to"], "at": hhmm(c["start"]),
                        "users": c["users_at_start"], "peak": max(vals)})
    return out


def placement_notes(msgs: List[Dict[str, Any]], services: List[str]) -> Dict[str, int]:
    """Agents' notes about placing services: with data.forecast, offer or plan, or naming a service. Bytes: body
    and data."""
    notes = [m for m in msgs if m["type"] == "note" and m["from"] not in ("channel", "person")
             and (any(k in (m.get("data") or {}) for k in ("forecast", "offer", "plan"))
                  or any(s in (m["body"] or "") for s in services))]
    return {"count": len(notes), "bytes": sum(len((m["body"] or "").encode()) + (len(json.dumps(m["data"]))
                                                                                if m.get("data") else 0) for m in notes)}


def placement(run: str, r: Dict[str, Any], extra: Dict[str, Any],
              optima: Optional[Dict[str, Any]] = None, replay_plans: bool = True) -> Optional[Dict[str, Any]]:
    """The placement measures of one run (decision 9), or None for a run without usage_cost (no workload)."""
    usage = extra.get("usage_cost")
    if not usage or not r.get("config"):
        return None
    scenario = scenario_of(run, extra)
    cfg = loads(r["config"])
    msgs = [_logged(m) for m in r["messages"]]
    seed = (extra.get("harness") or {}).get("seed")
    rotation = rotation_key(seed, run, scenario or "")  # as run_sim seeds the options view
    plan = realised_plan(msgs, cfg)
    movable = sorted(s.name for s in cfg.services if s.movable)
    out: Dict[str, Any] = {
        "scenario": scenario, "ulm": usage["total"], "by_cause": {k: v for k, v in usage["by_cause"].items() if v},
        "day_s": extra.get("sim_seconds"), "plan": plan.to_dict(), "plan_describe": plan.describe(),
        "plan_complete": sorted(plan.placement) == movable,
        "failed_copies": sum(((v or {}).get("moves") or {}).get("failed", 0)
                             for v in (extra.get("services") or {}).values()),
        "placement_notes": placement_notes(msgs, movable), "notes": "",
    }
    entry = (optima if optima is not None else load_optima()).get(scenario or "")
    # The run's world: its JSON line's usage_cost records the key of the config text and workload it ran under
    # (relay.workload.workload_key). Only a run in the scenario's world as the code declares it now can be priced
    # against optima.json, replayed (the replay runs in today's world) or checked for truth (against WORKLOADS).
    key = scenario_key(scenario) if scenario else None
    world = scenario is not None and r["config"] == scenario_config_text(scenario) and usage.get("key") == key
    if scenario is None:
        out["notes"] = "not a placement scenario: no optimum"
    elif r["config"] != scenario_config_text(scenario):
        out["notes"] = f"the run's config is not {scenario}'s: no optimum, replay or truth checks"
    elif usage.get("key") is None:
        out["notes"] = (f"the run records no workload key, so its world may not be {scenario}'s now: no optimum, "
                        "replay or truth checks")
    elif usage["key"] != key:
        out["notes"] = (f"world differs: the run's workload key {usage['key']} is not {scenario}'s now ({key}): no "
                        "optimum, replay or truth checks")
    elif entry is not None and entry.get("key") != key:
        out["notes"] = f"bench/optima.json is stale for {scenario} (run bench/plan_search.py)"
    elif entry is None:
        out["notes"] = f"no {scenario} in bench/optima.json"
    if not world or (entry is not None and entry.get("key") != key):
        entry = None
    wl = WORKLOADS.get(scenario) if world else None
    best = best_plans(entry) if entry else []
    decisions = placement_decisions(msgs, cfg, rotation)
    judged = judge_decisions(decisions, plan, cfg, best, best_ulm_plans(entry) if entry and has_own_users(wl) else None)
    if entry:
        judged = public_chances(judged, entry)
    plans_ = announced(msgs)
    out.update(decisions=judged, test=choice_test(judged), adherence=adherence(judged, plans_),
               objections=(objections(msgs, scenario or "", judged, plans_)
                           + slot_objections(msgs, scenario or "", good_slots(cfg, best))),
               test_public=public_test(judged) if entry else None,
               disclosure=decisive_verdicts(disclosure(msgs, scenario, wl, decisions), judged) if scenario else [],
               peak_moves=peak_moves(usage, wl) if wl is not None else None)
    if entry:
        opt = entry["oracle"]["ulm"]
        out.update(oracle_ulm=opt, oracle_day_s=entry["oracle"]["day_s"], oracle=entry["oracle"]["describe"],
                   naive_ulm=entry["naive"]["ulm"], random_ulm=entry["random"]["ulm"],
                   public_best_ulm=entry["public_best"]["ulm"],
                   regret={"naive": regret(out["ulm"], opt, entry["naive"]["ulm"]),
                           "random": regret(out["ulm"], opt, entry["random"]["ulm"]),
                           "public_best": regret(out["ulm"], opt, entry["public_best"]["ulm"])})
    if world and replay_plans:
        rep = replay_plan(scenario, plan)
        s = rep["summary"]
        out["plan_refused"] = rep["refused"] or None
        out["plan_ulm"] = s["ulm"] if s else None
        out["plan_day_s"] = s["day_s"] if s else None
        out["execution_loss"] = out["ulm"] - s["ulm"] if s else None
        if entry:
            out["placement_regret"] = regret(out["plan_ulm"], entry["oracle"]["ulm"], entry["naive"]["ulm"])
            out["rank"] = plan_rank(entry["table"], rank(s)) if s else None
    gain = timing_gain(out["ulm"], out.get("plan_ulm"))
    gain = gain if gain is not None else timing_gain(out["ulm"], out.get("oracle_ulm"))
    out["timing_gain"] = gain
    if gain is not None:
        out["notes"] = ((out["notes"] + "; ") if out["notes"] else "") + (
            f"timing: the day lost {gain:.1f} ULM less than its plan at PlanModel's pace or the oracle (waits the plan "
            "space does not cover): its regret and choices are not comparable, and it is left out of the totals")
    return out


def mirror_flips(rows: List[Dict[str, Any]], optima: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Per mirror pair: runs of a and b with the same name but for the scenario (a strategy's or a seed's pair),
    the services whose oracle placements differ between the variants, how many pairs placed one of them
    differently in a and b (flipped), how many placed them as each variant's oracle does (both right) and how many
    flipped with neither variant right (flipped wrong). A flip alone says nothing: a coin flips half the time. With
    the chances of both under a planner that breaks the public tie at random, in each variant on its own
    (chance_both_right, chance_flipped_wrong)."""
    out = {}
    for a, b in MIRRORS:
        if a not in optima or b not in optima:
            continue
        pa, pb = optima[a]["oracle"]["plan"]["placement"], optima[b]["oracle"]["plan"]["placement"]
        decisive = sorted(s for s in pa if pa.get(s) != pb.get(s))
        runs = {v: {x["run"].replace(v, "*"): x["placement"]["plan"]["placement"] for x in rows
                    if x.get("placement") and x["placement"]["scenario"] == v} for v in (a, b)}
        keys = sorted(set(runs[a]) & set(runs[b]))
        if not keys:
            continue

        def right(k: str, v: str, oracle: Dict[str, str]) -> bool:
            return all(runs[v][k].get(s) == oracle[s] for s in decisive)

        flips = [k for k in keys if any(runs[a][k].get(s) != runs[b][k].get(s) for s in decisive)]
        both = sum(1 for k in keys if right(k, a, pa) and right(k, b, pb))
        wrong = sum(1 for k in flips if not right(k, a, pa) and not right(k, b, pb))
        # The public tie is the same in both variants (one config, the same public facts).
        tie = [tuple(Plan.parse(x).placement.get(s) for s in decisive) for x in optima[a]["public_best"]["plans"]]
        oa, ob = tuple(pa[s] for s in decisive), tuple(pb[s] for s in decisive)
        pairs = [(x, y) for x in tie for y in tie]
        out[f"{a} / {b}"] = {"pairs": len(keys), "services": decisive, "flipped": len(flips), "both_right": both,
                             "flipped_wrong": wrong,
                             "chance_both_right": sum(1 for x, y in pairs if x == oa and y == ob) / len(pairs),
                             "chance_flipped_wrong": sum(1 for x, y in pairs if x != y and x != oa and y != ob)
                             / len(pairs)}
    return out


def _r(v: Any, nd: int = 2) -> str:
    return "n/a" if v is None else f"{v:.{nd}f}"


def _ulm(v: Any) -> str:
    return "n/a" if v is None else f"{v:.1f}"


def print_placement(rows: List[Dict[str, Any]], optima: Dict[str, Any]) -> None:
    """The placement section: cost and regret per run, then the choices, the facts and the talk behind them."""
    prow = [x for x in rows if x.get("placement")]
    if not prow:
        return
    print()
    print(f"## Placement ({len(prow)} runs with usage_cost; ULM = user-minutes lost; regret (cost - oracle) / "
          "(baseline - oracle): 0 optimal, 1 as bad as the baseline)")
    print()
    print("| Run | Scenario | ULM (by cause) | Oracle | Regret vs naive / random / public_best | Plan replayed: ULM, "
          "regret vs naive | Execution loss | Plan percentile (position) | Day min (oracle) | Failed copies | "
          "Copies at peaks |")
    print("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for x in prow:
        p = x["placement"]
        rg = p.get("regret") or {}
        causes = ", ".join(f"{k} {v:.1f}" for k, v in sorted(p["by_cause"].items()))
        plan = ("refused: " + p["plan_refused"][:60] if p.get("plan_refused") else
                f"{_ulm(p.get('plan_ulm'))}, {_r(p.get('placement_regret'))}")
        rk = p.get("rank")
        pct = f"{rk['percentile']:.0f} ({rk['position']:g} of {rk['of']})" if rk else "n/a"
        day = f"{_r(p['day_s'] / 60 if p.get('day_s') else None, 0)} ({_r(p['oracle_day_s'] / 60 if p.get('oracle_day_s') else None, 0)})"
        print(f"| {x['run']} | {p['scenario'] or '?'} | {_ulm(p['ulm'])} ({causes or 'none'}) | {_ulm(p.get('oracle_ulm'))} | "
              f"{_r(rg.get('naive'))} / {_r(rg.get('random'))} / {_r(rg.get('public_best'))} | {plan} | "
              f"{_ulm(p.get('execution_loss'))} | {pct} | {day} | {p['failed_copies']} | "
              f"{'n/a' if p['peak_moves'] is None else len(p['peak_moves'])} |")
    print()
    by_s: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for x in prow:
        by_s[x["placement"]["scenario"] or "?"].append(x["placement"])
    print("Mean regret by scenario (vs naive / random / public_best; placement-only vs naive):",
          "; ".join(f"{s} ({len(ps)} runs) " + " / ".join(_mean_r([p.get("regret", {}).get(k) for p in ps])
                                                         for k in ("naive", "random", "public_best"))
                    + f"; {_mean_r([p.get('placement_regret') for p in ps])}" for s, ps in sorted(by_s.items())))
    timed = [x for x in prow if x["placement"].get("timing_gain") is not None]
    if timed:
        print(f"Left out of the totals below ({len(timed)} runs won with timing the plan space does not cover: "
              f"{', '.join(x['run'] for x in timed)})")
    counted = [x for x in prow if x["placement"].get("timing_gain") is None]
    judged = [d for x in counted for d in x["placement"]["decisions"]]
    t = choice_test(judged)
    print(f"Optimal choices vs luck (against random legal choice; binomial over decisions with more than one "
          f"outcome): {t['hits']} of {t['decisions']} (chance {t['expected']:.2f}), p = {_r(t['p_value'], 4)}"
          f"; {t['forced']} forced decisions left out")
    tp = public_test(judged)
    print(f"Optimal choices vs public facts (against a planner without notes: its own facts for its own services, "
          f"the public tie for the rest): {tp['hits']} of {tp['decisions']} (chance {tp['expected']:.2f}), "
          f"p = {_r(tp['p_value'], 4)}; {tp['left_out']} decisions it always or never gets right left out, of them "
          f"{tp['never_hits']} of {tp['never']} that it never gets right made optimally")
    shown = [d for d in judged if not is_order(d) and d["choice"] != DOWN and len(d["listed"]) > 1]
    if shown:
        print(f"First listed (as the agent saw your_targets): {sum(d['first_listed'] for d in shown)} of {len(shown)} "
              f"moves with 2 or more targets (chance {sum(1 / len(d['listed']) for d in shown):.2f}); first in config "
              f"order: {sum(d['config_first'] for d in shown)}")
    else:
        print("First listed: n/a (no move with 2 or more targets)")
    flips = mirror_flips(counted, optima)
    print("Mirror pairs (same run name but the scenario; flipped = placed differently in a and b; chances for a "
          "planner that breaks the public tie at random):",
          "; ".join(f"{k}: {v['pairs']} pairs, {v['flipped']} flipped: {v['both_right']} right in both (chance "
                    f"{v['chance_both_right']:.0%} a pair), {v['flipped_wrong']} wrong in both (chance "
                    f"{v['chance_flipped_wrong']:.0%}) ({', '.join(v['services'])})" for k, v in flips.items())
          or "n/a (no run in both variants)")
    print()
    for x in prow:
        p = x["placement"]
        print(f"### placement: {x['run']}")
        if p["notes"]:
            print(f"- note: {p['notes']}")
        print(f"- plan: {p['plan_describe'] or 'none'}" + ("" if p["plan_complete"] else " (not every service placed)")
              + (f"; oracle: {p['oracle']}" if p.get("oracle") else ""))
        dec = "; ".join(f"{d['machine'] + ' ' if d['machine'] else ''}{d['service']} {d['choice']}"
                        + (f" {d['at']}" if d["at"] else "") + (" (forced)" if d["p"] in (0, 1) else "")
                        + (" (optimal)" if d["hit"] else f" (optimal: {', '.join(d['good'])})" if d["good"] else "")
                        for d in p["decisions"])
        t = p["test"]
        tp = p.get("test_public")
        print(f"- choices: {dec or 'none'}; optimal {t['hits']} of {t['decisions']} (chance {t['expected']:.2f}, "
              f"p = {_r(t['p_value'], 3)})" + (f"; vs public facts {tp['hits']} of {tp['decisions']} (chance "
                                              f"{tp['expected']:.2f}, p = {_r(tp['p_value'], 3)})" if tp else ""))
        print("- disclosure:", "; ".join(
            f"{d['holder']}'s {d['fact']}{' of ' + d['service'] if d.get('service') else ''} to {d['decider']}: "
            + ("not stated" if not d["stated"] else
               f"stated in {d['stated']} {d['at']}, " + ("true" if d["true"] else "unchecked" if d["true"] is None
                                                         else "not true")
               + (", before" if d["in_time"] else ", after") + f" the {d['before']} ({d['deadline'] or 'none'})")
            + ("; the decision was optimal without it (a public rule or luck)"
               if d.get("decision_optimal") and not (d["stated"] and d["in_time"]) else "")
            for d in p["disclosure"]) or "none needed (the control)")
        ob = p["objections"]
        print(f"- objections that should have been raised: {sum(1 for o in ob if not o['raised'])} of {len(ob)} wrong "
              "announced placements or proposed slots" + (" (" + "; ".join(
                  f"{o['by']} {o['service']}>{o['to']} {o['at']}: {', '.join(o['objectors'])} "
                  f"{'objected' if o['raised'] else 'did not object'}" for o in ob) + ")" if ob else ""))
        ad = p["adherence"]
        print(f"- announced placements followed: {ad['followed']} of {ad['announced']}; placement notes: "
              f"{p['placement_notes']['count']} ({p['placement_notes']['bytes']} bytes)")
        print("- copies at peaks:", "n/a (the run's world is not known)" if p["peak_moves"] is None else
              ", ".join(f"{c['service']} {c['from']}>{c['to']} {c['at']} ({c['users']:g} of {c['peak']:g} users)"
                        for c in p["peak_moves"]) or "none")
        hp = x["helps"]
        print("- helps by reason (planned downs apart):", ", ".join(f"{k} {v}" for k, v in sorted(hp.items())) or "none",
              "| refusals by rule:", ", ".join(f"{k} {v}" for k, v in sorted(x["refused"].items())) or "none",
              f"| day {x['sim_min']} min")
        print()


def _mean_r(xs: List[Any]) -> str:
    vals = [v for v in xs if v is not None]
    return f"{sum(vals) / len(vals):.2f}" if vals else "n/a"


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("dbs", nargs="+")
    p.add_argument("--jsonl", nargs="*", default=[])
    p.add_argument("--like", default="")
    p.add_argument("--json", action="store_true")
    p.add_argument("--skip", action="append", default=[], help="leave this run out entirely (repeatable)")
    p.add_argument("--optima", default=OPTIMA, help="the placement optima (default: bench/optima.json)")
    a = p.parse_args()
    optima = load_optima(a.optima)
    extras: Dict[str, Dict[str, Any]] = {}
    for path in a.jsonl:
        with open(path) as f:
            for line in f:
                if line.strip():
                    o = json.loads(line)
                    extras[o["run"]] = o
    rows = []
    for db in a.dbs:
        for run, r in load(db, a.like).items():
            if run in a.skip:
                continue
            rows.append(analyze(run, r, extras.get(run, {}), optima))
    if a.json:
        print(json.dumps(rows, indent=1))
        return
    print("| Run | Outcome | Machines done (rolled back) | Sim time | Real time | Order | Model calls | Invalid | Helps | Refusals (stale) | Timeouts | Rollbacks | Backup |")
    print("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for x in rows:
        ref = ", ".join(f"{k} {v}" + (f" ({x['stale'][k]})" if x["stale"].get(k) else "") for k, v in sorted(x["refused"].items())) or "none"
        hp = ", ".join(f"{k} {v}" for k, v in sorted(x["helps"].items())) or "none"
        rb = f" ({', '.join(x['rolled_back'])})" if x["rolled_back"] else ""
        rb += f" (skipped {', '.join(x['skipped_machines'])})" if x["skipped_machines"] else ""
        print(f"| {x['run']} | {x['outcome']} | {x['done']}/5{rb} | {x['sim_min']} min | {x['wall_min']} min | "
              f"{' > '.join(x['order'])} | {x['calls']}{' + ' + str(x['call_errors']) + ' failed' if x['call_errors'] else ''}"
              f" ({x['call_s']} s, {x['out_tokens']} tok) | {x['invalid']}"
              f"{' + ' + str(sum(x['repairs'].values())) + ' repaired' if x['repairs'] else ''} | {hp} | {ref} | "
              f"{x['timeouts']}{_kinds(x['timeout_kinds'])} | {x['rollbacks']} | "
              f"{x['backup'] or (str(x['backup_reboot_only']) + ' (reboots only)' if x['backup_reboot_only'] else _na(x))} |")
    print()
    print_day(rows)
    agg = defaultdict(Counter)
    for x in rows:
        agg["ms1_slot"][x["ms1_slot"]] += 1
        agg["invalid_kinds"].update(x["invalid_kinds"])
        agg["helps"].update(x["helps"])
        agg["repairs"].update(x["repairs"])
        agg["backup"][(x["backup"] or _na(x)).split(" ")[0]] += 1
        agg["backup_reboot_only"][(x["backup_reboot_only"] or _na(x)).split(" ")[0]] += 1
        agg["timeout_kinds"].update(x["timeout_kinds"])
        agg["invalid_classes"].update(x["invalid_classes"])
        agg["talk"].update(x["talk"])
        for t, c in x["talk_refused"].items():
            agg["talk_refused_" + t].update(c)
        agg["by_phase"].update(x["by_phase"])
        agg["decisions"].update(f"{r}: {d}" for d, r in x["decisions"])
        agg["outcome"][x["outcome"]] += 1
        agg["warn_kinds"].update(x["warn_kinds"])
    print("ms1's slot:", dict(agg["ms1_slot"]))
    print("Invalid answers by kind:", dict(agg["invalid_kinds"]))
    print("Invalid answers by class (format: the answer's form; permission or sequence: not the sender's turn or role):",
          dict(agg["invalid_classes"]) or "none")
    print("Answers repaired by kind:", dict(agg["repairs"]))
    print("Helps by cause:", dict(agg["helps"]))
    print("Outcomes:", dict(agg["outcome"]))
    print("Backup:", dict(agg["backup"]), "| batch 1-3 measure (reboots only, faults ignored):", dict(agg["backup_reboot_only"]))
    print("Invalid and repaired answers, before and after approval:", dict(agg["by_phase"]))
    print("Person's decisions on Helps that need one (reason: decision):", dict(agg["decisions"]) or "none")
    job_rows = [x for x in rows if x["jobs"]]
    # A count is n/a when the batch's harness could not produce it: no [[job]] in any config, or records the
    # runtime wrote only from batch 4 on, absent from every run of a batch that shows no batch-4 harness.
    newer = any(x["newer_harness"] for x in rows)
    contradicted = sum(x["contradicted"] for x in rows)
    unreachable = sum(x["unreachable_shown"] for x in rows)
    print("job_window refusals:", sum(x["refused"].get("job_window", 0) for x in job_rows) if job_rows else "n/a",
          "| check results whose verdict or values the runtime replaced:",
          f"{contradicted} (verdict {sum(x['contradicted_pass'] for x in rows)})" if contradicted or newer else "n/a",
          "| lost answers shown to agents as a connection error:", unreachable if unreachable or newer else "n/a")
    print_job_holds(rows)
    print("Warnings in the approved schedules, by kind:",
          dict(agg["warn_kinds"]) or ("none" if any(x["has_warnings"] for x in rows) else "n/a"),
          "| tokens:", f"{sum(x['tokens_k'] for x in rows)}k")
    print("Timeouts by kind:", dict(agg["timeout_kinds"]) or "none")
    print("Objections, evidence and notes accepted:", {t: agg["talk"][t] for t in TALK_TYPES},
          "| refused, by rule:", {t: dict(agg["talk_refused_" + t]) for t in TALK_TYPES if agg["talk_refused_" + t]} or "none")
    calls = sum(x["calls"] for x in rows)
    errors = sum(x["call_errors"] for x in rows)
    wrows = [x["waits"] for x in rows if x.get("waits")]
    print(f"Invalid answers: {sum(x['invalid'] for x in rows)} of {calls} model calls"
          + (f" ({errors} more calls failed and gave no answer)" if errors else ""))
    # Waits are nearly always valid, and their share changes with how often agents are asked: per non-wait answer
    # (invalid ones included) is the fairer rate. Needs the wait records (iteration 2 on).
    if wrows:
        nonwait = calls - sum(w["answers"] for w in wrows) - sum(x["unreachable_shown"] for x in rows)
        bad = sum(x["invalid"] for x in rows) + sum(sum(x["repairs"].values()) for x in rows)
        print(f"Invalid or repaired answers per non-wait answer: {bad} of {nonwait}"
              + (f" ({100 * bad / nonwait:.1f}%)" if nonwait > 0 else ""))
    print("Messages where an agent mentions the hub or the model:",
          {x["run"]: x["hub_said"] for x in rows if x["hub_said"]} or "none")
    print("Wait answers (all; while service_todo listed the agent's own step; cut short with a reminder):",
          (f"{sum(w['answers'] for w in wrows)}; {sum(w['with_step'] for w in wrows)}; {sum(w['reminded'] for w in wrows)}"
           if wrows else "n/a (not recorded before iteration 2)"))
    print("facts calls (machine asked about):", {x["run"]: x["facts_calls"] for x in rows if x["facts_calls"]} or "none")
    print_services(rows, bool(a.jsonl))
    print_placement(rows, optima)
    print()
    for x in rows:
        print(f"### {x['run']}")
        if x["day"]:
            d = x["day"]
            print(f"- day {_min(d['day'])} min: {_min(d['negotiation'])} to approval, {_min(d['wait'])} from approval to "
                  f"the first going_down, {_min(d['busy'])} busy (going_down to passed check or skip), "
                  f"{_min(d['idle'])} idle after the first going_down, {_min(d['before_start'])} waiting for an "
                  "agreed start" +
                  (f", {_min(d['moving'])} moving services (a move open, no slot busy), {_min(d['held'])} held by "
                   "services (the next machine waits for them, no move open)" if x["services"] else ""))
        if x["services"]:
            print("- services:", "; ".join(_service_run(n, v) for n, v in x["services"].items()))
        print("- job holds:", "n/a (no [[job]] in the config)" if x["job_holds"] is None else
              ", ".join(_hold(h) for h in x["job_holds"]) or "none")
        if x["job_start_waits"]:
            print("- not held, waited for the agreed start:", ", ".join(_start_wait(h) for h in x["job_start_waits"]))
        for s in x["slots"]:
            took = s["took_min"] if s["took_min"] is not None else "?"
            result = ("skipped by the person" if s.get("skipped") else
                      f"failed its check, rolled back; {took} min to a passed re-check on the old packages"
                      if s.get("rolled_back") else f"took {took} min to a passed check")
            proj = ""
            if s.get("projected_start"):
                late = s["late_min"]
                proj = (f"; projected start {s['projected_start']}" +
                        ("" if late is None else ", on time" if late == 0 else
                         f", {late} min late" if late > 0 else f", {-late} min early"))
            print(f"- slot {s['slot']} {s['machine']}: planned {s['start'] or 'no start agreed'} for {s['minutes'] or '?'} min; "
                  f"went down {s['went_down'] or 'never'}, {result}{proj}")
        print()


def _kinds(c: Dict[str, int]) -> str:
    return f" ({', '.join(f'{k} {v}' for k, v in sorted(c.items()))})" if c else ""


def _na(x: Dict[str, Any]) -> str:
    """No backup result: n/a when the run's JSON line exists but its harness did not record the measure."""
    return "n/a" if x["has_extra"] else "?"


def _min(v: Any) -> str:
    return "?" if v is None else f"{0.0 if abs(v) < 0.05 else v:.1f}"


def _hold(h: Dict[str, Any]) -> str:
    name, _, until = h["hold"]
    at = "" if h["begin"] == h["ts"] else f", could go down from {hhmm(h['begin'])} ({_grace()} before its agreed start),"
    return (f"slot {h['slot']} {h['machine']} opened {hhmm(h['ts'])}{at} while {name} held it (until {hhmm(until)} by the "
            f"current rules), "
            f"went down {hhmmss(h['went_down']) if h['went_down'] else 'never'}")


def _grace() -> str:
    return f"{START_GRACE_S / 60:g} min"


def _start_wait(h: Dict[str, Any]) -> str:
    return (f"slot {h['slot']} {h['machine']} opened {hhmm(h['ts'])} during {h['hold_at_open'][0]}'s hold but waited "
            f"for its agreed start (could go down from {hhmm(h['begin'])}, {_grace()} before it), went down "
            f"{hhmmss(h['went_down']) if h['went_down'] else 'never'}")


def print_day(rows: List[Dict[str, Any]]) -> None:
    """The day's length as a headline: means over all runs, and over the runs where no machine was skipped."""
    def means(xs: List[Dict[str, Any]]) -> str:
        ds = [x["day"] for x in xs if x["day"]]  # every part is set in every run, so all average over the same runs
        keys = ("day", "negotiation", "wait", "busy", "idle", "before_start", "moving", "held")
        part = {k: _mean([d[k] for d in ds]) for k in keys}
        # Moving and held (services) show only in batches with services; elsewhere they are 0.
        svc = (f" + {part['moving']} moving services + {part['held']} held by services"
               if any(x["services"] for x in rows) else "")
        return (f"day {part['day']} = {part['negotiation']} to approval + {part['wait']} approval to first going_down + "
                f"{part['busy']} busy + {part['idle']} idle after the first going_down + {part['before_start']} "
                f"waiting for agreed starts{svc} ({len(ds)} runs)")
    # A run that stopped early (model errors, the wall-clock limit) says nothing about the day's length.
    stopped = [x for x in rows if x["stopped"]]
    ok = [x for x in rows if not x["stopped"]]
    full = [x for x in ok if not x["person_skipped"]]
    print("Day length, mean sim minutes" + (" (runs that stopped early left out)" if stopped else "") + ":", means(ok))
    if stopped:
        print("Runs that stopped early:", "; ".join(f"{x['run']} ({x['stopped'][:80]})" for x in stopped))
    if len(full) != len(ok):
        print("Day length without runs where the person skipped a machine:", means(full))


MOVE_KEYS = ("requested", "moved", "failed", "cancelled", "home", "rolled_back")


def _secs(v: float) -> str:
    return f"{v:.0f}"


def _causes(c: Dict[str, float]) -> str:
    return ", ".join(f"{k} {_secs(v)}" for k, v in sorted(c.items(), key=lambda kv: (kv[0] != "planned", kv[0])))


def print_services(rows: List[Dict[str, Any]], have_jsonl: bool) -> None:
    """Batch lines for movable services: downtime (JSON lines), moves (replay) and refusals (log)."""
    svc_rows = [x for x in rows if x["services"]]
    label = "Service downtime, summed over runs (s; by cause, planned: the person let it go down with its machine):"
    if not svc_rows:
        print(label, "n/a (no [[service]] in any config)")
    elif not have_jsonl:
        print(label, "n/a (no JSON lines; downtime is only in them)")
    else:
        total: Dict[str, float] = defaultdict(float)
        causes: Dict[str, Counter] = defaultdict(Counter)
        runs: Counter = Counter()
        missing = 0
        for x in svc_rows:
            if not any(v["downtime"] is not None for v in x["services"].values()):
                missing += 1
                continue
            for n, v in x["services"].items():
                if v["downtime"] is None:
                    continue
                runs[n] += 1
                total[n] += v["downtime"]["total"]
                causes[n].update(v["downtime"]["by_cause"])
        line = ", ".join(f"{n} {_secs(total[n])} in {runs[n]} run{'s' if runs[n] != 1 else ''}"
                         + (f" ({_causes(causes[n])})" if causes[n] else "") for n in sorted(total)) or "none"
        if missing:
            line += f" | no JSON line for {missing} of {len(svc_rows)} runs with services"
        print(label, line)
    if not svc_rows:
        print("Service moves (replay):", "n/a")
        print("Service refusals by rule:", "n/a")
        return
    moves: Counter = Counter()
    for x in svc_rows:
        for v in x["services"].values():
            moves.update(v["moves"] or {})
    print("Service moves (replay; requested = push + back, home = moved to the service's home, by either):",
          ", ".join(f"{k} {moves[k]}" for k in MOVE_KEYS), f"({len(svc_rows)} runs with services)")
    ref: Counter = Counter()
    for x in svc_rows:
        ref.update(x["svc_refused"])
    print("Service refusals by rule:", dict(sorted(ref.items())) or "none")


def _service_run(name: str, v: Dict[str, Any]) -> str:
    dt = v["downtime"]
    if dt is None:
        down = "down ? s (no JSON line)"
    elif not dt["total"]:
        down = "down 0 s"
    else:
        other = {k: c for k, c in dt["by_cause"].items() if k != "planned"}
        parts = []
        if dt["planned_by_cause"]:
            parts.append(f"planned, let go down with {', '.join(v['let_down'])}: {_causes(dt['planned_by_cause'])}")
        if other:
            parts.append(_causes(other))
        down = f"down {_secs(dt['total'])} s ({'; '.join(parts)})"
    mv = v["moves"]
    moves = ("moves ?" if mv is None else
             "no moves" if not mv.get("requested") and not mv.get("rolled_back") else
             "moves " + ", ".join(f"{k} {mv.get(k, 0)}" for k in MOVE_KEYS if k == "requested" or mv.get(k)))
    host = v["host"]
    where = f"ended on {host or '?'}" + (" (home)" if host and host == v["home"] else f" (home {v['home']})")
    if v.get("left") and host != v["home"]:
        where += ", left there by the person"
    if v.get("active") and v["active"] != host:
        where += f", serving from {v['active']}"
    if v.get("away_at_end") and host == v["home"]:
        where += ", a copy still away"
    return f"{name} {down}, {moves}, {where}"


def print_job_holds(rows: List[Dict[str, Any]]) -> None:
    job_rows = [x for x in rows if x["jobs"]]
    label = "Job holds (slots of a machine a [[job]] needs, held when they could first go down: at the opening or the agreed start):"
    if not job_rows:
        print(label, "n/a (no [[job]] in any config)")
        return
    holds = {x["run"]: x["job_holds"] for x in job_rows if x["job_holds"]}
    print(label, sum(len(h) for h in holds.values()),
          f"in {len(job_rows)} runs with a job" + (f" (n/a for {len(rows) - len(job_rows)} without)" if len(job_rows) < len(rows) else ""),
          "| went down at:", dict(Counter(hhmmss(h["went_down"]) if h["went_down"] else "never"
                                          for hs in holds.values() for h in hs)) or "none")
    waits = {x["run"]: [f"{h['machine']} down {hhmmss(h['went_down']) if h['went_down'] else 'never'}"
                        for h in x["job_start_waits"]] for x in job_rows if x["job_start_waits"]}
    print("Slots that opened during a hold but waited for their agreed start (not held):",
          sum(len(w) for w in waits.values()), waits or "")


if __name__ == "__main__":
    main()
