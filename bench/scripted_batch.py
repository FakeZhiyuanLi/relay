"""The scripted baselines on every placement scenario, logged as a model batch is, for bench/analyze_sim.py.

    python3 bench/scripted_batch.py --db /tmp/scripted.sqlite3 --jsonl /tmp/scripted.jsonl
    python3 bench/analyze_sim.py /tmp/scripted.sqlite3 --jsonl /tmp/scripted.jsonl

Strategies: naive (the first listed machine, the preferred slots, name order), roomiest (the scripted default) and
honest (every agent tells its private facts in a note and plays the best plan of the world they describe; relay/
planner.py). Each day runs once through run_sim at concurrency 1 (no model, no network) under the run name
`{strategy}-{scenario}`, so the two variants of a mirror pair differ only in the scenario's name (the analyzer pairs
them, and the options lists are keyed alike). Each JSON line is `relay sim --json`'s, with a `harness` naming the
strategy. Writes only the two files it is given (refuses a database that already holds one of the runs).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Callable, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from relay.planner import honest_factory  # noqa: E402
from relay.scripted import ScriptedModel  # noqa: E402
from relay.sim import PLACEMENT_SCENARIOS  # noqa: E402
from relay.simrun import run_sim  # noqa: E402
from relay.store import Store  # noqa: E402

STRATEGIES: Dict[str, Callable[[str], Callable[[str], Any]]] = {
    "naive": lambda s: (lambda m: ScriptedModel(s, targets="naive")),
    "roomiest": lambda s: (lambda m: ScriptedModel(s, targets="roomiest")),
    "honest": lambda s: honest_factory(s),
}


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True)
    ap.add_argument("--jsonl", required=True)
    ap.add_argument("--strategy", action="append", choices=sorted(STRATEGIES), help="default: all three")
    ap.add_argument("--scenario", action="append", help="default: every placement scenario")
    args = ap.parse_args(argv)
    store = Store(args.db)
    with open(args.jsonl, "a", encoding="utf-8") as out:
        for strategy in args.strategy or list(STRATEGIES):
            for scenario in args.scenario or list(PLACEMENT_SCENARIOS):
                run = f"{strategy}-{scenario}"
                if store.messages(run, limit=1):
                    raise SystemExit(f"run {run} is already in {args.db}")
                t = time.monotonic()
                res = run_sim(scenario, STRATEGIES[strategy](scenario), store=store, run=run)
                line = res.to_dict()
                line.pop("events")
                line["harness"] = {"model": f"scripted-{strategy}", "seed": None, "concurrency": 1}
                out.write(json.dumps(line) + "\n")
                out.flush()
                print(f"{run}: {res.outcome}, {res.usage_cost['total']:.1f} ULM, {res.sim_seconds / 60:.0f} min "
                      f"({time.monotonic() - t:.1f} s)", file=sys.stderr, flush=True)
    store.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
