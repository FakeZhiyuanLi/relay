"""Records what relay's own tests do to the Python hub's channel, so the JavaScript port can be checked on the same calls.

    python3 hubs/j8/test/record.py OUT [test_module ...]      # from the repository root; default: every test module

Each channel a test makes becomes one file in OUT (JSON lines, gzip): the config and the log it started with, then every
call with its time and a hash of its result; after each call that may change the state, a hash of the whole referee state.
A channel that a test changed behind its own methods, or whose clock moved during a call, cannot be replayed: each file
is replayed on a fresh Python channel first and dropped (and counted) when that gives another result.
"""

import dataclasses
import gzip
import hashlib
import json
import os
import sys
import threading
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path[:0] = [ROOT, os.path.join(ROOT, "tests")]

from relay import channel as channel_module  # noqa: E402
from relay.channel import Channel, ChannelClosed  # noqa: E402
from relay.config import Condition, Config, Job, Machine, Rules, Service  # noqa: E402
from relay.protocol import InvalidMessage  # noqa: E402
from relay.rules import snapshot  # noqa: E402
from relay.store import Store  # noqa: E402

CHANGES = ("post", "tick", "resume", "close", "log_action")


def plain(v):
    """A value as JSON has it, with 5.0 as 5: JavaScript has one kind of number."""
    if isinstance(v, dict):
        return {str(k): plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [plain(x) for x in v]
    if isinstance(v, float) and v.is_integer():
        return int(v)
    return v


def digest(v):
    return hashlib.sha256(json.dumps(plain(v), sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:20]


def config_data(cfg):
    """What js/config.js takes."""
    return {"machines": [dataclasses.asdict(m) for m in cfg.machines], "rules": dataclasses.asdict(cfg.rules),
            "jobs": [dataclasses.asdict(j) for j in cfg.jobs], "services": [dataclasses.asdict(s) for s in cfg.services],
            "conditions": [dataclasses.asdict(c) for c in cfg.conditions],
            "reasoning": cfg.console.reasoning}


def config_from(d):
    return Config(machines=[Machine(**m) for m in d["machines"]], rules=Rules(**d["rules"]), jobs=[Job(**j) for j in d["jobs"]],
                  services=[Service(**s) for s in d["services"]], conditions=[Condition(**c) for c in d["conditions"]])


def call(ch, op):
    """Carry out one recorded call; returns what the hub's POST /practice would answer."""
    try:
        kind = op["op"]
        if kind == "post":
            return {"ok": ch.post(op["raw"], op["who"])}
        if kind == "read":
            return {"ok": ch.read(op["who"], op["after"], 0.0, op["limit"])}
        if kind == "log_action":
            return {"ok": ch.log_action(op["who"], op["record"])}
        if kind == "actions":
            return {"ok": ch.actions(op["who"])}
        if kind == "snapshot":
            return {"ok": snapshot(ch.referee)}
        return {"ok": getattr(ch, kind)()}
    except InvalidMessage as e:
        return {"error": {"type": "InvalidMessage", "text": str(e)}}
    except ChannelClosed as e:
        return {"error": {"type": "ChannelClosed", "text": str(e)}}


def open_channel(first, at):
    store = Store(":memory:")
    for table, rows in first["rows"].items():
        for row in rows:
            store._db.execute(f"INSERT INTO {table} VALUES ({', '.join('?' * len(row))})", row)
    for table, seq in first["sequence"].items():
        store._db.execute("DELETE FROM sqlite_sequence WHERE name = ?", (table,))
        store._db.execute("INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)", (table, seq))
    return Channel(config_from(first["config"]), store, first["run"], clock=lambda: at[0], config_text=first["config_text"])


def load(path):
    with gzip.open(path, "rt", encoding="utf-8") as f:
        first, *ops = [json.loads(line) for line in f]
    return first, ops


def replay(first, ops, until=None):
    """Replay on the Python channel. Returns the index of the first call with another result (None: all the same), or
    with `until`, that call's whole result."""
    at = [first["now"]]
    REPLAYING[0] = True
    try:
        ch = open_channel(first, at)
    finally:
        REPLAYING[0] = False
    try:
        for i, op in enumerate(ops):
            at[0] = op["now"]
            out = call(ch, op)
            if until == i:
                return out
            if digest(out) != op["want"]:
                return i
        return None
    finally:
        ch.store.close()


class Recording:
    def __init__(self, first):
        self.first = first
        self.ops = []
        self.usable = True


class Frozen:
    """The channel's clock, standing still during one recorded call."""

    def __init__(self, clock):
        self.clock = clock
        self.at = threading.local()

    def __call__(self):
        t = getattr(self.at, "t", None)
        return self.clock() if t is None else t

    def __getattr__(self, name):  # a test's own clock may have more to it
        return getattr(self.clock, name)


RECORDINGS = []
REPLAYING = [False]  # a replay's own channel is not recorded


def install():
    make = Channel.__init__

    def init(self, cfg, store, run, clock=channel_module.time.time, config_text=""):
        if REPLAYING[0]:
            return make(self, cfg, store, run, clock, config_text)
        frozen = Frozen(clock)
        frozen.at.t = now = clock()
        try:
            with store._lock:
                db = store._db
                rows = {t: [list(r) for r in db.execute(f"SELECT * FROM {t} WHERE run = ?", (run,))]
                        for t in ("messages", "actions", "alive")}
                sequence = {r[0]: r[1] for r in db.execute("SELECT name, seq FROM sqlite_sequence")
                            if r[0] in ("messages", "actions")}
            first = {"config": config_data(cfg), "config_text": config_text, "run": run, "now": now, "rows": rows,
                     "sequence": sequence}
            first = json.loads(json.dumps(first))
            make(self, cfg, store, run, frozen, config_text)
            self._recording = Recording(first)
            RECORDINGS.append(self._recording)
        finally:
            frozen.at.t = None

    def wrap(name, op_of):
        inner = getattr(Channel, name)

        def method(self, *args, **kw):
            rec = getattr(self, "_recording", None)
            frozen = self.clock
            if rec is None or not isinstance(frozen, Frozen) or getattr(frozen.at, "t", None) is not None:
                return inner(self, *args, **kw)
            op = op_of(*args, **kw)
            if op is None:  # a read that waits: not a call to compare
                return inner(self, *args, **kw)
            with self.cond:
                now = frozen.at.t = frozen.clock()
                try:
                    try:
                        op = json.loads(json.dumps({"op": name, "now": now, **op}))
                    except (TypeError, ValueError):
                        rec.usable = False  # not JSON: it could not have come over HTTP
                    out = None
                    try:
                        out = inner(self, *args, **kw)
                        res = {"ok": out}
                    except (InvalidMessage, ChannelClosed) as e:
                        res = {"error": {"type": type(e).__name__, "text": str(e)}}
                        raise
                    except BaseException:
                        rec.usable = False
                        raise
                    finally:
                        if rec.usable:
                            rec.ops.append({**op, "want": digest(res)})
                            if name in CHANGES:
                                rec.ops.append({"op": "snapshot", "now": now, "want": digest({"ok": snapshot(self.referee)})})
                    return out
                finally:
                    frozen.at.t = None

        setattr(Channel, name, method)

    install.undo = [(n, getattr(Channel, n)) for n in ("__init__", "post", "tick", "resume", "close", "state", "log_action", "actions",
                                                       "read")]
    Channel.__init__ = init
    wrap("post", lambda raw, sender: {"raw": raw, "who": sender})
    wrap("tick", lambda: {})
    wrap("resume", lambda: {})
    wrap("close", lambda: {})
    wrap("state", lambda: {})
    wrap("log_action", lambda who, record: {"who": who, "record": record})
    wrap("actions", lambda who: {"who": who})
    wrap("read", lambda who, after=0, wait=0.0, limit=500: None if wait > 0 else {"who": who, "after": after, "limit": limit})


def main(argv):
    out = os.path.abspath(argv[0])
    os.makedirs(out, exist_ok=True)
    os.chdir(ROOT)
    install()
    names = argv[1:] or sorted(f[:-3] for f in os.listdir("tests") if f.startswith("test_") and f.endswith(".py"))
    result = unittest.TextTestRunner(verbosity=0).run(unittest.defaultTestLoader.loadTestsFromNames(names))
    for name, fn in install.undo:
        setattr(Channel, name, fn)
    kept, dropped, seen, calls = 0, 0, set(), 0
    for rec in RECORDINGS:
        if not rec.ops:
            continue
        key = digest([rec.first, rec.ops])
        if key in seen:
            continue
        seen.add(key)
        if not rec.usable or replay(rec.first, rec.ops) is not None:
            dropped += 1
            continue
        with gzip.open(os.path.join(out, f"{key}.jsonl.gz"), "wt", encoding="utf-8", compresslevel=3) as f:
            for row in [rec.first] + rec.ops:
                f.write(json.dumps(row) + "\n")
        kept += 1
        calls += len(rec.ops)
    print(f"recorded {kept} channels, {calls} calls; {dropped} channels cannot be replayed")
    return 0 if result.wasSuccessful() and kept else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
