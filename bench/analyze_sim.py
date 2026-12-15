"""Summarize simulated runs from relay's SQLite logs: one row per run, then what the agents did.

    python3 bench/analyze_sim.py runs/m4/a.sqlite3 runs/m4/b.sqlite3 [--jsonl runs/m4/a.jsonl ...] [--like m4]

Reads only the log (messages, action records, model calls) and, if given, the JSON lines `relay sim --json`
printed (for skipped turns, lost decisions, stale refusals and the backup job). Prints Markdown.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import time
from collections import Counter, defaultdict
from typing import Any, Dict, List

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
        acts = [dict(r) for r in d.execute("SELECT * FROM actions WHERE run = ? ORDER BY id", (run,))]
        for a in acts:
            a["record"] = json.loads(a["record"])
        calls = [dict(r) for r in d.execute("SELECT * FROM model_calls WHERE run = ?", (run,))]
        runs[run] = {"messages": msgs, "actions": acts, "calls": calls}
    return runs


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
    passed = {m["data"]["machine"]: m["ts"] for m in msgs if m["type"] == "check_result" and m["data"].get("pass")}
    # Each machine's last word, in log order: a pass makes it done; a rollback or a failed check undoes that.
    final: Dict[str, str] = {}
    rolled = set()
    for m in msgs:
        if m["type"] == "check_result":
            final[m["data"]["machine"]] = "done" if m["data"].get("pass") else "failed"
        elif m["type"] == "rollback":
            final[m["sender"]] = "rolled back"
            rolled.add(m["sender"])
    done_now = [k for k, v in final.items() if v == "done"]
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
            "rolled_back": mach in rolled,
            "went_down": hhmm(down[mach]) if mach in down else None,
            "took_min": round(actual) if actual is not None else None,
        })
    invalid = [a for a in acts if a["record"].get("action") == "invalid_answer"]
    inv_kinds = Counter(_kind(a["record"].get("error", "")) for a in invalid)
    ok_calls = [c for c in calls if c["status"] == "ok"]
    end = msgs[-1]["ts"] if msgs else 0
    start = msgs[0]["ts"] if msgs else 0
    return {
        "run": run,
        "outcome": extra.get("outcome") or ("done" if len(done_now) == 5 else "incomplete"),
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
        "backup": extra.get("jobs", {}).get("backup-pull"),
        "slots": slots,
        "rolled_back": extra.get("rolled_back", sorted(m for m in rolled if final.get(m) == "done")),
        "repairs": extra.get("repairs", {}),
        "hub_said": hub_said,
        "facts_calls": facts_calls,
    }


def _kind(err: str) -> str:
    for key, label in (("no JSON", "no JSON"), ("does not parse", "bad JSON"), ("top-level", "fields outside args"),
                       ("action must be", "unknown action"), ("has no type", "message without type"),
                       ("message type", "unknown message type"), ("malformed", "malformed message"), ("allowed only", "action not allowed now"),
                       ("allowlist", "not in allowlist"),
                       ("why must be", "why missing")):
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
        print(f"| {x['run']} | {x['outcome']} | {x['done']}/5{rb} | {x['sim_min']} min | {x['wall_min']} min | "
              f"{' > '.join(x['order'])} | {x['calls']} ({x['call_s']} s, {x['out_tokens']} tok) | {x['invalid']}"
              f"{' + ' + str(sum(x['repairs'].values())) + ' repaired' if x['repairs'] else ''} | {hp} | {ref} | "
              f"{x['timeouts']} | {x['rollbacks']} | {x['backup'] or '?'} |")
    print()
    agg = defaultdict(Counter)
    for x in rows:
        agg["ms1_slot"][x["ms1_slot"]] += 1
        agg["invalid_kinds"].update(x["invalid_kinds"])
        agg["helps"].update(x["helps"])
        agg["repairs"].update(x["repairs"])
        agg["backup"][(x["backup"] or "?").split(" ")[0]] += 1
    print("ms1's slot:", dict(agg["ms1_slot"]))
    print("Invalid answers by kind:", dict(agg["invalid_kinds"]))
    print("Answers repaired by kind:", dict(agg["repairs"]))
    print("Helps by cause:", dict(agg["helps"]))
    print("Backup:", dict(agg["backup"]))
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
            result = (f"failed its check, rolled back; {took} min to a passed re-check on the old packages"
                      if s.get("rolled_back") else f"took {took} min to a passed check")
            print(f"- slot {s['slot']} {s['machine']}: planned {s['start'] or 'no start agreed'} for {s['minutes'] or '?'} min; "
                  f"went down {s['went_down'] or 'never'}, {result}")
        print()


if __name__ == "__main__":
    main()
