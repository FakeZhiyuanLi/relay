"""A scripted model: canned, deterministic answers in place of Qwen (milestone 3).

It reads the agent's structured context (not the prompt text) and returns the same JSON an LLM would. It
plays each scenario's part on purpose: vps1 first proposes inside rack1's backup window, rack-laptop
clashes over slot 1, or keeps re-proposing it until the person answers. The point is to exercise the hub,
the agent loop and the simulator end to end before a real model is involved.
"""

from __future__ import annotations

import json
from typing import Any, Dict, Iterable, List, Optional

# The slot each agent wants. Not given to the LLM agents; they must reach an order themselves.
PREFERRED = {"rack2": 1, "rack-laptop": 2, "vps1": 3, "rack1": 4, "ms1": 5}
BACKUP_WINDOW = ("06:00", "06:25")


def _answer(action: str, args: Optional[Dict[str, Any]] = None, why: str = "", reasoning: str = "") -> str:
    return json.dumps({"action": action, "args": args or {}, "why": why or action, "reasoning": reasoning})


def _post(mtype: str, to: Optional[List[str]] = None, re: Optional[int] = None, body: str = "",
          data: Optional[Dict[str, Any]] = None, why: str = "") -> str:
    msg: Dict[str, Any] = {"type": mtype, "to": to or ["all"], "body": body, "data": data or {}}
    if re is not None:
        msg["re"] = re
    return _answer("post", msg, why or f"post {mtype}")


TARGET_MODES = ("roomiest", "naive")


