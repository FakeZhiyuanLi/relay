"""The channel: the log plus the referee, behind one lock.

`Channel.post` is the only way a message enters the log. It validates the shape, asks the referee whether
the message breaks a rule, logs either the message or a `refused` reply, applies what it logged, and logs
the channel's own reactions (check requests, approval requests, help). A message and its reactions are
written in one transaction: if any write fails, none is kept and the referee is rebuilt from the log.
`Channel.tick` turns missed deadlines into `timeout` messages. Waiters (long polls, the event stream) are
woken on every append.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from .config import Config
from .protocol import InvalidMessage, normalize, utc_iso, visible_to
from .rules import Referee
from .store import Store

Clock = Callable[[], float]

# Refusals that are answered but not logged, so a looping agent cannot grow the log without limit.
# They are recorded in the rejects table instead.
UNLOGGED_RULES = ("budget", "stopped")


class ChannelClosed(RuntimeError):
    pass


class ConfigMismatch(RuntimeError):
    """The run was started with different machines or rules; replaying it under this config would lie."""


def _pinned(cfg: Config) -> Dict[str, Any]:
    out = {"machines": [vars(m) for m in cfg.machines], "rules": vars(cfg.rules), "jobs": [vars(j) for j in cfg.jobs]}
    if cfg.services:  # only then, so runs from before services resume as they were
        out["services"] = [vars(s) for s in cfg.services]
    return out


class Channel:
    def __init__(self, cfg: Config, store: Store, run: str, clock: Clock = time.time, config_text: str = "") -> None:
        self.cfg = cfg
        self.store = store
        self.run = run
        self.clock = clock
        self.cond = threading.Condition()
        self.closed = False
        stored = store.ensure_run(run, utc_iso(clock()), config_text)
        if stored and config_text and stored != config_text:
            from .config import loads

            if _pinned(loads(stored)) != _pinned(cfg):
                raise ConfigMismatch(
                    f"run {run} was started with other machines or rules; start a new run or restore its config"
                )
        self.referee = self._replay()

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
                msg = normalize(raw, sender, self.cfg.names)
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

    def tick(self) -> List[Dict[str, Any]]:
        """Post timeouts for missed deadlines. Call about once a second."""
        with self.cond:
            if self.closed:
                return []
            out: List[Dict[str, Any]] = []
            for d in self.referee.due(self.clock()):
                out.extend(self._log_with_reactions(d))
            if out:
                self.cond.notify_all()
            return out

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
        """Stop taking messages, wake every waiter. Waits for a post in progress to finish."""
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def state(self) -> Dict[str, Any]:
        with self.cond:
            out = self.referee.summary()
            out["run"] = self.run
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
        rid = self.store.append_action(self.run, who, utc_iso(ts), ts, record)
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
