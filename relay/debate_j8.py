"""A live debate whose hub runs on j8 (hubs/j8/): the log, the debate's rules, the model queue and its budget in JavaScript.

`J8DebateHub` stands where relay/debate_live.py's DebateHub does: the agents, the log's format, `relay debate page` and
`relay debate carry` are the same, and either hub can go on with a debate the other one began.
"""

from __future__ import annotations

import importlib.util
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

from .config import Config
from .debate_live import MAX_BODY
from .practice_j8 import PROGRAM, J8Process

_ENV = ("HOME", "PATH", "TMPDIR", "USER", "SSH_AUTH_SOCK", "XDG_CONFIG_HOME")  # and what the helper needs to sign in and to reach LabMon over ssh


def helper_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k in _ENV or k.startswith("ANTHROPIC_")}
    env["PYTHONPATH"] = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return env


def own_helper(module: str, *args: str) -> List[str]:
    """The command of a helper of relay's own. Without Anthropic's package it would end at once, and leave the hub without a model."""
    if importlib.util.find_spec("anthropic") is None:
        raise ValueError('provider = "anthropic" needs the anthropic package (Python 3.10+): run relay from the venv, .venv/bin/python -m relay ...')
    return [sys.executable, "-m", module, *args]


def model_data(cfg: Config) -> Dict[str, Any]:
    """What the queue on j8 needs of [model]; the helper has the rest."""
    m = cfg.model
    if m.provider != "anthropic":
        raise ValueError('the hub on j8 needs [model] provider = "anthropic"')
    return {"name": m.name, "max_tokens": m.max_tokens, "concurrency": m.concurrency, "timeout_s": m.timeout_s, "budget_usd": m.budget_usd}


class J8DebateHub:
    def __init__(self, cfg: Config, db: str, run: str, tokens: Dict[str, Any], question: Dict[str, Any], helper: Optional[List[str]] = None,
                 program: str = PROGRAM) -> None:
        """`tokens`: {"agents": {machine: token}, "person", "console"}. `helper`: the command that calls the model (tests give their own)."""
        self.program = program
        self.helper = helper or own_helper("relay.model_helper", cfg.model.name, cfg.model.effort, str(cfg.model.timeout_s))
        self.start = {"debate": {"question": question.get("question", ""), "public": question.get("public", ""), "max_rounds": question.get("max_rounds", 3),
                                 "machines": question["machines"]},
                      "names": cfg.names, "run": run, "db": os.path.abspath(os.path.expanduser(db)), "tokens": tokens, "max_body": MAX_BODY,
                      "model": model_data(cfg)}
        self.process: Optional[J8Process] = None

    def serve(self, host: str, port: int) -> Tuple[str, int]:
        self.process = J8Process(self.program, {**self.start, "listen": [host, port]}, self.helper, helper_env())
        return host, self.process.port

    def check(self) -> None:
        """Raises when the program has ended by itself."""
        if self.process is not None:
            self.process.check()

    def shutdown(self) -> None:
        if self.process is not None:
            self.process.stop()
            self.process = None
