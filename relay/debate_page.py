"""A debate as one page: what was decided, and the conversation that led there."""

from __future__ import annotations

import html
from typing import Any, Dict, List

from .debate import HUB, Debate, guard_line

TITLES = {"facts": "What each machine told", "propose": "Five plans, made without seeing each other", "challenge": "Challenges", "answer": "Answers and changed plans",
          "vote": "Votes"}
DOES = {"update_restart": "Update and restart", "update": "Update, no restart", "wait": "Wait"}

CSS = """
:root{--bg:#f6f7f9;--card:#fff;--ink:#1c2430;--soft:#5b6675;--line:#dde2e9;--c0:#2563a8;--c1:#b4541a;--c2:#2f7d4f;--c3:#7a4aa3;--c4:#a3324f;--c5:#55606e}
@media (prefers-color-scheme:dark){:root{--bg:#12161c;--card:#1b212a;--ink:#e6eaf0;--soft:#9aa6b5;--line:#2c3541;--c0:#7db2ec;--c1:#eda06a;--c2:#7fcf9d;--c3:#c39ae8;--c4:#ee8ba4;--c5:#a7b2c0}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 system-ui,sans-serif}
main{max-width:860px;margin:0 auto;padding:32px 20px 80px}h1{font-size:26px;line-height:1.25;margin:0 0 6px}h2{font-size:19px;margin:40px 0 12px}
.q{color:var(--soft);margin:0 0 24px}.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:16px 18px;margin:12px 0}
.who{font-weight:650}.meta{color:var(--soft);font-size:14px}.say{margin:4px 0 0}ul,ol{margin:8px 0 0;padding-left:22px}li{margin:4px 0}
.id{font:12px ui-monospace,monospace;color:var(--soft)}table{border-collapse:collapse;width:100%;font-size:15px}td,th{text-align:left;vertical-align:top;padding:8px 10px 8px 0;border-top:1px solid var(--line)}
th{font-weight:600;color:var(--soft);font-size:13px;border-top:0}.wide{overflow-x:auto}.no{color:var(--c4)}.yes{color:var(--c2)}details{margin-top:8px}summary{cursor:pointer;color:var(--soft);font-size:14px}
"""


def _e(x: Any) -> str:
    return html.escape(str(x))


def page(d: Debate, refresh: bool = False) -> str:
    color = {n: f"var(--c{i % 6})" for i, n in enumerate(d.names)}

    def who(n: str) -> str:
        return f'<span class="who" style="color:{color.get(n, "inherit")}">{_e(n)}</span>'

    def cites(c: List[str]) -> str:
        return f' <span class="id">{_e(", ".join(c))}</span>' if c else ""

    def plan(p: Dict[str, Any], e: Dict[str, Any]) -> str:
        rows = "".join(
            f"<tr><td>{i}</td><td>{who(s['machine'])}</td><td>{DOES[s['do']]}<br><span class=meta>{_e(s['when'])}</span></td><td>"
            + ("<br>".join(f"{_e(n)}: {'moves to ' + _e(w[3:]) if w.startswith('to:') else _e(w)}" for n, w in s["services"].items()) or "–")
            + f"</td><td>{_e(s['why'])}</td></tr>" for i, s in enumerate(p["steps"], 1))
        return (f'<div class=wide><table><tr><th></th><th>Machine</th><th>What</th><th>Its services</th><th>Why</th></tr>{rows}</table></div>'
                f'<p class=meta>By the hub\'s sum: {_e(d.sum_line(e))}.</p>'
                + ("<p class=meta>Before and after:</p><ul>" + "".join(f"<li>{_e(guard_line(g))}</li>" for g in p["safeguards"]) + "</ul>" if p["safeguards"] else ""))

    out = []
    o = d.outcome
    if o is None:
        head = "The debate is still going"
    elif o["agreed"]:
        head = f"Agreed: {o['plan']}'s plan, {len(o['votes'][o['plan']])} of {len(d.names)} votes, after {o['rounds']} round{'s' if o['rounds'] > 1 else ''}"
    else:
        head = f"No agreement after {o['rounds']} rounds: you decide"
    out.append(f"<h1>{_e(head)}</h1><p class=q>{_e(d.question)}</p>")
    if o:
        for p in ([o["plan"]] if o["agreed"] else d.live()):
            v = o["votes"].get(p, [])
            out.append(f'<div class=card>{who(p)}\'s plan <span class=meta>version {d.plans[p]["version"]}, votes: {_e(", ".join(v) or "none")}</span>'
                       + plan(d.plans[p]["plan"], d.plans[p]["estimate"]) + "</div>")
        for b in o["blocks"]:
            out.append(f'<div class=card>{who(b["by"])} <span class=no>blocks</span> {who(b["plan"])}\'s plan: {_e(b["because"])}{cites(b["cites"])}</div>')
        out.append("<p class=meta>Nothing was changed on any machine. This is a recommendation.</p>")
    phase, rnd = "facts", 0
    out.append(f"<h2>{TITLES['facts']}</h2>")
    for m in d.log[1:]:
        b = m["data"]
        if m["from"] == HUB:
            if m["type"] == "phase":
                if b.get("dropped"):
                    out.append(f'<p class=meta>Out, nobody voted for it: {_e(", ".join(b["dropped"]))}.</p>')
                phase, rnd = b["phase"], b["round"]
                out.append(f"<h2>{TITLES[phase]}{f', round {rnd}' if rnd else ''}</h2>")
            continue
        c = [f'<div class=card>{who(m["from"])}<p class=say>{_e(m["body"])}</p>']
        if b.get("facts"):
            c.append("<details><summary>" + f"{len(b['facts'])} facts</summary><ul>" + "".join(f'<li><span class=id>{_e(f["id"])}</span> {_e(f["text"])}</li>' for f in b["facts"]) + "</ul></details>")
        for p in b.get("points") or ():
            c.append(f'<ul><li>To {who(p["plan"])}: {_e(p["problem"])} <em>{_e(p["change"])}</em>{cites(p["cites"])}</li></ul>')
        for a in b.get("answers") or ():
            by = d.points[a["to"]]["by"]
            c.append(f'<ul><li><span class={"yes" if a["accept"] else "no"}>{"Accepts" if a["accept"] else "Refuses"}</span> {who(by)}\'s point: {_e(a["because"])}</li></ul>')
        if b.get("plan"):
            c.append(f'<details{" open" if phase == "propose" else ""}><summary>{"The changed plan" if phase == "answer" else "The plan"}</summary>' + plan(b["plan"], b["estimate"]) + "</details>")
        if b.get("withdraw_for"):
            c.append(f'<p>Withdraws its plan for {who(b["withdraw_for"])}\'s.</p>')
        if b.get("vote"):
            c.append(f'<p>Votes for {who(b["vote"])}\'s plan.' + (f' <span class=no>Blocks</span> {who(b["block"]["plan"])}\'s: {_e(b["block"]["because"])}{cites(b["block"]["cites"])}' if b.get("block") else "") + "</p>")
        out.append("".join(c) + "</div>")
    return ("<!DOCTYPE html><html lang=en><meta charset=utf-8><meta name=viewport content='width=device-width,initial-scale=1'>"
            + ("<meta http-equiv=refresh content=15>" if refresh and o is None else "")
            + f"<title>{_e(head)}</title><style>{CSS}</style><main>{''.join(out)}</main></html>").replace("Five plans", {2: "Two plans", 3: "Three plans", 4: "Four plans", 5: "Five plans"}.get(len(d.names), f"{len(d.names)} plans"), 1)
