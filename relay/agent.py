"""The relay agent: one loop per machine, one schema-checked action per model turn.

The agent keeps no state of its own. On start it reads every message it may see and its own action records
from the hub, so after its machine reboots it carries on where it left off. Each turn it builds a context
from the hub's state and its own threads, asks the model for one action as JSON, checks it (shape,
allowlist, the rules' may_act), and acts: post a message, read facts, or run an action through its driver.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from .config import Config
from .protocol import AGENT_TYPES, InvalidMessage, normalize
from .rules import RACE_RULES, START_GRACE_S, may_act_summary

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


WAIT_MIN_S = 300.0  # a wait ends early whenever anything the agent sees changes
WAIT_MAX_S = 1800.0


@dataclass
class Prepared:
    """What an agent sees at the start of a turn: everything the model is asked about."""

    new: List[Dict[str, Any]]
    state: Dict[str, Any]
    ctx: Dict[str, Any]
    key: str  # the turn's inputs without the clock; the same key means the same question
    skip: bool = False


@dataclass
class Decision:
    act: Optional[Dict[str, Any]]
    post: Optional[Dict[str, Any]]
    tries: int
    error: Optional[str] = None
    prepared: Optional[Prepared] = field(default=None, repr=False)
    invalid: List[Dict[str, str]] = field(default_factory=list)  # answers that were not accepted, for the record
    repaired: Optional[Dict[str, str]] = None  # the accepted answer before its repair, for the record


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
    obj, repair = _repair(obj)
    extra = sorted(set(obj) - {"action", "args", "why", "reasoning"})
    if extra:
        raise ActionError(
            "unknown top-level fields: " + ", ".join(extra)
            + '; the answer has only "action", "args", "why" and "reasoning", and a message goes inside "args"'
        )
    if obj.get("action") not in ACTIONS:
        hint = ""
        if obj.get("action") in AGENT_TYPES:
            hint = f'; {obj["action"]} is a message type: send it with {{"action": "post", "args": {{"type": "{obj["action"]}", ...}}}}'
        raise ActionError("action must be one of: " + ", ".join(ACTIONS) + hint)
    args = obj.get("args", {})
    if args is None:
        args = {}
    if not isinstance(args, dict):
        raise ActionError("args must be an object")
    why = obj.get("why")
    if not isinstance(why, str) or not why.strip():
        raise ActionError('why must be one short sentence, at the top level beside "action" (not inside "args")')
    reasoning = obj.get("reasoning") or ""
    if not isinstance(reasoning, str):
        reasoning = json.dumps(reasoning)
    out = {"action": obj["action"], "args": args, "why": why.strip()[:1000], "reasoning": reasoning[:16000]}
    if repair:
        out["repaired"] = repair
    return out


_MSG_FIELDS = {"type", "to", "re", "body", "data"}

# Records of the model's answers, not of the agent's actions: kept for the record, never shown back to the agent.
ANSWER_RECORDS = ("invalid_answer", "repaired_answer")


def _repair(obj: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """Repair the answer shapes that have exactly one reading. Returns the answer and what was repaired ("" if nothing;
    two repairs are joined with "+").

    - "why in args": {"action": ..., "args": {..., "why": "..."}} with no top-level why -> why (and reasoning) move up;
      also from args.message, so the "args.message" repair can follow.
    - "fields beside action": {"action": "post", "type": ..., "body": ...} -> the fields go into args.
    - "args.message": {"action": "post", "args": {"message": {...}}} -> the inner object is args.
    - "type as action": {"action": "agree", "args": {...message...}} -> a post of that type.
    - "evidence as text": an object or evidence message whose data.evidence is a sentence -> {"text": sentence}.
    """
    obj = dict(obj)
    args = obj.get("args")
    if args is not None and not isinstance(args, dict):
        return obj, ""  # args that is text or a list has no single reading; parse_action says why
    done: List[str] = []
    if isinstance(args, dict) and not _text(obj.get("why")) and obj.get("action") in ACTIONS + AGENT_TYPES:
        args = dict(args)
        holder: Optional[Dict[str, Any]] = args if _text(args.get("why")) else None
        if holder is None and isinstance(args.get("message"), dict) and _text(args["message"].get("why")):
            args["message"] = holder = dict(args["message"])  # one level further in: {"args": {"message": {..., "why"}}}
        if holder is not None:
            obj["why"] = holder.pop("why")
            inner_reasoning = holder.pop("reasoning", None)  # never part of a message; validate sets its own
            if not _text(obj.get("reasoning")) and _text(inner_reasoning):
                obj["reasoning"] = inner_reasoning
            obj["args"] = args
            done.append("why in args")
    kind = _repair_shape(obj, args)
    if kind:
        done.append(kind)
    msg = obj.get("args")
    if (obj.get("action") == "post" and isinstance(msg, dict) and msg.get("type") in ("object", "evidence")
            and isinstance(msg.get("data"), dict) and _text(msg["data"].get("evidence"))):
        # An objection's evidence written as a sentence: the sentence is the evidence.
        obj["args"] = {**msg, "data": {**msg["data"], "evidence": {"text": msg["data"]["evidence"]}}}
        done.append("evidence as text")
    return obj, "+".join(done)


def _text(v: Any) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _repair_shape(obj: Dict[str, Any], args: Optional[Dict[str, Any]]) -> str:
    """The message-shape repairs of _repair; changes obj in place and returns what was repaired."""
    if obj.get("action") == "post" and not args and _MSG_FIELDS & set(obj):
        obj["args"] = {k: obj.pop(k) for k in list(obj) if k in _MSG_FIELDS}
        return "fields beside action"
    if (obj.get("action") == "post" and isinstance(args, dict) and set(args) == {"message"}
            and isinstance(args["message"], dict) and "type" in args["message"]):
        obj["args"] = dict(args["message"])
        return "args.message"
    act = obj.get("action")
    if isinstance(act, str) and act in AGENT_TYPES and act not in ACTIONS:
        inner = args if isinstance(args, dict) else {}
        if set(inner) == {"message"} and isinstance(inner["message"], dict):
            inner = inner["message"]
        beside = {k: obj[k] for k in _MSG_FIELDS if k in obj}
        merged = {**inner, **beside, "type": act}
        # An empty message ({"action": "survey", "args": {}}) may mean "do the step", not "post this".
        said = merged.get("body") or merged.get("data")
        if said and inner.get("type", act) == act and beside.get("type", act) == act and not (set(inner) & set(beside)):
            if act == "help":
                merged.setdefault("to", ["person"])  # help goes to the person
            for k in beside:
                obj.pop(k)
            obj["action"], obj["args"] = "post", merged
            return "type as action"
    return ""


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
        self.skipped = 0
        self.model_calls = 0
        self.stale_refusals: Dict[str, int] = {}
        self.repairs: Dict[str, int] = {}  # answers accepted after a repair, by kind (see _repair)
        self._held: List[Dict[str, Any]] = []  # messages read while sleeping, not yet shown to the model
        self._wait_key: Optional[str] = None
        self._wait_until = 0.0
        self._resume()

    # ---------------------------------------------------------------- memory

    def _resume(self) -> None:
        """Rebuild what the agent knows from the hub: its visible messages and its own action records."""
        out = self.client.messages(after=0)
        self.inbox = list(out["messages"])
        self.last_id = self.inbox[-1]["id"] if self.inbox else 0
        self.records = [r for r in self.client.actions().get("actions", []) if r.get("action") not in ANSWER_RECORDS]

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
            "now": self.clock(),
            "my_start_at": (state.get("starts_at") or {}).get(self.machine),
        }

    def view(self, ctx: Dict[str, Any]) -> Dict[str, Any]:
        st = ctx["state"]
        return {
            "schedule_version": st["version"],
            "schedule": st["schedule"],
            "approved": st["approved"],
            "open_slot": st["open_slot"],
            "phases": st["phases"],
            "your_phase": ctx["my_phase"],
            "your_slot": ctx["my_slot"],
            "your_slot_is_open": self._slot_open(ctx),
            "you_rolled_back": self.machine in st.get("rolled_back", []),
            "you_agreed_current_version": ctx["agreed_current"],
            "you_posted_survey": ctx["surveyed"],
            "checks_waiting_for_you": ctx["pending_checks"],
            "your_machine_now": ctx["status"],
            "messages_left": st["budget"] - st["sent"].get(self.machine, 0),
            "help_open": st["help_open"],
        }

    def _slot_open(self, ctx: Dict[str, Any]) -> bool:
        """Your slot is open: approved, the earlier slots are done, and its agreed start (if any) has come."""
        st = ctx["state"]
        if st["approved"] is None or ctx["my_slot"] is None or st["open_slot"] != ctx["my_slot"]:
            return False
        start = ctx.get("my_start_at")
        return start is None or ctx["now"] >= start - START_GRACE_S

    def key(self, ctx: Dict[str, Any]) -> str:
        """The turn's inputs except the clock: if they have not changed, the model would be asked the same question."""
        records = [{k: v for k, v in rec.items() if k in ("action", "args", "ok", "result")} for rec in ctx["records"]]
        return json.dumps([self.view(ctx), [_short(m) for m in ctx["recent"]], records], sort_keys=True, default=str)

    def prompt(self, ctx: Dict[str, Any], error: Optional[str], rejected: str = "") -> List[Dict[str, str]]:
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
4. After the person approves, when your_slot_is_open: going_down, apply_updates, reboot if required, then back.
5. When the channel sends you a check_request, check that machine from outside and post check_result
   with data.machine, data.pass and data.evidence (the check's results).
6. If the outside check of YOUR machine fails, post rollback, run rollback, reboot if required, then back.
   (If a check you ran of another machine fails, post check_result and leave the rollback to its owner.) When the re-check
   passes, your machine is done for today on its old packages: the person decides about those updates
   later. Do not apply them again.

The channel enforces: one machine per slot; your slot opens only after the earlier slots pass their
checks, and not before its agreed start time (if you gave one); dependent machines are never down together; objections must cite a rule or evidence; a thread
past {r.max_rounds} rounds goes to the person; you have a budget of {r.message_budget} messages.
A refused message tells you the rule. Never repeat a refused message unchanged.

Answer with exactly one JSON object and nothing else:
{{"action": "{'|'.join(self.allowed)}", "args": {{...}}, "why": "one short sentence", "reasoning": "brief"}}
post: args is the message {{"type", "to": [machine names, "all" or "person"; never "channel"], "re": id or null, "body", "data"}}.
For example: {{"action": "post", "args": {{"type": "agree", "to": ["all"], "re": null, "body": "I agree to version 3.",
"data": {{"version": 3}}}}, "why": "Every machine holds a slot.", "reasoning": "brief"}}. No wrapper around the message;
"why" and "reasoning" stay outside args.
agree means "I accept schedule version N exactly as it stands"; to back someone's objection, post evidence re it.
facts: args {{"machine": name}}: what LabMon shows for any machine (status, services, pending updates).
check: args {{"target": machine}}. wait: args {{"seconds": n}}: you are asked again as soon as anything you can
see changes, when your slot's agreed start comes, or after n seconds ({int(WAIT_MIN_S)} to {int(WAIT_MAX_S)}).
Message types you may send: {', '.join(AGENT_TYPES)} (help goes to the person when you are stuck)."""
        view = {"now_utc": time.strftime("%H:%M", time.gmtime(ctx["now"])), **self.view(ctx)}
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
            if rejected:
                msgs.append({"role": "assistant", "content": rejected[:1500]})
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
            if "type" not in raw:
                raise ActionError(
                    "the message has no type: for post, args is the message itself, "
                    '{"type", "to", "re", "body", "data"}, with no wrapper object around it'
                    + (f" (found only: {', '.join(sorted(k for k in raw if k not in ('to', 'why', 'reasoning')))[:80]})"
                       if any(k not in ("to", "why", "reasoning") for k in raw) else ""))
            if raw.get("type") not in AGENT_TYPES:
                raise ActionError(f"message type {str(raw.get('type'))[:40]!r} does not exist; you may post only: {', '.join(AGENT_TYPES)}")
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

    @property
    def wake_at(self) -> Optional[float]:
        """When a waiting agent will be asked again even if nothing changes (None: not waiting)."""
        return self._wait_until if self._wait_key is not None else None

    def prepare(self) -> Prepared:
        """Read new messages and the hub's state, and decide whether the model needs to be asked at all.

        After the model chose to wait, it is not asked the same question again until something it sees
        changes (a message, the state, its machine) or the wait it asked for runs out.
        """
        new = self._held + self.read(wait=0.0)
        self._held = []
        state = self.client.state()
        ctx = self.context(state, new)
        key = self.key(ctx)
        skip = self._wait_key == key and self.clock() < self._wait_until
        return Prepared(new, state, ctx, key, skip)

    def decide(self, prep: Prepared) -> Decision:
        """Ask the model for one action and check it. Reads nothing new and changes nothing outside the agent."""
        error: Optional[str] = None
        rejected = ""
        invalid: List[Dict[str, str]] = []
        tries = 0
        while True:
            tries += 1
            self.model_calls += 1
            text = self.model(self.prompt(prep.ctx, error, rejected), prep.ctx)
            try:
                act = parse_action(text)
                post = self.validate(act, prep.state)
                repaired = None
                if act.get("repaired"):  # counted only once the repaired answer is accepted
                    self.repairs[act["repaired"]] = self.repairs.get(act["repaired"], 0) + 1
                    repaired = {"kind": act["repaired"], "answer": (text or "")[:1500]}
                return Decision(act, post, tries, None, prep, invalid, repaired)
            except ActionError as e:
                self.invalid += 1
                error = str(e)
                rejected = text or ""
                invalid.append({"error": error[:500], "answer": (text or "")[:1500]})
                if tries > MAX_RETRIES:
                    return Decision(None, None, tries, error, prep, invalid)

    def finish(self, d: Decision, wait: float = 0.0) -> Dict[str, Any]:
        """Carry out a decision: post, act on the machine, or wait."""
        self.turns += 1
        self._wait_key = None
        for bad in d.invalid:
            try:
                self.client.log_action({"action": "invalid_answer", "ok": False, **bad})
            except Exception:  # best effort, like every action record
                pass
        if d.repaired:
            try:
                self.client.log_action({"action": "repaired_answer", "ok": True, **d.repaired})
            except Exception:
                pass
        if d.act is None:
            out = self.client.post({
                "type": "help", "to": ["person"],
                "body": f"{self.machine}'s model gave {d.tries} invalid answers in a row; last error: {d.error}"[:2000],
                "why": "The model cannot produce a valid action.",
            })
            return {"machine": self.machine, "action": "help", "tries": d.tries, "error": d.error, "posted": out}
        if d.act["action"] == "wait" and d.prepared is not None:
            seconds = d.act["args"].get("seconds", 60)
            seconds = float(seconds) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else 60.0
            self._wait_key = d.prepared.key
            self._wait_until = self.clock() + min(max(seconds, WAIT_MIN_S), WAIT_MAX_S)
            start = d.prepared.ctx.get("my_start_at")
            if start is not None and self.clock() < start - START_GRACE_S < self._wait_until:
                self._wait_until = start - START_GRACE_S  # the agreed start wakes the agent on time
        rec = self.act(d.act, d.post, d.tries, wait)
        if rec.get("accepted") is False and rec.get("message_id") and d.prepared is not None:
            # Refused by a rule that reads the channel's state, and the channel had moved on since the
            # snapshot this answer was based on: a race, not a mistake (a cite refusal is never stale).
            if rec.get("refused") in RACE_RULES and rec["message_id"] - 1 > (d.prepared.state.get("last_id") or 0):
                rec["stale"] = True
                rule = rec.get("refused") or "?"
                self.stale_refusals[rule] = self.stale_refusals.get(rule, 0) + 1
        return rec

    def sleep(self, wait: float) -> Dict[str, Any]:
        """A skipped turn: nothing changed since the model chose to wait. Block for new messages, at most `wait` s."""
        self.skipped += 1
        if wait > 0:
            out = self.client.messages(after=self.last_id, wait=wait)
            if out["messages"]:
                self._held.extend(out["messages"])
                self.inbox.extend(out["messages"])
                self.last_id = out["messages"][-1]["id"]
        return {"machine": self.machine, "action": "wait", "skipped": True}

    def step(self, wait: float = 0.0) -> Dict[str, Any]:
        """One turn. Returns a record of what happened (also logged to the hub for actions)."""
        prep = self.prepare()
        if prep.skip:
            return self.sleep(wait)
        return self.finish(self.decide(prep), wait)

    def act(self, act: Dict[str, Any], post: Optional[Dict[str, Any]], tries: int, wait: float) -> Dict[str, Any]:
        a, args = act["action"], act["args"]
        rec: Dict[str, Any] = {"machine": self.machine, "action": a, "args": args, "why": act["why"], "tries": tries}
        if a == "post":
            try:
                out = self.client.post(post or {})
            except Exception as e:  # malformed for the hub (e.g. re names no message): the model must see why
                if not (isinstance(e, InvalidMessage) or getattr(e, "status", None) == 400):
                    raise
                error = getattr(e, "message", None) or str(e)
                record = {"action": "post", "args": args, "ok": False, "result": {"error": f"the hub rejected the message: {error}"[:500]},
                          "why": act["why"]}
                try:
                    self.client.log_action(record)
                except Exception:
                    pass
                self.records.append(record)
                rec["accepted"] = False
                rec["rejected"] = record["result"]["error"]
                return rec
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
