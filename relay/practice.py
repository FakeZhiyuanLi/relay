"""`relay practice`: a simulated patch day that waits for a real person.

The agents, the machines and the clock are the simulator's (scripted model, nothing real is touched). Only the
person is real: the day stops at each approval request and each help until someone approves or answers through the
hub's HTTP API, as on the real day (`relay approve`, or the approval app in apps/). While it waits, simulated time
stands still, so no deadline passes.
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import threading
import time
from functools import partial
from typing import Any, Callable, Dict, List, Optional, Tuple

from .channel import Channel
from .config import loads
from .hub import Hub, Tokens, _Handler
from .protocol import PERSON
from .scripted import ScriptedModel
from .sim import SimWorld
from .simrun import READ_CHECK_S, SCENARIOS, SimResult, check_pending, run_sim, scenario_config_text
from .store import Store

CONFIG_HEAD = "# Written by `relay practice`: a simulated day; nothing here reaches a real machine."
LOCK = "practice.lock"  # held while a day runs, so a second one cannot replace its config
RUN_PREFIX = "practice-"  # the approval app shows its practice banner for these runs
POLL_S = 0.2


class _PageHandler(_Handler):
    """Lets pages of one other origin use the hub, with a token as always. The approval app's j8 build needs it: its
    page asks the hub itself. Only a practice day can offer this; a real hub has no such setting."""

    def _from_page(self) -> bool:
        origin = self.hub.page_origin  # type: ignore[attr-defined]
        headers = getattr(self, "headers", None)  # none when the request could not be read
        return origin is not None and headers is not None and headers.get("Origin") == origin

    def end_headers(self) -> None:
        if self._from_page():
            self.send_header("Access-Control-Allow-Origin", self.headers["Origin"])
            self.send_header("Vary", "Origin")
        super().end_headers()

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204 if self._from_page() else 403)
        if self._from_page():
            self.send_header("Access-Control-Allow-Methods", "GET, POST")
            self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()


class PracticeHub(Hub):
    """The hub without its own ticker: the simulation ticks the channel, and only while its hub machine is up."""

    handler = _PageHandler
    page_origin: Optional[str] = None

    def _tick_loop(self) -> None:
        self._stop.wait()


class WaitingPerson:
    """Stands where the simulator's automatic person does, and waits for a real one (see run_sim's `person`)."""

    def __init__(self, channel: Channel, say: Callable[[str], None], stopped: threading.Event) -> None:
        self.channel = channel
        self.say = say
        self.stopped = stopped
        self.wake_at: Optional[float] = None
        self._last_id = 0
        self._helps: Dict[int, Dict[str, Any]] = {}

    @property
    def interventions(self) -> List[Dict[str, Any]]:
        """What the person did, from the log: they may answer before the day notices it is waiting for them."""
        kinds = {"approved": "approve", "answer": "answer", "stop": "stop"}
        return [{"kind": kinds[m["type"]], "id": m["id"], "accepted": True}
                for m in self.channel.store.messages(self.channel.run) if m["from"] == PERSON and m["type"] in kinds]

    def _waiting_for(self) -> Optional[Tuple[str, int]]:
        """What the day needs from the person now: ("approve", version) or ("answer", help id). A help that announces
        a check waits for its result first, as on a real day, and the day goes on until then."""
        self.wake_at = None
        state = self.channel.state()
        if state["stopped"]:
            return None
        # A proposal after the request replaces the plan: the hub then takes no approval until the agents ask again.
        if state["approve_requested"] == state["version"] and not state["approved"]:
            return "approve", state["approve_requested"]
        for m in self.channel.read(PERSON, after=self._last_id, wait=0.0, limit=100000):
            self._last_id = m["id"]
            if m["type"] == "help" and PERSON in m["to"]:
                self._helps[m["id"]] = m
        for help_id in state["help_open"]:
            if help_id not in self._helps:
                continue
            if not check_pending(self._helps[help_id], state, self.channel.clock()):
                return "answer", help_id
            wake = self._helps[help_id]["ts"] + READ_CHECK_S
            self.wake_at = wake if self.wake_at is None else min(self.wake_at, wake)
        return None

    def act(self) -> bool:
        acted = False
        while True:
            item = self._waiting_for()
            if item is None:
                return acted
            kind, number = item
            self.say(f"waiting for you to approve schedule version {number}" if kind == "approve"
                     else f"waiting for your answer to help {number}: {self._helps[number]['body']}")
            while self._waiting_for() == item:
                if self.stopped.wait(POLL_S):
                    return acted
            acted = True


def write_private(path: str, text: str) -> None:
    """Write a file only its owner can read (it may hold a token), replacing an older one whole."""
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _hold(directory: str) -> int:
    """The folder's lock, as an open file: the system drops it when this process ends, however it ends."""
    fd = os.open(os.path.join(directory, LOCK), os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise ValueError(f"a practice day already runs in {directory}; stop it, or give another --dir") from None
    return fd


def prepare(directory: str, scenario: str, listen: str) -> Tuple[str, Tokens, int]:
    """The practice folder: a config the relay command can use, and tokens (kept when they exist, so an approval
    app that is already set up keeps working). Returns the config's path, the tokens
    and the folder's lock (see _hold), which the caller closes."""
    config_path = os.path.join(directory, "relay.toml")
    if os.path.lexists(directory):
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                ours = f.readline().rstrip("\n") == CONFIG_HEAD
        except (OSError, UnicodeDecodeError):
            ours = os.path.isdir(directory) and not set(os.listdir(directory)) - {LOCK}
        if not ours:
            raise ValueError(f"{directory} holds other files; give --dir a new or empty folder")
    os.makedirs(directory, mode=0o700, exist_ok=True)
    lock = _hold(directory)
    try:
        return (*_write(directory, config_path, scenario, listen), lock)
    except BaseException:
        os.close(lock)
        raise


def _write(directory: str, config_path: str, scenario: str, listen: str) -> Tuple[str, Tokens]:
    os.chmod(directory, 0o700)
    tokens_path = os.path.join(directory, "tokens.json")
    names = loads(scenario_config_text(scenario)).names
    try:
        with open(tokens_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        kept = set(raw["agents"]) == set(names) and "app" in raw
    except (FileNotFoundError, KeyError, ValueError):
        kept = False
    if not kept:
        raw = {"agents": {m: secrets.token_urlsafe(24) for m in names}, "person": secrets.token_urlsafe(24),
               "console": secrets.token_urlsafe(24), "app": secrets.token_urlsafe(24)}
        write_private(tokens_path, json.dumps(raw, indent=2))
    hub = "\n".join([CONFIG_HEAD, "[hub]",
                     f"listen = {json.dumps(listen)}", f"db = {json.dumps(os.path.join(directory, 'relay.sqlite3'))}",
                     f"tokens = {json.dumps(tokens_path)}", "", ""])
    write_private(config_path, hub + scenario_config_text(scenario))
    return config_path, Tokens.load(tokens_path)


def practice(directory: str, scenario: str, listen: str, pace_s: float = 0.3,
             say: Callable[[str], None] = lambda text: print(f"practice: {text}", flush=True),
             stopped: Optional[threading.Event] = None, keep_serving: bool = True,
             page_origin: Optional[str] = None, j8_hub: Optional[str] = None) -> SimResult:
    """Run one practice day and serve its hub on `listen` until `stopped` is set (or, without keep_serving, until
    the day ends). `j8_hub`: the hub program that runs on j8 (practice_j8.py), instead of this process's hub."""
    if scenario not in SCENARIOS:
        raise ValueError(f"unknown scenario {scenario}; choose from {', '.join(SCENARIOS)}")
    host, _, port = listen.rpartition(":")
    stopped = stopped or threading.Event()
    directory = os.path.abspath(directory)  # the config names its files by it, and commands run from elsewhere
    config_path, tokens, lock = prepare(directory, scenario, listen)
    store = Store(os.path.join(directory, "relay.sqlite3"))
    run = RUN_PREFIX + time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    worlds: List[SimWorld] = []
    hubs: List[Any] = []
    make_channel: Optional[Callable[..., Any]] = None
    if j8_hub is not None:
        from .practice_j8 import J8Channel

        make_channel = partial(J8Channel, j8_hub, [host, int(port)], os.path.join(directory, "tokens.json"), page_origin)

    def person(channel: Any) -> WaitingPerson:
        if j8_hub is not None:
            hubs.append(channel)  # it serves already
            bound = channel.hub.host, channel.hub.port
        else:
            hub = PracticeHub(channel.cfg, channel, tokens, facts=lambda m: worlds[0].facts(m))
            hub.page_origin = page_origin
            bound = hub.serve(host, int(port))
            hubs.append(hub)
        say(f"run {run} ({scenario}) on http://{bound[0]}:{bound[1]}{' (the hub on j8)' if j8_hub else ''}; config {config_path}")
        return WaitingPerson(channel, say, stopped)

    def on_round(_step: int, _now: float, _phases: Dict[str, str]) -> None:
        if stopped.wait(pace_s):  # slow enough to watch; and the way out of a day that is being stopped
            raise KeyboardInterrupt

    try:
        result = run_sim(scenario, lambda m: ScriptedModel(scenario), store=store, run=run, person=person,
                         on_world=worlds.append, on_round=on_round, make_channel=make_channel)
        say(f"the day ended: {result.outcome}, order {' > '.join(result.order)}")
        if keep_serving:
            say("the hub keeps serving the finished day; Ctrl-C ends it")
            while not stopped.wait(1.0 if j8_hub else None):
                hubs[0].hub.check()
        return result
    finally:
        for hub in hubs:
            hub.shutdown()
        store.close()
        os.close(lock)
