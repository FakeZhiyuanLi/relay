"""The channel: the log plus the referee, behind one lock.

`Channel.post` is the only way a message enters the log. It validates the shape, asks the referee whether
the message breaks a rule, logs either the message or a `refused` reply, applies what it logged, and logs
the channel's own reactions (check requests, approval requests, help). A message and its reactions are
written in one transaction: if any write fails, none is kept and the referee is rebuilt from the log.
`Channel.tick` turns missed deadlines into `timeout` messages and records the hub's heartbeat (at most every
ALIVE_EVERY_S, in the store, not in the log); `Channel.resume`, when a hub serves a run again after it was not running
for RESUME_MIN_GAP_S or more, moves each open deadline later by exactly that time, so the time the hub was not running
never makes anybody overdue. Waiters (long polls, the event stream) are woken on every append.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .config import Config
from .protocol import InvalidMessage, normalize, utc_iso, visible_to
from .rules import Referee, apply_opened_change
from .store import Store

Clock = Callable[[], float]

# Refusals that are answered but not logged, so a looping agent cannot grow the log without limit.
# They are recorded in the rejects table instead.
UNLOGGED_RULES = ("budget", "stopped")
# The hub's heartbeat (Store.alive) is written at most this often by the tick loop: a resume measures the time the
# hub was not running from it, so it may count up to this much of running time too.
ALIVE_EVERY_S = 30.0


class ChannelClosed(RuntimeError):
    pass


class ConfigMismatch(RuntimeError):
    """The run was started with different machines or rules; replaying it under this config would lie."""


def _pinned(cfg: Config) -> Dict[str, Any]:
    out = {"machines": [vars(m) for m in cfg.machines], "rules": vars(cfg.rules), "jobs": [vars(j) for j in cfg.jobs]}
    if cfg.services:  # only then, so runs from before services resume as they were
        out["services"] = [vars(s) for s in cfg.services]
    if cfg.conditions:
        out["conditions"] = [vars(c) for c in cfg.conditions]
    return out


class Channel:
    def __init__(self, cfg: Config, store: Store, run: str, clock: Clock = time.time, config_text: str = "") -> None:
        self.cfg = cfg
        self.store = store
        self.run = run
        self.clock = clock
        self.cond = threading.Condition()
        self.closed = False
        self._alive_written: Optional[float] = None  # the heartbeat this channel last wrote (Store.alive)
        stored = store.ensure_run(run, utc_iso(clock()), config_text)
        if stored and config_text and stored != config_text:
            from .config import loads

            if _pinned(loads(stored)) != _pinned(cfg):
                raise ConfigMismatch(
                    f"run {run} was started with other machines or rules; start a new run or restore its config"
                )
        # Tool facts from the agents' action records (their code, not their models): every apply_updates that may
        # have opened a change on its machine, per agent. Kept beside the referee, never in its replayed state.
        self._applies: Dict[str, List[Dict[str, Any]]] = {}
        for rec in store.actions(run):
            self._index_action(rec["agent"], rec.get("ts", 0.0), rec)
        self.referee = self._replay()

    def _index_action(self, who: str, ts: float, rec: Dict[str, Any]) -> None:
        if rec.get("action") == "apply_updates" and apply_opened_change(rec):
            self._applies.setdefault(who, []).append(
                {"action": rec.get("id"), "ts": ts, "at": utc_iso(ts), "ok": bool(rec.get("ok"))})

    def applied_in_slot(self) -> Dict[str, Dict[str, Any]]:
        """Machines down for their slot (going_down) whose agent already ran an apply_updates that may have changed
        them since that going_down: {machine: {action, ts, at, ok}}, the first such apply record."""
        st = self.referee.state
        out = {}
        for m, recs in self._applies.items():
            if st.phase.get(m) == "down" and st.down_reason.get(m) == "going_down":
                since = st.down_ts.get(m, 0.0)
                mine = [r for r in recs if r["ts"] >= since]
                if mine:
                    out[m] = mine[0]
        return out

    def _replay(self) -> Referee:
        ref = Referee(self.cfg)
        for msg in self.store.messages(self.run):
            ref.apply(msg)
        return ref

    @property
    def last_id(self) -> int:
        return self.referee.state.last_id

    def _log(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        ts = self.clock()
        logged = self.store.append(self.run, utc_iso(ts), ts, msg)
        self.referee.apply(logged)
        return logged

    def _log_with_reactions(self, msg: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Log `msg` and every reaction in one transaction. On failure nothing is kept."""
        try:
            with self.store.transaction():
                out = [self._log(msg)]
                queue = list(out)
                while queue:
                    current = queue.pop(0)
                    for d in self.referee.react(current):
                        logged = self._log(d)
                        out.append(logged)
                        queue.append(logged)
        except BaseException:
            # The referee may hold messages the database rolled back: rebuild it from the log.
            self.referee = self._replay()
            raise
        return out

    def _reject(self, sender: str, error: str, raw: Any) -> None:
        try:
            excerpt = json.dumps(raw, ensure_ascii=True, default=str)[:500] if raw is not None else ""
        except (TypeError, ValueError):
            excerpt = repr(raw)[:500]
        self.store.reject(self.run, utc_iso(self.clock()), sender, error, excerpt)

    def post(self, raw: Any, sender: str) -> Dict[str, Any]:
        """Submit a message from `sender` (a machine name or "person").

        Returns {"accepted": bool, "message": the logged message or the refusal, "derived": [...]}.
        Raises InvalidMessage for a malformed message, after recording it as a reject.
        """
        with self.cond:
            if self.closed:
                raise ChannelClosed("the hub is shutting down")
            try:
                msg = normalize(raw, sender, self.cfg.names, self.cfg.rules.placement_data)
                # An objection or evidence that names a machine or a schedule version instead of a message
                # replies to that machine's claim or that version's proposal; the log keeps a plain re.
                msg["re"] = self.referee.resolve_re(msg)
                refusal = self.referee.check(msg, now=self.clock())
            except InvalidMessage as e:
                self._reject(sender, str(e), raw)
                raise
            if refusal is not None and refusal.rule in UNLOGGED_RULES:
                self._reject(sender, f"refused ({refusal.rule}): {refusal.reason}", raw)
                note = self.referee.refusal_message(msg, refusal)
                note.update({"id": None, "run": self.run, "at": utc_iso(self.clock())})
                return {"accepted": False, "message": note, "derived": []}
            if refusal is not None:
                logged = self._log_with_reactions(self.referee.refusal_message(msg, refusal))
                accepted = False
            else:
                logged = self._log_with_reactions(msg)
                accepted = True
            self.cond.notify_all()
            return {"accepted": accepted, "message": logged[0], "derived": logged[1:]}

    def heartbeat(self, force: bool = False) -> None:
        """Record in the store that the hub serving this run is running now (at most every ALIVE_EVERY_S unless
        `force`). Not a channel message: a later resume measures the time the hub was not running from it."""
        now = self.clock()
        if force or self._alive_written is None or not (0 <= now - self._alive_written < ALIVE_EVERY_S):
            self.store.set_alive(self.run, now)
            self._alive_written = now

    def tick(self) -> List[Dict[str, Any]]:
        """Post timeouts for missed deadlines, and record the hub's heartbeat. Call about once a second."""
        with self.cond:
            if self.closed:
                return []
            out: List[Dict[str, Any]] = []
            for d in self.referee.due(self.clock()):
                out.extend(self._log_with_reactions(d))
            if out:
                self.cond.notify_all()
            self.heartbeat()  # after the timeouts, so a failed write never holds one back (the tick loop shows it)
            return out

    def not_running_since(self) -> float:
        """When the hub serving this run was last known to run: its latest heartbeat (Store.alive) or its latest
        message, whichever is later (it logged that message, so it was running then). A log from before heartbeats
        has none: then its latest message."""
        alive = self.store.alive_at(self.run)
        last = self.referee.state.last_ts
        return last if alive is None else max(alive, last)

    def resume(self) -> Optional[Dict[str, Any]]:
        """Log the channel's `resumed` message when a hub starts serving a run that has open deadlines and was not
        running for RESUME_MIN_GAP_S or more (ms1, which hosts it, restarted for its update, say): nobody could post
        meanwhile, so each open deadline moves later by exactly that time (gap_s, from the heartbeat) instead of
        firing at the first tick. A shorter restart posts nothing and moves nothing. Call it before the first tick
        and before taking messages; it records a heartbeat. Returns the logged message, or None."""
        with self.cond:
            if self.closed:
                return None
            now = self.clock()
            d = self.referee.resumed_draft(now, since=self.not_running_since())
            res = None
            if d is not None:
                res = self._log_with_reactions(d)[0]
                self.cond.notify_all()
            self.heartbeat(force=True)
            return res

    def read(self, who: str, after: int = 0, wait: float = 0.0, limit: int = 500) -> List[Dict[str, Any]]:
        """Messages after `after` that `who` may see, waiting up to `wait` seconds for one."""
        deadline = time.monotonic() + max(0.0, wait)
        with self.cond:
            while True:
                if self.closed:
                    return []
                # Scan forward in pages; skip only rows that were actually looked at.
                while True:
                    rows = self.store.messages(self.run, after, limit)
                    found = [m for m in rows if visible_to(m, who)]
                    if found:
                        return found
                    if not rows:
                        break
                    after = rows[-1]["id"]
                    if len(rows) < limit:
                        break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                self.cond.wait(remaining)

    def close(self) -> None:
        """Stop taking messages, wake every waiter. Waits for a post in progress to finish. Records a last heartbeat,
        so a later resume measures from the stop."""
        with self.cond:
            if not self.closed:
                try:
                    self.heartbeat(force=True)
                except Exception:  # a closed store: the last tick's heartbeat stands
                    pass
            self.closed = True
            self.cond.notify_all()

    def state(self) -> Dict[str, Any]:
        with self.cond:
            out = self.referee.summary(now=self.clock())
            out["run"] = self.run
            # Not from the log: facts from the agents' action records (a replay of the messages has none).
            out["tool"] = {"applied_in_slot": self.applied_in_slot()}
            return out

    # ---- action records (an agent's own actions on its machine; not channel messages)

    def log_action(self, who: str, record: Dict[str, Any]) -> Dict[str, Any]:
        if who not in self.cfg.names:
            raise InvalidMessage("only agents record actions")
        if not isinstance(record, dict) or not isinstance(record.get("action"), str):
            raise InvalidMessage("an action record needs an action")
        text = json.dumps(record, ensure_ascii=True, default=str)
        if len(text) > 8192:
            raise InvalidMessage("an action record is larger than 8 KB")
        ts = self.clock()
        with self.cond:
            rid = self.store.append_action(self.run, who, utc_iso(ts), ts, record)
            self._index_action(who, ts, {**record, "id": rid})
        return {"id": rid}

    def actions(self, who: str) -> List[Dict[str, Any]]:
        agent = None if who in ("person", "console") else who
        return self.store.actions(self.run, agent)


def replay_state(cfg: Config, messages: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The state a fresh referee reaches from `messages`. Used by agents and tests."""
    ref = Referee(cfg)
    for m in messages:
        ref.apply(m)
    return ref.summary()


def new_run_name(now: Optional[float] = None) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now if now is not None else time.time()))
