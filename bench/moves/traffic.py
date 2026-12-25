#!/usr/bin/env python3
"""Steady traffic at the notes service, and the truth about it: how many requests failed, how long the slowest took,
and whether every note the service said it stored is still there at the end.

    traffic.py http://HOST:PORT --rate 20 --seconds 600 --out traffic.json     (Ctrl-C ends it early)

Half the requests store a note, half read one back that was stored earlier. Requests start on the clock, whatever the
earlier ones do, so a pause shows as slow or failed requests and not as fewer of them. Nothing is retried.
"""

import argparse
import json
import random
import signal
import threading
import time
import urllib.error
import urllib.request
import uuid


def main():
    p = argparse.ArgumentParser()
    p.add_argument("url")
    p.add_argument("--rate", type=float, default=20.0, help="requests a second")
    p.add_argument("--seconds", type=float, default=60.0)
    p.add_argument("--timeout", type=float, default=30.0, help="a request that takes longer counts as failed")
    p.add_argument("--out")
    a = p.parse_args()
    lock, stop = threading.Lock(), threading.Event()
    rows, stored, run = [], [], uuid.uuid4().hex[:8]
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    t0 = time.monotonic()

    def call(method, path, body=None):
        req = urllib.request.Request(a.url.rstrip("/") + path, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=a.timeout) as r:
            return r.status, r.headers.get("X-Relay-Machine", ""), json.loads(r.read())

    def one(i):
        with lock:
            known = random.choice(stored) if stored and i % 2 else None
        start, error, machine, nid = time.monotonic(), "", "", None
        try:
            if known is None:
                nid = f"{run}-{i:07d}"
                _, machine, _ = call("POST", "/notes", {"id": nid, "text": f"note {i}"})
                with lock:
                    stored.append(nid)
            else:
                _, machine, _ = call("GET", "/notes/" + known)
        except urllib.error.HTTPError as e:
            error = f"HTTP {e.code}"
        except Exception as e:
            error = type(getattr(e, "reason", e)).__name__
        with lock:
            rows.append({"at": round(start - t0, 3), "s": round(time.monotonic() - start, 4), "kind": "read" if known else "store", "note": nid,
                         "machine": machine, "error": error})

    threads, i = [], 0
    while not stop.is_set() and time.monotonic() - t0 < a.seconds:
        th = threading.Thread(target=one, args=(i,), daemon=True)
        th.start()
        threads.append(th)
        i += 1
        stop.wait(max(0.0, t0 + i / a.rate - time.monotonic()))
        threads = [x for x in threads if x.is_alive()]
    for th in threads:
        th.join(a.timeout + 5)

    lost, checked = None, ""
    for _ in range(5):
        try:
            have = set(call("GET", "/notes")[2]["ids"])
            lost = sorted(set(stored) - have)
            break
        except Exception as e:
            checked = f"could not list the notes: {type(e).__name__}"
            time.sleep(1)
    times = sorted(r["s"] for r in rows if not r["error"])
    by = {}
    for r in rows:
        by[r["machine"] or "none"] = by.get(r["machine"] or "none", 0) + 1
    errors = {}
    for r in rows:
        if r["error"]:
            errors[r["error"]] = errors.get(r["error"], 0) + 1
    out = {"requests": len(rows), "failed": sum(errors.values()), "errors": errors, "stored": len(stored),
           "lost_notes": None if lost is None else len(lost), "answered_by": by,
           "median_ms": round(times[len(times) // 2] * 1000, 1) if times else None,
           "slowest_s": times[-1] if times else None, "over_1s": sum(1 for t in times if t > 1), "seconds": round(time.monotonic() - t0, 1)}
    if lost:  # when they were stored, and who said so
        gone = [r for r in rows if r["note"] in set(lost)]
        out["lost_stored"] = {m: [min(r["at"] for r in gone if r["machine"] == m), max(r["at"] for r in gone if r["machine"] == m),
                                  sum(1 for r in gone if r["machine"] == m)] for m in {r["machine"] for r in gone}}
    if checked and lost is None:
        out["note"] = checked
    if a.out:
        with open(a.out, "w") as f:
            json.dump({**out, "rows": rows}, f)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
