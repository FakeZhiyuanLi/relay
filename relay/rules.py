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

from .config import Config, Job
from .protocol import AGENT_TYPES, ALL, CHANNEL, PERSON, PERSON_TYPES, InvalidMessage, has_evidence
from .services import (SERVICE_HELPS, SERVICE_RACE_RULES, SERVICE_RULES, SERVICE_TIMEOUTS, SERVICE_TYPES,
                       ServiceRules, init_service_state)

PENDING, DOWN, AWAITING_CHECK, FAILED, DONE = "pending", "down", "awaiting_check", "failed", "done"
# The person released the machine's slot: the day goes on without it. It may still come back and be checked.
SKIPPED = "skipped"

# A machine's own lifecycle. These are never refused for the budget or the round limit: a machine that
# is down must always be able to come back, roll back, and be checked.
# Never refused for the budget or the round limit: a machine (or a service) must always be able to come back.
LIFECYCLE = ("going_down", "back", "rollback", "check_result", "move_back", "service_moved")
# Negotiation messages a party of an escalated thread may not send until the person answers.
NEGOTIATION = ("propose", "object", "evidence", "note")
START_GRACE_S = 60.0  # going_down up to a minute before the agreed start is on time
MAX_HOLD_MINUTES = 720  # a slot length used for job windows is capped, so a hold always ends
JOB_MARGIN_S = 300  # a slot must end this long before a job window (slots run over), and start this long after
# A hub that was not running for less than this (a quick restart) posts no `resumed` and moves no deadline.
RESUME_MIN_GAP_S = 60
# Survey data keys the agent runtime fills from its machine's latest list_updates (its code, not its model; the
# model's differing values go to data.reported). The channel keeps them per machine as State.survey_facts.
# system_pending (macOS only): the softwareupdate labels among `updates`, the person's console step (the rest is
# brew, which that step never installs); None when the listing failed.
SURVEY_FACT_KEYS = ("updates", "reboot_required", "restart_expected", "manager", "guests", "guests_unknown",
                    "list_error", "priv_error", "priv", "dry_run", "system_pending")
# relay-priv transaction states that still own the machine (relay-priv UNRESOLVED): an apply record that left one
# opened a change, so a second apply in the same slot is refused.
OPEN_STATES = ("applying", "applied", "rolling_back", "rollback_failed")


# Managers whose changes go through relay-priv, which refuses the reboot while containers or VMs run.
GUEST_MANAGERS = ("apt", "dnf")
ALLOW_FILE = "/var/lib/relay-priv/allow-reboot"


# T1, the guests texts (one wording for the brief, relay status, the console and the agent): only the person's
# allowance lifts a guests block (K1), so no text offers "stop them" as a way round it. In a real run, stopping
# the guests only means relay-priv's allow-reboot file is not needed; a dry run stops nothing and creates no file.
def dry_allow_text(version: Any = "N", machines: Any = "M", help_id: Any = "HELP_ID") -> str:
    """R-dry-allow: what a dry run tells the person about a reboot that guests block, at any moment."""
    return (f"dry run: allow it with relay approve {version} --allow-reboot {machines} (before approval) or "
            f"relay answer {help_id} --allow-reboot (after approval). Do not stop any guest and do not create the "
            "allow-reboot file in a dry run.")


def guest_names(guests: Any) -> str:
    """How every guests text names a machine's guests: a string as given, else up to three of the list and how many
    more (console.py's guestNames() does the same)."""
    if isinstance(guests, str):
        return guests
    g = [str(x) for x in guests] if isinstance(guests, (list, tuple)) else []
    return _guest_names(g) if g else "guests unknown"


# relay-priv deletes the allow-reboot file only in a reboot that finds guests running (tools/relay-priv cmd_reboot):
# a file that no such reboot used (no reboot needed, the slot skipped, the guests stopped after all) stays and lets
# the next reboot run with guests. Every real text that names the touch also names its removal.
REMOVE_ALLOW_FILE = f"sudo rm -f {ALLOW_FILE}"


def allow_file_text(where: Any = "M") -> str:
    """The T1 sentences of a real run: stopping the guests only spares relay-priv's root file, and a file that no
    reboot with guests running used up is removed after the day."""
    return (f"Either stop the guests before its slot (then no file is needed), or keep them running and, as root on "
            f"{where}, run touch {ALLOW_FILE} before its slot. Remove it after the day if it was not used: "
            f"{REMOVE_ALLOW_FILE}.")


def _allow_how(machine: Any, version: Any, approved: bool, help_id: Any) -> str:
    """How the person allows the reboot: before approval with approve, after it (approve is refused then) with the
    answer to the agent's help."""
    if approved:
        return f"Allow it with: relay answer {help_id} --allow-reboot (approve is no longer possible)."
    return f"Allow it at approval: relay approve {version} --allow-reboot {machine}."


def real_allow_text(machine: Any = "M", guests: Any = "G", version: Any = "N", approved: bool = False,
                    help_id: Any = "HELP_ID") -> str:
    """A real run's text for a reboot that guests block on `machine`: before approval the person allows it with
    approve, after it (approve is refused then) with the answer to the agent's help. `guests`: the guest names (a
    list, or one string)."""
    how = _allow_how(machine, version, approved, help_id)
    return f"Reboot blocked by running guests on {machine} ({guest_names(guests)}). {how} {allow_file_text(machine)}"


def stopped_allow_text(machine: Any = "M", guests: Any = "G", version: Any = "N", approved: bool = False,
                       help_id: Any = "HELP_ID") -> str:
    """A real run's text when relay-priv's list made after the person's answer shows no guest running, but guests the
    survey saw still block (K1: only the allowance lifts a survey block). `guests` are the survey's: they are named as
    seen at the survey, never as running, and no file is offered (relay-priv needs none while none run)."""
    how = _allow_how(machine, version, approved, help_id)
    return (f"Reboot blocked by guests on {machine} seen at the survey ({guest_names(guests)}); the latest list shows "
            f"none running, so no allow-reboot file is needed. {how}")


def guests_text(machine: Any = "M", guests: Any = "G", version: Any = "N", dry: bool = False, approved: bool = False,
                help_id: Any = "HELP_ID", stopped: bool = False) -> str:
    """T1, the one source of the guests texts: what the person is told about a guests-blocked reboot on `machine`, by
    mode (dry), moment (approved) and, for real, whether a list made after the person's answer shows the guests
    stopped (stopped: `guests` are then the survey's). The approval brief, relay status, the console (its JS copies
    these texts, see tests) and the agent's gate refusal and help all say exactly this."""
    if dry:
        return (f"Reboot blocked by running guests on {machine} ({guest_names(guests)}); "
                + dry_allow_text(version, machine, help_id))
    if stopped:
        return stopped_allow_text(machine, guests, version, approved, help_id)
    return real_allow_text(machine, guests, version, approved, help_id)


def one_approval_text(version: Any = "N", machines: Any = "M") -> str:
    """Before approval, when guests block more than one machine (the brief and the console)."""
    names = machines if isinstance(machines, str) else ",".join(machines)
    return f"One approval allows them all: relay approve {version} --allow-reboot {names}."


DRY_ALLOW_TEXT = dry_allow_text()


def guests_block_reboot(facts: Dict[str, Any], allowed: bool) -> bool:
    """R-guests, the one rule for the agent gate (Agent._guests_block) and the approval brief: a machine's running
    guests block it only on apt/dnf, when the person has not allowed its reboot and a reboot is already required,
    it has updates to apply (count > 0) or its update count is unknown (the safe side: it may have some). A Linux
    machine with guests, a known 0 updates and no reboot required is not blocked: relay-priv applies nothing and
    asks for no reboot. `facts`: survey facts (updates) or a status (pending or count); the first count found
    decides, unless the facts say list_error (the listing failed: its count is not the machine's truth, so the
    count is unknown)."""
    if allowed or not facts.get("guests") or facts.get("manager") not in GUEST_MANAGERS:
        return False
    if facts.get("reboot_required") is True or facts.get("list_error"):
        return True
    for k in ("updates", "pending", "count"):
        n = facts.get(k)
        if isinstance(n, int) and not isinstance(n, bool):
            return n > 0
    return True  # no count: unknown blocks


def apply_opened_change(rec: Dict[str, Any]) -> bool:
    """Whether an apply_updates action record may have changed its machine: it succeeded (a dry run counts: it
    rehearses the change), it failed after changing something, relay-priv answered transaction_open, or it reports
    an unresolved transaction. relay-priv's txn is the transaction id (a str) on success and a summary (a dict
    with a state) on a failure; both are accepted. An apply that failed without changing anything may be retried."""
    if rec.get("ok"):
        return True
    res = rec.get("result") if isinstance(rec.get("result"), dict) else {}
    if res.get("ok") is True or res.get("changed") is True or res.get("error") == "transaction_open":
        return True
    txn = res.get("txn")
    states = [res.get("state")] + ([txn.get("state")] if isinstance(txn, dict) else [])
    return any(isinstance(x, str) and x in OPEN_STATES for x in states)

# Helps whose answer must carry a decision the channel acts on.
DECISION_HELPS = ("overdue", "timeout", "no_checker", "condition") + tuple(SERVICE_HELPS)


def help_decisions(reason: Any) -> Tuple[str, ...]:
    """The decisions the person can give to a help of this reason."""
    return ("confirmed", "skip") if reason == "condition" else SERVICE_HELPS.get(reason, ("wait", "skip"))


DECISIONS = ("wait", "skip", "down")
MAX_REASKS = 3  # overdue checks the channel asks for after a skip while down before it leaves it to the person


def _hhmm(t: float) -> str:
    return time.strftime("%H:%M", time.gmtime(t))


def _hhmmss(t: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(t))


def _system_pending(facts: Dict[str, Any]) -> Optional[int]:
    """A macOS survey's system_pending (its softwareupdate labels), or None: not macOS, or not known."""
    v = facts.get("system_pending")
    if facts.get("manager") != "macos" or not isinstance(v, int) or isinstance(v, bool) or v < 0:
        return None
    return v


def _minutes(seconds: int) -> str:
    """'7 min', or '1 h 05 min' from an hour."""
    mins = max(0, int(seconds)) // 60
    return f"{mins} min" if mins < 60 else f"{mins // 60} h {mins % 60:02d} min"


def _short(text: str, limit: int = 120) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _guest_names(guests: List[str], first: int = 3) -> str:
    """Up to `first` of a machine's guests, and how many more there are."""
    out = ", ".join(_short(g, 60) for g in guests[:first])
    return out + (f", +{len(guests) - first} more" if len(guests) > first else "")


# How the approval brief names minutes_source() in its lines.
_MINUTES_FROM = {"guard": "job guard", "patch_minutes": "patch_minutes", "agreed": "agreed",
                 "estimate": "owner's estimate"}
BRIEF_MAX = 4000  # the approve_request body; the full brief is always in its data


def resolve_start(hhmm: str, approved_ts: float) -> float:
    """An agreed start "HH:MM" (UTC) as a time: the one nearest to the approval, within 12 hours either way.

    "23:55" approved at 00:05 is ten minutes ago; "00:30" approved at 23:00 is tonight.
    """
    h, m = (int(x) for x in hhmm.split(":"))
    t = approved_ts - approved_ts % 86400 + h * 3600 + m * 60
    return min((t - 86400, t, t + 86400), key=lambda c: abs(c - approved_ts))


def job_windows(job: Job, around: float) -> List[Tuple[float, float]]:
    """The job's windows on the day before, the day of and the day after `around`."""
    h, m = (int(x) for x in job.at_utc.split(":"))
    day = around - around % 86400
    out = []
    for d in (-1, 0, 1):
        start = day + d * 86400 + h * 3600 + m * 60
        out.append((start, start + job.minutes * 60))
    return out


def _one_hold(cfg: Config, machine: str, dur: float, now: float) -> Optional[Tuple[str, float, float]]:
    best = None
    for job in cfg.jobs:
        if machine not in job.machines:
            continue
        for start, end in job_windows(job, now):
            end += JOB_MARGIN_S  # jobs run over too
            if start < now + dur and end > now and (best is None or end > best[2]):
                best = (job.name, start, end)
    return best


def job_hold(cfg: Config, machine: str, minutes: int, now: float) -> Optional[Tuple[str, float, float]]:
    """A job that `machine` must stay up for and that a slot of `minutes` (plus a margin) starting `now`
    would reach.

    Returns (job name, window start, until): `until` is the first time from which such a slot reaches no
    job window (after one window, the next may hold it too). None: no hold.
    """
    dur = min(max(1, minutes), MAX_HOLD_MINUTES) * 60 + JOB_MARGIN_S
    first = _one_hold(cfg, machine, dur, now)
    if first is None:
        return None
    until = first[2]
    for _ in range(20):
        nxt = _one_hold(cfg, machine, dur, until)
        if nxt is None:
            break
        until = nxt[2]
    else:
        # No slot this long fits between the windows: a job will be missed whatever happens, so hold only
        # through a window that is running now (with its margin) and report the miss.
        return _one_hold(cfg, machine, 1, now)
    return first[0], first[1], until


