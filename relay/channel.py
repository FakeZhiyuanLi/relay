"""The channel: the log plus the referee, behind one lock.

`Channel.post` is the only way a message enters the log. It validates the shape, asks the referee whether
the message breaks a rule, logs either the message or a `refused` reply, applies what it logged, and logs
the channel's own reactions (check requests, approval requests, help). `Channel.tick` turns missed
deadlines into `timeout` messages. Waiters (long polls, the event stream) are woken on every append.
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


class Channel:
    def __init__(self, cfg: Config, store: Store, run: str, clock: Clock = time.time, config_text: str = "") -> None:
        self.cfg = cfg
        self.store = store
        self.run = run
        self.clock = clock
        self.referee = Referee(cfg)
        self.cond = threading.Condition()
        self.closed = False
        store.ensure_run(run, utc_iso(clock()), config_text)
        for msg in store.messages(run):
            self.referee.apply(msg)

    @property
    def last_id(self) -> int:
        return self.referee.state.last_id

    def _now(self) -> float:
        # Never let time run backwards inside a run, so deadlines and `at` stay ordered.
        return max(self.clock(), self.referee.state.last_ts)

    def _log(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        ts = self._now()
        logged = self.store.append(self.run, utc_iso(ts), ts, msg)
        self.referee.apply(logged)
        return logged

    def _log_with_reactions(self, msg: Dict[str, Any]) -> List[Dict[str, Any]]:
        out = [self._log(msg)]
        queue = list(out)
        while queue:
            current = queue.pop(0)
            for d in self.referee.react(current):
                logged = self._log(d)
                out.append(logged)
                queue.append(logged)
        return out

    def post(self, raw: Any, sender: str) -> Dict[str, Any]:
        """Submit a message from `sender` (a machine name or "person").

        Returns {"accepted": bool, "message": the logged message or the refusal, "derived": [...]}.
        Raises InvalidMessage for a malformed message, after recording it as a reject.
        """
        with self.cond:
            try:
                msg = normalize(raw, sender, self.cfg.names)
                refusal = self.referee.check(msg)
            except InvalidMessage as e:
                excerpt = json.dumps(raw, ensure_ascii=False, default=str)[:500] if raw is not None else ""
                self.store.reject(self.run, utc_iso(self._now()), sender, str(e), excerpt)
                raise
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
            out: List[Dict[str, Any]] = []
            for d in self.referee.due(self._now()):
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
                found = [m for m in self.store.messages(self.run, after, limit) if visible_to(m, who)]
                if found:
                    return found
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return []
                # Skip ahead past messages the caller cannot see, so the scan stays short.
                after = max(after, self.last_id)
                self.cond.wait(remaining)

    def close(self) -> None:
        """Wake every waiter and stop answering reads (the hub is shutting down)."""
        with self.cond:
            self.closed = True
            self.cond.notify_all()

    def state(self) -> Dict[str, Any]:
        with self.cond:
            out = self.referee.summary()
            out["run"] = self.run
            return out


def replay_state(cfg: Config, messages: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The state a fresh referee reaches from `messages`. Used by agents and tests."""
    ref = Referee(cfg)
    for m in messages:
        ref.apply(m)
    return ref.summary()


def new_run_name(now: Optional[float] = None) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now if now is not None else time.time()))
