"""The channel's rules: the referee.

State is derived only from logged messages, in order (`Referee.apply`). Checking a new message
(`Referee.check`) and deriving the channel's own messages (`Referee.react`, `Referee.due`) never change
state; the caller logs what they return and applies it. Replaying a run's log through `apply` therefore
rebuilds the same state.
"""

from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Set, Tuple

from .config import Config
from .protocol import AGENT_TYPES, ALL, CHANNEL, PERSON, PERSON_TYPES, InvalidMessage, has_evidence

PENDING, DOWN, AWAITING_CHECK, FAILED, DONE = "pending", "down", "awaiting_check", "failed", "done"

# A machine's own lifecycle. These are never refused for the budget or the round limit: a machine that
# is down must always be able to come back, roll back, and be checked.
LIFECYCLE = ("going_down", "back", "rollback", "check_result")
# Negotiation messages a party of an escalated thread may not send until the person answers.
NEGOTIATION = ("propose", "object", "evidence")
# Refusals for these rules are not part of a disagreement, so they do not count as rounds.
START_GRACE_S = 60.0  # going_down up to a minute before the agreed start is on time


def _hhmm(t: float) -> str:
    return time.strftime("%H:%M", time.gmtime(t))


def resolve_start(hhmm: str, approved_ts: float) -> float:
    """An agreed start "HH:MM" (UTC) as a time: the one nearest to the approval, within 12 hours either way.

    "23:55" approved at 00:05 is ten minutes ago; "00:30" approved at 23:00 is tonight.
    """
    h, m = (int(x) for x in hhmm.split(":"))
    t = approved_ts - approved_ts % 86400 + h * 3600 + m * 60
    return min((t - 86400, t, t + 86400), key=lambda c: abs(c - approved_ts))


_NOT_A_ROUND = {"budget", "stopped", "round_limit", "sender", "help_open", "too_early"}

# Rules whose outcome other agents' messages can change, so a refusal can come from a race between agents
# that acted on the same snapshot. A rule that reads only the sender's own state (bad_phase, help_open,
# not_approved) or the message's form (cite, no_evidence, ...) never can.
RACE_RULES = {"lease", "stale_version", "locked", "one_machine_down", "round_limit", "checker_first"}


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
        self.approved_ts: Optional[float] = None
        self.phase: Dict[str, str] = {m: PENDING for m in names}
        self.down_reason: Dict[str, Optional[str]] = {m: None for m in names}
        self.check_attempts: Dict[str, int] = {m: 0 for m in names}
        self.failed_checks: Dict[str, int] = {m: 0 for m in names}
        self.rollbacks: Dict[str, int] = {m: 0 for m in names}
        self.sent: Dict[str, int] = {m: 0 for m in names}
        self.extra_budget: Dict[str, int] = {m: 0 for m in names}
        self.roots: Dict[int, int] = {}
        self.types: Dict[int, str] = {}
        self.threads: Dict[int, Thread] = {}
        # help id -> what it is about: {"reason": rounds|budget|failed_checks|agent, "thread"|"agent"|"machine"}
        self.helps: Dict[int, Dict[str, Any]] = {}
        self.open_helps: Dict[Tuple[str, str], int] = {}  # (reason, subject) -> help id, until answered
        self.last_refusal: Dict[Tuple[str, str], int] = {}  # (agent, rule) -> id of the last refusal
        # (agent, version) of stale_version refusals: the first is a race and not a round; a repeat is a loop.
        self.stale_seen: List[List[Any]] = []
        self.expectations: Dict[Tuple[int, str], Expectation] = {}
        self.stopped = False
        self.last_id = 0
        self.last_ts = 0.0


