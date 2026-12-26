"""The practice day's hub on j8: the hub's rules in JavaScript (hubs/j8/), run by 0x00 Community's j8 engine.

`J8Channel` stands where the simulation has its channel. The hub is a program of its own: every call goes to it over
HTTP (POST /practice), and the approval app and the relay commands use the same hub at the same address. A trial, for
practice days only: a real day runs on relay/hub.py.
"""

from __future__ import annotations

import dataclasses
import http.client
import json
import os
import secrets
import subprocess
import time
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional

from .channel import ChannelClosed
from .config import Config
from .protocol import InvalidMessage
from .store import Store

HERE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "hubs", "j8")
PROGRAM = os.path.join(HERE, "target", "release", "relay-hub-j8")
TIMEOUT_S = 30.0
IDLE_S = 5.0  # the program closes a connection that is silent for 20 s, so a call after a pause takes a new one


def config_data(cfg: Config) -> Dict[str, Any]:
    """The checked config as plain data, every default filled in (hubs/j8/js/config.js)."""
    return {"machines": [dataclasses.asdict(m) for m in cfg.machines], "rules": dataclasses.asdict(cfg.rules),
            "jobs": [dataclasses.asdict(j) for j in cfg.jobs], "services": [dataclasses.asdict(s) for s in cfg.services],
            "conditions": [dataclasses.asdict(c) for c in cfg.conditions],
            "reasoning": cfg.console.reasoning}


class J8Process:
    """The hub program, for as long as this object (or this process) lives. `start` is its first line of input."""

    def __init__(self, program: str, start: Dict[str, Any], helper: Optional[List[str]] = None, env: Optional[Dict[str, str]] = None) -> None:
        """`helper`: the command the program may ask things of; it and the program get `env`."""
        if not os.path.exists(program):
            raise ValueError(f"{program} does not exist; build it: cd hubs/j8 && cargo build --release --locked")
        self._driver = secrets.token_urlsafe(24)
        self._http: Optional[http.client.HTTPConnection] = None
        self.host = start["listen"][0]
        self._process = subprocess.Popen([program, "--js", os.path.join(HERE, "js"), *(["--helper", *helper] if helper else [])], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                         env={"LANG": "en_US.UTF-8", **(env or {})}, text=True, encoding="utf-8", bufsize=1,
                                         start_new_session=True)  # Ctrl-C is for this process, which ends the program
        self._process.stdin.write(json.dumps({**start, "driver": self._driver}) + "\n")
        self._process.stdin.flush()
        line = self._process.stdout.readline()  # it exits, and the pipe ends, when it cannot start
        try:
            self.said = json.loads(line)  # more than the port on a real day (relay/hub_j8.py)
            self.port = int(self.said["port"])
        except (ValueError, KeyError, TypeError):
            self.stop()
            raise OSError(f"the j8 hub did not start: {line.strip() or 'see its error above'}") from None
        self._http = http.client.HTTPConnection(self.host, self.port, timeout=TIMEOUT_S)
        self._used = time.monotonic()

    @property
    def pid(self) -> int:
        return self._process.pid

    def answer(self, op: Dict[str, Any]) -> Dict[str, Any]:
        """One step of the simulation: {"ok": result} or {"error": {"type", "text"}}."""
        if time.monotonic() - self._used > IDLE_S:
            self._http.close()  # the request opens it again
        self._http.request("POST", "/practice", json.dumps(op), {"Authorization": f"Bearer {self._driver}"})
        response = self._http.getresponse()
        text = response.read()
        self._used = time.monotonic()
        if response.status != 200:
            raise RuntimeError(f"the j8 hub answered {response.status} to {op['op']}: {text[:300]!r}")
        return json.loads(text)

    def call(self, op: Dict[str, Any]) -> Any:
        """One step's result; raises what the Python channel would."""
        out = self.answer(op)
        if "error" in out:
            raise {"InvalidMessage": InvalidMessage, "ChannelClosed": ChannelClosed}[out["error"]["type"]](out["error"]["text"])
        return out["ok"]

    def check(self) -> None:
        """Raises when the program has ended by itself."""
        if self._process.poll() is not None:
            raise OSError("the hub on j8 has ended")

    def close(self) -> None:
        """End the hub after a last heartbeat, as Hub.shutdown does."""
        try:
            self.call({"op": "close", "now": time.time()})
        except (OSError, http.client.HTTPException, RuntimeError):
            pass  # it is gone already
        self.stop()

    def stop(self) -> None:
        if self._http is not None:
            self._http.close()
        self._process.stdin.close()  # it ends when its input does
        try:
            self._process.wait(5.0)
        except subprocess.TimeoutExpired:
            self._process.kill()
            self._process.wait()
        self._process.stdout.close()


class J8Channel:
    """The part of Channel that the simulation uses (simrun.py, practice.py)."""

    def __init__(self, program: str, listen: List[Any], tokens_path: str, page_origin: Optional[str], cfg: Config, store: Store,
                 run: str, clock: Callable[[], float], config_text: str) -> None:
        self.cfg = cfg
        self.store = store  # the same file; this process only reads it
        self.run = run
        self.clock = clock
        with open(tokens_path, "r", encoding="utf-8") as f:
            tokens = json.load(f)
        self.hub = J8Process(program, {"config": config_data(cfg), "config_text": config_text, "run": run, "db": store.path, "now": clock(),
                                       "tokens": tokens, "listen": listen, "page_origin": page_origin})

    def _call(self, op: str, **fields: Any) -> Any:
        return self.hub.call({"op": op, "now": self.clock(), **fields})

    def post(self, raw: Any, sender: str) -> Dict[str, Any]:
        return self._call("post", raw=raw, who=sender)

    def tick(self) -> List[Dict[str, Any]]:
        return self._call("tick")

    def read(self, who: str, after: int = 0, wait: float = 0.0, limit: int = 500) -> List[Dict[str, Any]]:
        return self._call("read", who=who, after=after, limit=limit)

    def state(self) -> Dict[str, Any]:
        return self._call("state")

    def log_action(self, who: str, record: Dict[str, Any]) -> Dict[str, Any]:
        return self._call("log_action", who=who, record=record)

    def actions(self, who: str) -> List[Dict[str, Any]]:
        return self._call("actions", who=who)

    @property
    def last_id(self) -> int:
        return self._call("view")["last_id"]

    @property
    def referee(self) -> Any:
        """What the simulation reads of the referee, as it is now (a new copy each time)."""
        v = self._call("view")
        open_ = {i: SimpleNamespace(deadline=d, closed=False) for i, d in enumerate(v["deadlines"])}
        state = SimpleNamespace(phase=v["phase"], stopped=v["stopped"], rollbacks=v["rollbacks"], svc=v["svc"], waivers=v["waivers"],
                                moves={int(k): m for k, m in v["moves"].items()}, notes_open_at=v["notes_open_at"], expectations=open_)
        return SimpleNamespace(state=state, services_settled=lambda: v["services_settled"])

    def shutdown(self) -> None:
        """End the hub, after a last heartbeat, as Hub.shutdown does."""
        try:
            self._call("close")
        except (OSError, http.client.HTTPException, RuntimeError):
            pass  # it is gone already
        self.hub.stop()
