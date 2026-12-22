"""Write each simulated run as a plain-text timeline: messages and agent actions in order, with the reasoning.

    python3 bench/dump_run.py runs/m4/m4.sqlite3 --out runs/m4/text [--like m4]

For reading a run by eye, or giving it to a reviewer. Reads only the log, opened read-only.
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import time
import urllib.parse


def hms(t: float) -> str:
    return time.strftime("%H:%M:%S", time.gmtime(t))


def short(v, n=400) -> str:
    s = v if isinstance(v, str) else json.dumps(v, separators=(",", ":"))
    return s if len(s) <= n else s[:n] + "…"


def dump(d: sqlite3.Connection, run: str) -> str:
    rows = []
    for m in d.execute("SELECT * FROM messages WHERE run = ? ORDER BY id", (run,)):
        rows.append((m["ts"], 1, m["id"], "msg", dict(m)))
    for a in d.execute("SELECT * FROM actions WHERE run = ? ORDER BY id", (run,)):
        # The model's rejected or repaired answers come before the message they led to in the same second.
        answer = json.loads(a["record"]).get("action") in ("invalid_answer", "repaired_answer", "contradicted_check")
        rows.append((a["ts"], 0 if answer else 2, a["id"], "act", dict(a)))
    rows.sort(key=lambda r: (r[0], r[1], r[2]))
    out = [f"# {run}", ""]
    for ts, _, _, kind, r in rows:
        if kind == "msg":
            data = json.loads(r["data"])
            to = ",".join(json.loads(r["recipients"]))
            re_ = f" re #{r['re']}" if r.get("re") else ""
            out.append(f"[{hms(ts)}] #{r['id']} {r['sender']} -> {to} {r['type']}{re_}: {short(r['body'], 600)}")
            if data:
                out.append(f"    data: {short(data, 700)}")
            if r.get("why"):
                out.append(f"    why: {short(r['why'], 300)}")
            if r.get("reasoning"):
                out.append(f"    reasoning: {short(r['reasoning'], 900)}")
        else:
            rec = json.loads(r["record"])
            act = rec.get("action")
            if act == "post" and rec.get("ok") is not False:
                continue  # the message itself is listed; a post the hub rejected has no message, so show it
            line = f"[{hms(ts)}]    ({r['agent']} {act}"
            if act == "invalid_answer":
                line += f": {short(rec.get('error', ''), 200)} | answer: {short(rec.get('answer', ''), 1500)}"
            elif act == "repaired_answer":
                line += f": {rec.get('kind', '')} | answer: {short(rec.get('answer', ''), 1500)}"
            else:
                res = {k: v for k, v in rec.items() if k not in ("action",)}
                line += f": {short(res, 300)}"
            out.append(line + ")")
    return "\n".join(out) + "\n"


def connect_ro(db: str) -> sqlite3.Connection:
    """The log opened read-only (SQLite URI mode=ro): dumping a run never writes to its database."""
    d = sqlite3.connect("file:" + urllib.parse.quote(os.path.abspath(db)) + "?mode=ro", uri=True)
    d.row_factory = sqlite3.Row
    return d


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("db")
    p.add_argument("--out", required=True)
    p.add_argument("--like", default="")
    a = p.parse_args()
    d = connect_ro(a.db)
    os.makedirs(a.out, exist_ok=True)
    for (run,) in d.execute("SELECT DISTINCT run FROM messages WHERE run LIKE ? ORDER BY run", (f"%{a.like}%",)):
        with open(os.path.join(a.out, run + ".txt"), "w") as f:
            f.write(dump(d, run))
        print(run)


if __name__ == "__main__":
    main()
