"""Compares hubs/j8/js/protocol.js with relay/protocol.py on generated messages, valid and malformed.

    python3 hubs/j8/test/protocol_diff.py [messages] [seed]      (from the worktree root; needs node)

normalize() must give the same message, or the same InvalidMessage text. Whole-number floats (1.0) are not generated:
JavaScript cannot tell them from integers (a known, accepted difference). Also checks maybe_int and utc_iso, and that
the messages reached every `raise InvalidMessage` in protocol.py. Exit code 1 on any difference.
"""

import ast
import copy
import json
import os
import random
import re
import shutil
import subprocess
import sys
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(os.path.dirname(HERE)))
sys.path.insert(0, ROOT)

from relay import protocol as P  # noqa: E402

INF = float("inf")
MACHINES = ["ms1", "rack1", "rack2", "nas"]
TEXTS = ["", "a", "hello there", "it's", 'say "hi"', "it's \"both\"", "back\\slash", "tab\tnew\nline\r\x00\x07\x1f\x7f",
         "caf\u00e9", "\u65e5\u672c\u8a9e", "\U0001f600", "\u00ad\u200b\u2028\u00a0\ufeff\ue000", "\ud800", "x\udfffy",
         "\udc00\ud800", "constructor", "toString", "__proto__", "hasOwnProperty", "None", "True", "12", "\U0010ffff",
         "e\u0301", "\x85", "ms1", "rack1", "nas", "all", "person", "channel", "down", "wait", "skip"]
TIMES = ["00:00", "09:30", "19:59", "23:59", "24:00", "9:30", "12:60", "12:30\n", "12:30\n\n", "\n12:30", "1\u0663:4\u0665",
         "\uff11\uff12:30", "12:3\u0967", "12:30 ", "", "2\u0663:00", "12\uff1a30", "0\U0001d7d8:0\U0001d7ff"]
KEYS = ["a", "b", "web", "db", "from", "to", "types", "within_s", "users", "load_per_100", "room", "cpu", "own_load",
        "cpu_free", "runtimes", "forecast", "offer", "plan", "placement", "version", "slot", "start", "minutes",
        "machine", "pass", "evidence", "rule", "service", "services", "on", "reason", "decision", "allow_reboot",
        "updates", "system_pending", "reboot_required", "guests", "guests_unknown", "manager", "priv", "", "\u00e9",
        "\U0001f600", "\uffee", "__proto__", "constructor", "it's", 'q"q', "\ud83d", "Z" * 50, "\u65e5" * 45]