def slot_fits(cfg: Config, machine: str, minutes: int, now: float) -> bool:
    """Whether a slot of `minutes` (plus margins) fits between the job windows `machine` is needed for."""
    dur = min(max(1, minutes), MAX_HOLD_MINUTES) * 60 + JOB_MARGIN_S
    t = now
    for _ in range(21):
        nxt = _one_hold(cfg, machine, dur, t)
        if nxt is None:
            return True
        t = nxt[2]
    return False


# Refusals for these rules are never part of a disagreement, so they do not count as rounds.
_NOT_A_ROUND = {"budget", "stopped", "round_limit", "sender", "help_open", "too_early", "job_window", "slot_move",
                "fixed_slot", "stale_check", "needs_lost", "notes_first"} | SERVICE_RULES

# Rules whose outcome other agents' messages can change, so a refusal can come from a race between agents
# that acted on the same snapshot. A rule that reads only the sender's own state (bad_phase, help_open,
# not_approved) or the message's form (cite, no_evidence, ...) never can.
RACE_RULES = {"lease", "stale_version", "locked", "one_machine_down", "round_limit", "checker_first", "stale_check",
              "not_checker"} | SERVICE_RACE_RULES


@dataclass
class Refusal:
    rule: str
    reason: str
    re: Optional[int] = None
    data: Dict[str, Any] = field(default_factory=dict)


@dataclass
class Expectation:
    key: Tuple[int, str]
    waiting: Set[str]
    types: Tuple[str, ...]
    deadline: float
    loose: bool
    machine: Optional[str] = None
    closed: bool = False
    # When the deadline started counting: the message that set it, or a later message that moved it (a Help, the
    # person's answer). Informational: a `resumed` moves the deadline by the hub's outage and leaves the anchor.
    anchor: float = 0.0


@dataclass
class Thread:
    root: int
    rounds: int = 0
    parties: Set[str] = field(default_factory=set)
    help_id: Optional[int] = None
    negotiators: Set[str] = field(default_factory=set)  # agents that proposed or objected in this thread

    @property
    def escalated(self) -> bool:
        return self.help_id is not None


class State:
    def __init__(self, cfg: Config) -> None:
        names = cfg.names
        self.version = 0
        self.version_msg: Dict[int, int] = {}  # schedule version -> the propose that made it
        self.version_ts: Dict[int, float] = {}
        self.leases: Dict[int, str] = {}
        self.claims: Dict[str, Dict[str, Any]] = {}
        self.agreed: Dict[str, int] = {}
        self.approve_requested: Optional[int] = None
        self.approved: Optional[int] = None
        self.approved_ts: Optional[float] = None
        # A helper (patched = false) takes no slot: it is done from the start.
        self.phase: Dict[str, str] = {m: PENDING if cfg.machine(m).patched else DONE for m in names}
        self.down_reason: Dict[str, Optional[str]] = {m: None for m in names}
        self.check_attempts: Dict[str, int] = {m: 0 for m in names}
        self.failed_checks: Dict[str, int] = {m: 0 for m in names}
        self.rollbacks: Dict[str, int] = {m: 0 for m in names}
        self.sent: Dict[str, int] = {m: 0 for m in names}
        self.extra_budget: Dict[str, int] = {m: 0 for m in names}
        self.roots: Dict[int, int] = {}
        self.types: Dict[int, str] = {}
        self.threads: Dict[int, Thread] = {}
        # help id -> what it is about: {"reason": rounds|budget|failed_checks|agent|overdue|timeout|job_missed, ...}
        self.helps: Dict[int, Dict[str, Any]] = {}
        self.open_helps: Dict[Tuple[str, str], int] = {}  # (reason, subject) -> help id, until answered
        self.last_refusal: Dict[Tuple[str, str], int] = {}  # (agent, rule) -> id of the last refusal
        # (agent, version) of stale_version refusals: the first is a race and not a round; a repeat is a loop.
        self.stale_seen: List[List[Any]] = []
        # [thread, agent, rule] of other refusals: the first is a slip and not a round; a repeat is a loop.
        self.refusal_seen: List[List[Any]] = []
        self.expectations: Dict[Tuple[int, str], Expectation] = {}
        # check_request id -> {"machine", "checker", "kind": back|overdue|recheck, "open"}
        self.check_requests: Dict[int, Dict[str, Any]] = {}
        self.overdue: Dict[str, int] = {}  # machine -> the timeout that made it overdue (it has not come back)
        self.overdue_checks: Dict[str, Dict[str, Any]] = {}  # machine -> the latest check of it while overdue
        # skipped machine -> "lost" (down, and its checker found it unreachable) or "down" (down, and not known
        # to be lost); absent when it was up when skipped.
        self.skipped_down: Dict[str, str] = {}
        self.skip_id: Dict[str, int] = {}  # machine -> the person's answer that skipped it
        self.down_id: Dict[str, int] = {}  # machine -> the going_down or rollback that took it down last
        self.after_skip: List[str] = []  # machines that came back after the person skipped them (not patched in slot)
        self.moot_helps: Dict[int, str] = {}  # help id -> why it no longer applies
        self.timeouts: Dict[int, Dict[str, Any]] = {}  # timeout id -> {"kind", "machine", "for"}
        self.down_ts: Dict[str, float] = {}  # machine -> its latest going_down or rollback time
        self.done_ts: Dict[str, float] = {}  # machine -> the time its check passed
        self.down_spans: Dict[str, List[List[Optional[float]]]] = {m: [] for m in names}  # [start, end or None]
        self.estimates: Dict[str, int] = {}  # machine -> minutes its owner gave after approval (note)
        # machine -> its projected start at the approval, for machines in rules.pin_starts with no agreed start
        self.pinned_starts: Dict[str, float] = {}
        # machine -> the code-filled facts of its latest survey (SURVEY_FACT_KEYS that it carried)
        self.survey_facts: Dict[str, Dict[str, Any]] = {}
        # machines the person allowed to reboot with containers or VMs running: the approved data.allow_reboot,
        # plus `relay answer --allow-reboot` to a help from that machine
        self.allow_reboot: List[str] = []
        self.jobs_reported: List[str] = []  # "job|window start" already reported as missed
        # The newest approve_request's data.reboot_blocked (None before one carried it): `relay status` shows it.
        self.reboot_blocked: Optional[List[str]] = None
        self.resumed: List[float] = []  # hub times of the channel's `resumed` messages (the hub served the run again)
        # Options mode: the expectation of a note from every machine, opened by the run's first message (notes_first).
        self.notes_key: Optional[Tuple[int, str]] = None
        # When the last note closed that window: proposals open at this time (the note's ts + rules.notes_grace_s),
        # so that no propose decided before the closing note is taken. None while open, or if a timeout closed it.
        self.notes_open_at: Optional[float] = None
        init_service_state(self, cfg)
        self.stopped = False
        self.first_ts = 0.0
        self.last_id = 0
        self.last_ts = 0.0


