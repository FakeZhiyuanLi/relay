"""The report page for one run: a static, self-contained HTML file built from the log.

Every value that came from an agent or a model is escaped. The page has no scripts, no external
requests and a strict Content-Security-Policy, so it can be opened from disk or served by the hub.
"""

from __future__ import annotations

import html
import json
import statistics
import time
from collections import Counter, defaultdict
from typing import Any, Dict, List

from .config import Config
from .rules import Referee
from .store import Store

OK, WARN, BAD, INFO, IDLE = "#2fbf71", "#f5b324", "#f2545b", "#3b9eff", "#96a3b4"

CHIP = {
    "survey": IDLE, "propose": INFO, "object": WARN, "agree": OK, "evidence": IDLE, "going_down": INFO,
    "back": INFO, "check_result": OK, "rollback": WARN, "help": BAD, "check_request": IDLE, "refused": BAD,
    "timeout": BAD, "approve_request": WARN, "approved": OK, "answer": OK, "stop": BAD,
}

CSS = """
*{box-sizing:border-box}
body{margin:0;background:#06080c;color:#e4ebf3;font:14px/1.5 Inter,system-ui,-apple-system,"Segoe UI",sans-serif}
a{color:#60c3ff}a:hover{color:#8fd4ff}
main{max-width:1120px;margin:0 auto;padding:36px 24px 48px;display:flex;flex-direction:column;gap:32px}
h1{margin:0;font-size:34px;font-weight:700;letter-spacing:-.01em}
h2{margin:0 0 12px;font-size:20px;font-weight:600}
.muted{color:#96a3b4}
.mono{font-family:"JetBrains Mono",ui-monospace,SFMono-Regular,Menlo,monospace}
.pill{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:600}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px}
.tile{background:#0b0f15;border:1px solid #19212c;border-radius:6px;padding:14px}
.tile b{display:block;font-size:26px;font-weight:700}
.tile span{color:#96a3b4;font-size:13px}
.scroll{overflow-x:auto}
table{width:100%;border-collapse:separate;border-spacing:0;border:1px solid #19212c;border-radius:6px;font-size:14px}
th,td{text-align:left;padding:10px 14px;border-bottom:1px solid #19212c;vertical-align:top}
thead th{background:#111722;color:#96a3b4;font-size:12px;font-weight:600;letter-spacing:.04em;text-transform:uppercase}
tbody tr:last-child th,tbody tr:last-child td{border-bottom:0}
.chip{font-family:"JetBrains Mono",ui-monospace,monospace;font-size:11px;font-weight:500;letter-spacing:.04em;padding:1px 7px;border-radius:4px;white-space:nowrap}
ol.log{list-style:none;margin:0;padding:0;background:#0b0f15;border:1px solid #19212c;border-radius:6px}
ol.log li{display:flex;gap:14px;padding:9px 18px;border-bottom:1px solid #111722}
ol.log li:last-child{border-bottom:0}
ol.log .t{flex:none;width:64px;color:#96a3b4;font-size:12px;padding-top:2px}
ol.log .head{display:flex;flex-wrap:wrap;align-items:center;gap:8px}
ol.log .why{color:#96a3b4;font-size:13px;font-style:italic}
details{color:#96a3b4;font-size:13px}
pre{white-space:pre-wrap;word-break:break-word;margin:4px 0 0}
footer{display:flex;flex-wrap:wrap;gap:8px 24px;padding-top:16px;border-top:1px solid #19212c;color:#96a3b4;font-size:13px}
"""


def e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _hhmm(at: str) -> str:
    return at[11:16] if at and len(at) >= 16 else ""