class Gen:
    def __init__(self, seed):
        self.r = random.Random(seed)

    def num(self):
        r = self.r
        return r.choice([0, 1, 2, 3, 4, 5, -1, -7, 86400, 86401, 1440, 1441, 0.5, 1.25, -0.5, 1e-05, 1.5e-06, 2.5e-07,
                         0.00012, 1e-300, 1234567.891, 2 ** 53 - 1, -(2 ** 40), INF, -INF, r.random(),
                         r.uniform(0, 1) * 10 ** r.randint(-9, 3), r.randint(-3, 2000)])

    def text(self):
        r = self.r
        if r.random() < 0.8:
            return r.choice(TEXTS + TIMES)
        # Letters and signs that both Unicode versions know; a surrogate now and then.
        pools = ["abc XYZ-_.", "\u00e9\u00fc\u00df\u0416\u05d0", "\u65e5\u672c\u8a9e\u30c6", "\U0001f600\U0001f680\U00020000", "\"'\\\n\t\x01"]
        return "".join(r.choice(r.choice(pools)) for _ in range(r.randint(1, 60))) * r.choice([1, 1, 1, 6, 40])

    def scalar(self):
        return self.r.choice([None, True, False, self.num, self.num, self.text, self.text])

    def value(self, depth=0):
        r = self.r
        k = r.random()
        if depth > 10 or k < 0.6:
            v = self.scalar()
            return v() if callable(v) else v
        if k < 0.8:
            return [self.value(depth + 1) for _ in range(r.choice([0, 1, 2, 3, 3, 5, 17, 21]) if depth < 2 else r.randint(0, 2))]
        return {r.choice(KEYS): self.value(depth + 1) for _ in range(r.choice([0, 1, 2, 3, 6]) if depth < 2 else r.randint(0, 2))}

    def deep(self, n=None):
        """Lists and objects around a value, about MAX_DEPTH deep."""
        r = self.r
        v = r.choice([0, "x", [], {}, None, "\ud800"])
        for _ in range(n or r.randint(5, 12)):
            v = [v] if r.random() < 0.5 else {"k": v} if r.random() < 0.7 else [1, v, []]
        return v

    def points(self):
        r = self.r
        n = r.choice([0, 1, 2, 3, 3, 4, 200, 201]) if r.random() < 0.3 else r.randint(1, 4)
        return [[r.choice(TIMES[:4]), r.choice([0, 5, 12.5, 0.001, 300])] for _ in range(n)]

    def forecast(self):
        r = self.r
        out = {}
        for k in r.sample(["web", "db", "wiki", "caf\u00e9", "__proto__"], r.randint(1, 4)):
            out[k] = self.points() if r.random() < 0.5 else {"users": self.points(), "load_per_100": r.choice([0, 1, 0.75])}
        if r.random() < 0.05:
            out = {"s%d" % i: [["10:00", 1]] for i in range(r.choice([32, 33]))}
        return out

    def offer(self):
        r = self.r
        full = {"room": r.randint(0, 4), "cpu": r.choice([1, 8, 2.5, 0.5]), "own_load": self.points(),
                "cpu_free": [["01:00", "02:30", r.choice([0, 1.5, 4])] for _ in range(r.choice([0, 1, 3, 200, 201]))],
                "runtimes": r.sample(["incus", "podman", "docker", "x" * 64, "\U0001f600" * 64], r.randint(0, 5))}
        return {k: full[k] for k in r.sample(sorted(full), r.randint(1, 5))}

    def placement(self):
        r = self.r
        return {k: r.choice(MACHINES + ["down"]) for k in r.sample(["web", "db", "wiki", "\U0001f600", "\uffee"], r.randint(1, 5))}

    def data(self, mtype):
        """Valid data for the type (most of the time a rich one)."""
        r = self.r
        opt = lambda d: {k: v for k, v in d.items() if r.random() < 0.6}  # noqa: E731
        if mtype == "propose":
            return {"slot": r.randint(1, 4), **opt({"minutes": r.randint(1, 1440), "placement": self.placement()}),
                    **({"start": r.choice(TIMES)} if r.random() < 0.4 else {})}
        if mtype in ("agree", "approved"):
            return {"version": r.randint(1, 9), **opt({"allow_reboot": r.sample(MACHINES, r.randint(0, 4))})}
        if mtype == "check_result":
            return {"machine": r.choice(MACHINES), "pass": r.random() < 0.5, **opt({"evidence": {"tcp": "ok"}, "service": "web"})}
        if mtype in ("going_down", "back", "rollback"):
            return opt({"machine": r.choice(MACHINES + [None])})
        if mtype in ("object", "evidence"):
            return opt({"evidence": {"a": 1}, "rule": "lease", "version": 2, "machine": "nas"})
        if mtype == "survey":
            return opt({"updates": r.choice([None, 0, 12]), "system_pending": r.choice([None, 0, 2]), "reboot_required": r.choice([None, True]),
                        "restart_expected": False, "dry_run": True, "guests": ["vm%d" % i for i in range(r.choice([0, 2, 20, 21]))],
                        "guests_unknown": ["\U0001f600" * r.choice([1, 150, 300, 301])], "manager": r.choice(["apt", None]), "list_error": "e" * r.choice([1, 300, 301]),
                        "priv_error": None, "priv": r.choice([None, {}, {"state": "ok"}]), "reported": {"updates": 3}})
        if mtype == "note":
            return opt({"minutes": r.randint(1, 1440), "forecast": self.forecast(), "offer": self.offer(), "plan": self.placement(), "text": self.text()})
        if mtype == "help":
            return opt({"reason": r.choice(["services_held", "services_held", "other"]),
                        "services": r.choice([["web"], ["web", "db"], [], ["web", "web"], ["s%d" % i for i in range(17)], ["1", 1], [""]])})
        if mtype == "answer":
            return opt({"decision": r.choice([None, "wait", "skip", "down"]), "allow_reboot": r.choice([None, True, False])})
        if mtype in ("move_service", "move_back", "service_moved"):
            return {"service": "web", "to": r.choice(MACHINES), **opt({"from": "ms1", "on": "nas"})}
        return self.value(1) if r.random() < 0.2 else {}

    def sized(self):
        """Data whose JSON text is within a few bytes of DATA_MAX: any difference in how a value is written shows."""
        r = self.r
        d = {"v%d" % i: r.choice([self.num, self.text, self.scalar])() for i in range(r.randint(1, 20))}
        d = {k: (v() if callable(v) else v) for k, v in d.items() if not isinstance(v, str) or len(v) < 200}
        d = {k: re.sub("[\ud800-\udfff]", "", v) if isinstance(v, str) else v for k, v in d.items()}
        n = len(json.dumps(d, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
        d["pad"] = "p" * (P.DATA_MAX - n - 9 + r.randint(-2, 2))
        return d

    def mutate(self, v):
        """Replaces, removes or adds something at a random place."""
        r = self.r
        if not isinstance(v, (dict, list)) or not v or r.random() < 0.15:
            if isinstance(v, dict) and r.random() < 0.6:
                return {**v, r.choice(KEYS): self.value(2)}
            return self.deep() if r.random() < 0.15 else self.value(1)
        v = copy.copy(v)
        k = r.choice(list(v)) if isinstance(v, dict) else r.randrange(len(v))
        a = r.random()
        if a < 0.12:
            del v[k]
        elif a < 0.18 and isinstance(v, list):
            v.append(v[k])
        else:
            v[k] = self.mutate(v[k])
        return v

    def placement_message(self):
        """A note or propose with one or two placement keys, changed once inside them (options mode)."""
        r = self.r
        if r.random() < 0.2:
            key, value, m = "placement", self.placement(), {"type": "propose", "data": {"slot": 1}}
        else:
            key = r.choice(["forecast", "offer", "plan"])
            value, m = getattr(self, {"plan": "placement"}.get(key, key))(), {"type": "note", "data": {}}
        a = r.random()
        if a < 0.6:
            k = r.choice(list(value))
            value[k] = self.mutate(value[k])
        elif a < 0.7:
            value[r.choice(KEYS)] = self.value(1)
        elif a < 0.8:
            value = r.choice([{}, [], None, "x", 3, True, {"": "nas"}, {"": [["10:00", 1]]}])
        m["data"][key] = value
        return m

    def message(self):
        r = self.r
        if r.random() < 0.25:
            return self.placement_message()
        mtype = r.choice(P.ALL_TYPES + ("note", "note", "propose", "survey"))
        m = {"type": mtype, "data": self.data(mtype)}
        if r.random() < 0.15:  # one wrong value, at the top of the data or of the message
            if isinstance(m["data"], dict) and m["data"] and r.random() < 0.8:
                m["data"][r.choice(list(m["data"]))] = self.value(2)
            else:
                m[r.choice(["expects", "to", "re", "data"])] = self.value(2)
            return m
        if r.random() < 0.5:
            m["to"] = r.choice(["all", "person", ["person", "ms1"], ["rack1", "nas", "rack1"], ["all"]])
        if r.random() < 0.3:
            m["re"] = r.randint(1, 50)
        for k, top in (("body", P.BODY_MAX), ("why", P.WHY_MAX), ("reasoning", P.REASONING_MAX)):
            if r.random() < 0.3:
                m[k] = self.text()
            if r.random() < 0.03:
                c = r.choice(["a", "\u00e9", "\u65e5", "\U0001f600"])
                m[k] = c * (top // len(c.encode("utf-8"))) + r.choice(["", "", "a", "\u00e9"])
        if r.random() < 0.3:
            m["expects"] = {"from": r.sample(MACHINES + ["person"], r.randint(1, 3)), "types": r.sample(P.ALL_TYPES, r.randint(1, 3)),
                            "within_s": r.choice([5, 900, 86400])}
        if r.random() < 0.1:
            m.update({k: v for k, v in {"from": r.choice(["ms1", None, "nas"]), "id": 3, "run": "r", "at": None}.items() if r.random() < 0.5})
        a = r.random()
        if a < 0.05:
            m["data"] = self.sized()
        elif a < 0.10:
            m[r.choice(["data", "expects"])] = {"k": self.deep()}
        elif a < 0.65:
            for _ in range(r.choice([1, 1, 1, 2, 3])):
                k = r.choice(list(m)) if m and r.random() < 0.85 else None
                if k is None:
                    m = self.mutate(m)
                    if not isinstance(m, dict):
                        break
                else:
                    m[k] = self.mutate(m[k])
        return m


def loads(text):
    """As the hub reads a body: JSON text first (it joins surrogate pairs); 1e999 is an infinite number."""
    return json.loads(text)


def dumps(v):
    return json.dumps(v).replace("-Infinity", "-1e999").replace("Infinity", "1e999")


def show(v):
    """The result as comparable text: sorted keys, infinite numbers as the JavaScript side shows them."""
    def plain(x):
        if isinstance(x, dict):
            return {k: plain(y) for k, y in x.items()}
        if isinstance(x, list):
            return [plain(y) for y in x]
        return "<Infinity>" if x == INF and isinstance(x, float) else "<-Infinity>" if x == -INF and isinstance(x, float) else x
    return json.dumps(plain(v), sort_keys=True)


def raises():
    """(first line, last line) of each `raise InvalidMessage` statement in protocol.py."""
    with open(P.__file__, encoding="utf-8") as f:
        tree = ast.parse(f.read())
    return sorted((n.lineno, n.end_lineno) for n in ast.walk(tree) if isinstance(n, ast.Raise))


def main():
    count = int(sys.argv[1]) if len(sys.argv) > 1 else 20000
    seed = int(sys.argv[2]) if len(sys.argv) > 2 else 1
    node = shutil.which("node") or next((p for p in ("/opt/homebrew/bin/node", os.path.expanduser("~/.local/bin/node")) if os.path.exists(p)), None)
    if node is None:
        sys.exit("node not found")
    g = Gen(seed)
    lines = []
    for _ in range(count):
        parts = MACHINES[:g.r.choice([1, 3, 4, 4])]
        lines.append(dumps(["normalize", g.message(), g.r.choice(["ms1", "ms1", "person", "channel"]), parts, g.r.random() < 0.6]))
    for text in [None, "", "0", "-0", "+7", " 12 ", "\u00a012\x1f", "1_000", "1__0", "_1", "1_", "\u0661\u0662", "\U0001d7d8\U0001d7ff", "1.0", "1e3", "0x1", "--1",
                 "- 1", "abc", "\ufeff1", "12\n", "\x00", "007", "\uff11", "\u00b2", "9007199254740991"]:
        lines.append(dumps(["maybe_int", text]))
    for ts in [0, 0.999, 951782400.5, 1765792799.9999, 4102444800, 1e9 / 7]:
        lines.append(dumps(["utc_iso", ts]))
    p = subprocess.run([node, os.path.join(HERE, "protocol_diff.mjs")], input="\n".join(lines).encode("ascii"), stdout=subprocess.PIPE, check=True)
    got = p.stdout.decode("utf-8").split("\n")[:-1]
    if len(got) != len(lines):
        sys.exit("%d results for %d cases" % (len(got), len(lines)))

    fns = {"normalize": P.normalize, "maybe_int": P.maybe_int, "utc_iso": P.utc_iso}
    ok = bad = differ = 0
    seen = {}
    for line, js in zip(lines, got):
        kind, *args = loads(line)
        try:
            want = {"ok": fns[kind](*args)}
            ok += kind == "normalize"
        except P.InvalidMessage as e:
            want = {"invalid": str(e)}
            bad += 1
            at = traceback.extract_tb(e.__traceback__)[-1].lineno
            seen[at] = seen.get(at, 0) + 1
        if show(want) != show(json.loads(js)):
            differ += 1
            if differ <= 5:
                print("DIFFERENT\n  case:   %s\n  python: %s\n  js:     %s" % (line[:600], show(want)[:600], js[:600]))
    print("%d messages: %d accepted, %d refused; %d differences (seed %d)" % (count, ok, bad, differ, seed))
    missed = [a for a, b in raises() if not any(a <= n <= b for n in seen)]
    print("raise statements reached: %d of %d%s" % (len(raises()) - len(missed), len(raises()), "; not: lines %s" % missed if missed else ""))
    return 1 if differ or missed else 0


if __name__ == "__main__":
    sys.exit(main())
