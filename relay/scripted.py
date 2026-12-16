"""A scripted model: canned, deterministic answers in place of Qwen (milestone 3).

It reads the agent's structured context (not the prompt text) and returns the same JSON an LLM would. It
plays each scenario's part on purpose: vps1 first proposes inside rack1's backup window, rack-laptop
clashes over slot 1, or keeps re-proposing it until the person answers. The point is to exercise the hub,
the agent loop and the simulator end to end before a real model is involved.
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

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


class ScriptedModel:
    def __init__(self, scenario: str = "clean") -> None:
        self.scenario = scenario
        self.calls = 0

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

        # 2. My own slot.
        reason = st.get("down_reason", {}).get(me)
        if phase == "down":
            if reason == "rollback" and status["changed"]:
                return _answer("rollback", {}, "Undo my updates.")
            if reason == "going_down" and status["pending"] > 0:
                return _answer("apply_updates", {}, "Apply my updates in my slot.")
            if status["reboot_required"]:
                return _answer("reboot", {}, "A reboot is required.")
            return _post("back", body=f"{me} is back up.", why="My change is done.")
        if phase == "failed":
            fail = [m for m in inbox if m["type"] == "check_result" and m.get("data", {}).get("machine") == me]
            return _post("rollback", re=fail[-1]["id"] if fail else None,
                         body=f"My check failed; rolling {me} back.", why="A failed check means a rollback.")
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
            return _post("propose", re=self._propose_re(ctx), body=f"{me} claims slot {want}" + (f" at {start} UTC." if start else "."),
                         data=data, why="Claim my slot.")

        # 5. Agree.
        if st["approved"] is None and len(st["schedule"]) == len(st["phases"]) and not ctx["agreed_current"]:
            return _post("agree", data={"version": st["version"]}, body=f"{me} agrees to version {st['version']}.",
                         why="Every machine holds a slot.")

        # 6. My slot is open.
        if st["approved"] is not None and st["open_slot"] == mine and phase == "pending":
            start_at = ctx.get("my_start_at")
            if start_at is not None and ctx["now"] < start_at - 60:
                return _answer("wait", {"seconds": 300}, f"My slot starts at {current_start} UTC as agreed.")
            if ctx.get("job_hold"):
                return _answer("wait", {"seconds": 600}, f"My slot would reach {ctx['job_hold'][0]}; I start after it.")
            return _post("going_down", body=f"{me} starts its slot.", why="My slot is open.")

        return _answer("wait", {"seconds": 60}, "Nothing to do yet.")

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
        if ctx["machine"] != "vps1" or self.scenario != "backup-window":
            return None
        objected = any(m["type"] == "object" and "vps1" in m["to"] for m in ctx["recent"])
        return "07:00" if objected else "06:10"

    def _propose_re(self, ctx: Dict[str, Any]) -> Optional[int]:
        obj = [m for m in ctx["recent"] if m["type"] == "object" and ctx["machine"] in m["to"]]
        return obj[-1]["id"] if obj else None

    def _negotiate_extras(self, ctx: Dict[str, Any]) -> Optional[str]:
        """rack1 objects to a vps1 slot inside its backup window, once per proposal."""
        if ctx["machine"] != "rack1" or ctx["state"]["approved"] is not None:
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
