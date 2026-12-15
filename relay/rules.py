"""The channel's rules: the referee.

State is derived only from logged messages, in order (`Referee.apply`). Checking a new message
(`Referee.check`) and deriving the channel's own messages (`Referee.react`, `Referee.due`) never change
state; the caller logs what they return and applies it. Replaying a run's log through `apply` therefore
rebuilds the same state.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from .config import Config
from .protocol import AGENT_TYPES, ALL, CHANNEL, PERSON, PERSON_TYPES, InvalidMessage, has_evidence

PENDING, DOWN, AWAITING_CHECK, FAILED, DONE = "pending", "down", "awaiting_check", "failed", "done"

# Refusals for these rules are not part of a disagreement, so they do not count as rounds.
_NOT_A_ROUND = {"budget", "stopped", "round_limit", "sender"}


@dataclass
class Refusal:
    rule: str
    reason: str
    re: Optional[int] = None


@dataclass
class Expectation:
    key: Tuple[int, str]
    waiting: Set[str]
    types: Tuple[str, ...]
    deadline: float
    loose: bool
    machine: Optional[str] = None
    closed: bool = False


@dataclass
class Thread:
    root: int
    rounds: int = 0
    parties: Set[str] = field(default_factory=set)
    help_id: Optional[int] = None

    @property
    def escalated(self) -> bool:
        return self.help_id is not None


class State:
    def __init__(self, cfg: Config) -> None:
        names = cfg.names
        self.version = 0
        self.leases: Dict[int, str] = {}
        self.claims: Dict[str, Dict[str, Any]] = {}
        self.agreed: Dict[str, int] = {}
        self.approve_requested: Optional[int] = None
        self.approved: Optional[int] = None
        self.phase: Dict[str, str] = {m: PENDING for m in names}
        self.down_reason: Dict[str, Optional[str]] = {m: None for m in names}
        self.check_attempts: Dict[str, int] = {m: 0 for m in names}
        self.rollbacks: Dict[str, int] = {m: 0 for m in names}
        self.sent: Dict[str, int] = {m: 0 for m in names}
        self.roots: Dict[int, int] = {}
        self.types: Dict[int, str] = {}
        self.threads: Dict[int, Thread] = {}
        self.help_threads: Dict[int, int] = {}
        self.expectations: Dict[Tuple[int, str], Expectation] = {}
        self.stopped = False
        self.last_id = 0
        self.last_ts = 0.0


class Referee:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.names = cfg.names
        self.state = State(cfg)

    # ----------------------------------------------------------------- helpers

    def knows(self, msg_id: int) -> bool:
        return msg_id in self.state.types

    def root_of(self, msg_id: int) -> int:
        return self.state.roots.get(msg_id, msg_id)

    def is_done(self, machine: str) -> bool:
        phase = self.state.phase[machine]
        if self.cfg.rules.checker_must_pass:
            return phase == DONE
        return phase in (AWAITING_CHECK, DONE)

    def order(self) -> List[str]:
        """Machines in slot order (only those holding a slot)."""
        return [m for _, m in sorted(self.state.leases.items())]

    def open_slot(self) -> Optional[int]:
        """The slot that may go down now, once the schedule is approved."""
        if self.state.approved is None:
            return None
        for slot, m in sorted(self.state.leases.items()):
            if not self.is_done(m):
                return slot
        return None

    def down(self) -> List[str]:
        return sorted(m for m, p in self.state.phase.items() if p == DOWN)

    def schedule(self) -> List[Dict[str, Any]]:
        out = []
        for slot, m in sorted(self.state.leases.items()):
            c = self.state.claims[m]
            out.append({"slot": slot, "machine": m, "start": c.get("start"), "minutes": c.get("minutes")})
        return out

    @staticmethod
    def _machine_of(msg: Dict[str, Any]) -> str:
        if msg["type"] == "check_result":
            return msg["data"].get("machine")
        return msg["data"].get("machine") or msg["from"]

    # ------------------------------------------------------------------- check

    def check(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        """Return a Refusal if `msg` (normalized, not yet logged) breaks a rule.

        Raises InvalidMessage if it names an unknown message in `re` or an unknown machine.
        """
        s = self.state
        sender = msg["from"]
        mtype = msg["type"]
        data = msg["data"]
        re_id = msg["re"]
        if re_id is not None and not self.knows(re_id):
            raise InvalidMessage(f"re names no message of this run: {re_id}")
        if mtype == "check_result" and data.get("machine") not in self.names:
            raise InvalidMessage("data.machine is not a machine of this run")
        if mtype in ("going_down", "back", "rollback") and data.get("machine") not in (None, *self.names):
            raise InvalidMessage("data.machine is not a machine of this run")

        is_agent = sender in self.names
        if is_agent and mtype not in AGENT_TYPES:
            return Refusal("sender", f"agents cannot send {mtype}")
        if sender == PERSON and mtype not in PERSON_TYPES:
            return Refusal("sender", f"the person sends only {', '.join(PERSON_TYPES)}")
        if not is_agent and sender != PERSON:
            return Refusal("sender", f"{sender} cannot post")

        if is_agent:
            if s.stopped:
                return Refusal("stopped", "the run was stopped", re_id)
            if s.sent[sender] >= self.cfg.rules.message_budget:
                return Refusal("budget", f"you have used your budget of {self.cfg.rules.message_budget} messages", re_id)
            if re_id is not None:
                t = s.threads.get(self.root_of(re_id))
                if t is not None and t.escalated:
                    return Refusal(
                        "round_limit",
                        f"this thread went past {self.cfg.rules.max_rounds} rounds and waits for the person's answer",
                        t.help_id,
                    )

        handler = getattr(self, "_check_" + mtype, None)
        return handler(msg) if handler else None

    def _check_object(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        if msg["re"] is None:
            return Refusal("cite", "an objection must reply (re) to the message it objects to")
        rule = msg["data"].get("rule")
        if not (isinstance(rule, str) and rule.strip()) and not has_evidence(msg["data"]):
            return Refusal("cite", "an objection must cite a rule (data.rule) or data (data.evidence)", msg["re"])
        return None

    def _check_evidence(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        if msg["re"] is None:
            return Refusal("cite", "evidence must reply (re) to the claim it supports")
        if not has_evidence(msg["data"]):
            return Refusal("cite", "evidence needs data.evidence", msg["re"])
        return None

    def _check_answer(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        if msg["re"] is None or self.state.types.get(msg["re"]) != "help":
            return Refusal("cite", "an answer must reply (re) to a help message", msg["re"])
        return None

    def _check_propose(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        s = self.state
        if s.approved is not None:
            return Refusal("locked", f"schedule version {s.approved} is approved; it no longer changes", msg["re"])
        slot = msg["data"]["slot"]
        holder = s.leases.get(slot)
        if holder is not None and holder != msg["from"]:
            claim_id = s.claims[holder]["id"]
            t = s.threads.get(self.root_of(claim_id))
            if t is not None and t.escalated:
                return Refusal(
                    "round_limit", f"the clash over slot {slot} waits for the person's answer", t.help_id
                )
            return Refusal("lease", f"slot {slot} is held by {holder}", claim_id)
        return None

    def _check_agree(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        v = msg["data"]["version"]
        if v != self.state.version:
            return Refusal("stale_version", f"the schedule is at version {self.state.version}, not {v}", msg["re"])
        return None

    def _check_approved(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        s = self.state
        v = msg["data"]["version"]
        if s.approved is not None:
            return Refusal("locked", f"version {s.approved} is already approved", msg["re"])
        if s.approve_requested is None or v != s.approve_requested or v != s.version:
            return Refusal(
                "stale_version",
                f"approval was requested for version {s.approve_requested}; the schedule is at {s.version}",
                msg["re"],
            )
        return None

    def _owner(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        target = msg["data"].get("machine")
        if target is not None and target != msg["from"]:
            return Refusal("owner_only", f"only {target}'s own agent may send {msg['type']} for it", msg["re"])
        return None

    def _check_going_down(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        r = self._owner(msg)
        if r:
            return r
        s = self.state
        m = msg["from"]
        if s.approved is None:
            return Refusal("not_approved", "the schedule is not approved yet", msg["re"])
        if m not in s.claims:
            return Refusal("not_approved", "you hold no slot in the approved schedule", msg["re"])
        if s.phase[m] != PENDING:
            return Refusal("bad_phase", f"{m} is {s.phase[m]}, not pending", msg["re"])
        my_slot = s.claims[m]["slot"]
        waiting = [o for slot, o in sorted(s.leases.items()) if slot < my_slot and not self.is_done(o)]
        if waiting:
            return Refusal(
                "checker_first",
                f"slot {my_slot} opens after {', '.join(waiting)} pass{'es' if len(waiting) == 1 else ''} its check",
                msg["re"],
            )
        if self.cfg.rules.one_machine_down:
            clash = [o for o in self.cfg.related(m) if s.phase[o] == DOWN]
            if clash:
                return Refusal(
                    "one_machine_down", f"{', '.join(clash)} is down and depends on or is needed by {m}", msg["re"]
                )
        return None

    def _check_back(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        r = self._owner(msg)
        if r:
            return r
        p = self.state.phase[msg["from"]]
        if p != DOWN:
            return Refusal("bad_phase", f"{msg['from']} is {p}, not down", msg["re"])
        return None

    def _check_rollback(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        r = self._owner(msg)
        if r:
            return r
        m = msg["from"]
        p = self.state.phase[m]
        if p == PENDING:
            return Refusal("bad_phase", f"{m} has not changed anything to roll back", msg["re"])
        # A rollback after a passed check (a neighbour found the breakage later) takes the machine
        # down again, so it obeys the same rule as going_down.
        if p != DOWN and self.cfg.rules.one_machine_down:
            clash = [o for o in self.cfg.related(m) if self.state.phase[o] == DOWN]
            if clash:
                return Refusal(
                    "one_machine_down", f"{', '.join(clash)} is down and depends on or is needed by {m}", msg["re"]
                )
        return None

    def _check_check_result(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        target = msg["data"]["machine"]
        checker = self.cfg.machine(target).checked_by
        if msg["from"] != checker:
            return Refusal("not_checker", f"{target} is checked by {checker}", msg["re"])
        if self.state.phase[target] != AWAITING_CHECK:
            return Refusal("no_check_pending", f"{target} is {self.state.phase[target]}, not awaiting a check", msg["re"])
        if self.cfg.rules.checker_must_pass and not has_evidence(msg["data"]):
            return Refusal("no_evidence", "a check result must carry data.evidence", msg["re"])
        return None

    # ------------------------------------------------------------------- apply

    def apply(self, msg: Dict[str, Any]) -> None:
        """Update the state with a logged message (it has id and ts)."""
        s = self.state
        mid, mtype, sender, data = msg["id"], msg["type"], msg["from"], msg["data"]
        if mid <= s.last_id:
            raise ValueError(f"message {mid} applied out of order")
        s.last_id = mid
        s.last_ts = max(s.last_ts, msg["ts"])
        s.types[mid] = mtype
        root = self.root_of(msg["re"]) if msg["re"] is not None else mid
        s.roots[mid] = root

        # The budget counts every attempt: accepted messages and refused ones, except refusals for
        # the budget itself or after stop, so a stubborn agent cannot loop for free.
        if sender in self.names:
            s.sent[sender] += 1
        elif mtype == "refused" and data.get("rule") not in ("budget", "stopped"):
            for x in msg["to"]:
                if x in s.sent:
                    s.sent[x] += 1

        t = s.threads.get(root)
        if t is None:
            t = s.threads[root] = Thread(root)
        if sender in self.names:
            t.parties.add(sender)
        if mtype == "refused":
            t.parties.update(x for x in msg["to"] if x in self.names)
        counts = mtype == "object" or (mtype == "refused" and data.get("rule") not in _NOT_A_ROUND)
        if counts and not t.escalated:
            t.rounds += 1

        self._satisfy(msg)

        if mtype == "propose":
            old = s.claims.get(sender)
            if old is not None and s.leases.get(old["slot"]) == sender:
                del s.leases[old["slot"]]
            s.leases[data["slot"]] = sender
            s.claims[sender] = {
                "slot": data["slot"],
                "start": data.get("start"),
                "minutes": data.get("minutes"),
                "id": mid,
            }
            s.version += 1
        elif mtype == "agree":
            s.agreed[sender] = data["version"]
        elif mtype == "approve_request":
            s.approve_requested = data["version"]
        elif mtype == "approved":
            s.approved = data["version"]
        elif mtype == "going_down":
            s.phase[sender] = DOWN
            s.down_reason[sender] = "going_down"
            self._expect(msg, "down", {sender}, ("back", "rollback"), self.cfg.rules.back_within_s, sender)
        elif mtype == "back":
            s.phase[sender] = AWAITING_CHECK
            s.down_reason[sender] = None
        elif mtype == "check_request":
            s.check_attempts[data["machine"]] += 1
        elif mtype == "check_result":
            target = data["machine"]
            if data["pass"]:
                s.phase[target] = DONE
            else:
                s.phase[target] = FAILED
                self._expect(msg, "failed", {target}, ("rollback",), self.cfg.rules.back_within_s, target)
        elif mtype == "rollback":
            s.phase[sender] = DOWN
            s.down_reason[sender] = "rollback"
            s.rollbacks[sender] += 1
            self._expect(msg, "rollback", {sender}, ("back",), self.cfg.rules.back_within_s, sender)
        elif mtype == "help":
            ht = s.threads.get(data["thread"])
            if ht is not None:
                ht.help_id = mid
            s.help_threads[mid] = data["thread"]
        elif mtype == "answer":
            ht = s.threads.get(s.help_threads.get(msg["re"], -1))
            if ht is not None and ht.help_id == msg["re"]:
                ht.help_id = None
                ht.rounds = 0
        elif mtype == "timeout":
            e = s.expectations.get((data["for"], data["kind"]))
            if e is not None:
                e.closed = True
        elif mtype == "stop":
            s.stopped = True
            for e in s.expectations.values():
                e.closed = True

        if msg.get("expects"):
            ex = msg["expects"]
            loose = sender == CHANNEL
            self._expect(msg, "expects", set(ex["from"]), tuple(ex["types"]), ex["within_s"], data.get("machine") if loose else None, loose)

    def _expect(
        self,
        msg: Dict[str, Any],
        kind: str,
        waiting: Set[str],
        types: Tuple[str, ...],
        within_s: int,
        machine: Optional[str],
        loose: bool = True,
    ) -> None:
        if self.state.stopped:
            return
        key = (msg["id"], kind)
        self.state.expectations[key] = Expectation(key, set(waiting), types, msg["ts"] + within_s, loose, machine)

    def _satisfy(self, msg: Dict[str, Any]) -> None:
        sender, mtype = msg["from"], msg["type"]
        for e in self.state.expectations.values():
            if e.closed or sender not in e.waiting or mtype not in e.types:
                continue
            if e.loose:
                if e.machine is not None and self._machine_of(msg) != e.machine:
                    continue
            elif msg["re"] != e.key[0]:
                continue
            e.waiting.discard(sender)
            if not e.waiting:
                e.closed = True

    # ------------------------------------------------------------------- react

    def refusal_message(self, msg: Dict[str, Any], refusal: Refusal) -> Dict[str, Any]:
        attempt = {"type": msg["type"], "re": msg["re"], "data": msg["data"], "body": msg["body"][:200]}
        return draft(
            "refused",
            [msg["from"]],
            body=f"Refused ({refusal.rule}): {refusal.reason}.",
            re=refusal.re,
            data={"rule": refusal.rule, "reason": refusal.reason, "attempt": attempt},
        )

    def react(self, msg: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Messages the channel posts in reply to a logged and applied message."""
        s = self.state
        out: List[Dict[str, Any]] = []
        mtype = msg["type"]
        if s.stopped:
            return out
        if mtype == "back":
            m = msg["from"]
            checker = self.cfg.machine(m).checked_by
            out.append(
                draft(
                    "check_request",
                    [checker],
                    body=f"{m} is back. Check it from outside and post check_result with evidence.",
                    re=msg["id"],
                    data={"machine": m, "attempt": s.check_attempts[m] + 1},
                    expects={"from": [checker], "types": ["check_result"], "within_s": self.cfg.rules.check_within_s},
                )
            )
        if mtype == "agree" and s.approved is None and s.approve_requested != s.version:
            if len(s.leases) == len(self.names) and all(s.agreed.get(m) == s.version for m in self.names):
                out.append(
                    draft(
                        "approve_request",
                        [PERSON],
                        body=f"All {len(self.names)} agents agreed on schedule version {s.version}.",
                        data={"version": s.version, "schedule": self.schedule()},
                        expects={"from": [PERSON], "types": ["approved"], "within_s": self.cfg.rules.approve_within_s},
                    )
                )
        root = s.roots[msg["id"]]
        t = s.threads.get(root)
        if t is not None and not t.escalated and t.rounds > self.cfg.rules.max_rounds:
            parties = sorted(t.parties)
            out.append(
                draft(
                    "help",
                    [PERSON] + parties,
                    body=f"A thread between {', '.join(parties) or 'agents'} is still open after {t.rounds} rounds.",
                    re=root,
                    data={"thread": root, "rounds": t.rounds, "parties": parties},
                )
            )
        return out

    def due(self, now: float) -> List[Dict[str, Any]]:
        """Timeouts for expectations whose deadline has passed."""
        if self.state.stopped:
            return []
        out = []
        for e in sorted(self.state.expectations.values(), key=lambda x: (x.deadline, x.key)):
            if e.closed or e.deadline > now:
                continue
            missing = sorted(e.waiting)
            out.append(
                draft(
                    "timeout",
                    [ALL],
                    body=f"No {' or '.join(e.types)} from {', '.join(missing)} in time.",
                    re=e.key[0],
                    data={"for": e.key[0], "kind": e.key[1], "missing": missing, "types": list(e.types)},
                )
            )
        return out

    # ------------------------------------------------------------------- views

    def summary(self) -> Dict[str, Any]:
        s = self.state
        return {
            "version": s.version,
            "schedule": self.schedule(),
            "agreed": dict(s.agreed),
            "approve_requested": s.approve_requested,
            "approved": s.approved,
            "open_slot": self.open_slot(),
            "phases": dict(s.phase),
            "down": self.down(),
            "check_attempts": dict(s.check_attempts),
            "rollbacks": dict(s.rollbacks),
            "sent": dict(s.sent),
            "budget": self.cfg.rules.message_budget,
            "help_open": sorted(t.help_id for t in s.threads.values() if t.help_id is not None),
            "expecting": [
                {"for": e.key[0], "kind": e.key[1], "from": sorted(e.waiting), "types": list(e.types), "deadline": e.deadline}
                for e in s.expectations.values()
                if not e.closed
            ],
            "stopped": s.stopped,
            "last_id": s.last_id,
        }