class Referee(ServiceRules):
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

    def released(self, machine: str) -> bool:
        """The machine's slot no longer holds the later slots back: it is done, or the person skipped it."""
        return self.is_done(machine) or self.state.phase[machine] == SKIPPED

    def open_slot(self) -> Optional[int]:
        """The slot that may go down now, once the schedule is approved."""
        if self.state.approved is None:
            return None
        for slot, m in sorted(self.state.leases.items()):
            if not self.released(m):
                return slot
        return None

    def down(self) -> List[str]:
        return sorted(m for m, p in self.state.phase.items() if p == DOWN)

    def expected_minutes(self, machine: str) -> int:
        """Minutes a machine's slot is expected to take: the longest of the agreed minutes, its patch_minutes,
        the guard (job_guard_minutes, a floor: an agent's guess never shortens it) and its owner's later estimate."""
        s = self.state
        agreed = (s.claims.get(machine) or {}).get("minutes") or 0
        base = max(agreed, self.cfg.machine(machine).patch_minutes, self.cfg.rules.job_guard_minutes)
        return min(max(base, s.estimates.get(machine, 0)), MAX_HOLD_MINUTES)  # an estimate may only lengthen it

    def minutes_source(self, machine: str) -> str:
        """Which input sets expected_minutes: estimate, agreed (an agent's number), patch_minutes or guard."""
        s = self.state
        agreed = (s.claims.get(machine) or {}).get("minutes") or 0
        patch = self.cfg.machine(machine).patch_minutes
        guard = self.cfg.rules.job_guard_minutes
        if s.estimates.get(machine, 0) > max(agreed, patch, guard):
            return "estimate"
        if agreed > max(patch, guard):
            return "agreed"
        return "patch_minutes" if patch >= guard else "guard"

    def projected_minutes(self, machine: str) -> int:
        """For the projection only: the owner's later estimate wins, longer or shorter. Options mode (the
        placement scenarios, Round 2 step 2) projects a slot with the machine's own patch_minutes (what its slot
        takes, moves included), not with the job guard: the guard is a floor for job windows, and slots of 7 to 25
        minutes projected at 30 misled the agents about when later slots open. An agent's agreed minutes count
        only where the config has no patch_minutes. The job guard still decides every job hold (expected_minutes)."""
        est = self.state.estimates.get(machine)
        if est:
            return est
        if self.cfg.rules.placement_data:
            agreed = (self.state.claims.get(machine) or {}).get("minutes") or 0
            mins = self.cfg.machine(machine).patch_minutes or agreed or self.cfg.rules.job_guard_minutes
            return min(mins, MAX_HOLD_MINUTES)
        return self.expected_minutes(machine)

    def projection(self) -> Dict[str, Tuple[Optional[float], Optional[float]]]:
        """When each slot is likely to run, from the state alone (no clock): done slots from their real times,
        a slot that is down from its going_down, later slots one after another, each after its agreed start
        and after any job window that would hold it. Before approval it starts at the current version's time."""
        return {m: (p["start"], p["end"]) for m, p in self.projection_detail().items()}

    def projection_detail(self) -> Dict[str, Dict[str, Any]]:
        """The projection with how each slot got its times: `opens` (when the earlier slots are projected to pass,
        or its agreed or pinned start), `start` and `end`, and `hold`: the job window that holds a pending slot
        projected to open at `opens` ((job, window start, until), the referee's own job_hold with the job guard
        minutes), or None. A slot that is down or done has no hold and its real start.

        Options mode: patch_minutes is what a slot takes from its opening (moves out included), so a slot that went
        down (first attempt) keeps its end at its opening plus those minutes (after any job hold there), at least a
        minute after its going_down; measuring from the going_down would count the moves out twice. A rollback
        restarts the work, so a rolled-back slot ends its minutes after its latest going_down or rollback, as in
        guided mode, which always does that."""
        s = self.state
        base = s.approved_ts if s.approved_ts is not None else s.version_ts.get(s.version, s.last_ts)
        out: Dict[str, Dict[str, Any]] = {}
        prev_end = base
        for _, m in sorted(s.leases.items()):
            mins = self.projected_minutes(m)
            phase = s.phase[m]
            if phase == SKIPPED:
                out[m] = {"opens": None, "start": None, "end": None, "hold": None}
                continue
            hold = None
            if phase != PENDING and m in s.down_ts:
                start = opens = s.down_ts[m]
                if phase == DONE and m in s.done_ts:
                    end = s.done_ts[m]
                elif self.cfg.rules.placement_data and not s.rollbacks.get(m):
                    opened, held = self._projected_opening(m, prev_end, base)
                    end = max((held[2] if held is not None else opened) + mins * 60, start + 60)
                else:
                    end = start + mins * 60
            else:
                opens, hold = self._projected_opening(m, prev_end, base)
                start = hold[2] if hold is not None else opens
                end = start + mins * 60
            out[m] = {"opens": opens, "start": start, "end": end, "hold": hold}
            prev_end = max(prev_end, end)
        return out

    def _projected_opening(self, m: str, prev_end: float, base: float) -> Tuple[float, Any]:
        """Where the projection opens `m`'s slot (after the earlier slots, its agreed or pinned start), and the job
        hold there (job_hold with the job guard minutes), or None. With a hold, the slot may start at its end."""
        s = self.state
        opens = prev_end
        agreed = (s.claims.get(m) or {}).get("start")
        if agreed:
            opens = max(opens, resolve_start(agreed, base))
        elif m in s.pinned_starts:
            opens = max(opens, s.pinned_starts[m])
        return opens, job_hold(self.cfg, m, self.expected_minutes(m), opens)

    def job_guards(self, machine: str, around: float) -> List[Dict[str, Any]]:
        """Options mode: each job window `machine` must stay up for, next after `around`, with the times between
        which a slot that opens waits for it (job_hold with the job guard minutes: a slot of expected_minutes plus
        JOB_MARGIN_S may not reach the window, and may start JOB_MARGIN_S after it ends). Facts, not advice."""
        out = []
        dur = min(max(1, self.expected_minutes(machine)), MAX_HOLD_MINUTES) * 60 + JOB_MARGIN_S
        for job in self.cfg.jobs:
            if machine not in job.machines:
                continue
            w0, w1 = min((w for w in job_windows(job, around) if w[1] + JOB_MARGIN_S > around), key=lambda w: w[0])
            out.append({"job": job.name, "window": f"{_hhmm(w0)}-{_hhmm(w1)} UTC",
                        "held_if_opens_after": f"{_hhmm(w0 - dur)} UTC", "waits_until": f"{_hhmm(w1 + JOB_MARGIN_S)} UTC"})
        return out

    def schedule(self) -> List[Dict[str, Any]]:
        out = []
        detail = self.projection_detail()
        options = self.cfg.rules.placement_data
        for slot, m in sorted(self.state.leases.items()):
            c = self.state.claims[m]
            d = detail.get(m) or {}
            p0, p1 = d.get("start"), d.get("end")
            pin = self.state.pinned_starts.get(m)
            row = {"slot": slot, "machine": m, "start": c.get("start"), "minutes": c.get("minutes"),
                   "projected_start": _hhmm(p0) if p0 is not None else None,
                   "projected_end": _hhmm(p1) if p1 is not None else None,
                   "pinned_start": _hhmm(pin) if pin is not None else None}
            if options:
                # Options mode (Round 2 step 2): the minutes the projection used, and whether a job window holds the
                # slot where it is projected to open (it opens at `opens`, and its going_down waits until `until`).
                hold = d.get("hold")
                row["projected_minutes"] = self.projected_minutes(m)
                row["job_hold"] = ({"job": hold[0], "opens": _hhmm(d["opens"]), "until": _hhmm(hold[2])}
                                   if hold is not None else None)
            out.append(row)
        return out

    def warnings(self) -> List[str]:
        """What the person should know about the current schedule before approving it."""
        s = self.state
        out = []
        base = s.version_ts.get(s.version, s.last_ts)
        proj = self.projection()
        prev: Optional[Tuple[int, str]] = None
        for slot, m in sorted(s.leases.items()):
            c = s.claims[m]
            p0, _ = proj.get(m, (None, None))
            patch = self.cfg.machine(m).patch_minutes
            if c.get("minutes") is None and not patch:
                out.append(f"slot {slot} ({m}) gives no minutes; {self.expected_minutes(m)} assumed")
            elif not patch:
                out.append(f"slot {slot} ({m}): {c['minutes']} minutes is the agent's guess (no patch_minutes); "
                           f"{self.expected_minutes(m)} assumed for job windows")
            if c.get("start") and prev is not None:
                agreed = resolve_start(c["start"], base)
                prev_end = proj.get(prev[1], (None, None))[1]
                if prev_end is not None and prev_end - agreed > 300:
                    out.append(f"slot {slot} ({m}) agreed {c['start']} UTC, but slot {prev[0]} runs until about {_hhmm(prev_end)}")
            if p0 is not None and s.phase[m] == PENDING:
                before = (proj.get(prev[1], (None, None))[1] if prev is not None else None) or base
                if c.get("start"):
                    before = max(before, resolve_start(c["start"], base))
                hold = job_hold(self.cfg, m, self.expected_minutes(m), before)
                if hold is not None:
                    out.append(f"slot {slot} ({m}) waits for {hold[0]} until {_hhmm(hold[2])} UTC")
                elif self.cfg.jobs and not slot_fits(self.cfg, m, self.expected_minutes(m), before):
                    out.append(f"slot {slot} ({m}): no {self.expected_minutes(m)}-minute slot fits between its job "
                               "windows, so a job will be missed")
                near = self.near_job(m, proj.get(m, (None, None)))
                if near is not None:
                    out.append(f"slot {slot} ({m}) is projected to end {_hhmm(near[2])} UTC, {near[3]} min before "
                               f"{near[0]} at {_hhmm(near[1])} UTC (with {JOB_MARGIN_S // 60} min to spare): an overrun "
                               f"of {near[3]} min would reach it")
            prev = (slot, m)
        out.extend(self._survey_warnings())
        return out

    def _survey_warnings(self) -> List[str]:
        """What the machines' code-filled survey facts say the person must fix or know: relay-priv that did not
        answer (or, in a dry run, is missing or differs from the expected RELAY_PRIV_SHA256), and guests the probe could not see.
        Running guests and the allow-reboot step are in the approval brief, not here."""
        s = self.state
        order = [m for _, m in sorted(s.leases.items())] + [m for m in self.names if m not in s.leases.values()]
        out = []
        for m in order:
            f = s.survey_facts.get(m) or {}
            if f.get("priv_error"):
                out.append(f"{m}: relay-priv did not answer at its survey ({_short(f['priv_error'])}); its apply will "
                           "fail until the person fixes it")
            priv = f.get("priv") if isinstance(f.get("priv"), dict) else {}
            if priv.get("installed") is False:
                out.append(f"{m}: relay-priv is not installed (a dry run does not need it; the real day does)")
            elif priv.get("matches_checkout") is False:
                sha = priv.get("sha256")
                out.append(f"{m}: the installed relay-priv{f' (sha256 {sha[:8]})' if isinstance(sha, str) else ''} "
                           "differs from the one relay expects (RELAY_PRIV_SHA256): a --for-real start would be "
                           "refused")
            unknown = f.get("guests_unknown")
            if isinstance(unknown, list) and unknown:
                out.append(f"{m}: could not tell whether containers or VMs run ({_short(str(unknown[0]))})")
        return out

    def job_overlaps(self, machine: str, span: Tuple[Optional[float], Optional[float]]) -> List[Dict[str, Any]]:
        """Every job window the projected slot overlaps, computed by the channel (not claimed by an agent), and
        whether the job needs the machine. A window the slot only comes near is not an overlap (see near_job)."""
        p0, p1 = span
        out: List[Dict[str, Any]] = []
        if p0 is None or p1 is None:
            return out
        for job in self.cfg.jobs:
            for w0, w1 in job_windows(job, p0):  # a slot is at most MAX_HOLD_MINUTES: these three days cover it
                lo, hi = max(p0, w0), min(p1, w1)
                if hi > lo:
                    out.append({"job": job.name, "window": f"{_hhmm(w0)}-{_hhmm(w1)}",
                                "overlap_minutes": int(-(-(hi - lo) // 60)), "needs_machine": machine in job.machines})
        return out

    def reboot_expected(self, machine: str) -> Optional[bool]:
        """Whether the machine's slot will restart it, from its survey facts and config. None: unknown (no survey,
        or it gave no count). relay-priv asks for a reboot after every Linux apply; macOS lists its restart."""
        f = self.state.survey_facts.get(machine) or {}
        if f.get("reboot_required") is True:
            return True  # a reboot is already pending
        n = f.get("updates")
        if _system_pending(f) is not None:
            n = _system_pending(f)  # macOS: only the system updates restart it; brew never does
        if not isinstance(n, int) or isinstance(n, bool):
            return None
        if n == 0:
            return False
        if f.get("manager") in ("apt", "dnf") or f.get("restart_expected") is True \
                or self.cfg.machine(machine).restart_with_apply:
            return True
        return False if f.get("manager") == "macos" else None

    def approval_brief(self) -> Tuple[List[str], Dict[str, Any]]:
        """The approve_request's per-slot lines and data, all computed by the channel from logged messages (the
        survey facts the agents' code filled, the person's allow_reboot, the projection and the config): when each
        slot opens and runs, its length and where that comes from, its updates and reboot, production machines,
        guests that make relay-priv refuse the reboot, and every job window it overlaps. A machine without a survey
        shows unknown."""
        s = self.state
        proj = self.projection()
        lines: List[str] = []
        rows: Dict[str, Dict[str, Any]] = {}
        prev: Optional[str] = None
        for slot, m in sorted(s.leases.items()):
            c = s.claims[m]
            p0, p1 = proj.get(m, (None, None))
            f = s.survey_facts.get(m) or {}
            after = f"after {prev} passes its check" if prev else ""
            if c.get("start"):
                opens = f"at {c['start']} UTC (agreed)" + (f", {after}" if after else "")
            elif m in self.cfg.rules.pin_starts:
                opens = ((after + ", not before" if after else "at approval, not before")
                         + " its projected start at approval (pinned)")
            else:
                opens = (f"as soon as {prev} passes its check: it may start before its projected time" if prev
                         else "as soon as the schedule is approved")
            updates = f.get("updates") if isinstance(f.get("updates"), int) and not isinstance(f.get("updates"), bool) else None
            system = _system_pending(f)
            brew = (updates - system) if system is not None and updates is not None and updates >= system else None
            guests = list(f["guests"]) if isinstance(f.get("guests"), list) else None
            reboot = self.reboot_expected(m)
            allowed = m in s.allow_reboot
            row = {
                "slot": slot, "production": self.cfg.machine(m).production,
                "projected": f"{_hhmm(p0)}-{_hhmm(p1)}" if p0 is not None and p1 is not None else None,
                "expected_minutes": self.expected_minutes(m), "minutes_from": self.minutes_source(m), "opens": opens,
                "source": "survey" if f else "unknown", "updates": updates, "system_pending": system, "brew": brew,
                "reboot_expected": reboot,
                "guests": guests, "guests_unknown": list(f.get("guests_unknown") or []),
                "priv_error": f.get("priv_error") or None, "allow_reboot": allowed,
                "reboot_blocked_by_guests": guests_block_reboot(f, allowed),
                "job_overlaps": self.job_overlaps(m, (p0, p1)),
            }
            if f.get("list_error"):  # the count above is then not the machine's truth
                row["list_error"] = _short(str(f["list_error"]), 80)
            rows[m] = row
            length = (f"{row['expected_minutes']} min "
                      f"({_MINUTES_FROM.get(row['minutes_from'], row['minutes_from'])})")
            if self.cfg.rules.placement_data:
                # Options mode projects with the machine's own minutes; the job guard still decides job holds.
                row["projected_minutes"] = self.projected_minutes(m)
                length = (f"{row['projected_minutes']} min projected, {row['expected_minutes']} min for job windows "
                          f"({_MINUTES_FROM.get(row['minutes_from'], row['minutes_from'])})")
            text = (f"Slot {slot} {m}{' (production)' if row['production'] else ''}: "
                    f"{row['projected'] + ' UTC' if row['projected'] else 'no projection'}, {length}; opens {opens}.")
            if not f:
                text += " No survey: updates, reboot and guests unknown."
            else:
                if system is not None:  # macOS: the person installs the system updates; brew is not that step
                    counted = f" {system} system updates + {brew if brew is not None else 'unknown'} brew, "
                else:
                    counted = f" {updates if updates is not None else 'Unknown'} updates, "
                text += counted + {True: "reboot expected", False: "no reboot expected", None: "reboot unknown"}[reboot]
                if f.get("list_error"):
                    text += f" (its list failed: {_short(str(f['list_error']), 80)})"
                if guests:
                    text += f"; guests: {_guest_names(guests)}" + ("; reboot allowed by the person" if allowed else "")
                    if not allowed and f.get("manager") in GUEST_MANAGERS:
                        if not row["reboot_blocked_by_guests"]:
                            text += " (nothing to apply and no reboot pending: they do not block it)"
                        elif (updates is None or f.get("list_error")) and f.get("reboot_required") is not True:
                            text += " (update count unknown: they block it until the person allows the reboot)"
                text += "."
            for o in row["job_overlaps"]:
                text += (f" Overlaps {o['job']} {o['window']} UTC by {o['overlap_minutes']} min"
                         f"{'' if o['needs_machine'] else f' (the job does not need {m})'}.")
            lines.append(text)
            prev = m
        for c in self.cfg.conditions:
            lines.append(f"Before {c.before} starts you will be asked to confirm: {_short(c.text.strip(), 300)}")
        prod = [m for m, r in rows.items() if r["production"]]
        if prod:
            lines.append("Production: " + "; ".join(
                f"{m} slot {rows[m]['slot']} {rows[m]['projected'] or '?'} UTC, "
                + {True: "reboot expected", False: "no reboot expected", None: "reboot unknown"}[rows[m]["reboot_expected"]]
                for m in prod) + ".")
        blocked = [m for m, r in rows.items() if r["reboot_blocked_by_guests"]]
        if blocked:
            # R-dry-allow: a dry run is never told to create relay-priv's allow-reboot file (nothing would consume
            # it, and it would disarm relay-priv's guest guard on the real day); relay's allowance is enough there.
            # T1: only the allowance lifts the block (K1); the brief is the before-approval text.
            parts = [guests_text(m, rows[m]["guests"], s.version,
                                 dry=(s.survey_facts.get(m) or {}).get("dry_run") is True) for m in blocked]
            if len(blocked) > 1:
                parts.append(one_approval_text(s.version, blocked))
            lines.append(" ".join(parts))
        out: Dict[str, Any] = {"machines": rows, "production": prod, "reboot_blocked": blocked}
        plans = {m: s.claims[m]["placement"] for _, m in sorted(s.leases.items()) if s.claims[m].get("placement")}
        if plans:  # only when a propose carried one, so a brief without plans is as it was
            lines.append("Placement plans from the proposals (not binding; each host decides with move_service): "
                         + "; ".join(f"{m}: " + ", ".join(f"{svc} {to}" for svc, to in sorted(p.items()))
                                     for m, p in plans.items()) + ".")
            out["placement"] = plans
        return lines, out

    def near_job(self, machine: str, span: Tuple[Optional[float], Optional[float]]
                 ) -> Optional[Tuple[str, float, float, int]]:
        """A job window `machine` must stay up for that its projected slot ends close to: less than the slot's own
        expected length before the window (plus margin). (job, window start, projected end, minutes of slack)."""
        p0, p1 = span
        if p0 is None or p1 is None:
            return None
        mins = self.expected_minutes(machine)
        for job in self.cfg.jobs:
            if machine not in job.machines:
                continue
            for w0, _ in job_windows(job, p1):
                slack = w0 - (p1 + JOB_MARGIN_S)
                if 0 <= slack < mins * 60:
                    return job.name, w0, p1, int(slack // 60)
        return None

    def lost(self) -> List[str]:
        """Machines the person skipped while they were down and their checker could not reach."""
        return sorted(m for m, k in self.state.skipped_down.items() if k == "lost")

    def blocked_by(self, machine: str) -> List[str]:
        """Skipped machines that keep this machine from going down: lost machines it needs, and related machines
        skipped while down that may still be installing."""
        s = self.state
        return sorted(set([o for o in self.cfg.machine(machine).depends_on if s.skipped_down.get(o) == "lost"]
                          + [o for o in self.cfg.related(machine) if s.skipped_down.get(o) == "down"]))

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

    def open_requests(self, target: str) -> List[int]:
        return sorted(rid for rid, r in self.state.check_requests.items() if r["open"] and r["machine"] == target)

    def request_for(self, msg: Dict[str, Any]) -> Tuple[Optional[int], Optional[str]]:
        """The check_request a check_result answers, and why there is none ("none" or "closed")."""
        s = self.state
        target = msg["data"].get("machine")
        re_id = msg.get("re")
        if re_id is not None and re_id in s.check_requests and s.check_requests[re_id]["machine"] == target:
            req = s.check_requests[re_id]
            if req["checker"] != msg["from"]:
                return None, "other"
            return (re_id, None) if req["open"] else (None, "closed")
        mine = [rid for rid in self.open_requests(target) if s.check_requests[rid]["checker"] == msg["from"]]
        if mine:
            return mine[-1], None
        return None, "none"

    def checker_now(self, target: str, first_try: bool = True, avoid: Optional[str] = None) -> Optional[str]:
        """Who should check `target` next: its configured checker, or a substitute when that one cannot (lost,
        skipped while down, or overdue; on a second request also simply down). None: nobody can."""
        s = self.state
        first = self.cfg.machine(target).checked_by

        def able(m: str) -> bool:
            return (m != target and m != avoid and s.phase[m] != DOWN and m not in s.overdue
                    and not (s.phase[m] == SKIPPED and s.skipped_down.get(m)))

        if able(first) or (first_try and s.phase[first] == DOWN and first not in s.overdue):
            return first
        for m in self.names:
            if able(m):
                return m
        return None

    def start_at(self, machine: str) -> Optional[float]:
        """The agreed start ("HH:MM" UTC) of a machine's slot as a time (see resolve_start)."""
        s = self.state
        c = s.claims.get(machine) or {}
        if s.approved_ts is None:
            return None
        if not c.get("start"):
            return s.pinned_starts.get(machine)
        return resolve_start(c["start"], s.approved_ts)

    def resolve_re(self, msg: Dict[str, Any]) -> Optional[int]:
        """For an objection or evidence with no re: the message it is about. data.machine names a machine's
        claim; else data.version names the propose that made that version. The channel logs the result."""
        if msg["type"] not in ("object", "evidence") or msg["re"] is not None:
            return msg["re"]
        s = self.state
        data = msg["data"]
        m = data.get("machine")
        if isinstance(m, str) and m in s.claims:
            return s.claims[m]["id"]
        v = data.get("version")
        if isinstance(v, int) and not isinstance(v, bool) and v in s.version_msg:
            return s.version_msg[v]
        return None

    # ------------------------------------------------------------------- check

    def check(self, msg: Dict[str, Any], now: Optional[float] = None) -> Optional[Refusal]:
        """Return a Refusal if `msg` (normalized, not yet logged) breaks a rule.

        `now` is the time the message arrives; without it, rules about times (agreed starts, job windows)
        are not checked. Raises InvalidMessage if it names an unknown message in `re` or an unknown machine.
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
        if mtype in SERVICE_TYPES or (mtype in ("check_result", "check_request") and data.get("service") is not None):
            if not s.svc:
                return Refusal("sender", "this run has no services to move")
            if data.get("service") not in s.svc:
                raise InvalidMessage(f"data.service is not a service of this run ({', '.join(sorted(s.svc))})")
            if mtype == "move_service" and data.get("to") not in self.names:
                raise InvalidMessage("data.to is the machine that takes the service; it must be a machine of this run")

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
        if self.is_planned_down(msg):
            return self._check_planned_down(msg)
        if ("agent", msg["from"]) in self.state.open_helps:
            return Refusal("help_open", "your earlier help message is still waiting for the person", self.state.open_helps[("agent", msg["from"])])
        return None

    def _check_object(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        if msg["re"] is None:
            return Refusal("cite", "an objection must reply (re) to the message it objects to, or name the machine "
                                   "(data.machine) or schedule version (data.version) it objects to")
        rule = msg["data"].get("rule")
        if not (isinstance(rule, str) and rule.strip()) and not has_evidence(msg["data"]):
            return Refusal("cite", "an objection must cite a rule (data.rule) or data (data.evidence)", msg["re"])
        return None

    def _check_evidence(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        if msg["re"] is None:
            return Refusal("cite", "evidence must reply (re) to the claim it supports, or name data.machine or data.version")
        rule = msg["data"].get("rule")
        if not (isinstance(rule, str) and rule.strip()) and not has_evidence(msg["data"]):
            return Refusal("cite", "evidence must cite a rule (data.rule) or data (data.evidence)", msg["re"])
        return None

    def _check_answer(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        s = self.state
        if msg["re"] is None or s.types.get(msg["re"]) != "help":
            return Refusal("cite", "an answer must reply (re) to a help message", msg["re"])
        if msg["re"] not in s.open_helps.values():
            if msg["re"] in s.moot_helps:
                return Refusal("cite", f"help {msg['re']} no longer applies: {s.moot_helps[msg['re']]}", msg["re"])
            return Refusal("cite", f"help {msg['re']} is already answered", msg["re"])
        info = s.helps.get(msg["re"]) or {}
        if msg["data"].get("allow_reboot") is True and info.get("reason") != "agent":
            return Refusal("cite", "data.allow_reboot answers a help from a machine's agent: it allows that machine's "
                           "reboot while containers or VMs run", msg["re"])
        allowed = help_decisions(info.get("reason"))
        if info.get("reason") in DECISION_HELPS and msg["data"].get("decision") not in allowed:
            return Refusal("cite", "this help needs a decision: data.decision " + " or ".join(f'"{d}"' for d in allowed),
                           msg["re"])
        if info.get("reason") in DECISION_HELPS and not self._help_current(info):
            m = info.get("machine")
            return Refusal("cite", f"help {msg['re']} no longer applies: {m} is {s.phase.get(m)} now", msg["re"])
        return None

    def fixed_slots(self) -> Dict[str, int]:
        """Slots the person fixed in the config (`last_slots`): machine -> slot, the last slots in order."""
        fixed = self.cfg.rules.last_slots
        first = len(self.cfg.slotted) - len(fixed) + 1
        return {m: first + i for i, m in enumerate(fixed)}

    def notes_window(self, now: Optional[float] = None) -> Optional[Tuple[List[str], Optional[float]]]:
        """Options mode, while the channel takes no propose: (the machines whose note is missing, when proposals open
        at the latest). The run's first message opens the window, so before it every machine is missing and the time
        is not set (None). After the last note, ([], its ts + notes_grace_s) until `now` (default: the log's last
        message time) reaches that time: an answer decided before the closing note comes in the same instant, or
        within the grace, and is refused. None once proposals are open, and always in guided mode."""
        s = self.state
        if not self.cfg.rules.placement_data:
            return None
        if s.last_id == 0:
            return sorted(self.names), None
        e = s.expectations.get(s.notes_key) if s.notes_key is not None else None
        if e is not None and not e.closed:
            return sorted(e.waiting), e.deadline
        if s.notes_open_at is not None and (s.last_ts if now is None else now) < s.notes_open_at:
            return [], s.notes_open_at
        return None

    def _check_propose(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        s = self.state
        if s.approved is not None:
            return Refusal("locked", f"schedule version {s.approved} is approved; it no longer changes", msg["re"])
        notes = self.notes_window(self._now)
        if notes is not None:
            # The slot order changes the cost: it is decided after the facts are shared, not by the first claim. A
            # propose that is the run's first message opens the window with its refusal (logged now).
            until = notes[1] if notes[1] is not None else (self._now or 0.0) + self.cfg.rules.notes_within_s
            if notes[0]:
                why = ("in this run slots are claimed only after every machine has posted a note (its facts, or that "
                       f"it has nothing to share); no note yet from {', '.join(notes[0])}; proposals open at "
                       f"{_hhmmss(until)} UTC at the latest")
            else:
                why = ("in this run slots are claimed only after every machine has posted a note and every agent "
                       "could read the last one; every machine has posted its note; proposals open at "
                       f"{_hhmmss(until)} UTC")
            return Refusal("notes_first", why + "; send the propose again once claims_wait_for_notes is null",
                           msg["re"])
        slot = msg["data"]["slot"]
        me = msg["from"]
        if me not in self.cfg.slotted:
            return Refusal("owner_only", f"{me} is a helper: it is not patched in this run and takes no slot", msg["re"])
        if slot > len(self.cfg.slotted):
            return Refusal("cite", f"this run has slots 1 to {len(self.cfg.slotted)}", msg["re"])
        fixed = self.fixed_slots()
        if fixed:
            if me in fixed and slot != fixed[me]:
                return Refusal("fixed_slot", f"the person fixed {me}'s slot: slot {fixed[me]}", msg["re"])
            holder = next((m for m, x in fixed.items() if x == slot), None)
            if me not in fixed and holder is not None:
                return Refusal("fixed_slot", f"the person fixed slot {slot} for {holder}", msg["re"])
        start = self.cfg.machine(me).start
        if start and msg["data"].get("start") != start:
            return Refusal("fixed_start", f"the agreed plan starts {me} at {start} UTC: propose with data.start \"{start}\"", msg["re"])
        holder = s.leases.get(slot)
        if holder is not None and holder != me:
            claim_id = s.claims[holder]["id"]
            t = s.threads.get(self.root_of(claim_id))
            if t is not None and t.escalated:
                return Refusal("round_limit", f"the clash over slot {slot} waits for the person's answer", t.help_id)
            return Refusal("lease", f"slot {slot} is held by {holder}", claim_id)
        old = s.claims.get(me)
        if old is not None and old["slot"] != slot and s.leases.get(old["slot"]) == me and msg["data"].get("move") is not True:
            return Refusal(
                "slot_move",
                f"you hold slot {old['slot']}; to move to slot {slot}, send the same propose with data.move true "
                "(a note changes nothing, if you only meant to say something)",
                msg["re"],
            )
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
        s = self.state
        # A machine skipped while down but not known to be lost may still be installing or rebooting: it counts
        # as down, both ways.
        clash = [o for o in self.cfg.related(machine) if s.phase[o] == DOWN]
        if clash:
            return Refusal("one_machine_down", f"{', '.join(sorted(set(clash)))} is down and depends on or is needed by {machine}", re_id)
        held = [o for o in self.cfg.related(machine) if s.skipped_down.get(o) == "down"]
        if held:
            return Refusal("needs_lost", f"{', '.join(held)} was skipped while down and may still be installing or "
                                         f"rebooting; {machine} depends on it or is needed by it, so it may not go down "
                                         f"until it comes back. The person decides about {machine}'s slot", re_id)
        # A lost machine keeps the machines that need it from going down; the machines it needs can do nothing
        # more to it.
        lost = self.blocked_by(machine)
        if lost:
            return Refusal("needs_lost", f"{', '.join(lost)} was skipped while down and is lost for today; {machine} "
                                         f"needs it, so it may not go down. The person decides about {machine}'s slot", re_id)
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
        waiting = [o for slot, o in sorted(s.leases.items()) if slot < my_slot and not self.released(o)]
        if waiting:
            return Refusal(
                "checker_first",
                f"slot {my_slot} opens after {', '.join(waiting)} pass{'es' if len(waiting) == 1 else ''} its check",
                msg["re"],
            )
        unmet = self.unconfirmed(m)
        if unmet:
            return Refusal("condition", f"the person has not confirmed what must be true before {m} starts: "
                           + "; ".join(_short(self.cfg.conditions[i].text, 120) for i, _ in unmet), unmet[0][1])
        start = self.start_at(m)
        now = getattr(self, "_now", None)
        if start is not None and now is not None and now < start - START_GRACE_S:
            agreed = s.claims[m].get("start")
            return Refusal(
                "too_early",
                (f"slot {my_slot} starts at {agreed} UTC as agreed" if agreed else
                 f"slot {my_slot} was approved to start at {_hhmm(start)} UTC (its projection, pinned for {m})")
                + f"; it is {_hhmm(now)} UTC",
                msg["re"],
            )
        if now is not None:
            mins = self.expected_minutes(m)
            hold = job_hold(self.cfg, m, mins, now)
            if hold is not None:
                name, w0, w1 = hold
                job = next(j for j in self.cfg.jobs if j.name == name)
                return Refusal(
                    "job_window",
                    f"{job.runs_on}'s {name} runs {_hhmm(w0)}-{_hhmm(w0 + job.minutes * 60)} UTC and needs {', '.join(job.machines)} up; "
                    f"a {mins}-minute slot starting now (plus {JOB_MARGIN_S // 60} min to spare on each side) would reach it. "
                    f"Go down from {_hhmm(w1)} UTC",
                    msg["re"],
                    {"job": name, "until": w1},
                )
        r = self._check_services_down(m, msg["re"])
        if r:
            return r
        return self._one_down(m, msg["re"])

    def unconfirmed(self, m: str) -> List[Tuple[int, int]]:
        """The conditions before m's slot that the person has not confirmed yet: (index in the config, help id)."""
        s = self.state
        keys = [(i, s.open_helps.get(("condition", f"{m}:condition-{i}"))) for i, c in enumerate(self.cfg.conditions) if c.before == m]
        return [(i, h) for i, h in keys if h is not None]

    def _check_back(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        r = self._owner(msg)
        if r:
            return r
        p = self.state.phase[msg["from"]]
        if p == SKIPPED and self.state.skipped_down.get(msg["from"]):
            return None  # a machine skipped while down that comes back is checked as usual
        if p != DOWN:
            return Refusal("bad_phase", f"{msg['from']} is {p}, not down", msg["re"])
        return None

    def _check_rollback(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        r = self._owner(msg)
        if r:
            return r
        m = msg["from"]
        p = self.state.phase[m]
        if p == PENDING or (p == SKIPPED and m not in self.state.down_ts):
            return Refusal("bad_phase", f"{m} is {p}: it changed nothing to roll back", msg["re"])
        # A rollback after a passed check (a neighbour found the breakage later) takes the machine
        # down again, so it obeys the same rule as going_down.
        if p != DOWN:
            return self._check_services_down(m, msg["re"]) or self._one_down(m, msg["re"])
        return None

    def _check_check_result(self, msg: Dict[str, Any]) -> Optional[Refusal]:
        s = self.state
        if msg["data"].get("service") is not None:
            return self._check_service_result(msg)
        target = msg["data"]["machine"]
        rid, why = self.request_for(msg)
        if rid is None:
            asked = [s.check_requests[r]["checker"] for r in self.open_requests(target)]
            if why == "closed":
                return Refusal("stale_check", f"check request {msg['re']} for {target} is already closed", msg["re"])
            if why == "other":
                asked = s.check_requests[msg["re"]]["checker"]
                return Refusal("not_checker", f"check request {msg['re']} for {target} was sent to {asked}, not to you", msg["re"])
            if asked:
                return Refusal("not_checker", f"{target}'s check was asked of {', '.join(sorted(set(asked)))}", msg["re"])
            return Refusal("no_check_pending", f"no check of {target} is asked for ({target} is {s.phase[target]})", msg["re"])
        if s.check_requests[rid]["kind"] != "overdue" and s.phase[target] != AWAITING_CHECK:
            return Refusal("no_check_pending", f"{target} is {s.phase[target]}, not awaiting a check", msg["re"])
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
        if s.last_id == 0:
            s.first_ts = msg["ts"]
            if self.cfg.rules.placement_data:
                # notes_first: no propose until every machine has posted a note, or until the deadline (a timeout).
                self._expect(msg, "notes", set(self.names), ("note",), self.cfg.rules.notes_within_s, None)
                s.notes_key = (mid, "notes")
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
        # A round is a repeat: an objection from an agent that already proposed or objected in this thread, or a
        # refusal of an agent already refused for the same rule in it. A first objection or slip is not a loop.
        counts = False
        if mtype == "object":
            counts = sender in t.negotiators
        elif mtype == "refused" and data.get("rule") not in _NOT_A_ROUND and msg["to"] and msg["to"][0] in self.names:
            agent = msg["to"][0]
            if data.get("rule") == "stale_version":
                attempt = data.get("attempt") or {}
                key = [agent, (attempt.get("data") or {}).get("version")]
                counts = key in s.stale_seen
                if not counts:
                    s.stale_seen.append(key)
            else:
                key = [root, agent, data.get("rule")]
                counts = key in s.refusal_seen
                if not counts:
                    s.refusal_seen.append(key)
        if mtype in ("object", "propose") and sender in self.names:
            t.negotiators.add(sender)
        if counts and not t.escalated:
            t.rounds += 1

        notes = s.expectations.get(s.notes_key) if s.notes_key is not None else None
        notes_open = notes is not None and not notes.closed
        self._satisfy(msg)
        if notes_open and notes.closed:
            # notes_first: this note was the last one missing. Proposals open a grace after it, so a propose decided
            # before it (the same round of a simulated day, or a model call in flight) is refused, not accepted.
            s.notes_open_at = msg["ts"] + self.cfg.rules.notes_grace_s

        if mtype == "propose":
            old = s.claims.get(sender)
            if old is not None and s.leases.get(old["slot"]) == sender:
                del s.leases[old["slot"]]
            s.leases[data["slot"]] = sender
            s.claims[sender] = {"slot": data["slot"], "start": data.get("start"), "minutes": data.get("minutes"), "id": mid}
            # A placement plan (not binding; options mode only, where its shape was checked): the brief shows it.
            if "placement" in data and self.cfg.rules.placement_data:
                s.claims[sender]["placement"] = dict(data["placement"])
            s.version += 1
            s.version_msg[s.version] = mid
            s.version_ts[s.version] = msg["ts"]
            # An approval request for an older version can no longer be answered.
            self._close(lambda e: "approved" in e.types)
        elif mtype == "agree":
            s.agreed[sender] = data["version"]
        elif mtype == "survey" and sender in self.names:
            s.survey_facts[sender] = {k: copy.deepcopy(data[k]) for k in SURVEY_FACT_KEYS if k in data}
        elif mtype == "approve_request":
            s.approve_requested = data["version"]
            if isinstance(data.get("reboot_blocked"), list):
                s.reboot_blocked = [str(m) for m in data["reboot_blocked"]]
        elif mtype == "approved":
            s.approved = data["version"]
            s.approved_ts = msg["ts"]
            for m in data.get("allow_reboot") or []:
                if m in self.names and m not in s.allow_reboot:
                    s.allow_reboot.append(m)
            proj = self.projection()
            for m in self.cfg.rules.pin_starts:
                if m in s.claims and not s.claims[m].get("start") and proj.get(m, (None, None))[0] is not None:
                    s.pinned_starts[m] = proj[m][0]
            self._expect_open_slot(msg)
        elif mtype == "going_down":
            s.phase[sender] = DOWN
            s.down_reason[sender] = "going_down"
            s.down_ts[sender] = msg["ts"]
            s.down_id[sender] = mid
            s.overdue_checks.pop(sender, None)
            s.down_spans[sender].append([msg["ts"], None])
            self._close_helps(sender, ("slot",), f"{sender} started its slot")
            self._expect(msg, "down", {sender}, ("back", "rollback"), self.cfg.back_within_s(sender), sender)
        elif mtype == "back":
            if s.phase[sender] == SKIPPED and sender not in s.after_skip:
                s.after_skip.append(sender)
            s.phase[sender] = AWAITING_CHECK
            s.down_reason[sender] = None
            s.skipped_down.pop(sender, None)
            s.overdue_checks.pop(sender, None)
            if s.down_spans[sender] and s.down_spans[sender][-1][1] is None:
                s.down_spans[sender][-1][1] = msg["ts"]
            s.overdue.pop(sender, None)
            self._close_requests(sender, lambda r: True)
            self._close_helps(sender, None, f"{sender} came back")
            self._close(lambda e: e.machine == sender and ("check_result" in e.types or e.key[1] in ("down", "rollback")))
        elif mtype in SERVICE_TYPES or (mtype in ("check_request", "check_result") and data.get("service") is not None):
            self._apply_service(msg)
        elif mtype == "check_request":
            target = data["machine"]
            kind = data.get("kind", "back")
            if kind != "overdue":
                s.check_attempts[target] += 1
            if kind == "recheck":
                self._close_requests(target, lambda r: True)
            if kind == "overdue":
                # The newest overdue check replaces older ones: a checker answers one, not each re-ask.
                self._close_requests(target, lambda r: r["kind"] == "overdue")
            s.check_requests[mid] = {"machine": target, "checker": msg["to"][0] if msg["to"] else "", "kind": kind, "open": True}
        elif mtype == "check_result":
            target = data["machine"]
            rid, _ = self.request_for(msg)
            req = s.check_requests.get(rid) if rid is not None else None
            if req is not None:
                req["open"] = False
                self._close(lambda e: e.key[0] == rid)
            if req is not None and req["kind"] == "overdue":
                # Information for the person: the machine has not come back, so there is nothing to judge yet.
                s.overdue_checks[target] = {"id": mid, "pass": bool(data.get("pass")),
                                            "reachable": (data.get("evidence") or {}).get("reachable")}
                if (s.phase[target] == SKIPPED and s.skipped_down.get(target) == "down"
                        and s.overdue_checks[target]["reachable"] is False and mid > s.down_id.get(target, 0)):
                    s.skipped_down[target] = "lost"  # skipped before its check came in; now known to be gone
                    self._close_requests(target, lambda r: True)
                    # A slot help asked because this machine blocked the slot no longer applies: the slot may
                    # start, so it gets a fresh deadline.
                    mooted = False
                    for key, hid in list(s.open_helps.items()):
                        info = s.helps.get(hid) or {}
                        if info.get("kind") == "slot" and info.get("blocked") and not self._help_current(info):
                            s.moot_helps[s.open_helps.pop(key)] = f"{target} is lost, so {info.get('machine')} may go down"
                            mooted = True
                    if mooted:
                        self._expect_open_slot(msg)
            elif data["pass"]:
                s.phase[target] = DONE
                s.done_ts[target] = msg["ts"]
                self._close_helps(target, ("check",), f"{target}'s check was posted")
                self._expect_open_slot(msg)
            else:
                s.phase[target] = FAILED
                s.failed_checks[target] += 1
                self._close_helps(target, ("check",), f"{target}'s check was posted")
                self._expect(msg, "failed", {target}, ("rollback",), self.cfg.back_within_s(target), target)
        elif mtype == "rollback":
            s.phase[sender] = DOWN
            s.down_reason[sender] = "rollback"
            s.rollbacks[sender] += 1
            s.down_ts[sender] = msg["ts"]
            s.down_id[sender] = mid
            s.overdue.pop(sender, None)
            s.overdue_checks.pop(sender, None)
            self._close_helps(sender, ("down", "rollback", "failed"), f"{sender} is rolling back")
            s.skipped_down.pop(sender, None)  # rolling back from skipped: it is down again, in its own right
            if not (s.down_spans[sender] and s.down_spans[sender][-1][1] is None):
                s.down_spans[sender].append([msg["ts"], None])
            # A check of the old change is moot; the next `back` asks for a new one.
            self._close_requests(sender, lambda r: True)
            self._close(lambda e: e.machine == sender and "check_result" in e.types)
            self._close(lambda e: e.key[1] == "slot")
            self._close(lambda e: e.machine == sender and e.key[1] in ("down", "rollback"))  # one back deadline at a time
            self._expect(msg, "rollback", {sender}, ("back",), self.cfg.back_within_s(sender), sender)
        elif mtype == "help":
            info = self._help_subject(msg, root)
            hd = msg.get("data") if isinstance(msg.get("data"), dict) else {}
            if info.get("reason") == "agent" and isinstance(hd.get("guests"), list) and hd["guests"]:
                # The guests the agent's gate named (code-filled), so relay status names the same ones as the help.
                info["guests"] = [str(g)[:60] for g in hd["guests"][:20]]
                info["guests_stopped"] = hd.get("guests_stopped") is True
            s.helps[mid] = info
            if sender in self.names and s.phase[sender] == DOWN:
                # A down machine that asks the person (on macOS the install is the person's step) waits for them:
                # its back deadline is at least back_within_s from the Help, and again from the answer.
                self._move_back_deadline(sender, msg["ts"])
            if info["reason"] == "job_missed":
                s.jobs_reported.append(info["subject"])
            s.open_helps[(info["reason"], info["subject"])] = mid
            if info["reason"] in ("rounds", "agent"):
                ht = s.threads.get(info["thread"])
                if ht is not None and ht.help_id is None:
                    ht.help_id = mid
        elif mtype == "answer":
            info = s.helps.get(msg["re"])
            if (info is not None and info["reason"] == "agent" and msg["data"].get("allow_reboot") is True
                    and info["subject"] not in s.allow_reboot):
                # The person allows the reboot of the machine whose agent asked, with its containers or VMs running.
                s.allow_reboot.append(info["subject"])
            if info is not None and s.open_helps.get((info["reason"], info["subject"])) == msg["re"]:
                del s.open_helps[(info["reason"], info["subject"])]
                if info["reason"] == "agent" and s.phase.get(info["subject"]) == DOWN:
                    self._move_back_deadline(info["subject"], msg["ts"])
                ht = s.threads.get(info.get("thread", -1))
                if ht is not None and ht.help_id == msg["re"]:
                    ht.help_id = None
                    ht.rounds = 0
                if info["reason"] == "budget":
                    s.extra_budget[info["subject"]] += self.cfg.rules.message_budget
                if info["reason"] == "failed_checks":
                    s.failed_checks[info["subject"]] = 0
                if info["reason"] in DECISION_HELPS:
                    self._decide(msg, info)
        elif mtype == "timeout":
            e = s.expectations.get((data["for"], data["kind"]))
            if e is not None:
                e.closed = True
            m = data.get("machine")
            tkind = self._timeout_kind(data)
            if data["kind"] in SERVICE_TIMEOUTS:
                tkind = data["kind"]
            elif data["for"] in s.service_checks:
                tkind = "service_check"
            s.timeouts[mid] = {"kind": tkind, "machine": m, "for": data["for"]}
            if m in s.phase and data["kind"] in ("down", "rollback") and s.phase[m] == DOWN:
                s.overdue[m] = mid
            if s.timeouts[mid]["kind"] == "slot" and m in s.phase and s.phase[m] == PENDING:
                hold = job_hold(self.cfg, m, self.expected_minutes(m), msg["ts"])
                if hold is None and self.services_blocking_slot(m):
                    # Waiting for services to move (or for the person's decision on them): not late either, a few
                    # times; after that the person gets the usual slot Help.
                    s.timeouts[mid]["held"] = True
                    s.slot_holds[m] = s.slot_holds.get(m, 0) + 1
                    self._expect(msg, "slot", {m}, ("going_down",), self.cfg.rules.slot_within_s, m)
                elif hold is None:
                    # A slot Help from before that no longer applies (say, it was blocked and is not now) would hide
                    # this one: it is moot, and the timeout asks afresh.
                    hid = s.open_helps.get(("timeout", f"{m}:slot"))
                    if hid is not None and not self._help_current(s.helps.get(hid) or {}):
                        s.moot_helps[s.open_helps.pop(("timeout", f"{m}:slot"))] = f"{m}'s slot changed"
                elif hold is not None:
                    # Held by a job window that began after the slot opened: not late, its deadline moves.
                    s.timeouts[mid]["held"] = True
                    self._expect(msg, "slot", {m}, ("going_down",), int(hold[2] - msg["ts"] + self.cfg.rules.slot_within_s), m)
        elif mtype == "refused":
            attempt = data.get("attempt") or {}
            info = s.helps.get(attempt.get("re")) if attempt.get("type") == "answer" else None
            if (info and info.get("reason") in DECISION_HELPS and PERSON in msg["to"]
                    and s.open_helps.get((info["reason"], info["subject"])) == attempt.get("re")
                    and not self._help_current(info)):
                # The person answered a help whose machine has moved on: the help is closed as moot.
                del s.open_helps[(info["reason"], info["subject"])]
                s.moot_helps[attempt["re"]] = f"{info.get('machine')} is {s.phase.get(info.get('machine'))} now"
            if data.get("rule") == "job_window" and data.get("until") and msg["to"]:
                # The holder may not start before the job's window ends: its slot deadline starts from there.
                holder = msg["to"][0]
                if holder in s.claims and s.phase.get(holder) == PENDING:
                    self._close(lambda e: e.key[1] == "slot")
                    within = int(max(0.0, data["until"] - msg["ts"]) + self.cfg.rules.slot_within_s)
                    self._expect(msg, "slot", {holder}, ("going_down",), within, holder)
        elif mtype == "note":
            mins = data.get("minutes")
            if s.approved is not None and isinstance(mins, int) and s.phase.get(sender) in (PENDING, DOWN):
                s.estimates[sender] = mins
        elif mtype == "resumed" and sender == CHANNEL:
            # The hub serves the run again after it was not running for data.gap_s seconds (ms1, which hosts it,
            # installed and restarted, say): nobody could post meanwhile, so every deadline open now moves later by
            # exactly that outage. Nothing goes overdue for it, and nothing else moves: an agreed start or a job
            # window is wall-clock time, so a slot deadline set from one keeps its distance to it. From the logged
            # data, so a replay moves the same deadlines.
            s.resumed.append(msg["ts"])
            gap = data.get("gap_s")
            if isinstance(gap, (int, float)) and not isinstance(gap, bool) and gap > 0:
                for e in s.expectations.values():
                    if not e.closed:
                        e.deadline += float(gap)
        elif mtype == "stop":
            s.stopped = True
            self._close(lambda e: True)

        self._sync_service_deadlines(msg)

        if msg.get("expects"):
            ex = msg["expects"]
            loose = sender == CHANNEL and data.get("kind") != "service"  # a service check answers its own request
            machine = data.get("machine") if loose else None
            self._expect(msg, "expects", set(ex["from"]), tuple(ex["types"]), ex["within_s"], machine, loose)

    @staticmethod
    def _timeout_kind(data: Dict[str, Any]) -> str:
        """What a timeout was about: down, rollback, slot, failed, check, or other (approval, agents' own)."""
        kind = data.get("kind")
        if kind in ("down", "rollback", "slot", "failed"):
            return kind
        if kind == "expects" and data.get("types") == ["check_result"] and data.get("machine"):
            return "check"
        return "other"

    def _decide(self, msg: Dict[str, Any], info: Dict[str, Any]) -> None:
        """The person's decision on an overdue or timeout help. It acts only while the help is current."""
        s = self.state
        m = info.get("machine")
        decision = msg["data"].get("decision")
        kind = info.get("kind")
        if info.get("reason") in SERVICE_HELPS:
            if not self._help_current(info):
                return
            if self._decide_service(msg, info):
                return
        if m not in s.phase or decision not in DECISIONS or not self._help_current(info):
            return
        if decision == "skip":
            was_down = s.phase[m] == DOWN
            if was_down:
                seen = s.overdue_checks.get(m) or {}
                # Lost only when its checker found it unreachable after it went down; otherwise it may still be
                # installing or rebooting, and counts as down until a check finds it unreachable.
                s.skipped_down[m] = "lost" if seen.get("reachable") is False and seen.get("id", 0) > s.down_id.get(m, 0) else "down"
            s.phase[m] = SKIPPED
            s.skip_id[m] = msg["id"]
            for i, h in self.unconfirmed(m):  # nothing left to confirm
                s.moot_helps[s.open_helps.pop(("condition", f"{m}:condition-{i}"))] = f"{m} is skipped today"
            s.overdue.pop(m, None)
            # An open overdue check of a machine skipped while down stays open: its result can still show the
            # machine is lost. Every other request is moot.
            self._close_requests(m, lambda r: not (was_down and r["kind"] == "overdue"))
            kept = {rid for rid, r in s.check_requests.items() if r["open"] and r["machine"] == m}
            self._close(lambda e: e.machine == m and e.key[0] not in kept)
            self._expect_open_slot(msg)
            return
        within = self.cfg.rules.overdue_wait_s
        if kind in ("down", "rollback"):
            self._expect(msg, "down", {m}, ("back", "rollback"), within, m)
        elif kind == "slot":
            self._expect(msg, "slot", {m}, ("going_down",), int(self._slot_deadline(m, msg["ts"], within) - msg["ts"]), m)
        elif kind == "failed":
            self._expect(msg, "failed", {m}, ("rollback",), within, m)
        # check: react posts a new check_request

    def _help_current(self, info: Dict[str, Any]) -> bool:
        """Whether the machine is still in the state the help was about."""
        s = self.state
        m = info.get("machine")
        kind = info.get("kind")
        p = s.phase.get(m)
        if kind in ("down", "rollback"):
            return p == DOWN and s.overdue.get(m) == info.get("timeout")
        if kind == "slot":
            if info.get("blocked") and not self.blocked_by(m):
                return False  # it was asked because the slot was blocked, and it no longer is
            return p == PENDING and s.approved is not None and self.open_slot() == (s.claims.get(m) or {}).get("slot")
        if kind == "failed":
            return p == FAILED
        if kind == "check":
            return p == AWAITING_CHECK
        if info.get("reason") == "condition":
            return p == PENDING
        svc = self._help_current_service(info)
        return bool(svc)

    def _overdue_live(self, machine: str) -> bool:
        """An overdue check of the machine is asked for and its deadline has not passed (a timed-out request
        can still be answered, but nobody is waiting for it any more)."""
        s = self.state
        live = {e.key[0] for e in s.expectations.values() if not e.closed and "check_result" in e.types}
        return any(s.check_requests[r]["kind"] == "overdue" and r in live for r in self.open_requests(machine))

    def _close_requests(self, machine: str, pred: Any) -> None:
        for rid, r in self.state.check_requests.items():
            if r["open"] and r["machine"] == machine and pred(r):
                r["open"] = False
                self._close(lambda e, rid=rid: e.key[0] == rid)

    def _close_helps(self, machine: str, kinds: Optional[Tuple[str, ...]], why: str) -> None:
        """Decision helps about a machine whose state has moved on are moot (of the given kinds; None: all)."""
        s = self.state
        for key in [k for k in s.open_helps if k[0] in DECISION_HELPS and k[1].split(":")[0] == machine
                    and (kinds is None or k[1].split(":")[1] in kinds)]:
            s.moot_helps[s.open_helps.pop(key)] = why

    def _help_subject(self, msg: Dict[str, Any], root: int) -> Dict[str, Any]:
        data = msg["data"]
        if self.is_planned_down(msg):
            return self.planned_down_subject(msg)
        if msg["from"] in self.names:
            return {"reason": "agent", "subject": msg["from"], "thread": root}
        reason = data.get("reason", "rounds")
        if reason == "budget":
            return {"reason": "budget", "subject": data["agent"]}
        if reason == "failed_checks":
            return {"reason": "failed_checks", "subject": data["machine"]}
        if reason in DECISION_HELPS:
            return {"reason": reason, "subject": f"{data['machine']}:{data['kind']}", "machine": data["machine"],
                    "kind": data["kind"], "timeout": data.get("timeout"), "blocked": bool(data.get("blocked_by")),
                    "services": data.get("services"), "move": data.get("move")}
        if reason == "job_missed":
            return {"reason": "job_missed", "subject": data["key"]}
        return {"reason": "rounds", "subject": str(data["thread"]), "thread": data["thread"]}

    def _expect_open_slot(self, msg: Dict[str, Any]) -> None:
        """When a slot opens, its holder is expected to start (going_down) in time."""
        slot = self.open_slot()
        if slot is None:
            return
        holder = self.state.leases[slot]
        if self.state.phase[holder] == PENDING:
            self._close(lambda e: e.key[1] == "slot")
            # A slot with an agreed start is expected to begin by its start, not by when it opened, and a
            # job window that holds it moves the start to the window's end.
            start = self.start_at(holder)
            begin = max(msg["ts"], start if start is not None else msg["ts"])
            deadline = self._slot_deadline(holder, begin, self.cfg.rules.slot_within_s)
            self._expect(msg, "slot", {holder}, ("going_down",), int(deadline - msg["ts"]), holder)

    def _slot_deadline(self, holder: str, begin: float, within: float) -> float:
        """When a slot that may start at `begin` is late: `within` later, moved past every job window that
        holds the slot meanwhile (a window that starts before the deadline counts too)."""
        mins = self.expected_minutes(holder)
        dur = min(mins, MAX_HOLD_MINUTES) * 60 + JOB_MARGIN_S
        deadline = begin + within
        if not slot_fits(self.cfg, holder, mins, begin):
            return deadline  # no job window can be avoided: the slot is late as usual
        for _ in range(20):
            moved = deadline
            for job in self.cfg.jobs:
                if holder not in job.machines:
                    continue
                for w0, w1 in job_windows(job, begin) + job_windows(job, begin + 86400):
                    if w0 < moved + dur and w1 + JOB_MARGIN_S > begin:
                        moved = max(moved, w1 + JOB_MARGIN_S + within)
            if moved == deadline:
                break
            deadline = moved
        return deadline

    def _move_back_deadline(self, machine: str, base: float) -> None:
        """The open back deadline of a down machine (after going_down or rollback) ends no earlier than
        back_within_s after `base`. A machine already overdue keeps its overdue Help."""
        if machine in self.state.overdue:
            return
        until = base + self.cfg.back_within_s(machine)
        for e in self.state.expectations.values():
            if not e.closed and e.machine == machine and e.key[1] in ("down", "rollback") and e.deadline < until:
                e.deadline = until
                e.anchor = base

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
        self.state.expectations[key] = Expectation(key, set(waiting), types, msg["ts"] + within_s, loose, machine,
                                                   anchor=msg["ts"])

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
                if mtype == "check_result" and msg["data"].get("service") is not None:
                    continue  # a service check is not a check of its host machine
                if e.machine is not None and self._machine_of(msg) != e.machine:
                    continue
            elif msg["re"] != e.key[0]:
                continue
            e.waiting.discard(sender)
            if not e.waiting:
                e.closed = True

    # ------------------------------------------------------------------- react

    def refusal_message(self, msg: Dict[str, Any], refusal: Refusal) -> Dict[str, Any]:
        attempt = {"type": msg["type"], "re": msg["re"], "data": msg["data"], "body": msg["body"][:2000]}
        re_id = refusal.re
        if re_id is None:
            # Repeated refusals of the same kind form one thread, so a loop reaches the round limit.
            re_id = self.state.last_refusal.get((msg["from"], refusal.rule))
        return draft(
            "refused",
            [msg["from"]],
            body=f"Refused ({refusal.rule}): {refusal.reason}.",
            re=re_id,
            data={"rule": refusal.rule, "reason": refusal.reason, "attempt": attempt, **refusal.data},
        )

    def _check_request(self, target: str, re_id: Optional[int], kind: str, body: str,
                       avoid: Optional[str] = None) -> Dict[str, Any]:
        """A check_request to the machine's checker, or to a substitute when the checker is lost (or `avoid`,
        one that did not answer); a help to the person when nobody can check it."""
        s = self.state
        checker = self.checker_now(target, first_try=(kind == "back"), avoid=avoid)
        if checker is None:
            return draft("help", [PERSON], body=f"Nobody is left to check {target}: every other machine is down or lost. "
                         'Answer with data.decision "wait" (ask again) or "skip" (its slot is released unchecked).',
                         re=re_id, data={"reason": "no_checker", "machine": target, "kind": "check"})
        data: Dict[str, Any] = {"machine": target, "attempt": s.check_attempts[target] + (0 if kind == "overdue" else 1),
                                "kind": kind}
        first = self.cfg.machine(target).checked_by
        if checker != first:
            data["substitute_for"] = first
            body += f" {first}, its checker, cannot: you check it instead."
        if kind == "overdue":
            data["overdue"] = True
        return draft("check_request", [checker], body=body, re=re_id, data=data,
                     expects={"from": [checker], "types": ["check_result"], "within_s": self.cfg.rules.check_within_s})

    def react(self, msg: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Messages the channel posts in reply to a logged and applied message."""
        s = self.state
        out: List[Dict[str, Any]] = []
        mtype = msg["type"]
        if s.stopped:
            return out
        if mtype == "back":
            m = msg["from"]
            out.append(self._check_request(m, msg["id"], "back",
                                           f"{m} is back. Check it from outside and post check_result with evidence."))
        if mtype == "timeout":
            out.extend(self._react_timeout(msg))
        if mtype == "approved":  # asked at once, so there is time to make them true
            for i, c in enumerate(self.cfg.conditions):
                out.append(draft("help", [PERSON, c.before], re=msg["id"],
                                 body=f"Before {c.before} starts: {c.text.strip()} Answer with data.decision \"confirmed\" once this is so, or \"skip\" "
                                      f"to leave {c.before} out today. {c.before} does not start before.",
                                 data={"reason": "condition", "machine": c.before, "kind": f"condition-{i}"}))
        if s.svc:
            out.extend(self._react_service(msg, asked=any(d["type"] == "help" for d in out)))
        if mtype == "answer":
            info = s.helps.get(msg["re"]) or {}
            m = info.get("machine")
            decision = msg["data"].get("decision")
            if (info.get("reason") in DECISION_HELPS and info.get("kind") == "check" and decision == "wait"
                    and m in s.phase and s.phase[m] == AWAITING_CHECK):
                out.append(self._check_request(m, msg["id"], "recheck",
                                               f"{m} still waits for its check. Check it from outside and post check_result with evidence."))
            if info.get("reason") in DECISION_HELPS and decision == "skip" and m in s.phase and s.phase[m] == SKIPPED:
                out.extend(self._reroute(m, msg["id"]))
                if (s.skipped_down.get(m) == "down" and not self._overdue_live(m)
                        and self.checker_now(m, first_try=False) is not None):
                    out.append(self._check_request(
                        m, msg["id"], "overdue",
                        f"{m} was skipped while down. Check it from outside and post check_result: if it is "
                        "unreachable it counts as lost, and the machines it holds back can go on."))
        if mtype == "agree" and s.approved is None and s.approve_requested != s.version:
            if len(s.leases) == len(self.cfg.slotted) and all(s.agreed.get(m) == s.version for m in self.cfg.slotted):
                warnings = self.warnings()
                lines, brief = self.approval_brief()
                body = "\n".join([f"All {len(self.cfg.slotted)} agents agreed on schedule version {s.version}."] + lines
                                  + ([f"Note: {'; '.join(warnings)}."] if warnings else []))
                if len(body) > BRIEF_MAX:
                    body = body[:BRIEF_MAX - 60] + "... (the rest is in data.machines and data.warnings)"
                out.append(
                    draft(
                        "approve_request",
                        [PERSON],
                        body=body,
                        data={"version": s.version, "schedule": self.schedule(), "warnings": warnings, **brief},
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
            if s.phase[m] == FAILED and s.failed_checks[m] >= self.cfg.rules.max_rounds and ("failed_checks", m) not in s.open_helps:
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

    def _react_timeout(self, msg: Dict[str, Any]) -> List[Dict[str, Any]]:
        """A missed deadline of a machine: ask its checker to look (when it has not come back) and ask the
        person to decide, wait or skip. Deadlines of the person or of agents' own requests get nothing."""
        s = self.state
        info = s.timeouts.get(msg["id"]) or {}
        kind, m = info.get("kind"), info.get("machine")
        if kind in SERVICE_TIMEOUTS:
            return self._react_service_timeout(msg, info)
        if kind not in ("down", "rollback", "slot", "failed", "check") or m not in s.phase:
            return []
        out: List[Dict[str, Any]] = []
        mins = int((msg["ts"] - s.down_ts.get(m, msg["ts"])) // 60)
        if info.get("held"):
            return []
        if kind in ("down", "rollback"):
            if s.phase[m] != DOWN:
                return []
            out.extend(self._reroute(m, msg["id"]))
            out.append(self._check_request(
                m, msg["id"], "overdue",
                f"{m} went down at {_hhmm(s.down_ts.get(m, msg['ts']))} UTC and has not come back after {mins} min. "
                "Check it from outside and post check_result; an unreachable result is expected and accepted."))
            seen = s.overdue_checks.get(m)
            found = ""
            if seen and seen.get("reachable") is False:
                found = f"The last check (message {seen['id']}) found it unreachable. "
            elif seen and seen.get("reachable") is True:
                found = f"The last check (message {seen['id']}) reached it, but it has not posted back. "
            elif seen:
                found = f"The last check (message {seen['id']}) did not say whether it was reachable. "
            body = (f"{m} went down at {_hhmm(s.down_ts.get(m, msg['ts']))} UTC and has not come back after {mins} min. "
                    f"{found}Its checker is asked to check it again. Answer with data.decision \"wait\" ({self.cfg.rules.overdue_wait_s // 60} "
                    "more minutes) or \"skip\" (its slot is released; it can still come back and be checked).")
        elif kind == "slot":
            if s.phase[m] != PENDING or self.open_slot() != (s.claims.get(m) or {}).get("slot"):
                return []
            lost = self.blocked_by(m)
            if lost:
                body = (f"{m}'s slot is open, but {', '.join(lost)} was skipped while down ({', '.join(lost)} is lost, or may "
                        f"still come back), and {m} may not go down while it is. Answer with data.decision \"skip\" "
                        f"({m} is not patched today) or \"wait\".")
            else:
                body = (f"{m}'s slot is open but it has not started. Answer with data.decision \"wait\" "
                        f"({self.cfg.rules.overdue_wait_s // 60} more minutes) or \"skip\" (it is not patched today).")
        elif kind == "failed":
            if s.phase[m] != FAILED:
                return []
            body = (f"{m} failed its check and has not rolled back. Answer with data.decision \"wait\" "
                    f"({self.cfg.rules.overdue_wait_s // 60} more minutes) or \"skip\" (its slot is released as it is).")
        else:
            if s.phase[m] == SKIPPED and s.skipped_down.get(m) == "down":
                # Skipped while down, and its overdue check went unanswered: ask again, a substitute if need be.
                silent = s.check_requests.get((s.timeouts.get(msg["id"]) or {}).get("for"), {}).get("checker")
                asked = [r for r in s.check_requests if s.check_requests[r]["machine"] == m
                         and s.check_requests[r]["kind"] == "overdue" and r > s.skip_id.get(m, 0)]
                if self._overdue_live(m) or len(asked) >= MAX_REASKS:
                    return []  # still held back: its related slots' Helps reach the person
                if self.checker_now(m, first_try=False, avoid=silent) is None:
                    return []
                return [self._check_request(
                    m, msg["id"], "overdue",
                    f"{m} was skipped while down and its last check was not posted. Check it from outside and post "
                    "check_result: if it is unreachable it counts as lost, and the machines it holds back can go on.",
                    avoid=silent)]
            if s.phase[m] != AWAITING_CHECK:
                return []
            body = (f"{m} is back but its check was not posted in time. Answer with data.decision \"wait\" (the check "
                    "is asked for again) or \"skip\" (its slot is released unchecked).")
        reason = "overdue" if kind in ("down", "rollback") else "timeout"
        if (reason, f"{m}:{kind}") not in s.open_helps:
            data: Dict[str, Any] = {"reason": reason, "machine": m, "kind": kind, "timeout": msg["id"]}
            if kind == "slot" and self.blocked_by(m):
                data["blocked_by"] = self.blocked_by(m)
            out.append(draft("help", [PERSON], body=body, re=msg["id"], data=data))
        return out

    def _reroute(self, lost: str, re_id: int) -> List[Dict[str, Any]]:
        """Open check requests that a lost or late machine was asked to answer go to a substitute."""
        s = self.state
        out = []
        for rid, r in sorted(s.check_requests.items()):
            if r["open"] and r["checker"] == lost and r["kind"] != "overdue" and s.phase.get(r["machine"]) == AWAITING_CHECK:
                out.append(self._check_request(r["machine"], re_id, "recheck",
                                               f"{r['machine']} waits for its check. Check it from outside and post check_result with evidence."))
        return out

    def resumed_draft(self, now: float, since: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """The channel's `resumed` message for a hub that serves this run again after it was not running from
        `since` (its last heartbeat or message; default: its last message) to `now`. None: nothing to resume (no
        messages, the run was stopped, no deadline is open) or the outage was shorter than RESUME_MIN_GAP_S (a
        quick restart moves nothing, so repeated restarts never keep a machine from going overdue). It goes to the
        person only, so no agent is woken or asked again for it; applying it moves every open deadline later by
        data.gap_s, the outage."""
        s = self.state
        open_ = sorted((e for e in s.expectations.values() if not e.closed), key=lambda e: (e.deadline, e.key))
        if not s.last_id or s.stopped or not open_:
            return None
        prev = s.last_ts
        since = prev if since is None else since
        gap_s = int(max(0.0, now - since))
        if gap_s < RESUME_MIN_GAP_S:
            return None
        late = [e for e in open_ if e.deadline <= now]
        moved = ", ".join(f"{e.key[1]}{f' ({e.machine})' if e.machine else ''}" for e in open_[:6])
        body = (f"The hub resumed this run at {_hhmm(now)} UTC; it was last running at {_hhmm(since)} UTC, so it was "
                f"not running for {_minutes(gap_s)} (its last message was at {_hhmm(prev)} UTC). Each open deadline "
                f"moves {_minutes(gap_s)} later, so time the hub was not running makes nobody overdue: "
                f"{moved}{', ...' if len(open_) > 6 else ''}.")
        if late:
            body += f" {len(late)} of them would have passed while the hub was not running."
        return draft("resumed", [PERSON], body=body,
                     data={"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now)), "previous_last_ts": prev,
                           "gap_s": gap_s,
                           "deadlines": [{"for": e.key[0], "kind": e.key[1], "machine": e.machine} for e in open_[:20]],
                           "would_have_passed": len(late)})

    def due(self, now: float) -> List[Dict[str, Any]]:
        """Timeouts for expectations whose deadline has passed, and jobs a down machine made miss."""
        if self.state.stopped:
            return []
        out = []
        for e in sorted(self.state.expectations.values(), key=lambda x: (x.deadline, x.key)):
            if e.closed or e.deadline > now:
                continue
            missing = sorted(e.waiting)
            special = self.service_timeout_draft(e) if self.state.svc else None
            if self.state.notes_key == e.key:
                special = ([ALL], f"No note from {', '.join(missing)} by {_hhmm(e.deadline)} UTC: slots may be "
                                  "claimed now (propose).")
            out.append(
                draft(
                    "timeout",
                    special[0] if special else [ALL],
                    body=special[1] if special else
                         (f"No {' or '.join(e.types)} about {e.machine} from {', '.join(missing)} in time."
                          if e.machine and e.machine not in missing else
                          f"No {' or '.join(e.types)} from {', '.join(missing)} in time."),
                    re=e.key[0],
                    data={"for": e.key[0], "kind": e.key[1], "missing": missing, "types": list(e.types),
                          "machine": e.machine},
                )
            )
        out.extend(self._missed_jobs(now))
        return out

    def _missed_jobs(self, now: float) -> List[Dict[str, Any]]:
        """A job whose window has ended while a machine it needs was down, by the log (going_down to back)."""
        s = self.state
        out = []
        if not s.first_ts:
            return out
        for job in self.cfg.jobs:
            for w0, w1 in job_windows(job, now):
                key = f"{job.name}|{_hhmm(w0)}|{int(w0 // 86400)}"
                if w1 > now or w0 < s.first_ts or key in s.jobs_reported:
                    continue
                down = [m for m in job.machines
                        if any(a < w1 and (b is None or b > w0) for a, b in s.down_spans.get(m, []))]
                if down:
                    out.append(draft(
                        "help", [PERSON] + job.machines,
                        body=f"{job.runs_on}'s {job.name} ({_hhmm(w0)}-{_hhmm(w1)} UTC) was missed: "
                             f"{', '.join(down)} was down during it.",
                        data={"reason": "job_missed", "job": job.name, "key": key, "down": down}))
        return out

    # ------------------------------------------------------------------- views

    def summary(self, now: Optional[float] = None) -> Dict[str, Any]:
        """The state as the agents see it. `now` (the channel's clock) only decides whether the grace after the last
        note has passed (notes_window, options mode); without it the log's last message time stands in."""
        s = self.state
        return {
            "version": s.version,
            "schedule": self.schedule(),
            "agreed": dict(s.agreed),
            "approve_requested": s.approve_requested,
            "approved": s.approved,
            "open_slot": self.open_slot(),
            "fixed_slots": self.fixed_slots(),
            **({"fixed_starts": fs} if (fs := {m.name: m.start for m in self.cfg.machines if m.start}) else {}),
            "phases": dict(s.phase),
            "down_reason": dict(s.down_reason),
            "down": self.down(),
            "check_attempts": dict(s.check_attempts),
            "failed_checks": dict(s.failed_checks),
            "rollbacks": dict(s.rollbacks),
            # Done, but on the old packages: rolled back and the re-check passed. Its updates stay pending.
            "rolled_back": sorted(m for m in self.names if s.phase[m] == DONE and s.rollbacks[m] > 0),
            "skipped": sorted(m for m in self.names if s.phase[m] == SKIPPED),
            **({"helpers": self.cfg.helpers} if self.cfg.helpers else {}),
            "lost": self.lost(),
            "skipped_down": dict(s.skipped_down),
            "after_skip": list(s.after_skip),
            # An agent's help names its machine too (the subject), so relay status and the console can fill in the
            # help id of a guests allowance (T1).
            "helps": [{"id": h, **{k: v for k, v in s.helps.get(h, {}).items() if k in ("reason", "machine", "kind", "guests", "guests_stopped", "planned")},
                       **({"machine": s.helps[h]["subject"]} if (s.helps.get(h) or {}).get("reason") == "agent" else {}),
                       # A planned down names its services, so its host's agent waits for the answer about them.
                       **({"services": list(s.helps[h]["services"])} if (s.helps.get(h) or {}).get("planned") else {})}
                      for h in sorted(s.open_helps.values())],
            "overdue": dict(s.overdue),
            "overdue_checks": copy.deepcopy(s.overdue_checks),
            "check_requests": [
                {"id": rid, "machine": r["machine"], "checker": r["checker"], "kind": r["kind"]}
                for rid, r in sorted(s.check_requests.items()) if r["open"]
            ],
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
            # Options mode: who has not posted a note yet, and when proposals open at the latest (None once open).
            **({"notes_window": ({"waiting_for": nw[0], "until": nw[1]}
                                 if (nw := self.notes_window(now)) is not None else None)}
               if self.cfg.rules.placement_data else {}),
            **({"services": self.services_summary(),
                "service_checks": [{"id": rid, "machine": r["machine"], "service": r["service"], "checker": r["checker"]}
                                   for rid, r in sorted(s.service_checks.items()) if r["open"]],
                "room": {m: max(0, self.push_room(m)) for m in self.names if self.capacity(m) > 0},
                "services_settled": self.services_settled(),
                "moves_closed": self.moves_closed(),
                "targets": {n: self.move_targets(n) for n, v in self.state.svc.items() if v["movable"]},
                "waivers": {m: list(v) for m, v in s.waivers.items()},
                "service_blockers": self.service_blockers()} if s.svc else {}),
            "last_id": s.last_id,
            "approved_at": s.approved_ts,
            "starts_at": {m: t for m in self.names if (t := self.start_at(m)) is not None},
            "pinned_starts": dict(s.pinned_starts),
            # Tool facts the agents' code put in their surveys, and the machines allowed to reboot with guests.
            "survey_facts": copy.deepcopy(s.survey_facts),
            "allow_reboot": list(s.allow_reboot),
            "reboot_blocked": list(s.reboot_blocked) if s.reboot_blocked is not None else None,
            "resumed": list(s.resumed),
            # The hub's time and message id of each machine's latest going_down or rollback: an agent's records with
            # seen >= down_msg[m] belong to that span.
            "down_since": dict(s.down_ts),
            "down_msg": dict(s.down_id),
            "expected_minutes": {m: self.expected_minutes(m) for m in self.names},
            # Options mode (Round 2 step 2): the minutes each machine's slot is projected to take, and the job windows
            # that would hold its slot (between which times a slot that opens waits, and until when).
            **({"slot_minutes": {m: self.projected_minutes(m) for m in self.names},
                # From the run's first message, not the clock: the state (and so the agents' turn key) never
                # changes just because time passes.
                "job_guards": {m: g for m in self.names if s.last_id and (g := self.job_guards(m, s.first_ts))}}
               if self.cfg.rules.placement_data else {}),
        }


def snapshot(referee: Referee) -> Dict[str, Any]:
    """Every field of the referee's state, as plain data, to compare a live state with a replayed one."""
    s = referee.state
    out: Dict[str, Any] = {}
    for k, v in vars(s).items():
        if k == "threads":
            v = {r: {"rounds": t.rounds, "parties": sorted(t.parties), "help_id": t.help_id,
                     "negotiators": sorted(t.negotiators)} for r, t in v.items()}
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


def _summary_held(summary: Dict[str, Any], machine: str) -> List[str]:
    """Movable services that hold `machine`, judged from the state summary (as the channel counts them)."""
    waived = (summary.get("waivers") or {}).get(machine, [])
    out = []
    for name, v in sorted((summary.get("services") or {}).items()):
        mv = v.get("move")
        if v["movable"] and name not in waived and (v["host"] == machine or v.get("stray") == machine
                                                     or (mv and machine in (mv["to"], mv["from"]))):
            out.append(name)
    return out


def may_act_summary(
    summary: Dict[str, Any], cfg: Config, machine: str, action: str, target: Optional[str] = None,
    service: Optional[str] = None,
) -> Tuple[bool, str]:
    """Whether `machine`'s agent may run `action` now, judged from the hub's state summary."""
    if summary.get("stopped"):
        return False, "the run was stopped"
    phase = summary["phases"].get(machine)
    reason = summary.get("down_reason", {}).get(machine)
    if action in ("post", "facts", "list_updates", "wait"):
        return True, ""
    if action == "apply_updates":
        if not (phase == DOWN and reason == "going_down"):
            return False, "apply_updates is allowed only in your own approved slot, after going_down"
        done = ((summary.get("tool") or {}).get("applied_in_slot") or {}).get(machine)
        if done:
            return False, (f"you already applied in this slot (action {done['action']} at {done['at'][11:16]} UTC, "
                           f"{'ok' if done.get('ok') else 'failed after changing the machine'}): do not apply again. "
                           "Reboot if your_machine_now.reboot_required, then post back; if it failed partway, post rollback")
        return True, ""
    if action == "reboot":
        if cfg.machine(machine).restart_with_apply and not (phase == DOWN and reason == "rollback"):
            # Its update step restarts it; a second restart would be a second outage of the hub.
            return False, f"apply_updates restarts {machine} itself; reboot only after a rollback"
        if phase == SKIPPED and _summary_held(summary, machine):
            return False, (f"{machine} still runs {', '.join(_summary_held(summary, machine))}: it is not rebooted while "
                           "it holds a service")
        if phase in (DOWN, SKIPPED):
            return True, ""
        return False, "reboot is allowed only while your machine is down in its own slot"
    if action == "rollback":
        if phase == DOWN and reason == "rollback":
            return True, ""
        return False, "post rollback on the channel before rolling back"
    if action == "start_service":
        svc = (summary.get("services") or {}).get(service)
        if svc is None:
            return False, "start_service needs args.service, a service of this run"
        mv = svc.get("move")
        if mv is None or mv["to"] != machine:
            return False, (f"no move of {service} to {machine} is open: wait for move_service"
                           + (f" (or post move_back first: {service} is yours)" if svc["home"] == machine else ""))
        if mv.get("moved"):
            return False, f"{service} on {machine} was already reported (service_moved)"
        return True, ""
    if action == "check" and service is not None:
        if target is None or target not in cfg.names:
            return False, f"check of a service needs args.target, the machine that runs {service} now"
        asked = [r["checker"] for r in summary.get("service_checks", []) if r["machine"] == target and r["service"] == service]
        if machine not in asked:
            return False, (f"you do not check {service} on {target}" + (f"; {', '.join(asked)} does" if asked else
                           "; nobody asked for that check"))
        return True, ""
    if action == "check":
        if target is None or target not in cfg.names:
            return False, "check needs args.target, a machine"
        asked = [r["checker"] for r in summary.get("check_requests", []) if r["machine"] == target]
        if cfg.machine(target).checked_by != machine and machine not in asked:
            who = ", ".join(sorted(set(asked))) or cfg.machine(target).checked_by
            return False, f"you do not check {target}; {who} does"
        return True, ""
    return False, f"unknown action {action}"


def may_act(referee: Referee, machine: str, action: str, target: Optional[str] = None) -> Tuple[bool, str]:
    return may_act_summary(referee.summary(), referee.cfg, machine, action, target)
