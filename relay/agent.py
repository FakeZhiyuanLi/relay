"""The relay agent: one loop per machine, one schema-checked action per model turn.

The agent keeps no state of its own. On start it reads every message it may see and its own action records
from the hub, so after its machine reboots it carries on where it left off. Each turn it builds a context
from the hub's state and its own threads, asks the model for one action as JSON, checks it (shape,
allowlist, the rules' may_act), and acts: post a message, read facts, or run an action through its driver.
"""

from __future__ import annotations

import json
import time
from typing import Any, Callable, Dict, List, Optional, Protocol

from .config import Config
from .protocol import AGENT_TYPES, InvalidMessage, normalize
from .rules import may_act_summary

ACTIONS = ("post", "facts", "list_updates", "apply_updates", "reboot", "rollback", "check", "wait")
MAX_RETRIES = 2
CONTEXT_MESSAGES = 40


class Client(Protocol):
    def post(self, message: Dict[str, Any]) -> Dict[str, Any]: ...
    def messages(self, after: int = 0, wait: float = 0.0) -> Dict[str, Any]: ...
    def state(self) -> Dict[str, Any]: ...
    def facts(self, machine: str) -> Dict[str, Any]: ...
    def log_action(self, record: Dict[str, Any]) -> Dict[str, Any]: ...
    def actions(self) -> Dict[str, Any]: ...


class Driver(Protocol):
    def list_updates(self) -> Dict[str, Any]: ...
    def apply_updates(self) -> Dict[str, Any]: ...
    def reboot(self) -> Dict[str, Any]: ...
    def rollback(self) -> Dict[str, Any]: ...
    def status(self) -> Dict[str, Any]: ...
    def check(self, target: str) -> Dict[str, Any]: ...


# A model takes chat messages plus the structured context and returns the raw answer text.
Model = Callable[[List[Dict[str, str]], Dict[str, Any]], str]


class ActionError(ValueError):
    pass


def parse_action(text: str) -> Dict[str, Any]:
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t.lower().startswith("json"):
            t = t[4:]
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end < start:
        raise ActionError("the answer has no JSON object; answer with exactly one JSON object")
    try:
        obj = json.loads(t[start : end + 1])
    except ValueError as e:
        raise ActionError(f"the JSON does not parse: {e}") from None
    if not isinstance(obj, dict):
        raise ActionError("the answer must be a JSON object")
    extra = sorted(set(obj) - {"action", "args", "why", "reasoning"})
    if extra:
        raise ActionError("unknown fields: " + ", ".join(extra))
    if obj.get("action") not in ACTIONS:
        raise ActionError("action must be one of: " + ", ".join(ACTIONS))
    args = obj.get("args", {})
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ActionError("args must be an object")
    why = obj.get("why")
    if not isinstance(why, str) or not why.strip():
        raise ActionError("why must be one short sentence")
    reasoning = obj.get("reasoning") or ""
    if not isinstance(reasoning, str):
        reasoning = json.dumps(reasoning)
    return {"action": obj["action"], "args": args, "why": why.strip()[:1000], "reasoning": reasoning[:16000]}