def draft(
    mtype: str,
    to: List[str],
    body: str = "",
    re: Optional[int] = None,
    data: Optional[Dict[str, Any]] = None,
    expects: Optional[Dict[str, Any]] = None,
    sender: str = CHANNEL,
) -> Dict[str, Any]:
    return {
        "from": sender,
        "to": sorted(set(to)),
        "type": mtype,
        "re": re,
        "body": body,
        "data": data or {},
        "why": "",
        "expects": expects,
        "reasoning": "",
    }


def may_act(referee: Referee, machine: str, action: str, target: Optional[str] = None) -> Tuple[bool, str]:
    """Whether `machine`'s agent may run `action` now. Agents call this before acting."""
    s = referee.state
    if s.stopped:
        return False, "the run was stopped"
    if action in ("post", "facts", "list_updates", "wait"):
        return True, ""
    if action == "apply_updates":
        if s.phase.get(machine) == DOWN and s.down_reason.get(machine) == "going_down":
            return True, ""
        return False, "apply_updates is allowed only in your own approved slot, after going_down"
    if action == "reboot":
        if s.phase.get(machine) == DOWN:
            return True, ""
        return False, "reboot is allowed only while your machine is down in its own slot"
    if action == "rollback":
        if s.phase.get(machine) == DOWN and s.down_reason.get(machine) == "rollback":
            return True, ""
        return False, "post rollback on the channel before rolling back"
    if action == "check":
        if target is None or target not in referee.names:
            return False, "check needs a target machine"
        if referee.cfg.machine(target).checked_by != machine:
            return False, f"you do not check {target}"
        return True, ""
    return False, f"unknown action {action}"
