"""A live debate whose hub runs on j8 (hubs/j8/): the log, the debate's rules, the model queue and its budget in JavaScript.

`J8DebateHub` stands where relay/debate_live.py's DebateHub does: the agents, the log's format, `relay debate page` and
`relay debate carry` are the same, and either hub can go on with a debate the other one began.
"""

from __future__ import annotations

import os
import sys
from typing import Any, Dict, List, Optional, Tuple

from .config import Config
from .debate_live import MAX_BODY
from .practice_j8 import PROGRAM, J8Process

_ENV = ("HOME", "PATH", "TMPDIR", "USER", "XDG_CONFIG_HOME")  # and what the model helper's sign-in may need


class J8DebateHub:
    def __init__(self, cfg: Config, db: str, run: str, tokens: Dict[str, Any], question: Dict[str, Any], helper: Optional[List[str]] = None,
                 program: str = PROGRAM) -> None:
        """`tokens`: {"agents": {machine: token}, "person", "console"}. `helper`: the command that calls the model (tests give their own)."""
        if cfg.model.provider != "anthropic":
            raise ValueError('a debate on j8 needs [model] provider = "anthropic"')
        self.program = program
        self.helper = helper or [sys.executable, "-m", "relay.model_helper", cfg.model.name, cfg.model.effort, str(cfg.model.timeout_s)]
        m = cfg.model
        self.start = {"debate": {"question": question.get("question", ""), "public": question.get("public", ""), "max_rounds": question.get("max_rounds", 3),
                                 "machines": question["machines"]},
                      "names": cfg.names, "run": run, "db": os.path.abspath(os.path.expanduser(db)), "tokens": tokens, "max_body": MAX_BODY,
                      "model": {"name": m.name, "max_tokens": m.max_tokens, "concurrency": m.concurrency, "timeout_s": m.timeout_s,
                                "budget_usd": m.budget_usd}}
        self.process: Optional[J8Process] = None

    def serve(self, host: str, port: int) -> Tuple[str, int]:
        env = {k: v for k, v in os.environ.items() if k in _ENV or k.startswith("ANTHROPIC_")}
        env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.process = J8Process(self.program, {**self.start, "listen": [host, port]}, self.helper, env)
        return host, self.process.port

    def check(self) -> None:
        """Raises when the program has ended by itself."""
        if self.process is not None:
            self.process.check()

    def shutdown(self) -> None:
        if self.process is not None:
            self.process.stop()
            self.process = None
