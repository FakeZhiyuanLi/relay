"""The append-only SQLite log: messages, rejects and model calls."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from typing import Any, Dict, Iterator, List, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run TEXT NOT NULL,
  at TEXT NOT NULL,
  ts REAL NOT NULL,
  sender TEXT NOT NULL,
  recipients TEXT NOT NULL,
  type TEXT NOT NULL,
  re INTEGER,
  body TEXT NOT NULL,
  data TEXT NOT NULL,
  why TEXT NOT NULL,
  expects TEXT,
  reasoning TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_run ON messages (run, id);
CREATE TABLE IF NOT EXISTS rejects (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run TEXT NOT NULL,
  at TEXT NOT NULL,
  sender TEXT NOT NULL,
  error TEXT NOT NULL,
  excerpt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS model_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run TEXT NOT NULL,
  agent TEXT NOT NULL,
  priority INTEGER NOT NULL,
  queued REAL NOT NULL,
  started REAL,
  ended REAL,
  prompt_tokens INTEGER,
  completion_tokens INTEGER,
  status TEXT NOT NULL,
  error TEXT
);
CREATE TABLE IF NOT EXISTS runs (
  run TEXT PRIMARY KEY,
  started TEXT NOT NULL,
  config TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            path = os.path.expanduser(path)
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def ensure_run(self, run: str, started: str, config_text: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO runs (run, started, config) VALUES (?, ?, ?)", (run, started, config_text)
            )

    def append(self, run: str, at: str, ts: float, msg: Dict[str, Any]) -> Dict[str, Any]:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO messages (run, at, ts, sender, recipients, type, re, body, data, why, expects, reasoning)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    run,
                    at,
                    ts,
                    msg["from"],
                    json.dumps(msg["to"]),
                    msg["type"],
                    msg["re"],
                    msg["body"],
                    json.dumps(msg["data"], ensure_ascii=False),
                    msg["why"],
                    json.dumps(msg["expects"]) if msg.get("expects") else None,
                    msg.get("reasoning") or "",
                ),
            )
            out = dict(msg)
            out.update({"id": cur.lastrowid, "run": run, "at": at, "ts": ts})
            return out

    def messages(self, run: str, after: int = 0, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        q = "SELECT * FROM messages WHERE run = ? AND id > ? ORDER BY id"
        args: List[Any] = [run, after]
        if limit:
            q += " LIMIT ?"
            args.append(limit)
        with self._lock:
            rows = self._db.execute(q, args).fetchall()
        return [_row(r) for r in rows]

    def reject(self, run: str, at: str, sender: str, error: str, excerpt: str) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO rejects (run, at, sender, error, excerpt) VALUES (?, ?, ?, ?, ?)",
                (run, at, sender, error[:500], excerpt[:500]),
            )

    def rejects(self, run: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM rejects WHERE run = ? ORDER BY id", (run,)).fetchall()
        return [dict(r) for r in rows]

    def model_call_start(self, run: str, agent: str, priority: int, queued: float) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO model_calls (run, agent, priority, queued, status) VALUES (?, ?, ?, ?, 'queued')",
                (run, agent, priority, queued),
            )
            return int(cur.lastrowid)

    def model_call_update(self, call_id: int, **fields: Any) -> None:
        allowed = {"started", "ended", "prompt_tokens", "completion_tokens", "status", "error"}
        keys = [k for k in fields if k in allowed]
        if not keys:
            return
        with self._lock:
            self._db.execute(
                "UPDATE model_calls SET " + ", ".join(f"{k} = ?" for k in keys) + " WHERE id = ?",
                [fields[k] for k in keys] + [call_id],
            )

    def model_calls(self, run: str) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM model_calls WHERE run = ? ORDER BY id", (run,)).fetchall()
        return [dict(r) for r in rows]


def _row(r: sqlite3.Row) -> Dict[str, Any]:
    return {
        "id": r["id"],
        "run": r["run"],
        "at": r["at"],
        "ts": r["ts"],
        "from": r["sender"],
        "to": json.loads(r["recipients"]),
        "type": r["type"],
        "re": r["re"],
        "body": r["body"],
        "data": json.loads(r["data"]),
        "why": r["why"],
        "expects": json.loads(r["expects"]) if r["expects"] else None,
        "reasoning": r["reasoning"],
    }


def iter_runs(store: Store) -> Iterator[str]:
    with store._lock:
        rows = store._db.execute("SELECT run FROM runs ORDER BY started").fetchall()
    for r in rows:
        yield r["run"]
