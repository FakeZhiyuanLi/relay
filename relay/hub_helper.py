"""What a real day's hub on j8 (hubs/j8/) asks of Python: Claude, LabMon's facts, and the report's page. The hub starts this program:
`python -m relay.hub_helper CONFIG DB RUN`. The lines are relay/model_helper.py's; a question with "op" is one of these. It decides nothing.
"""

from __future__ import annotations

import sys
from typing import Any, Callable, Dict

from .claude import Claude
from .config import Config, load
from .hub import LabMonFacts
from .model_helper import serve
from .report import render
from .store import Store


def operations(cfg: Config, db: str, run: str) -> Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]:
    facts = LabMonFacts(cfg.labmon.command, cfg.labmon.cache_s)

    def report(_: Dict[str, Any]) -> Dict[str, Any]:
        store = Store(db)
        try:  # mode None: the report infers dry or real from the agents' own records, as with the Python hub
            return {"page": render(cfg, store, run, reasoning=cfg.console.reasoning, model_name=cfg.model.name, mode=None)}
        finally:
            store.close()

    return {"facts": lambda q: {"facts": facts(q["machine"])}, "report": report}


if __name__ == "__main__":
    config = load(sys.argv[1])
    m = config.model
    serve(Claude(m.name, m.effort, float(m.timeout_s), max_retries=1), sys.stdin, sys.stdout, operations(config, *sys.argv[2:4]))
