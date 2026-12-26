"""A real patch day's hub on j8 (hubs/j8/): the log, the referee, the clock, the model queue and its budget in JavaScript.

`J8Hub` stands where relay/hub.py's Hub does. The agents, the router, the approval app and the relay commands are the same, and either
hub can go on with a run the other one began: they write the same log.
"""

from __future__ import annotations

import os
import time
from typing import Any, Dict, List, Optional, Tuple

from .channel import ConfigMismatch, _pinned
from .config import Config, loads
from .console import CONSOLE_CSP, CONSOLE_HTML, CONSOLE_JS
from .debate_j8 import helper_env, model_data, own_helper
from .practice_j8 import PROGRAM, J8Process, config_data
from .store import Store


class J8Hub:
    def __init__(self, cfg: Config, store: Store, run: str, tokens: Dict[str, Any], config_text: str, config_path: str = "",
                 helper: Optional[List[str]] = None, program: str = PROGRAM) -> None:
        """`store`: the run's database; this process only reads it. `config_path`: the file the helper loads. `helper`: tests give their own."""
        stored = store.run_config(run)
        if stored and config_text and stored != config_text and _pinned(loads(stored)) != _pinned(cfg):
            raise ConfigMismatch(f"run {run} was started with other machines or rules; start a new run or restore its config")
        self.cfg, self.store, self.run, self.program = cfg, store, run, program
        self.helper = helper or own_helper("relay.hub_helper", os.path.abspath(config_path), store.path, run)
        self.start = {"live": True, "config": config_data(cfg), "config_text": stored or config_text, "run": run, "db": os.path.abspath(store.path), "now": time.time(),
                      "tokens": tokens, "model": model_data(cfg), "pages": {"html": CONSOLE_HTML, "js": CONSOLE_JS, "csp": CONSOLE_CSP}}
        self.process: Optional[J8Process] = None
        self.resumed: Optional[Dict[str, Any]] = None
        self.replayed = 0

    def serve(self, host: str, port: int) -> Tuple[str, int]:
        self.process = J8Process(self.program, {**self.start, "listen": [host, port]}, self.helper, helper_env())
        self.resumed, self.replayed = self.process.said["resumed"], self.process.said["last_id"]
        return host, self.process.port

    def check(self) -> None:
        """Raises when the program has ended by itself."""
        if self.process is not None:
            self.process.check()

    def shutdown(self) -> None:
        """A last heartbeat and no more messages, then the end."""
        if self.process is not None:
            self.process.close()
            self.process = None