class Agent:
    def __init__(
        self,
        machine: str,
        cfg: Config,
        client: Client,
        driver: Driver,
        model: Model,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.machine = machine
        self.cfg = cfg
        self.me = cfg.machine(machine)
        self.client = client
        self.driver = driver
        self.model = model
        self.clock = clock
        self.allowed = tuple(self.me.actions) if self.me.actions else ACTIONS
        self.inbox: List[Dict[str, Any]] = []
        self.last_id = 0
        self.records: List[Dict[str, Any]] = []
        self.turns = 0
        self.invalid = 0
        self._resume()

    # ---------------------------------------------------------------- memory

    def _resume(self) -> None:
        """Rebuild what the agent knows from the hub: its visible messages and its own action records."""
        out = self.client.messages(after=0)
        self.inbox = list(out["messages"])
        self.last_id = self.inbox[-1]["id"] if self.inbox else 0
        self.records = list(self.client.actions().get("actions", []))

    def read(self, wait: float = 0.0) -> List[Dict[str, Any]]:
        out = self.client.messages(after=self.last_id, wait=wait)
        new = out["messages"]
        if new:
            self.inbox.extend(new)
            self.last_id = new[-1]["id"]
        return new

    # ---------------------------------------------------------------- context

    def context(self, state: Dict[str, Any], new: List[Dict[str, Any]]) -> Dict[str, Any]:
        mine = [m for m in self.inbox if m["from"] == self.machine or self.machine in m["to"] or "all" in m["to"]]
        checks_for_me = [
            m["data"]["machine"]
            for m in self.inbox
            if m["type"] == "check_request" and self.machine in m["to"] and state["phases"].get(m["data"]["machine"]) == "awaiting_check"
        ]
        return {
            "machine": self.machine,
            "checks": self.me.checked_by,
            "i_check": [m.name for m in self.cfg.machines if m.checked_by == self.machine],
            "depends_on": self.me.depends_on,
            "production": self.me.production,
            "state": state,
            "my_phase": state["phases"].get(self.machine),
            "my_slot": next((r["slot"] for r in state["schedule"] if r["machine"] == self.machine), None),
            "agreed_current": state["agreed"].get(self.machine) == state["version"],
            "surveyed": any(m["from"] == self.machine and m["type"] == "survey" for m in self.inbox),
            "pending_checks": sorted(set(checks_for_me)),
            "new": new,
            "recent": mine[-CONTEXT_MESSAGES:],
            "records": self.records[-10:],
            "status": self.driver.status(),
        }

    def prompt(self, ctx: Dict[str, Any], error: Optional[str]) -> List[Dict[str, str]]:
        r = self.cfg.rules
        others = [m for m in self.cfg.names if m != self.machine]
        system = f"""You are the relay agent for the machine "{self.machine}" on a homelab patch day.
You change only {self.machine}. Other agents own {', '.join(others)}. You reach them only through
channel messages. Your machine is checked from outside by {self.me.checked_by}; you check
{', '.join(ctx['i_check']) or 'no machine'}. {self.machine} depends on {', '.join(self.me.depends_on) or 'no machine'}.

Goal: every machine gets its updates, one slot at a time, and every check passes.
1. Post a survey of your machine (list_updates first).
2. Claim a slot with propose (data.slot 1-{len(self.cfg.names)}, optional start "HH:MM" UTC and minutes).
   Object (with data.rule or data.evidence, and re) when a proposal breaks a rule or a time window.
3. When every machine holds a slot, agree to the current schedule version (data.version).
4. After the person approves, in your open slot: going_down, apply_updates, reboot if required, then back.
5. When the channel sends you a check_request, check that machine from outside and post check_result
   with data.machine, data.pass and data.evidence (the check's results).
6. If your check fails, post rollback, run rollback, reboot if required, then back.

The channel enforces: one machine per slot; your slot opens only after the earlier slots pass their
checks; dependent machines are never down together; objections must cite a rule or evidence; a thread
past {r.max_rounds} rounds goes to the person; you have a budget of {r.message_budget} messages.
A refused message tells you the rule. Never repeat a refused message unchanged.

Answer with exactly one JSON object and nothing else:
{{"action": "{'|'.join(self.allowed)}", "args": {{...}}, "why": "one short sentence", "reasoning": "brief"}}
post: args is the message {{"type", "to": [machine names, "all" or "person"; never "channel"], "re": id or null, "body", "data"}}.
check: args {{"target": machine}}. wait: args {{"seconds": n}} (waits for a new message, at most n s).
Message types you may send: {', '.join(AGENT_TYPES)} (help goes to the person when you are stuck)."""
        st = ctx["state"]
        view = {
            "schedule_version": st["version"],
            "schedule": st["schedule"],
            "approved": st["approved"],
            "open_slot": st["open_slot"],
            "phases": st["phases"],
            "your_phase": ctx["my_phase"],
            "your_slot": ctx["my_slot"],
            "you_agreed_current_version": ctx["agreed_current"],
            "you_posted_survey": ctx["surveyed"],
            "checks_waiting_for_you": ctx["pending_checks"],
            "your_machine_now": ctx["status"],
            "messages_left": st["budget"] - st["sent"].get(self.machine, 0),
            "help_open": st["help_open"],
        }
        recent = [_short(m) for m in ctx["recent"]]
        records = [{k: v for k, v in rec.items() if k in ("action", "args", "ok", "result")} for rec in ctx["records"]]
        user = (
            "State:\n" + json.dumps(view, separators=(",", ":"))
            + "\n\nRecent messages (oldest first):\n" + "\n".join(json.dumps(m, separators=(",", ":")) for m in recent)
            + "\n\nYour last actions:\n" + json.dumps(records, separators=(",", ":"))
            + "\n\nWhat is your one next action?"
        )
        msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
        if error:
            msgs.append({"role": "user", "content": f"Your last answer was not accepted: {error}. Answer again with one valid JSON object."})
        return msgs

    # ---------------------------------------------------------------- checks

    def validate(self, act: Dict[str, Any], state: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Return the message to post for a post action; raise ActionError if the action is not allowed."""
        a = act["action"]
        if a not in self.allowed:
            raise ActionError(f"{a} is not in your allowlist: {', '.join(self.allowed)}")
        if a == "post":
            raw = dict(act["args"])
            raw.setdefault("to", ["all"])
            raw["why"] = act["why"]
            raw["reasoning"] = act["reasoning"]
            if raw.get("type") not in AGENT_TYPES:
                raise ActionError(f"you may post only: {', '.join(AGENT_TYPES)}")
            try:
                normalize(raw, self.machine, self.cfg.names)
            except InvalidMessage as e:
                raise ActionError(f"the message is malformed: {e}") from None
            return raw
        target = act["args"].get("target") if a == "check" else None
        ok, reason = may_act_summary(state, self.cfg, self.machine, a, target)
        if not ok:
            raise ActionError(reason)
        return None

    # ---------------------------------------------------------------- one turn

    def step(self, wait: float = 0.0) -> Dict[str, Any]:
        """One turn. Returns a record of what happened (also logged to the hub for actions)."""
        new = self.read(wait=0.0)
        state = self.client.state()
        ctx = self.context(state, new)
        error: Optional[str] = None
        act: Optional[Dict[str, Any]] = None
        post: Optional[Dict[str, Any]] = None
        tries = 0
        while True:
            tries += 1
            text = self.model(self.prompt(ctx, error), ctx)
            try:
                act = parse_action(text)
                post = self.validate(act, state)
                break
            except ActionError as e:
                self.invalid += 1
                error = str(e)
                if tries > MAX_RETRIES:
                    act = None
                    break
        self.turns += 1
        if act is None:
            out = self.client.post({
                "type": "help", "to": ["person"],
                "body": f"{self.machine}'s model gave {tries} invalid answers in a row; last error: {error}"[:2000],
                "why": "The model cannot produce a valid action.",
            })
            return {"machine": self.machine, "action": "help", "tries": tries, "error": error, "posted": out}
        return self.act(act, post, tries, wait)

    def act(self, act: Dict[str, Any], post: Optional[Dict[str, Any]], tries: int, wait: float) -> Dict[str, Any]:
        a, args = act["action"], act["args"]
        rec: Dict[str, Any] = {"machine": self.machine, "action": a, "args": args, "why": act["why"], "tries": tries}
        if a == "post":
            out = self.client.post(post or {})
            rec["accepted"] = out["accepted"]
            rec["message_id"] = out["message"]["id"]
            if not out["accepted"]:
                rec["refused"] = out["message"]["data"].get("rule")
            return rec
        if a == "wait":
            seconds = args.get("seconds", wait)
            seconds = float(seconds) if isinstance(seconds, (int, float)) else wait
            rec["new"] = len(self.read(wait=max(0.0, min(seconds, wait))))
            return rec
        if a == "facts":
            target = args.get("machine", self.machine)
            if target not in self.cfg.names:
                target = self.machine
            result: Dict[str, Any] = self.client.facts(target)
        elif a == "list_updates":
            result = self.driver.list_updates()
        elif a == "apply_updates":
            result = self.driver.apply_updates()
        elif a == "reboot":
            result = self.driver.reboot()
        elif a == "rollback":
            result = self.driver.rollback()
        elif a == "check":
            result = self.driver.check(args["target"])
            result["target"] = args["target"]
        else:  # unreachable: validated above
            result = {"ok": False, "error": "unknown action"}
        record = {"action": a, "args": args, "ok": bool(result.get("ok", True)), "result": _trim(result), "why": act["why"]}
        try:
            self.client.log_action(record)
        except Exception:  # the machine may be going down (reboot); the record is best effort
            pass
        self.records.append(record)
        rec["result"] = record["result"]
        return rec


def _short(m: Dict[str, Any]) -> Dict[str, Any]:
    out = {"id": m["id"], "from": m["from"], "to": m["to"], "type": m["type"]}
    if m.get("re"):
        out["re"] = m["re"]
    if m.get("body"):
        out["body"] = m["body"][:300]
    if m.get("data"):
        data = json.dumps(m["data"], separators=(",", ":"))
        out["data"] = m["data"] if len(data) <= 600 else data[:600] + "..."
    return out


def _trim(result: Dict[str, Any], limit: int = 2000) -> Dict[str, Any]:
    text = json.dumps(result, separators=(",", ":"), default=str)
    if len(text) <= limit:
        return result
    out = {k: v for k, v in result.items() if not isinstance(v, (list, dict))}
    out["truncated"] = True
    return out