def _dur(seconds: float) -> str:
    seconds = int(round(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m:02d}m"
    if m:
        return f"{m}m {s:02d}s"
    return f"{s}s"


def collect(cfg: Config, store: Store, run: str) -> Dict[str, Any]:
    """Everything the report shows, as plain data (also used for the JSON summary and tests)."""
    msgs = store.messages(run)
    ref = Referee(cfg)
    # A check of a machine that has not come back answers an "overdue" request: information, not a verdict.
    # Which request a result answered is the referee's call (it may carry no re), so ask it during the replay.
    answered_overdue = set()
    for m in msgs:
        if m["type"] == "check_result":
            rid, _ = ref.request_for(m)
            if rid is not None and ref.state.check_requests[rid]["kind"] == "overdue":
                answered_overdue.add(m["id"])
        ref.apply(m)
    st = ref.state
    by_type = Counter(m["type"] for m in msgs)
    refused = Counter(m["data"].get("rule") for m in msgs if m["type"] == "refused")
    start = msgs[0]["ts"] if msgs else 0.0
    end = msgs[-1]["ts"] if msgs else 0.0

    surveys = {m["from"]: m["data"] for m in msgs if m["type"] == "survey"}
    verdicts = [m for m in msgs if m["type"] == "check_result" and m["id"] not in answered_overdue]
    machines = []
    for mc in cfg.machines:
        name = mc.name
        downs = [m for m in msgs if m["type"] == "going_down" and m["from"] == name]
        checks = [m for m in verdicts if m["data"].get("machine") == name]
        last_check = checks[-1] if checks else None
        rollbacks = st.rollbacks[name]
        phase = st.phase[name]
        if phase == "done" and name in st.after_skip:
            result, color = "Pass after it was skipped (updates may not be applied)", WARN
        elif phase == "done":
            result, color = ("Pass after rollback", WARN) if rollbacks else ("Pass", OK)
        elif phase == "failed":
            result, color = "Check failed", BAD
        elif phase in ("down", "awaiting_check"):
            result, color = phase.replace("_", " ").capitalize(), INFO
        elif phase == "skipped" and st.skipped_down.get(name) == "lost":
            result, color = "Skipped by the person: lost (unreachable while down)", BAD
        elif phase == "skipped" and st.skipped_down.get(name) == "down":
            result, color = "Skipped by the person while down (may still be installing or rebooting)", WARN
        elif phase == "skipped":
            result, color = "Skipped by the person", WARN
        else:
            result, color = "Not started", IDLE
        slot = st.claims.get(name, {}).get("slot")
        window = ""
        if downs:
            window = _hhmm(downs[0]["at"]) + "–" + (_hhmm(last_check["at"]) if last_check and last_check["data"].get("pass") else "")
        survey = surveys.get(name, {})
        # The scripted agent writes data.updates; model agents usually copy their status's pending count.
        upd = next((v for v in (survey.get("updates"), survey.get("pending"), survey.get("count"))
                    if isinstance(v, int) and not isinstance(v, bool)), None)
        # Checks made by another machine in place of the configured checker (lost or late).
        subs = sorted({m["from"] for m in checks if m["from"] != mc.checked_by})
        machines.append({
            "name": name, "slot": slot, "checked_by": mc.checked_by + (f" (checked by {', '.join(subs)} instead)" if subs else ""),
            "updates": upd, "rollbacks": rollbacks,
            "checks": len(checks), "failed_checks": sum(1 for c in checks if not c["data"].get("pass")),
            "result": result, "color": color, "window": window, "production": mc.production,
        })

    # Conflicts: threads with objections or counted refusals.
    threads: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for m in msgs:
        threads[st.roots[m["id"]]].append(m)
    conflicts = []
    for root, tm in threads.items():
        t = st.threads.get(root)
        objections = [m for m in tm if m["type"] == "object"]
        refusals = [m for m in tm if m["type"] == "refused"]
        if not objections and not refusals:
            continue
        rootmsg = tm[0]
        parties = sorted({m["from"] for m in tm if m["from"] in cfg.names} | {x for m in refusals for x in m["to"] if x in cfg.names})
        helped = [m for m in tm if m["type"] == "help"]
        answered = [m for m in tm if m["type"] == "answer"]
        what = rootmsg["body"] or rootmsg["type"]
        if refusals and not objections:
            rules = Counter(r["data"].get("rule") for r in refusals)
            what = f"{rootmsg['from']}'s {rootmsg['type']}; refused: " + ", ".join(f"{k} ×{v}" for k, v in rules.items())
        last = tm[-1]
        if answered:
            ended = "The person answered: " + (answered[-1]["body"] or "")
        elif helped:
            ended = "Sent to the person (Help), not answered yet"
        else:
            ended = f"Last: {last['from']} {last['type']}" + (f" — {last['body']}" if last["body"] else "")
        conflicts.append({
            "at": rootmsg["at"], "parties": parties, "what": what, "ended": ended,
            "rounds": max(len(objections) + len([r for r in refusals if r["data"].get("rule") not in ("budget", "stopped", "round_limit", "sender")]), 1),
            "help": bool(helped),
        })

    # A failed outside check is a disagreement between the checker and the machine's owner.
    for i, c in enumerate(msgs):
        if c["type"] != "check_result" or c["data"].get("pass") or c["id"] in answered_overdue:
            continue
        target = c["data"].get("machine")
        later = [m for m in msgs[i + 1:] if (m["type"] == "check_result" and m["data"].get("machine") == target
                                             and m["id"] not in answered_overdue)
                 or (m["type"] == "rollback" and m["from"] == target)]
        rolled = any(m["type"] == "rollback" for m in later)
        nxt = next((m for m in later if m["type"] == "check_result"), None)
        if nxt is not None and nxt["data"].get("pass"):
            ended = f"{target} rolled back; {c['from']}'s next check passed" if rolled else f"{c['from']}'s next check passed"
        elif nxt is not None:
            ended = f"{target} rolled back; the next check failed too" if rolled else "The next check failed too"
        else:
            ended = f"{target} rolled back" if rolled else "Still failing at the end of the run"
        failed = {k: v for k, v in (c["data"].get("evidence") or {}).items() if v not in ("ok", True)}
        conflicts.append({
            "at": c["at"], "parties": sorted({c["from"], target}),
            "what": f"{c['from']}'s outside check of {target} failed" + (f": {json.dumps(failed, ensure_ascii=False)}" if failed else ""),
            "ended": ended, "rounds": 1 + sum(1 for m in later if m["type"] == "check_result" and not m["data"].get("pass")),
            "help": False,
        })

    interventions = [m for m in msgs if m["from"] == "person"]
    calls = store.model_calls(run)
    ok_calls = [c for c in calls if c["status"] == "ok" and c["started"] and c["ended"]]
    gen = [c["completion_tokens"] / max(c["ended"] - c["started"], 1e-6) for c in ok_calls if c["completion_tokens"]]
    waits = [c["started"] - c["queued"] for c in ok_calls]
    model = {
        "calls": len(calls),
        "errors": sum(1 for c in calls if c["status"] != "ok"),
        "prompt_tokens": sum(c["prompt_tokens"] or 0 for c in ok_calls),
        "completion_tokens": sum(c["completion_tokens"] or 0 for c in ok_calls),
        "tok_s_mean": round(statistics.mean(gen), 1) if gen else None,
        "wait_s_mean": round(statistics.mean(waits), 2) if waits else None,
        "busy_s": round(sum(c["ended"] - c["started"] for c in ok_calls), 1),
    }
    return {
        "run": run,
        "start": msgs[0]["at"] if msgs else "",
        "end": msgs[-1]["at"] if msgs else "",
        "seconds": end - start,
        "messages": len(msgs),
        "agent_messages": sum(1 for m in msgs if m["from"] in cfg.names),
        "by_type": dict(by_type),
        "refused": dict(refused),
        "machines": machines,
        "done": sum(1 for m in machines if m["result"].startswith("Pass")),
        "conflicts": sorted(conflicts, key=lambda c: c["at"]),
        "interventions": [{"at": m["at"], "type": m["type"], "body": m["body"], "re": m["re"]} for m in interventions],
        "helps": by_type.get("help", 0),
        "timeouts": by_type.get("timeout", 0),
        "rollbacks": sum(m["rollbacks"] for m in machines),
        "rejects": len(store.rejects(run)),
        "model": model,
        "log": msgs,
    }


def render(cfg: Config, store: Store, run: str, reasoning: str = "summary", model_name: str = "",
           title: str = "Patch day report", note: str = "") -> str:
    d = collect(cfg, store, run)
    tiles = [
        (_dur(d["seconds"]), "total time"),
        (f"{d['done']} of {len(d['machines'])}", "machines updated"),
        (str(len(d["interventions"])), "your interventions"),
        (str(len(d["conflicts"])), "conflicts" + (f", {d['helps']} sent to you" if d["helps"] else ", all settled by agents")),
        (str(d["rollbacks"]), "rollback" + ("" if d["rollbacks"] == 1 else "s")),
        (str(d["agent_messages"]), "messages from agents"),
    ]
    out: List[str] = []
    w = out.append
    w("<!doctype html>")
    w('<html lang="en"><head><meta charset="utf-8">')
    w('<meta name="viewport" content="width=device-width, initial-scale=1">')
    w("<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; style-src 'unsafe-inline'; img-src data:\">")
    w(f"<title>{e(title)} · {e(run)}</title><style>{CSS}</style></head><body><main>")
    w('<header style="display:flex;flex-direction:column;gap:8px">')
    w(f'<div style="display:flex;flex-wrap:wrap;gap:12px;align-items:center"><span class="muted">relay</span>'
      f'<span class="pill mono" style="background:#111722;color:#96a3b4">{e(run)}</span>'
      + (f'<span class="pill" style="background:rgb(245 179 36 / .14);color:#f5b324">{e(note)}</span>' if note else "")
      + "</div>")
    w(f"<h1>{e(title)}</h1>")
    w(f'<p class="muted" style="margin:0;font-size:15px">An experiment in agent teamwork · {e(d["start"][:10])} · '
      f'{e(_hhmm(d["start"]))} to {e(_hhmm(d["end"]))} UTC · {len(d["machines"])} machines, {len(d["machines"])} agents</p>')
    w("</header>")
    w('<section aria-label="Summary" class="tiles">')
    for big, small in tiles:
        w(f'<div class="tile"><b>{e(big)}</b><span>{e(small)}</span></div>')
    w("</section>")

    w('<section><h2>Machines</h2><div class="scroll"><table><thead><tr>'
      "<th scope=col>Machine</th><th scope=col>Slot</th><th scope=col>Updates</th><th scope=col>Checked by</th>"
      "<th scope=col>Checks</th><th scope=col>Result</th><th scope=col>Window (UTC)</th></tr></thead><tbody>")
    for m in sorted(d["machines"], key=lambda x: (x["slot"] is None, x["slot"] or 0)):
        upd = f"{m['updates']} packages" if isinstance(m["updates"], int) else "—"
        if m["rollbacks"]:
            upd += f", rolled back {m['rollbacks']}×"
        checks = f"{m['checks']}" + (f" ({m['failed_checks']} failed)" if m["failed_checks"] else "")
        w(f"<tr><th scope=row>{e(m['name'])}{' <span class=muted>(production)</span>' if m['production'] else ''}</th>"
          f"<td>{e(m['slot'] or '—')}</td><td>{e(upd)}</td><td>{e(m['checked_by'])}</td><td>{e(checks)}</td>"
          f"<td style=\"color:{m['color']}\">{e(m['result'])}</td><td class=mono>{e(m['window'] or '—')}</td></tr>")
    w("</tbody></table></div></section>")

    w("<section><h2>Conflicts and how they ended</h2>")
    if d["conflicts"]:
        w('<div class="scroll"><table><thead><tr><th scope=col>Time</th><th scope=col>Between</th>'
          "<th scope=col>What happened</th><th scope=col>How it ended</th><th scope=col>Rounds</th></tr></thead><tbody>")
        for c in d["conflicts"]:
            w(f"<tr><td class=mono>{e(_hhmm(c['at']))}</td><td>{e(', '.join(c['parties']))}</td>"
              f"<td>{e(c['what'])}</td><td>{e(c['ended'])}</td><td>{e(c['rounds'])}</td></tr>")
        w("</tbody></table></div>")
    else:
        w('<p class="muted">No objections or refusals in this run.</p>')
    w("</section>")

    w("<section><h2>Where the person came in</h2>")
    if d["interventions"]:
        w("<ol class=log>")
        for i in d["interventions"]:
            w(f"<li><span class='t mono'>{e(_hhmm(i['at']))}</span><div><div class=head>"
              f"<span class=chip style=\"color:{CHIP.get(i['type'], IDLE)};background:{CHIP.get(i['type'], IDLE)}22\">{e(i['type'])}</span>"
              f"</div><div>{e(i['body'])}</div></div></li>")
        w("</ol>")
    else:
        w('<p class="muted">Never.</p>')
    w("</section>")

    numbers = [
        ("messages by type", ", ".join(f"{k} {v}" for k, v in sorted(d["by_type"].items()))),
        ("refusals by rule", ", ".join(f"{k} {v}" for k, v in sorted(d["refused"].items())) or "none"),
        ("timeouts", str(d["timeouts"])),
        ("help messages", str(d["helps"])),
        ("malformed or unlogged attempts", str(d["rejects"])),
    ]
    mdl = d["model"]
    if mdl["calls"]:
        numbers += [
            ("model calls", f"{mdl['calls']} ({mdl['errors']} failed)"),
            ("tokens", f"{mdl['prompt_tokens']} in, {mdl['completion_tokens']} out"),
            ("generation speed", f"{mdl['tok_s_mean']} tok/s per call" if mdl["tok_s_mean"] else "—"),
            ("waiting in the model queue", f"{mdl['wait_s_mean']} s per call" if mdl["wait_s_mean"] is not None else "—"),
        ]
    w('<section><h2>Numbers</h2><div class="scroll"><table><tbody>')
    for k, v in numbers:
        w(f"<tr><th scope=row style='width:30%'>{e(k)}</th><td>{e(v)}</td></tr>")
    w("</tbody></table></div></section>")

    w("<section><h2>Every message</h2><ol class=log>")
    for m in d["log"]:
        color = CHIP.get(m["type"], IDLE)
        label = m["type"]
        if m["type"] == "check_result":
            label = "check pass" if m["data"].get("pass") else "check fail"
            color = OK if m["data"].get("pass") else BAD
        if m["type"] == "refused":
            label = f"refused · {m['data'].get('rule')}"
        to = ", ".join(m["to"])
        w(f"<li id=m{int(m['id'])}><span class='t mono'>{e(_hhmm(m['at']))}<br>#{int(m['id'])}</span><div style='min-width:0'>"
          f"<div class=head><b>{e(m['from'])}</b><span class=muted>→ {e(to)}</span>"
          f"<span class=chip style=\"color:{color};background:{color}22\">{e(label)}</span>"
          + (f"<a href='#m{int(m['re'])}' class=muted style='font-size:12px'>re #{int(m['re'])}</a>" if m["re"] else "")
          + "</div>")
        if m["body"]:
            w(f"<div>{e(m['body'])}</div>")
        if m["data"] and m["type"] not in ("refused",):
            w(f"<details><summary>data</summary><pre class=mono>{e(json.dumps(m['data'], indent=1, ensure_ascii=False))}</pre></details>")
        if reasoning != "hidden" and m["why"]:
            w(f"<div class=why>Why: {e(m['why'])}</div>")
        if reasoning == "full" and m.get("reasoning"):
            w(f"<details><summary>reasoning</summary><pre>{e(m['reasoning'])}</pre></details>")
        w("</div></li>")
    w("</ol></section>")

    w("<footer>")
    if model_name:
        w(f"<span>Model: {e(model_name)}</span>")
    w(f"<span>Generated {e(time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime()))} from the run's log</span>")
    w("<span style='flex-basis:100%'>relay only reads LabMon and adds one note per run; it never changes LabMon.</span>")
    w("</footer></main></body></html>")
    return "\n".join(out)


def summary_line(d: Dict[str, Any]) -> str:
    return (f"{d['done']}/{len(d['machines'])} machines updated in {_dur(d['seconds'])}; "
            f"{len(d['interventions'])} interventions, {len(d['conflicts'])} conflicts, {d['rollbacks']} rollbacks, "
            f"{d['agent_messages']} agent messages")