class Referee:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.names = cfg.names
        self.state = State(cfg)
        self._now: Optional[float] = None

    # ----------------------------------------------------------------- helpers

    def knows(self, msg_id: int) -> bool:
        return msg_id in self.state.types

    def root_of(self, msg_id: int) -> int:
        return self.state.roots.get(msg_id, msg_id)

    def budget_of(self, agent: str) -> int:
        return self.cfg.rules.message_budget + self.state.extra_budget.get(agent, 0)

    def is_done(self, machine: str) -> bool:
        phase = self.state.phase[machine]
        if self.cfg.rules.checker_must_pass:
            return phase == DONE
        return phase in (AWAITING_CHECK, DONE)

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

    def escalated_for(self, agent: str) -> Optional[Thread]:
        for t in self.state.threads.values():
            if t.escalated and agent in t.parties:
                return t
        return None

    @staticmethod
    def _machine_of(msg: Dict[str, Any]) -> str:
        if msg["type"] == "check_result":
            return msg["data"].get("machine")
        return msg["data"].get("machine") or msg["from"]

    # ------------------------------------------------------------------- check

    def start_at(self, machine: str) -> Optional[float]:
        """The agreed start ("HH:MM" UTC) of a machine's slot as a time (see resolve_start)."""
        s = self.state
        c = s.claims.get(machine) or {}
        if not c.get("start") or s.approved_ts is None:
            return None
        return resolve_start(c["start"], s.approved_ts)

    def check(self, msg: Dict[str, Any], now: Optional[float] = None) -> Optional[Refusal]:
        """Return a Refusal if `msg` (normalized, not yet logged) breaks a rule.

        `now` is the time the message arrives; without it, rules about agreed start times are not checked.
        Raises InvalidMessage if it names an unknown message in `re` or an unknown machine.
        """
        self._now = now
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
            if mtype == "help":
                return self._check_agent_help(msg)
            if mtype not in LIFECYCLE:
                if s.sent[sender] >= self.budget_of(sender):
                    return Refusal("budget", f"you have used your budget of {self.budget_of(sender)} messages", re_id)
                if re_id is not None:
                    t = s.threads.get(self.root_of(re_id))
                    if t is not None and t.escalated:
                        return Refusal(
                            "round_limit",
                            f"this thread went past {self.cfg.rules.max_rounds} rounds and waits for the person's answer",
                            t.help_id,
                        )
                if mtype in NEGOTIATION:
                    t = self.escalated_for(sender)
                    if t is not None:
                        return Refusal(
                            "round_limit", "your disagreement waits for the person's answer; do not reopen it elsewhere", t.help_id
                        )

        handler = getattr(self, "_check_" + mtype, None)
        return handler(msg) if handler else None

    def _check_agent_help(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        if PERSON not in msg["to"]:
            return Refusal("cite", "a help message must be addressed to person")
        if ("agent", msg["from"]) in self.state.open_helps:
            return Refusal("help_open", "your earlier help message is still waiting for the person", self.state.open_helps[("agent", msg["from"])])
        return None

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
        if msg["re"] not in self.state.open_helps.values():
            return Refusal("cite", f"help {msg['re']} is already answered", msg["re"])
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
                return Refusal("round_limit", f"the clash over slot {slot} waits for the person's answer", t.help_id)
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

    def _one_down(self, machine: str, re_id: Optional[int]) -> Optional[Refusal]:
        if not self.cfg.rules.one_machine_down:
            return None
        clash = [o for o in self.cfg.related(machine) if self.state.phase[o] == DOWN]
        if clash:
            return Refusal("one_machine_down", f"{', '.join(clash)} is down and depends on or is needed by {machine}", re_id)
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
        start = self.start_at(m)
        now = getattr(self, "_now", None)
        if start is not None and now is not None and now < start - START_GRACE_S:
            return Refusal(
                "too_early",
                f"slot {my_slot} starts at {s.claims[m]['start']} UTC as agreed; it is {_hhmm(now)} UTC",
                msg["re"],
            )
        return self._one_down(m, msg["re"])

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
        if p != DOWN:
            return self._one_down(m, msg["re"])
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

        # The budget counts every attempt: accepted messages and refused ones (refusals for the budget
        # itself or after stop are never logged), so a stubborn agent cannot loop for free.
        if sender in self.names:
            s.sent[sender] += 1
        elif mtype == "refused":
            for x in msg["to"]:
                if x in s.sent:
                    s.sent[x] += 1
                    s.last_refusal[(x, data.get("rule"))] = mid

        t = s.threads.get(root)
        if t is None:
            t = s.threads[root] = Thread(root)
        if sender in self.names:
            t.parties.add(sender)
        if mtype == "refused":
            t.parties.update(x for x in msg["to"] if x in self.names)
        counts = mtype == "object" or (mtype == "refused" and data.get("rule") not in _NOT_A_ROUND)
        if mtype == "refused" and data.get("rule") == "stale_version":
            attempt = data.get("attempt") or {}
            key = [msg["to"][0] if msg["to"] else "", (attempt.get("data") or {}).get("version")]
            counts = key in s.stale_seen
            if not counts:
                s.stale_seen.append(key)
        if counts and not t.escalated:
            t.rounds += 1

        self._satisfy(msg)

        if mtype == "propose":
            old = s.claims.get(sender)
            if old is not None and s.leases.get(old["slot"]) == sender:
                del s.leases[old["slot"]]
            s.leases[data["slot"]] = sender
            s.claims[sender] = {"slot": data["slot"], "start": data.get("start"), "minutes": data.get("minutes"), "id": mid}
            s.version += 1
            # An approval request for an older version can no longer be answered.
            self._close(lambda e: "approved" in e.types)
        elif mtype == "agree":
            s.agreed[sender] = data["version"]
        elif mtype == "approve_request":
            s.approve_requested = data["version"]
        elif mtype == "approved":
            s.approved = data["version"]
            s.approved_ts = msg["ts"]
            self._expect_open_slot(msg)
        elif mtype == "going_down":
            s.phase[sender] = DOWN
            s.down_reason[sender] = "going_down"
            self._expect(msg, "down", {sender}, ("back", "rollback"), self.cfg.rules.back_within_s, sender)
        elif mtype == "back":
            s.phase[sender] = AWAITING_CHECK
            s.down_reason[sender] = None
            self._close(lambda e: e.machine == sender and "check_result" in e.types)
        elif mtype == "check_request":
            s.check_attempts[data["machine"]] += 1
        elif mtype == "check_result":
            target = data["machine"]
            if data["pass"]:
                s.phase[target] = DONE
                self._expect_open_slot(msg)
            else:
                s.phase[target] = FAILED
                s.failed_checks[target] += 1
                self._expect(msg, "failed", {target}, ("rollback",), self.cfg.rules.back_within_s, target)
        elif mtype == "rollback":
            s.phase[sender] = DOWN
            s.down_reason[sender] = "rollback"
            s.rollbacks[sender] += 1
            # A check of the old change is moot; the next `back` asks for a new one.
            self._close(lambda e: e.machine == sender and "check_result" in e.types)
            self._close(lambda e: e.key[1] == "slot")
            self._expect(msg, "rollback", {sender}, ("back",), self.cfg.rules.back_within_s, sender)
        elif mtype == "help":
            info = self._help_subject(msg, root)
            s.helps[mid] = info
            s.open_helps[(info["reason"], info["subject"])] = mid
            if info["reason"] in ("rounds", "agent"):
                ht = s.threads.get(info["thread"])
                if ht is not None and ht.help_id is None:
                    ht.help_id = mid
        elif mtype == "answer":
            info = s.helps.get(msg["re"])
            if info is not None and s.open_helps.get((info["reason"], info["subject"])) == msg["re"]:
                del s.open_helps[(info["reason"], info["subject"])]
                ht = s.threads.get(info.get("thread", -1))
                if ht is not None and ht.help_id == msg["re"]:
                    ht.help_id = None
                    ht.rounds = 0
                if info["reason"] == "budget":
                    s.extra_budget[info["subject"]] += self.cfg.rules.message_budget
                if info["reason"] == "failed_checks":
                    s.failed_checks[info["subject"]] = 0
        elif mtype == "timeout":
            e = s.expectations.get((data["for"], data["kind"]))
            if e is not None:
                e.closed = True
        elif mtype == "stop":
            s.stopped = True
            self._close(lambda e: True)

        if msg.get("expects"):
            ex = msg["expects"]
            loose = sender == CHANNEL
            machine = data.get("machine") if loose else None
            self._expect(msg, "expects", set(ex["from"]), tuple(ex["types"]), ex["within_s"], machine, loose)

    def _help_subject(self, msg: Dict[str, Any], root: int) -> Dict[str, Any]:
        data = msg["data"]
        if msg["from"] in self.names:
            return {"reason": "agent", "subject": msg["from"], "thread": root}
        reason = data.get("reason", "rounds")
        if reason == "budget":
            return {"reason": "budget", "subject": data["agent"]}
        if reason == "failed_checks":
            return {"reason": "failed_checks", "subject": data["machine"]}
        return {"reason": "rounds", "subject": str(data["thread"]), "thread": data["thread"]}

    def _expect_open_slot(self, msg: Dict[str, Any]) -> None:
        """When a slot opens, its holder is expected to start (going_down) in time."""
        slot = self.open_slot()
        if slot is None:
            return
        holder = self.state.leases[slot]
        if self.state.phase[holder] == PENDING:
            self._close(lambda e: e.key[1] == "slot")
            # A slot with an agreed start is expected to begin by its start, not by when it opened.
            start = self.start_at(holder)
            later = max(0.0, start - msg["ts"]) if start is not None else 0.0
            self._expect(msg, "slot", {holder}, ("going_down",), int(self.cfg.rules.slot_within_s + later), holder)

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

    def _close(self, pred: Any) -> None:
        for e in self.state.expectations.values():
            if not e.closed and pred(e):
                e.closed = True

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
        re_id = refusal.re
        if re_id is None:
            # Repeated refusals of the same kind form one thread, so a loop reaches the round limit.
            re_id = self.state.last_refusal.get((msg["from"], refusal.rule))
        return draft(
            "refused",
            [msg["from"]],
            body=f"Refused ({refusal.rule}): {refusal.reason}.",
            re=re_id,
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
        if t is not None and not t.escalated and t.rounds > self.cfg.rules.max_rounds and mtype != "help":
            parties = sorted(t.parties)
            out.append(
                draft(
                    "help",
                    [PERSON] + parties,
                    body=f"A thread between {', '.join(parties) or 'agents'} is still open after {t.rounds} rounds.",
                    re=root,
                    data={"reason": "rounds", "thread": root, "rounds": t.rounds, "parties": parties},
                )
            )
        # An agent that has used its budget can only make its own lifecycle moves: ask the person.
        for x in [msg["from"]] + list(msg["to"]):
            if x in self.names and s.sent[x] >= self.budget_of(x) and ("budget", x) not in s.open_helps:
                if not any(d["type"] == "help" and d["data"].get("agent") == x for d in out):
                    out.append(
                        draft(
                            "help",
                            [PERSON, x],
                            body=f"{x} has used its budget of {self.budget_of(x)} messages. An answer gives it {self.cfg.rules.message_budget} more.",
                            data={"reason": "budget", "agent": x, "sent": s.sent[x]},
                        )
                    )
        if mtype == "check_result" and not msg["data"].get("pass"):
            m = msg["data"]["machine"]
            if s.failed_checks[m] >= self.cfg.rules.max_rounds and ("failed_checks", m) not in s.open_helps:
                out.append(
                    draft(
                        "help",
                        [PERSON, m, self.cfg.machine(m).checked_by],
                        body=f"{m} failed its check {s.failed_checks[m]} times.",
                        re=msg["id"],
                        data={"reason": "failed_checks", "machine": m, "fails": s.failed_checks[m]},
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
            "down_reason": dict(s.down_reason),
            "down": self.down(),
            "check_attempts": dict(s.check_attempts),
            "failed_checks": dict(s.failed_checks),
            "rollbacks": dict(s.rollbacks),
            # Done, but on the old packages: rolled back and the re-check passed. Its updates stay pending.
            "rolled_back": sorted(m for m in self.names if s.phase[m] == DONE and s.rollbacks[m] > 0),
            "sent": dict(s.sent),
            "budget": self.cfg.rules.message_budget,
            "budgets": {m: self.budget_of(m) for m in self.names},
            "help_open": sorted(s.open_helps.values()),
            "expecting": [
                {"for": e.key[0], "kind": e.key[1], "from": sorted(e.waiting), "types": list(e.types), "deadline": e.deadline}
                for e in s.expectations.values()
                if not e.closed
            ],
            "stopped": s.stopped,
            "last_id": s.last_id,
            "approved_at": s.approved_ts,
            "starts_at": {m: t for m in self.names if (t := self.start_at(m)) is not None},
        }


def snapshot(referee: Referee) -> Dict[str, Any]:
    """Every field of the referee's state, as plain data, to compare a live state with a replayed one."""
    s = referee.state
    out: Dict[str, Any] = {}
    for k, v in vars(s).items():
        if k == "threads":
            v = {r: {"rounds": t.rounds, "parties": sorted(t.parties), "help_id": t.help_id} for r, t in v.items()}
        elif k == "expectations":
            v = {
                f"{key[0]}:{key[1]}": {"waiting": sorted(e.waiting), "types": list(e.types), "deadline": e.deadline,
                                       "loose": e.loose, "machine": e.machine, "closed": e.closed}
                for key, e in v.items()
            }
        elif k in ("open_helps", "last_refusal"):
            v = {f"{a}|{b}": x for (a, b), x in v.items()}
        out[k] = v
    return copy.deepcopy(out)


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


def may_act_summary(
    summary: Dict[str, Any], cfg: Config, machine: str, action: str, target: Optional[str] = None
) -> Tuple[bool, str]:
    """Whether `machine`'s agent may run `action` now, judged from the hub's state summary."""
    if summary.get("stopped"):
        return False, "the run was stopped"
    phase = summary["phases"].get(machine)
    reason = summary.get("down_reason", {}).get(machine)
    if action in ("post", "facts", "list_updates", "wait"):
        return True, ""
    if action == "apply_updates":
        if phase == DOWN and reason == "going_down":
            return True, ""
        return False, "apply_updates is allowed only in your own approved slot, after going_down"
    if action == "reboot":
        if phase == DOWN:
            return True, ""
        return False, "reboot is allowed only while your machine is down in its own slot"
    if action == "rollback":
        if phase == DOWN and reason == "rollback":
            return True, ""
        return False, "post rollback on the channel before rolling back"
    if action == "check":
        if target is None or target not in cfg.names:
            return False, "check needs args.target, a machine"
        if cfg.machine(target).checked_by != machine:
            return False, f"you do not check {target}"
        return True, ""
    return False, f"unknown action {action}"


def may_act(referee: Referee, machine: str, action: str, target: Optional[str] = None) -> Tuple[bool, str]:
    return may_act_summary(referee.summary(), referee.cfg, machine, action, target)
