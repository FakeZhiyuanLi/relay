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
from typing import Any, Dict, List, Optional, Tuple

from .config import Config
from .rules import RACE_RULES, REMOVE_ALLOW_FILE, Referee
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
.banner{margin:0;padding:10px 14px;border-radius:6px;background:rgb(242 84 91 / .12);border:1px solid rgb(242 84 91 / .5);color:#ffb3b6;font-weight:600}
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


MODES = ("real", "dry", "sim")
CHANGE_ACTIONS = ("apply_updates", "reboot", "rollback")
# How one machine's apply records are read, strongest first (a later refusal does not undo an earlier apply).
APPLY_PRECEDENCE = ("person_step", "would", "nothing_dry", "applied", "nothing", "failed", "none")


def _int(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _apply_state(rec: Dict[str, Any]) -> str:
    """One apply_updates record's class: person_step > dry run (would / nothing_dry) > applied > nothing > failed."""
    res = rec.get("result") if isinstance(rec.get("result"), dict) else {}
    ok = bool(rec.get("ok", res.get("ok", True))) and res.get("ok", True) is not False
    if res.get("person_step"):
        return "person_step"
    if res.get("dry_run"):
        if not ok:
            return "failed"
        return "nothing_dry" if res.get("nothing_to_apply") or _int(res.get("would_apply")) == 0 else "would"
    if ok:
        return "nothing" if res.get("nothing_to_apply") or _int(res.get("applied")) == 0 else "applied"
    return "failed"


def _back_apply(backs: List[Dict[str, Any]]) -> Optional[Tuple[str, Dict[str, Any]]]:
    """(apply state, result) from the newest back whose data the agent's runtime filled from its own records
    (data.facts_from "relay records") and that names a change; None if there is none. Used only when the hub
    has no apply record for the machine (one lost while the hub could not be reached, or a person step the agent
    asked for without calling apply_updates)."""
    for b in reversed(backs):
        data = b["data"]
        change = data.get("change")
        if data.get("facts_from") != "relay records" or not isinstance(change, str) or change == "none":
            continue
        dry = data.get("dry_run") is True
        if change == "person_step":
            return "person_step", {"person_step": True, **({"dry_run": True} if dry else {})}
        if change == "apply_failed":
            return "failed", {"ok": False, "error": data.get("apply_error") or "no reason given",
                              **({"dry_run": True} if dry else {})}
        if dry and "would_apply" in data:  # would_apply, or a rollback after one
            n = _int(data.get("would_apply"))
            return ("nothing_dry" if n == 0 else "would"), {"dry_run": True, "would_apply": n}
        new = {"new": data["new"]} if _int(data.get("new")) else {}
        if not dry and _int(data.get("applied")) is not None:  # applied, or a rollback after it
            n = _int(data.get("applied"))
            return ("nothing" if n == 0 else "applied"), {"applied": n, **new}
        if not dry and (change == "applied" or (change in ("rolled_back", "rollback_failed")
                                                and "applied" in data and data["applied"] is None)):
            # A real apply whose count is unknown (it outlived its call: the agent's back says "applied (count
            # unknown)", data.applied None): applied, with no number. A rollback's back carries data.applied only
            # when the span also had an ok apply.
            return "applied", dict(new)
    return None


def _apply_facts(store: Store, run: str, names: List[str], backs: Dict[str, List[Dict[str, Any]]],
                 surveys: Optional[Dict[str, Dict[str, Any]]] = None
                 ) -> Tuple[Dict[str, Dict[str, Any]], str, List[str]]:
    """What the agents' own action records say each machine did: (per machine, mode, dry machines).

    mode is "dry run" (only dry-run changes), "mixed", "real" or "none" (no change was recorded). A back message
    with data.dry_run also marks its machine as rehearsed, and so does a survey with data.dry_run (code-filled from
    the agent's driver) when the machine has no real change record. Back data.change is read from back messages
    only, never from status (whose change is relay-priv's transaction state). With no apply record at all, the
    newest runtime-filled back data stands in (apply_from "back").
    """
    recs: Dict[str, List[Dict[str, Any]]] = {n: [] for n in names}
    for r in store.actions(run):
        if r.get("agent") in recs and r.get("action") in CHANGE_ACTIONS + ("list_updates",):
            recs[r["agent"]].append(r)
    dry_machines, real_any = set(), False
    out: Dict[str, Dict[str, Any]] = {}
    for n in names:
        mine = recs[n]
        real_here = False
        for r in mine:
            res = r.get("result") if isinstance(r.get("result"), dict) else {}
            if r["action"] not in CHANGE_ACTIONS:
                continue
            if res.get("dry_run"):
                dry_machines.add(n)
            elif r.get("ok") and res.get("ok", True) and not res.get("person_step"):
                real_any = real_here = True
        if any(b["data"].get("dry_run") is True for b in backs.get(n, [])):
            dry_machines.add(n)
        applies = [r for r in mine if r["action"] == "apply_updates"]
        state, chosen = "none", None
        for r in applies:
            k = _apply_state(r)
            if APPLY_PRECEDENCE.index(k) <= APPLY_PRECEDENCE.index(state):
                state, chosen = k, r  # the latest record of the strongest class
        res = chosen.get("result") if chosen is not None and isinstance(chosen.get("result"), dict) else {}
        source = "records" if chosen is not None else None
        if chosen is None:
            from_back = _back_apply(backs.get(n, []))
            if from_back is not None:
                state, res = from_back
                source = "back"
                if state in ("applied", "nothing"):
                    real_any = real_here = True
        if not real_here and (surveys or {}).get(n, {}).get("dry_run") is True:
            dry_machines.add(n)
        out[n] = {"apply_state": state, "record": chosen, "result": res, "apply_from": source,
                  "lists": [r for r in mine if r["action"] == "list_updates"]}
    if dry_machines and real_any:
        mode = "mixed"
    elif dry_machines:
        mode = "dry run"
    elif real_any:
        mode = "real"
    else:
        mode = "none"
    return out, mode, sorted(dry_machines)


ROLLBACK_BACK_CHANGES = {"rolled_back": "rolled_back", "rollback_failed": "failed", "rollback_impossible": "impossible"}


# How a machine's day stands, by machine_result's code: the report's words and colour. The hub also gives the code to
# the approval app (GET /state, results), so both tell the same story.
RESULTS = {
    "after_skip": ("Pass after it was skipped (updates may not be applied)", WARN),
    "rollback_failed": ("Pass, but the rollback failed (relay-priv's change is still open)", BAD),
    "rollback_closed": ("Pass; the rollback failed and the person finished it (relay-priv's change is closed)", WARN),
    "rollback_impossible": ("Pass, but rollback not possible (the person's install stays)", WARN),
    "rolled_back": ("Pass after rollback", WARN),
    "done": ("Pass", OK),
    "failed": ("Check failed", BAD),
    "down": ("Down", INFO),
    "awaiting_check": ("Awaiting check", INFO),
    "lost": ("Skipped by the person: lost (unreachable while down)", BAD),
    "skipped_down": ("Skipped by the person while down (may still be installing or rebooting)", WARN),
    "skipped": ("Skipped by the person", WARN),
    "pending": ("Not started", IDLE),
}


def machine_result(phase: str, after_skip: bool, rollbacks: int, rollback: Optional[str], skipped_down: Optional[str]) -> str:
    """The RESULTS code of a machine. `rollback` is _rollback_state's answer for a machine that rolled back."""
    if phase == "done":
        if after_skip:
            return "after_skip"
        code = {"failed": "rollback_failed", "closed_by_person": "rollback_closed",
                "impossible": "rollback_impossible"}.get(rollback or "")
        return code or ("rolled_back" if rollbacks else "done")
    if phase == "skipped":
        return {"lost": "lost", "down": "skipped_down"}.get(skipped_down or "", "skipped")
    return phase if phase in RESULTS else "pending"


def machine_results(store: Store, run: str, state: Dict[str, Any]) -> Dict[str, str]:
    """Each machine's code, for a state summary (Referee.summary)."""
    out = {}
    for name, phase in state["phases"].items():
        rollbacks, rollback = state["rollbacks"].get(name, 0), None
        if phase == "done" and rollbacks:  # rare, so the log is read only then
            backs = [m for m in store.messages(run) if m["type"] == "back" and m["from"] == name]
            rollback = _rollback_state(store, run, name, backs)
        out[name] = machine_result(phase, name in state["after_skip"], rollbacks, rollback, state["skipped_down"].get(name))
    return out


def _rollback_state(store: Store, run: str, name: str, backs: List[Dict[str, Any]]) -> Optional[str]:
    """How the machine's last real rollback ended: "rolled_back", "failed" (relay-priv rollback_incomplete or any
    other error: its change stays open), "closed_by_person" (it failed, and a later relay-priv done of the agent
    closed the change: the person finished it) or "impossible" (macOS: the person's install stays); None when there
    is no real rollback record or back (a dry run, a sim without records, or no rollback at all).

    The agent's own rollback records count first (a nothing_to_roll_back answer says nothing about the machine and
    is skipped); with none, the newest runtime-filled back's data.change stands in."""
    state = None
    closed = False  # a close_change succeeded after the last failed rollback (new4#0)
    for r in store.actions(run):
        if r.get("agent") != name:
            continue
        res = r.get("result") if isinstance(r.get("result"), dict) else {}
        if r.get("action") == "close_change":
            if state == "failed" and r.get("ok") and res.get("ok", True) is not False:
                closed = True
            continue
        if r.get("action") != "rollback":
            continue
        if res.get("dry_run") or res.get("error") == "nothing_to_roll_back":
            continue
        closed = False
        if res.get("person_step"):
            state = "impossible"
        elif r.get("ok", True) and res.get("ok", True) is not False:
            state = "rolled_back"
        else:
            state = "failed"
    if state == "failed" and closed:
        # The agent's relay-priv done closed the change after its rollback failed: relay-priv's done takes only an
        # applied or rolled-back change, so the person finished it (the T3 help asks them to). Not "still open".
        return "closed_by_person"
    if state is not None:
        return state
    for b in reversed(backs):
        data = b["data"]
        if data.get("facts_from") == "relay records" and data.get("dry_run") is not True \
                and data.get("change") in ROLLBACK_BACK_CHANGES:
            return ROLLBACK_BACK_CHANGES[data["change"]]
    return None


def _rebooted_with_guests(store: Store, run: str, name: str) -> bool:
    """A real reboot of the machine that relay-priv ran with guests running (it used the allow-reboot file up)."""
    for r in store.actions(run):
        res = r.get("result") if isinstance(r.get("result"), dict) else {}
        if (r.get("agent") == name and r.get("action") == "reboot" and r.get("ok") and res.get("ok", True) is not False
                and not res.get("dry_run") and res.get("running_guests")):
            return True
    return False


def _close_failure(store: Store, run: str, name: str) -> Optional[str]:
    """relay-priv done's refusal when the machine's change was never closed in this run: no close_change record
    succeeded and one failed for a reason other than nothing_to_close (an earlier process closed it). None if fine."""
    errors = []
    for r in store.actions(run):
        if r.get("agent") != name or r.get("action") != "close_change":
            continue
        res = r.get("result") if isinstance(r.get("result"), dict) else {}
        if r.get("ok") and res.get("ok", True) is not False:
            return None
        errors.append(str(res.get("error") or "failed"))
    errors = [x for x in errors if x != "nothing_to_close"]
    return errors[-1][:80] if errors else None


def _person_step_pending(fact: Dict[str, Any], back: Optional[Dict[str, Any]], since: Optional[int]) -> Optional[int]:
    """System updates still pending after the person's install, as an int when something says so.

    macOS pending counts brew too, which the person's install never touches, so system_pending (softwareupdate
    labels only) wins: from the last back, then from a fresh list (not reused) made after the person-step record
    and, when records carry `seen`, after message `since` (the person's answer, else the machine's going_down).
    A back's plain pending counts only when the back says the change was the person's step.

    A failed listing is no evidence: when the back says list_error, or the newest such list made before the back
    failed (list_error), nothing says the install happened (None).
    """
    data = back["data"] if back else {}
    if data.get("list_error"):
        return None
    after = fact["record"]["id"] if fact.get("record") else 0
    fresh = []
    for r in reversed(fact["lists"]):
        if r["id"] <= after:
            break
        res = r.get("result") if isinstance(r.get("result"), dict) else {}
        seen = _int(r.get("seen"))
        if res.get("reused") or (since is not None and seen is not None and seen < since):
            continue
        if back is not None and seen is not None and seen > back["id"]:
            continue  # listed after the back: not what the back reported
        if r.get("ok", True):
            fresh.append(res)
    if fresh and fresh[0].get("list_error"):
        return None
    if _int(data.get("system_pending")) is not None:
        return _int(data.get("system_pending"))
    for res in fresh:
        if _int(res.get("system_pending")) is not None and not res.get("list_error"):
            return _int(res.get("system_pending"))
    if data.get("change") == "person_step" and _int(data.get("pending")) is not None:
        return _int(data.get("pending"))
    return None


def _span_text(span: List[Optional[float]]) -> str:
    a, b = span
    start = time.strftime("%H:%M", time.gmtime(a)) if a else "?"
    if b is None:
        return f"{start}– (not back)"
    return f"{start}–{time.strftime('%H:%M', time.gmtime(b))} ({round((b - a) / 60)} min)"


def collect(cfg: Config, store: Store, run: str, mode: Optional[str] = None) -> Dict[str, Any]:
    """Everything the report shows, as plain data (also used for the JSON summary and tests).

    mode is what kind of run this was: "real", "dry" (agents without --for-real) or "sim" (the simulator). When
    None it is inferred: "dry" if any apply record, back or survey carries dry_run, else "real". A dry run gets
    the DRY RUN banner even before any apply record exists (explicitly, or from its surveys).
    """
    if mode is not None and mode not in MODES:
        raise ValueError(f"mode must be one of {', '.join(MODES)}, not {mode!r}")
    msgs = store.messages(run)
    ref = Referee(cfg)
    back_span: Dict[int, List[Optional[float]]] = {}  # back message id -> the down span it closed (hub times)
    # A check of a machine that has not come back answers an "overdue" request: information, not a verdict.
    # Which request a result answered is the referee's call (it may carry no re), so ask it during the replay.
    answered_overdue = set()
    for m in msgs:
        if m["type"] == "check_result":
            rid, _ = ref.request_for(m)
            if rid is not None and ref.state.check_requests[rid]["kind"] == "overdue":
                answered_overdue.add(m["id"])
        ref.apply(m)
        if m["type"] == "back" and m["from"] in ref.state.down_spans:
            spans = ref.state.down_spans[m["from"]]
            if spans and spans[-1][1] == m["ts"]:
                back_span[m["id"]] = list(spans[-1])
    st = ref.state
    by_type = Counter(m["type"] for m in msgs)
    refused = Counter(m["data"].get("rule") for m in msgs if m["type"] == "refused")
    start = msgs[0]["ts"] if msgs else 0.0
    end = msgs[-1]["ts"] if msgs else 0.0

    surveys = {m["from"]: m["data"] for m in msgs if m["type"] == "survey"}
    backs: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for m in msgs:
        if m["type"] == "back":
            backs[m["from"]].append(m)
    facts, rec_mode, dry_machines = _apply_facts(store, run, cfg.names, backs, surveys)
    helps_of: Dict[str, set] = defaultdict(set)  # machine -> ids of helps from it or about it
    for m in msgs:
        if m["type"] == "help":
            for who in {m["from"], m["data"].get("machine")}:
                if who in cfg.names:
                    helps_of[who].add(m["id"])
    run_mode = mode or ("dry" if dry_machines else "real")
    if run_mode == "dry" and rec_mode in ("none", "real"):
        rec_mode = "dry run" if rec_mode == "none" else "mixed"
    elif run_mode == "real" and mode is not None and rec_mode == "dry run":
        rec_mode = "mixed"
    verdicts = [m for m in msgs if m["type"] == "check_result" and m["id"] not in answered_overdue]
    run_over = bool(st.stopped) or all(st.phase[n] in ("done", "skipped") for n in cfg.names)
    machines = []
    for mc in (m for m in cfg.machines if m.patched):  # a helper has no slot and no updates to report
        name = mc.name
        downs = [m for m in msgs if m["type"] == "going_down" and m["from"] == name]
        checks = [m for m in verdicts if m["data"].get("machine") == name]
        last_check = checks[-1] if checks else None
        rollbacks = st.rollbacks[name]
        # T3: a rollback that did not work leaves the machine on the new (or partly restored) packages, and on
        # Linux relay-priv's change stays open: never "Pass after rollback" / old_packages for it.
        rb_state = _rollback_state(store, run, name, backs.get(name, [])) if rollbacks else None
        close_error = _close_failure(store, run, name)
        phase = st.phase[name]
        result, color = RESULTS[machine_result(phase, name in st.after_skip, rollbacks, rb_state, st.skipped_down.get(name))]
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

        # What was installed comes from the agent's own apply records, never from the survey.
        fact = facts[name]
        apply_state, res = fact["apply_state"], fact["result"]
        dry = bool(res.get("dry_run"))
        applied, would = _int(res.get("applied")), _int(res.get("would_apply"))
        last_back = backs[name][-1] if backs.get(name) else None
        pending = None
        if apply_state == "applied":
            text = (f"{applied} applied" if applied is not None else "applied (count unknown)") + (
                f", {_int(res.get('new'))} new" if _int(res.get("new")) else "")
        elif apply_state == "nothing":
            text = "nothing to apply"
        elif apply_state == "would":
            text = f"would apply {would if would is not None else 'an unknown number'} (dry run)"
        elif apply_state == "nothing_dry":
            text = "nothing to apply (dry run)"
        elif apply_state == "failed":
            text = "apply failed: " + str(res.get("error") or "no reason given")[:80] + (" (dry run)" if dry else "")
        elif apply_state == "person_step":
            if dry:
                text = "the person's step (dry run)"
            else:
                # A list counts only if it was made after the person answered this machine's help (or, with no
                # answer, after it went down): an earlier list still shows what the person was to install.
                since = st.down_id.get(name)
                answers = [m["id"] for m in msgs if m["type"] == "answer" and m["from"] == "person"
                           and m["re"] in helps_of.get(name, ()) and m["id"] > (since or 0)]
                pending = _person_step_pending(fact, last_back, answers[-1] if answers else since)
                text = "the person's step" + (f", {pending} still pending" if pending else "")
        else:
            text = f"not applied (survey said {upd})" if upd is not None else "—"
        if fact.get("apply_from") == "back":
            text += " (from the agent's records, in its back message)"
        if rb_state == "failed":
            text += ", rollback failed (relay-priv's change is still open: the person rolls back or closes it)"
        elif rb_state == "closed_by_person":
            text += ", rollback failed, then the person finished it (relay-priv's change was closed afterwards)"
        elif rb_state == "impossible":
            text += ", rollback not possible (macOS has no rollback: the person's install stays)"
        elif rollbacks:
            text += f", rolled back {rollbacks}×"
        if close_error:
            text += f"; relay-priv done refused ({close_error}): the change may still be open"

        if phase != "done":
            outcome = "not_done"
        elif name in st.after_skip:
            outcome = "not_applied"
        elif rb_state == "failed":
            outcome = "rollback failed"
        elif rb_state == "closed_by_person":
            outcome = "closed by the person"
        elif rb_state == "impossible":
            outcome = "rollback not possible"
        elif rollbacks:
            outcome = "old_packages"
        elif apply_state in ("applied", "nothing"):
            outcome = "updated"
        elif apply_state in ("would", "nothing_dry") or (apply_state == "person_step" and dry):
            outcome = "rehearsed"
        elif apply_state == "person_step" and pending == 0:
            outcome = "updated"
        else:
            outcome = "unverified"

        spans = [list(sp) for sp in st.down_spans.get(name, [])]
        # fixed4#0: relay-priv uses the allow-reboot file up only in a reboot that finds guests running. A real
        # machine the person allowed that is finished for the day (or the run is over) with no such reboot may
        # still have the file, which would let the next reboot run with guests: the report says to remove it.
        allow_left = (name in st.allow_reboot and run_mode == "real" and name not in dry_machines
                      and survey.get("dry_run") is not True and survey.get("manager") != "macos"
                      and (phase in ("done", "skipped") or run_over)
                      and not _rebooted_with_guests(store, run, name))
        if allow_left:
            text += (f"; the allow-reboot file may be left (no reboot found guests running): as root on {name}, "
                     f"{REMOVE_ALLOW_FILE}")
        machines.append({
            "name": name, "slot": slot, "checked_by": mc.checked_by + (f" (checked by {', '.join(subs)} instead)" if subs else ""),
            "updates": upd, "rollbacks": rollbacks,
            "checks": len(checks), "failed_checks": sum(1 for c in checks if not c["data"].get("pass")),
            "result": result, "color": color, "window": window, "production": mc.production,
            "outcome": outcome, "apply_state": apply_state, "updates_text": text, "apply_from": fact.get("apply_from"),
            "rollback_state": rb_state, "close_error": close_error, "allow_file_left": allow_left,
            "applied": applied if apply_state == "applied" else (0 if apply_state == "nothing" else None),
            "would_apply": would if apply_state in ("would", "nothing_dry") else None,
            "apply_seconds": _int(res.get("seconds")) if apply_state in ("applied", "nothing") else None,
            # Down -> back by the hub's clock (State.down_spans): the measured time a slot took.
            "down_spans": spans,
            "down_minutes": [round((b - a) / 60, 1) if b is not None else None for a, b in spans],
        })

    # Conflicts: threads with objections or counted refusals. A refusal the agent logged as stale (it acted on a
    # snapshot the channel had moved past, and the rule is one that reads the channel's state) is a race, not a
    # conflict. Only stale_refusal records mark races; runs without them count every refusal.
    stale = {r.get("message_id") for r in store.actions(run) if r.get("action") == "stale_refusal"}
    threads: Dict[int, List[Dict[str, Any]]] = defaultdict(list)
    for m in msgs:
        threads[st.roots[m["id"]]].append(m)
    conflicts = []
    races = 0
    for root, tm in threads.items():
        objections = [m for m in tm if m["type"] == "object"]
        refusals = [m for m in tm if m["type"] == "refused"]
        raced = [r for r in refusals if r["id"] in stale and r["data"].get("rule") in RACE_RULES]
        races += len(raced)
        refusals = [r for r in refusals if r not in raced]
        if not objections and not refusals:
            continue
        rootmsg = tm[0]
        parties = sorted({m["from"] for m in tm if m["from"] in cfg.names} | {x for m in refusals for x in m["to"] if x in cfg.names})
        helped = [m for m in tm if m["type"] == "help"]
        answered = [m for m in tm if m["type"] == "answer"]
        what = rootmsg["body"] or rootmsg["type"]
        if refusals and not objections:
            # Name the refused attempt and its sender (the refusal's recipient), not the thread's root.
            groups: Dict[Tuple[str, str, str, str], List[Dict[str, Any]]] = {}
            for r in refusals:
                att = r["data"].get("attempt") or {}
                adata = att.get("data") or {}
                detail = ""
                if att.get("type") == "propose" and adata.get("slot") is not None:
                    detail = f" (slot {adata['slot']})"
                elif att.get("type") == "agree" and adata.get("version") is not None:
                    detail = f" (version {adata['version']})"
                key = (r["to"][0] if r["to"] else "?", str(att.get("type") or "message"), detail, str(r["data"].get("rule")))
                groups.setdefault(key, []).append(r)
            what = "; ".join(
                f"{who}'s {typ}{detail} refused ({rule})" + (f" ×{len(rs)}" if len(rs) > 1 else "")
                + (f": {rs[-1]['data'].get('reason')}" if rs[-1]["data"].get("reason") else "")
                for (who, typ, detail, rule), rs in groups.items())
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
    rb_states = {m["name"]: m["rollback_state"] for m in machines}
    for i, c in enumerate(msgs):
        if c["type"] != "check_result" or c["data"].get("pass") or c["id"] in answered_overdue:
            continue
        target = c["data"].get("machine")
        later = [m for m in msgs[i + 1:] if (m["type"] == "check_result" and m["data"].get("machine") == target
                                             and m["id"] not in answered_overdue)
                 or (m["type"] == "rollback" and m["from"] == target)]
        rolled = any(m["type"] == "rollback" for m in later)
        nxt = next((m for m in later if m["type"] == "check_result"), None)
        rb_word = {"failed": f"{target}'s rollback failed", "impossible": f"{target} could not roll back",
                   "closed_by_person": f"{target}'s rollback failed and the person finished it"}.get(
            rb_states.get(target), f"{target} rolled back")
        if nxt is not None and nxt["data"].get("pass"):
            ended = f"{rb_word}; {c['from']}'s next check passed" if rolled else f"{c['from']}'s next check passed"
        elif nxt is not None:
            ended = f"{rb_word}; the next check failed too" if rolled else "The next check failed too"
        else:
            ended = rb_word if rolled else "Still failing at the end of the run"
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
        # The final outside check passed (kept for compatibility): not the same as updated.
        "done": sum(1 for m in machines if m["result"].startswith("Pass")),
        "mode": rec_mode,
        "run_mode": run_mode,
        "dry_machines": dry_machines,
        "updated": sum(1 for m in machines if m["outcome"] == "updated"),
        "rehearsed": sum(1 for m in machines if m["outcome"] == "rehearsed"),
        "old_packages": [m["name"] for m in machines if m["outcome"] == "old_packages"],
        "not_applied": [m["name"] for m in machines if m["outcome"] == "not_applied"],
        "unverified": [m["name"] for m in machines if m["outcome"] == "unverified"],
        "rollback_failed": [m["name"] for m in machines if m["rollback_state"] == "failed"],
        "rollback_impossible": [m["name"] for m in machines if m["rollback_state"] == "impossible"],
        "closed_by_person": [m["name"] for m in machines if m["rollback_state"] == "closed_by_person"],
        "allow_file_left": [m["name"] for m in machines if m["allow_file_left"]],
        "close_failed": [m["name"] for m in machines if m["close_error"]],
        "failed_services": {n: [str(x) for x in b[-1]["data"]["failed_services"]][:30] for n, b in backs.items()
                            if b and isinstance(b[-1]["data"].get("failed_services"), list) and b[-1]["data"]["failed_services"]},
        "races": races,
        "back_spans": back_span,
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
           title: str = "Patch day report", note: str = "", mode: Optional[str] = None) -> str:
    d = collect(cfg, store, run, mode)
    n = len(d["machines"])
    dry = d["mode"] in ("dry run", "mixed")
    count_tiles = []
    if d["mode"] != "dry run":
        count_tiles.append((f"{d['updated']} of {n}", "machines updated"))
    if dry:
        count_tiles.append((f"{d['rehearsed']} of {n}", "machines rehearsed (dry run: nothing installed)"))
    if d["done"] != (d["rehearsed"] if d["mode"] == "dry run" else d["updated"]) or d["mode"] == "mixed":
        count_tiles.append((f"{d['done']} of {n}", "passed their outside check"))
    if dry:
        suffix = " (dry run)" if d["mode"] == "dry run" else " (partly a dry run)"
        title = title + suffix
    tiles = [
        (_dur(d["seconds"]), "total time"),
        *count_tiles,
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
      + ('<span class="pill" style="background:rgb(242 84 91 / .18);color:#f2545b">DRY RUN</span>' if dry else "")
      + (f'<span class="pill" style="background:rgb(245 179 36 / .14);color:#f5b324">{e(note)}</span>' if note else "")
      + "</div>")
    w(f"<h1>{e(title)}</h1>")
    if d["mode"] == "dry run":
        w('<p role=note class=banner>DRY RUN: nothing was installed, rebooted or rolled back. '
          '"Would apply" counts come from the agents\' dry-run apply records.</p>')
    elif d["mode"] == "mixed":
        w(f'<p role=note class=banner>PARTLY A DRY RUN: nothing was installed, rebooted or rolled back on '
          f'{e(", ".join(d["dry_machines"]))}. "Would apply" counts come from the agents\' dry-run apply records.</p>')
    if d["rollback_failed"] or d["close_failed"]:
        w(f'<p role=note class=banner>CHANGE STILL OPEN: '
          + e("; ".join(([f"the rollback failed on {', '.join(d['rollback_failed'])}"] if d["rollback_failed"] else [])
                        + ([f"relay-priv done refused on {', '.join(d['close_failed'])}"] if d["close_failed"] else [])))
          + '. As root there, relay-priv status shows the change; roll it back or close it before the next patch '
          'day.</p>')
    if d["failed_services"]:
        w('<p role=note class=banner>SERVICES FAILED SINCE THE UPDATE, KEPT BY YOUR ANSWER: '
          + e("; ".join(f"{n}: {', '.join(v)}" for n, v in d["failed_services"].items())) + '</p>')
    if d["allow_file_left"]:
        w(f'<p role=note class=banner>REMOVE AN UNUSED ALLOW-REBOOT FILE on {e(", ".join(d["allow_file_left"]))}: '
          'you allowed the reboot with guests running, and no reboot found guests running, so relay-priv did not use '
          f'the file up. If you created it, as root there run {e(REMOVE_ALLOW_FILE)} before the next patch day.</p>')
    if d["rollback_impossible"]:
        w(f'<p role=note class=banner>ROLLBACK NOT POSSIBLE on {e(", ".join(d["rollback_impossible"]))}: macOS has '
          'no rollback of system updates, so the person\'s install stays.</p>')
    w(f'<p class="muted" style="margin:0;font-size:15px">An experiment in agent teamwork · {e(d["start"][:10])} · '
      f'{e(_hhmm(d["start"]))} to {e(_hhmm(d["end"]))} UTC · {len(d["machines"])} machines, {len(d["machines"])} agents</p>')
    w("</header>")
    w('<section aria-label="Summary" class="tiles">')
    for big, small in tiles:
        w(f'<div class="tile"><b>{e(big)}</b><span>{e(small)}</span></div>')
    w("</section>")

    w('<section><h2>Machines</h2><div class="scroll"><table><thead><tr>'
      "<th scope=col>Machine</th><th scope=col>Slot</th><th scope=col>Updates (from apply records)</th><th scope=col>Checked by</th>"
      "<th scope=col>Checks</th><th scope=col>Result</th><th scope=col>Window (UTC)</th>"
      "<th scope=col>Down → back (UTC, hub clock)</th></tr></thead><tbody>")
    for m in sorted(d["machines"], key=lambda x: (x["slot"] is None, x["slot"] or 0)):
        checks = f"{m['checks']}" + (f" ({m['failed_checks']} failed)" if m["failed_checks"] else "")
        down = "; ".join(_span_text(sp) for sp in m["down_spans"]) or "—"
        if m["apply_seconds"]:
            down += f"; apply took {_dur(m['apply_seconds'])}"
        w(f"<tr><th scope=row>{e(m['name'])}{' <span class=muted>(production)</span>' if m['production'] else ''}</th>"
          f"<td>{e(m['slot'] or '—')}</td><td>{e(m['updates_text'])}</td><td>{e(m['checked_by'])}</td><td>{e(checks)}</td>"
          f"<td style=\"color:{m['color']}\">{e(m['result'])}</td><td class=mono>{e(m['window'] or '—')}</td>"
          f"<td class=mono>{e(down)}</td></tr>")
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
        ("refusals from races (agents acted on the same snapshot)", str(d["races"])),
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
        if m["type"] == "back" and m["id"] in d["back_spans"]:
            w(f"<div class=muted style='font-size:13px'>Down → back by the hub's clock: {e(_span_text(d['back_spans'][m['id']]))} UTC</div>")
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
    w("<span style='flex-basis:100%'>relay only reads LabMon; it never changes LabMon.</span>")
    w("</footer></main></body></html>")
    return "\n".join(out)


def summary_line(d: Dict[str, Any]) -> str:
    n = len(d["machines"])
    if d.get("mode") == "dry run":
        head = f"{d['rehearsed']}/{n} machines rehearsed (dry run: nothing installed)"
    elif d.get("mode") == "mixed":
        head = (f"{d['updated']}/{n} machines updated, {d['rehearsed']}/{n} rehearsed (dry run) "
                f"({d['done']} passed their check)")
    else:
        head = f"{d['updated']}/{n} machines updated ({d['done']} passed their check)"
    if d.get("rollback_failed"):
        head += f"; rollback failed on {', '.join(d['rollback_failed'])} (change still open)"
    if d.get("rollback_impossible"):
        head += f"; rollback not possible on {', '.join(d['rollback_impossible'])}"
    if d.get("closed_by_person"):
        head += f"; rollback failed and the person finished it on {', '.join(d['closed_by_person'])}"
    if d.get("failed_services"):
        head += "; services failed since the update on " + ", ".join(d["failed_services"])
    if d.get("allow_file_left"):
        head += f"; remove an unused allow-reboot file on {', '.join(d['allow_file_left'])} ({REMOVE_ALLOW_FILE})"
    return (f"{head} in {_dur(d['seconds'])}; "
            f"{len(d['interventions'])} interventions, {len(d['conflicts'])} conflicts, {d['rollbacks']} rollbacks, "
            f"{d['agent_messages']} agent messages")
