"""Replays recorded channel calls (record.py, fuzz.py) on the hub program that runs on j8, over its HTTP API:

    python3 hubs/j8/test/replay.py DIR [PART/PARTS]

Every answer must be the one the Python hub gave, and so must the whole referee state after each call.
"""

import json
import os
import sys
import time

import record

from relay.practice_j8 import PROGRAM, J8Process  # noqa: E402  (record.py put the repository on the path)


def memory_mb(pid):
    return int(os.popen(f"ps -o rss= -p {pid}").read() or 0) // 1024


def open_log(hub, first):
    """Start a new log in the hub, with the rows the recorded one had: one by one, as a request has a size limit."""
    for table, rows in first.pop("rows").items():
        for row in rows:
            hub.call({"op": "rows", "now": first["now"], "table": table, "rows": [row]})
    hub.call({**first, "op": "open"})


def main():
    folder = sys.argv[1]
    part, parts = (int(x) for x in (sys.argv[2] if len(sys.argv) > 2 else "0/1").split("/"))
    files = sorted(f for f in os.listdir(folder) if f.endswith(".gz"))[part::parts]
    tokens = {"agents": {}, "person": "p" * 24, "console": "c" * 24, "app": "a" * 24}
    hub = J8Process(PROGRAM, {"replay": True, "now": 0, "tokens": tokens, "listen": ["127.0.0.1", 0], "page_origin": None})
    calls, bad, took = 0, 0, 0.0
    try:
        for name in files:
            first, ops = record.load(os.path.join(folder, name))
            open_log(hub, first)
            for i, op in enumerate(ops):
                if len(json.dumps(op)) > 60_000:
                    continue  # over the size limit of a request, as on the Python hub: it never reaches the channel
                began = time.perf_counter()
                out = hub.answer({k: v for k, v in op.items() if k != "want"})
                took += time.perf_counter() - began
                calls += 1
                if record.digest(out) != op["want"]:
                    bad += 1
                    print(f"differs: {name} call {i}: {json.dumps(op)[:200]}")
                    break
        print(f"{len(files)} channels, {calls} calls on j8: {f'{bad} channels differ' if bad else 'all the same'}; "
              f"{1000 * took / max(1, calls):.2f} ms a call, hub at {memory_mb(hub.pid)} MB")
    finally:
        hub.stop()
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
