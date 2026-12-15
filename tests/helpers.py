"""Shared test fixtures: a small config, a controllable clock and a channel on an in-memory log."""

from __future__ import annotations

import os
import sys
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from relay.channel import Channel  # noqa: E402
from relay.config import loads  # noqa: E402
from relay.store import Store  # noqa: E402

FIVE = """
[rules]
max_rounds = 3
message_budget = 40
check_within_s = 600
back_within_s = 1200
approve_within_s = 1800

[[machine]]
name = "rack1"
production = true
checked_by = "vps1"
depends_on = ["vps1", "ms1"]

[[machine]]
name = "vps1"
production = true
checked_by = "rack1"
depends_on = ["ms1"]

[[machine]]
name = "rack2"
checked_by = "rack-laptop"
depends_on = ["ms1"]

[[machine]]
name = "rack-laptop"
checked_by = "rack2"
depends_on = ["ms1"]

[[machine]]
name = "ms1"
checked_by = "rack1"
"""

# The order the agents are expected to reach (never given to them).
ORDER = ["rack2", "rack-laptop", "vps1", "rack1", "ms1"]


class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


def config(text: str = FIVE, **rules: Any):
    cfg = loads(text)
    for k, v in rules.items():
        setattr(cfg.rules, k, v)
    return cfg


def channel(cfg=None, store: Optional[Store] = None, run: str = "test", clock: Optional[Clock] = None) -> Channel:
    return Channel(cfg or config(), store or Store(":memory:"), run, clock=clock or Clock())


class Script:
    """Drives a channel with short calls, as scripted agents would."""

    def __init__(self, ch: Channel) -> None:
        self.ch = ch

    def send(self, who: str, mtype: str, to: Optional[List[str]] = None, **fields: Any) -> Dict[str, Any]:
        msg: Dict[str, Any] = {"type": mtype, "to": to or ["all"]}
        msg.update(fields)
        return self.ch.post(msg, who)

    def ok(self, who: str, mtype: str, **fields: Any) -> Dict[str, Any]:
        out = self.send(who, mtype, **fields)
        if not out["accepted"]:
            raise AssertionError(f"{who} {mtype} was refused: {out['message']['data']}")
        return out

    def refused(self, who: str, mtype: str, rule: str, **fields: Any) -> Dict[str, Any]:
        out = self.send(who, mtype, **fields)
        if out["accepted"]:
            raise AssertionError(f"{who} {mtype} was accepted; expected refusal by {rule}")
        got = out["message"]["data"]["rule"]
        if got != rule:
            raise AssertionError(f"{who} {mtype} refused by {got} ({out['message']['data']['reason']}), expected {rule}")
        return out

    def schedule(self, order: List[str] = ORDER) -> int:
        """Every machine claims its slot in `order`, then all agree. Returns the version."""
        for i, m in enumerate(order, start=1):
            self.ok(m, "propose", data={"slot": i})
        v = self.ch.state()["version"]
        for m in order:
            self.ok(m, "agree", data={"version": v})
        return v

    def approve(self, version: int) -> Dict[str, Any]:
        return self.ok("person", "approved", data={"version": version})

    def scheduled_and_approved(self, order: List[str] = ORDER) -> int:
        v = self.schedule(order)
        self.approve(v)
        return v

    def checker(self, machine: str) -> str:
        return self.ch.cfg.machine(machine).checked_by

    def patch(self, machine: str, passes: bool = True) -> None:
        """One machine's slot: going_down, back, then its checker's result."""
        self.ok(machine, "going_down")
        out = self.ok(machine, "back")
        req = [d for d in out["derived"] if d["type"] == "check_request"]
        assert req, "back should produce a check_request"
        self.ok(
            self.checker(machine),
            "check_result",
            re=req[0]["id"],
            data={"machine": machine, "pass": passes, "evidence": {"http": 200 if passes else 502}},
        )
