"""Summarize simulated runs from relay's SQLite logs: one row per run, then what the agents did.

    python3 bench/analyze_sim.py runs/m4/a.sqlite3 runs/m4/b.sqlite3 [--jsonl runs/m4/a.jsonl ...] [--like m4]

Reads only the log (messages, action records, model calls) and, if given, the JSON lines `relay sim --json`
printed (for skipped turns, lost decisions, stale refusals and the backup job). Prints Markdown.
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
from relay.rules import Referee  # noqa: E402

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


def replay(r: Dict[str, Any]) -> Any:
    """The referee's state at the end of the run, rebuilt from the log under the run's own config."""
    if not r.get("config"):
        return None
    ref = Referee(loads(r["config"]))
    for m in r["messages"]:
        ref.apply({**m, "from": m["sender"], "to": m["recipients"]})
    return ref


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
    verdicts = [m for m in msgs if m["type"] == "check_result" and m["re"] not in overdue_reqs]
    passed = {m["data"]["machine"]: m["ts"] for m in verdicts if m["data"].get("pass")}
    # Each machine's last word, in log order: a pass makes it done; a rollback or a failed check undoes that.
    final: Dict[str, str] = {}
    rolled = set()
    for m in msgs:
        if m["type"] == "check_result" and m["re"] not in overdue_reqs:
            final[m["data"]["machine"]] = "done" if m["data"].get("pass") else "failed"
        elif m["type"] == "rollback":
            final[m["sender"]] = "rolled back"
            rolled.add(m["sender"])
    ref = replay(r)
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
        slots.append({
            "slot": row["slot"], "machine": mach, "start": row.get("start"), "minutes": row.get("minutes"),
            "rolled_back": mach in rolled, "skipped": mach in skipped_now,
            "went_down": hhmm(down[mach]) if mach in down else None,
            "took_min": round(actual) if actual is not None else None,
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
        "rollbacks": by.get("rollback", 0),
        "calls": len(calls),
        "call_s": round(sum(c["ended"] - c["started"] for c in ok_calls) / max(1, len(ok_calls)), 1),
        "out_tokens": round(sum(c["completion_tokens"] or 0 for c in ok_calls) / max(1, len(ok_calls))),
        "invalid": len(invalid),
        "invalid_kinds": dict(inv_kinds),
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
        "warnings": warnings,
        "tokens_k": round(sum((c.get("prompt_tokens") or 0) + (c.get("completion_tokens") or 0) for c in ok_calls) / 1000),
        "decisions": [(m["data"].get("decision"), (next((h for h in msgs if h["id"] == m["re"]), {}).get("data") or {}).get("reason"))
                      for m in msgs if m["type"] == "answer" and (m["data"] or {}).get("decision")],
    }


def _kind(err: str) -> str:
    for key, label in (("no JSON", "no JSON"), ("does not parse", "bad JSON"), ("top-level", "fields outside args"),
                       ("action must be", "unknown action"), ("has no type", "message without type"),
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
              f"{' > '.join(x['order'])} | {x['calls']} ({x['call_s']} s, {x['out_tokens']} tok) | {x['invalid']}"
              f"{' + ' + str(sum(x['repairs'].values())) + ' repaired' if x['repairs'] else ''} | {hp} | {ref} | "
              f"{x['timeouts']} | {x['rollbacks']} | {x['backup'] or (str(x['backup_reboot_only']) + ' (reboots only)' if x['backup_reboot_only'] else '?')} |")
    print()
    agg = defaultdict(Counter)
    for x in rows:
        agg["ms1_slot"][x["ms1_slot"]] += 1
        agg["invalid_kinds"].update(x["invalid_kinds"])
        agg["helps"].update(x["helps"])
        agg["repairs"].update(x["repairs"])
        agg["backup"][(x["backup"] or "?").split(" ")[0]] += 1
        agg["backup_reboot_only"][(x["backup_reboot_only"] or "?").split(" ")[0]] += 1
        agg["by_phase"].update(x["by_phase"])
        agg["decisions"].update(f"{r}: {d}" for d, r in x["decisions"])
        agg["outcome"][x["outcome"]] += 1
        agg["warn_kinds"].update(x["warn_kinds"])
    print("ms1's slot:", dict(agg["ms1_slot"]))
    print("Invalid answers by kind:", dict(agg["invalid_kinds"]))
    print("Answers repaired by kind:", dict(agg["repairs"]))
    print("Helps by cause:", dict(agg["helps"]))
    print("Outcomes:", dict(agg["outcome"]))
    print("Backup:", dict(agg["backup"]), "| batch 1-3 measure (reboots only, faults ignored):", dict(agg["backup_reboot_only"]))
    print("Invalid and repaired answers, before and after approval:", dict(agg["by_phase"]))
    print("Person's decisions on late machines:", dict(agg["decisions"]) or "none")
    print("job_window refusals:", sum(x["refused"].get("job_window", 0) for x in rows),
          "| check results whose verdict or values the runtime replaced:", sum(x["contradicted"] for x in rows),
          f"(verdict {sum(x['contradicted_pass'] for x in rows)})",
          "| lost answers shown to agents as a connection error:", sum(x["unreachable_shown"] for x in rows))
    print("Warnings in the approved schedules, by kind:", dict(agg["warn_kinds"]) or "none",
          "| tokens:", f"{sum(x['tokens_k'] for x in rows)}k")
    calls = sum(x["calls"] for x in rows)
    print(f"Invalid answers: {sum(x['invalid'] for x in rows)} of {calls} model calls")
    print("Messages where an agent mentions the hub or the model:",
          {x["run"]: x["hub_said"] for x in rows if x["hub_said"]} or "none")
    print("facts calls (machine asked about):", {x["run"]: x["facts_calls"] for x in rows if x["facts_calls"]} or "none")
    print()
    for x in rows:
        print(f"### {x['run']}")
        for s in x["slots"]:
            took = s["took_min"] if s["took_min"] is not None else "?"
            result = ("skipped by the person" if s.get("skipped") else
                      f"failed its check, rolled back; {took} min to a passed re-check on the old packages"
                      if s.get("rolled_back") else f"took {took} min to a passed check")
            print(f"- slot {s['slot']} {s['machine']}: planned {s['start'] or 'no start agreed'} for {s['minutes'] or '?'} min; "
                  f"went down {s['went_down'] or 'never'}, {result}")
        print()


if __name__ == "__main__":
    main()