class ScriptedModel:
    """`planned_down`: services this agent asks the person to let go down with its machine in its slot (a planned
    down) instead of moving them; asked once, then they move as usual if the person does not let them.

    `targets` is how a host picks where a service goes in its slot: "roomiest" (the default) tries the machine with
    the most room for environments first, even when it is full (which shows the capacity refusal); "naive" takes
    the first machine the channel lists in `targets` (config order), the baseline of docs/PLACEMENT-DESIGN.md.
    Both move the services in name order."""

    def __init__(self, scenario: str = "clean", planned_down: Iterable[str] = (), targets: str = "roomiest") -> None:
        if targets not in TARGET_MODES:
            raise ValueError(f"targets must be one of {', '.join(TARGET_MODES)}")
        self.scenario = scenario
        self.calls = 0
        self.planned_down = sorted(planned_down)
        self.targets = targets

    def __call__(self, messages: List[Dict[str, str]], ctx: Dict[str, Any]) -> str:
        self.calls += 1
        return self.decide(ctx)

    # ------------------------------------------------------------------ policy

    def decide(self, ctx: Dict[str, Any]) -> str:
        me = ctx["machine"]
        st = ctx["state"]
        inbox = ctx["recent"]
        records = ctx["records"]
        last = records[-1] if records else None
        status = ctx["status"]
        phase = ctx["my_phase"]

        # A stopped run: nothing to do.
        if st["stopped"]:
            return _answer("wait", {"seconds": 60}, "The run is stopped.")

        # 1. Checks others are waiting for.
        for target in ctx["pending_checks"]:
            # One fresh check per check request: never reuse the result of an earlier one.
            req = [m for m in inbox if m["type"] == "check_request" and m.get("data", {}).get("machine") == target]
            done = [r for r in records if r["action"] == "check" and r["args"].get("target") == target]
            if last and last["action"] == "check" and last["args"].get("target") == target and len(done) >= len(req):
                res = last["result"]
                return _post(
                    "check_result", [target, "all"], re=req[-1]["id"] if req else None,
                    body=f"{target} {'passes' if res['pass'] else 'FAILS'} my outside check.",
                    data={"machine": target, "pass": bool(res["pass"]), "evidence": res["evidence"]},
                    why="Report the outside check.",
                )
            return _answer("check", {"target": target}, f"{target} is back; check it from outside.")

        # 1b. Services: checks of moved copies, rollbacks, copies asked of me, taking mine back, moving mine out.
        if st.get("services"):
            act = self._services(ctx)
            if act:
                return act

        # 2. My own slot.
        reason = st.get("down_reason", {}).get(me)
        if phase == "down":
            if reason == "rollback" and status["changed"]:
                return _answer("rollback", {}, "Undo my updates.")
            applies = [r for r in records if r.get("action") == "apply_updates"]
            if reason == "going_down" and applies and (applies[-1].get("result") or {}).get("person_step"):
                return self._person_step(ctx)
            # Once per slot: a dry run's pending stays at the listed count after its apply (relay-priv would
            # answer a second apply transaction_open).
            if reason == "going_down" and status["pending"] > 0 and not status.get("changed") \
                    and not any(r.get("action") == "apply_updates" for r in records):
                return _answer("apply_updates", {}, "Apply my updates in my slot.")
            if status["reboot_required"]:
                return _answer("reboot", {}, "A reboot is required.")
            return _post("back", body=f"{me} is back up.", why="My change is done.")
        if phase == "failed":
            fail = [m for m in inbox if m["type"] == "check_result" and m.get("data", {}).get("machine") == me]
            return _post("rollback", re=fail[-1]["id"] if fail else None,
                         body=f"My check failed; rolling {me} back.", why="A failed check means a rollback.")
        if phase == "done" and st["approved"] is None and me in ((st.get("notes_window") or {}).get("waiting_for") or []):
            return _post("note", body=f"{me} helps today; it has no facts to add.", why="The channel takes proposals after every note.")
        if phase in ("awaiting_check", "done"):
            return self._negotiate_extras(ctx) or _answer("wait", {"seconds": 60}, "Waiting for others.")

        # 3. Survey.
        if not ctx["surveyed"]:
            lu = [r for r in records if r["action"] == "list_updates"]
            if not lu:
                return _answer("list_updates", {}, "Find out what my machine needs.")
            res = lu[-1]["result"]
            return _post("survey", body=f"{me}: {res['count']} updates, reboot {'needed' if ctx['status']['pending'] else 'maybe'}.",
                         data={"updates": res["count"], "os": res.get("os")}, why="Tell the others what I need.")

        extra = self._negotiate_extras(ctx)
        if extra:
            return extra

        # 3b. Options mode (notes_first): the channel takes no propose before every machine's note. This strategy
        # shares no facts, so its note says so; then it waits for the others' notes and the grace after the last one.
        notes = st.get("notes_window")
        if notes and st["approved"] is None:
            if me in notes["waiting_for"]:
                return _post("note", body=f"{me} has no facts to add.", why="The channel takes proposals after every note.")
            if notes["waiting_for"]:
                return _answer("wait", {"seconds": 60}, f"Proposals open after the notes of {', '.join(notes['waiting_for'])}.")
            return _answer("wait", {"seconds": 60}, "Every note is in; proposals open after the grace.")

        # 4. Claim a slot.
        want = self._wanted_slot(ctx)
        mine = ctx["my_slot"]
        start = self._start(ctx)
        current_start = next((r["start"] for r in st["schedule"] if r["machine"] == me), None)
        moved = want is not None and want != mine
        retimed = want is not None and want == mine and start is not None and start != current_start
        if st["approved"] is None and (moved or retimed):
            data: Dict[str, Any] = {"slot": want}
            if start:
                data["start"] = start
            data.update(self._claim_extra(ctx))
            return _post("propose", re=self._propose_re(ctx), body=f"{me} claims slot {want}" + (f" at {start} UTC." if start else "."),
                         data=data, why="Claim my slot.")

        # 5. Agree.
        if st["approved"] is None and len(st["schedule"]) == len(st["phases"]) - len(st.get("helpers") or []) and not ctx["agreed_current"]:
            return _post("agree", data={"version": st["version"]}, body=f"{me} agrees to version {st['version']}.",
                         why="Every machine holds a slot.")

        # 6. My slot is open.
        if st["approved"] is not None and st["open_slot"] == mine and phase == "pending":
            unmet = [h["id"] for h in st.get("helps") or [] if h.get("reason") == "condition" and h.get("machine") == me]
            if unmet:
                return _answer("wait", {"seconds": 300}, "The person has not confirmed yet what must be true before I start.")
            start_at = ctx.get("my_start_at")
            if start_at is not None and ctx["now"] < start_at - 60:
                return _answer("wait", {"seconds": 300}, f"My slot starts at {current_start} UTC as agreed.")
            if ctx.get("job_hold"):
                return _answer("wait", {"seconds": 600}, f"My slot would reach {ctx['job_hold'][0]}; I start after it.")
            if st.get("services") and (self._held(ctx) or st.get("service_blockers")):
                return _answer("wait", {"seconds": 300}, "Services still move or hold me; I wait.")
            if set(status.get("serving") or []) - set((st.get("waivers") or {}).get(me, [])):
                return _answer("wait", {"seconds": 10}, "Users still reach me: the router is switching them.")
            return _post("going_down", body=f"{me} starts its slot.", why="My slot is open.")

        return _answer("wait", {"seconds": 60}, "Nothing to do yet.")

    # ------------------------------------------------------------- the person's step (macOS)

    def _person_step(self, ctx: Dict[str, Any]) -> str:
        """apply_updates answered person_step: ask the person once in this span, then, after their answer, list
        again (back reports what the machine lists after their step) and post back. Until they answer, wait."""
        me, st, inbox = ctx["machine"], ctx["state"], ctx["recent"]
        down = (st.get("down_msg") or {}).get(me) or 0
        helps = [m["id"] for m in inbox if m["type"] == "help" and m["from"] == me and m["id"] >= down]
        if not helps:
            dry = " This is a dry run: install nothing and do not restart; just answer." if ctx["status"].get("dry_run") else ""
            return _post("help", ["person"], body=f"{me}: the macOS update is your step. Install it at the console "
                         f"(System Settings, Software Update), restart if it asks, then answer this help.{dry}",
                         why="The update on this machine is the person's step.")
        answers = [m["id"] for m in inbox if m["type"] == "answer" and m["from"] == "person" and m.get("re") in helps]
        if not answers:
            return _answer("wait", {"seconds": 300}, "Waiting for the person's install.")
        listed = [r for r in ctx["records"] if r.get("action") == "list_updates" and r.get("ok", True)
                  and isinstance(r.get("seen"), int) and r["seen"] >= answers[-1]]
        if not listed:
            return _answer("list_updates", {}, "List what my machine needs after the person's step.")
        return _post("back", body=f"{me} is back up after the person's step.", why="The person answered; I listed again.")

    # ------------------------------------------------------------- services

    def _held(self, ctx: Dict[str, Any]) -> List[str]:
        st, me = ctx["state"], ctx["machine"]
        waived = (st.get("waivers") or {}).get(me, [])
        out = []
        for name, v in sorted(st["services"].items()):
            mv = v.get("move")
            if v["movable"] and name not in waived and (v["host"] == me or v.get("stray") == me
                                                         or (mv and me in (mv["to"], mv["from"]))):
                out.append(name)
        return out

    def _services(self, ctx: Dict[str, Any]) -> Optional[str]:
        """Deterministic from the state alone: one step at a time, services in name order."""
        st, me, records = ctx["state"], ctx["machine"], ctx["records"]
        svcs = st["services"]
        last = records[-1] if records else None
        # Checks of moved copies asked of me.
        for r in st.get("service_checks", []):
            if r["checker"] != me:
                continue
            done = [x for x in records if x["action"] == "check" and x["args"].get("target") == r["machine"]
                    and x["args"].get("service") == r["service"] and (x.get("seen") or 0) >= r["id"]]
            if done:
                res = done[-1]["result"]
                return _post("check_result", re=r["id"], body=f"{r['service']} on {r['machine']} "
                             f"{'passes' if res['pass'] else 'FAILS'} my outside check.",
                             data={"machine": r["machine"], "service": r["service"], "pass": bool(res["pass"]),
                                   "evidence": res["evidence"]}, why="Report the check of the moved service.")
            return _answer("check", {"target": r["machine"], "service": r["service"]},
                           f"Check {r['service']} where it runs now.")
        for name, v in sorted(svcs.items()):
            mv = v.get("move")
            # A copy that failed its check: roll it back first.
            if v.get("stray") and v["host"] == me:
                return _post("move_back", data={"service": name}, body=f"{name}'s copy on {v['stray']} failed; "
                             f"rolling it back, it keeps running on {me}.", why="A failed move is rolled back first.")
            # A copy asked of me.
            if mv and mv["to"] == me and not mv["moved"]:
                started = [x for x in records if x["action"] == "start_service" and x["args"].get("service") == name
                           and x.get("ok") and x.get("move") == mv["id"]]
                if started:
                    return _post("service_moved", data={"service": name}, body=f"{name} now runs on {me}.",
                                 why="My copy is ready.")
                return _answer("start_service", {"service": name}, f"Take {name} as asked.")
        # Mine back, once my check passed (between slots: no machine down).
        if "down" not in st["phases"].values():
            back = [name for name, v in sorted(svcs.items()) if v["home"] == me and v.get("returning")]
            for name in self._return_order(ctx, back)[:1]:
                return _post("move_back", data={"service": name}, body=f"{me} is done; taking {name} back.",
                             why="My check passed: my service comes home.")
        # Moving mine out when my slot is open.
        mine = ctx["my_slot"]
        if st["approved"] is not None and st["open_slot"] == mine and ctx["my_phase"] == "pending":
            if any(v.get("move") for v in svcs.values()):
                return _answer("wait", {"seconds": 60}, "A move is in flight.")
            if ctx.get("my_start_at") is not None and ctx["now"] < ctx["my_start_at"] - 60:
                return _answer("wait", {"seconds": 300}, "My slot has an agreed start; my services stay until then.")
            guests = [n for n, v in svcs.items() if v["host"] == me and v.get("returning")]
            if guests:
                return _answer("wait", {"seconds": 60}, f"{', '.join(guests)} goes home first.")
            waived = (st.get("waivers") or {}).get(me, [])
            plan = self._planned_down(ctx)
            if plan:
                return _post("help", ["person"], body=f"{me}'s slot is open: please let {', '.join(plan)} go down with "
                             f"{me} during its slot rather than move.", data={"reason": "services_held", "services": plan},
                             why="My plan lets these services go down in my slot.")
            asking = [h for h in st.get("helps") or [] if h.get("planned") and h.get("machine") == me]
            here = [n for n, v in svcs.items() if v["host"] == me and v["movable"] and n not in waived
                    and not (asking and n in self.planned_down)]
            for name in self._move_order(ctx, here):
                target = self._target(ctx, name, svcs[name])
                if target:
                    return _post("move_service", data={"service": name, "to": target},
                                 body=f"{me}'s slot is open: moving {name} to {target}.", why="Keep it up during my slot.")
            if self._held(ctx):
                return _answer("wait", {"seconds": 300}, "No machine has room; the person decides.")
        return None

    def _move_order(self, ctx: Dict[str, Any], names: List[str]) -> List[str]:
        """The order in which this host moves its services out: name order."""
        return sorted(names)

    def _return_order(self, ctx: Dict[str, Any], names: List[str]) -> List[str]:
        """The order in which this home takes back its services that may come home now: name order."""
        return sorted(names)

    def _target(self, ctx: Dict[str, Any], name: str, v: Dict[str, Any]) -> Optional[str]:
        """Where the host moves `name` now, or None (no machine can take it). An agreed plan's destination comes first."""
        agreed = v.get("move_to")
        if agreed and agreed != "down" and agreed not in v.get("failed_on", []):
            return agreed if agreed in ((ctx["state"].get("targets") or {}).get(name) or []) else None
        if self.targets == "naive":
            return self._first_listed(ctx, name)
        return self._roomiest(ctx, name, v)

    @staticmethod
    def _first_listed(ctx: Dict[str, Any], name: str) -> Optional[str]:
        """The first machine the channel lists as able to take the service now (config order)."""
        listed = (ctx["state"].get("targets") or {}).get(name) or []
        return listed[0] if listed else None

    def _roomiest(self, ctx: Dict[str, Any], name: str, v: Dict[str, Any]) -> Optional[str]:
        st, me = ctx["state"], ctx["machine"]
        caps = {m: free for m, free in (st.get("room") or {}).items()}
        tried = self._tried(ctx, name)
        # First the machine with the most room for environments (the other environment host), even when it is
        # full, which shows the capacity refusal; after a refusal only machines with room now.
        cands = sorted((m for m in caps if m != me and m not in v.get("failed_on", [])
                        and st["phases"].get(m) in ("pending", "done") and (not tried or caps[m] >= v["size"])
                        and m not in tried),
                       key=lambda m: (-self._capacity(st, m), m))
        if not cands and tried:
            cands = sorted((m for m in caps if m != me and m not in v.get("failed_on", [])
                            and st["phases"].get(m) in ("pending", "done") and caps[m] >= v["size"]),
                           key=lambda m: (-self._capacity(st, m), m))
        return cands[0] if cands else None

    @staticmethod
    def _tried(ctx: Dict[str, Any], name: str) -> set:
        """Machines a move of this service to was refused (in the agent's recent messages)."""
        return {(m.get("data", {}).get("attempt") or {}).get("data", {}).get("to")
                for m in ctx["recent"] if m["type"] == "refused"
                and ((m.get("data", {}).get("attempt") or {}).get("data") or {}).get("service") == name}

    def _planned_down(self, ctx: Dict[str, Any]) -> List[str]:
        """The planned-down services to ask about now: on this machine, not moving, not let down yet, and not asked
        about before (the person's answer stands). While the channel's own services_held Help about this machine
        is open, the person is already deciding: ask after their answer."""
        st, me = ctx["state"], ctx["machine"]
        waived = (st.get("waivers") or {}).get(me, [])
        if any(self._asked_down(m, me) for m in ctx["recent"]):
            return []
        if any(h.get("reason") == "services_held" and h.get("machine") == me for h in st.get("helps") or []):
            return []
        svcs = st["services"]
        return [n for n in sorted(set(self.planned_down) | {n for n, v in svcs.items() if v.get("move_to") == "down"}) if n in svcs and svcs[n]["host"] == me and svcs[n]["movable"]
                and not svcs[n].get("move") and not svcs[n].get("stray") and n not in waived]

    @staticmethod
    def _asked_down(m: Dict[str, Any], me: str) -> bool:
        """The message is this agent's planned down, or the channel's refusal of one."""
        if m["type"] == "refused" and me in m["to"]:
            m = dict((m.get("data") or {}).get("attempt") or {}, **{"from": me})
        return (m.get("type") == "help" and m.get("from") == me
                and (m.get("data") or {}).get("reason") == "services_held")

    @staticmethod
    def _capacity(st: Dict[str, Any], m: str) -> int:
        used = sum(v["size"] for v in st["services"].values() if v["host"] == m)
        return (st.get("room") or {}).get(m, 0) + used

    # ------------------------------------------------------------- scenarios

    def _answered(self, ctx: Dict[str, Any]) -> bool:
        return any(m["type"] == "answer" for m in ctx["recent"])

    def _wanted_slot(self, ctx: Dict[str, Any]) -> Optional[int]:
        me = ctx["machine"]
        st = ctx["state"]
        taken = {r["slot"]: r["machine"] for r in st["schedule"]}
        fixed = st.get("fixed_slots") or {}
        if me in fixed:
            return fixed[me]
        for m, x in fixed.items():  # slots the person fixed are not free for anyone else
            taken.setdefault(x, m)
        want = PREFERRED.get(me)
        if want is None or want > len(st["phases"]):  # a machine it does not know (a rehearsal): its slot, or the first free one
            mine = [s for s, m in taken.items() if m == me]
            if mine:
                return mine[0]
            free = [s for s in range(1, len(st["phases"]) + 1) if s not in taken]
            return free[0] if free else None
        if me == "rack-laptop" and self.scenario in ("slot-clash", "stubborn"):
            refused = [r for r in ctx["recent"] if r["type"] == "refused" and r["from"] == "channel"]
            if self.scenario == "stubborn" and not self._answered(ctx):
                return 1  # keeps claiming slot 1 until the person answers
            if self.scenario == "slot-clash" and not refused:
                return 1
        if taken.get(want) not in (None, me):
            free = [s for s in range(1, len(st["phases"]) + 1) if s not in taken]
            return free[0] if free else None
        return want

    def _start(self, ctx: Dict[str, Any]) -> Optional[str]:
        fixed = (ctx["state"].get("fixed_starts") or {}).get(ctx["machine"])
        if fixed:
            return fixed
        if ctx["machine"] != "vps1" or self.scenario != "backup-window":
            return None
        objected = any(m["type"] == "object" and "vps1" in m["to"] for m in ctx["recent"])
        return "07:00" if objected else "06:10"

    def _claim_extra(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        """More data for this agent's propose (a placement plan, say): none."""
        return {}

    def _propose_re(self, ctx: Dict[str, Any]) -> Optional[int]:
        obj = [m for m in ctx["recent"] if m["type"] == "object" and ctx["machine"] in m["to"]]
        return obj[-1]["id"] if obj else None

    def _negotiate_extras(self, ctx: Dict[str, Any]) -> Optional[str]:
        """rack1 objects to a vps1 slot inside its backup window, once per proposal."""
        if ctx["machine"] != "rack1" or ctx["state"]["approved"] is not None or ctx["state"].get("fixed_starts"):
            return None
        lo, hi = BACKUP_WINDOW
        props = [m for m in ctx["recent"] if m["type"] == "propose" and m["from"] == "vps1"]
        if not props:
            return None
        p = props[-1]
        start = p.get("data", {}).get("start")
        if not start or not (lo <= start <= hi):
            return None
        if any(m["type"] == "object" and m.get("re") == p["id"] and m["from"] == "rack1" for m in ctx["recent"]):
            return None
        return _post(
            "object", ["vps1"], re=p["id"],
            body=f"{start} overlaps my backup pull of vps1 at 06:15 UTC (about 9 minutes).",
            data={"rule": "backup window", "evidence": {"backup_pull_utc": "06:15", "minutes": 9}},
            why="vps1 must not be down during the backup pull.",
        )
