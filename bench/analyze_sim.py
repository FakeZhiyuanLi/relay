"""Summarize simulated runs from relay's SQLite logs: one row per run, then what the agents did.

    python3 bench/analyze_sim.py runs/m4/a.sqlite3 runs/m4/b.sqlite3 [--jsonl runs/m4/a.jsonl ...] [--like m4]

Reads only the log (messages, action records, model calls) and, if given, the JSON lines `relay sim --json`
printed (for skipped turns, lost decisions, stale refusals, the backup job and service downtime). Prints Markdown.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from collections import Counter, defaultdict
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from relay.config import loads  # noqa: E402
from relay.agent import _as_bool  # noqa: E402
from relay.rules import START_GRACE_S, Referee, job_hold, resolve_start  # noqa: E402
from relay.services import SERVICE_RULES, SERVICE_TYPES  # noqa: E402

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


def analyze(run: str, r: Dict[str, Any], extra: Dict[str, Any]) -> Dict[str, Any]:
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


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("dbs", nargs="+")
    p.add_argument("--jsonl", nargs="*", default=[])
    p.add_argument("--like", default="")
    p.add_argument("--json", action="store_true")
    p.add_argument("--skip", action="append", default=[], help="leave this run out entirely (repeatable)")
    a = p.parse_args()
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
            rows.append(analyze(run, r, extras.get(run, {})))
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
