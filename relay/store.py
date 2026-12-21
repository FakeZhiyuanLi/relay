"""The append-only SQLite log: messages, rejects and model calls (and the hub's heartbeat per run)."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from contextlib import contextmanager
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
CREATE TABLE IF NOT EXISTS actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  run TEXT NOT NULL,
  agent TEXT NOT NULL,
  at TEXT NOT NULL,
  ts REAL NOT NULL,
  record TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS actions_run ON actions (run, agent, id);
CREATE TABLE IF NOT EXISTS runs (
  run TEXT PRIMARY KEY,
  started TEXT NOT NULL,
  config TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS alive (
  run TEXT PRIMARY KEY,
  ts REAL NOT NULL
);
"""
# alive: the hub's heartbeat per run (Channel.heartbeat, from the hub's tick loop; not a channel message). A hub
# that serves the run again measures the time it was not running from it. Created by CREATE TABLE IF NOT EXISTS,
# so a log from before it opens as it is and has no heartbeat (the resume then counts from the last message).


# Claude only: the model that answered (a fallback may differ from the one asked), the cached input tokens,
# and the call's list-price cost in USD. NULL for oMLX calls.
MODEL_CALL_COLUMNS = (("model", "TEXT"), ("cache_read_tokens", "INTEGER"), ("cache_write_tokens", "INTEGER"),
                      ("cost_usd", "REAL"))


class Store:
    def __init__(self, path: str) -> None:
        if path != ":memory:":
            path = os.path.expanduser(path)
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._depth = 0
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(SCHEMA)
        # Columns added after the first logs were written (Claude as the model): add them to an older log.
        have = {r[1] for r in self._db.execute("PRAGMA table_info(model_calls)").fetchall()}
        for col, kind in MODEL_CALL_COLUMNS:
            if col not in have:
                self._db.execute(f"ALTER TABLE model_calls ADD COLUMN {col} {kind}")

    def close(self) -> None:
        with self._lock:
            self._db.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Group writes: all are kept or none. Holds the store's lock throughout."""
        with self._lock:
            if self._depth:
                self._depth += 1
                try:
                    yield
                finally:
                    self._depth -= 1
                return
            self._db.execute("BEGIN IMMEDIATE")
            self._depth = 1
            try:
                yield
            except BaseException:
                self._depth = 0
                self._db.execute("ROLLBACK")
                raise
            self._depth = 0
            self._db.execute("COMMIT")

    def append_action(self, run: str, agent: str, at: str, ts: float, record: Dict[str, Any]) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO actions (run, agent, at, ts, record) VALUES (?, ?, ?, ?, ?)",
                (run, agent, at, ts, json.dumps(record, ensure_ascii=True, default=str)),
            )
            return int(cur.lastrowid)

    def actions(self, run: str, agent: Optional[str] = None) -> List[Dict[str, Any]]:
        q = "SELECT * FROM actions WHERE run = ?"
        args: List[Any] = [run]
        if agent is not None:
            q += " AND agent = ?"
            args.append(agent)
        with self._lock:
            rows = self._db.execute(q + " ORDER BY id", args).fetchall()
        out = []
        for r in rows:
            rec = json.loads(r["record"])
            rec.update({"id": r["id"], "agent": r["agent"], "at": r["at"], "ts": r["ts"]})
            out.append(rec)
        return out

    def ensure_run(self, run: str, started: str, config_text: str) -> str:
        """Create the run if it is new. Returns the config text the run was started with."""
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO runs (run, started, config) VALUES (?, ?, ?)", (run, started, config_text)
            )
            row = self._db.execute("SELECT config FROM runs WHERE run = ?", (run,)).fetchone()
            return row["config"] if row else config_text

    def run_config(self, run: str) -> Optional[str]:
        """The config text the run was started with, or None (no such run)."""
        with self._lock:
            row = self._db.execute("SELECT config FROM runs WHERE run = ?", (run,)).fetchone()
        return row["config"] if row else None

    def set_alive(self, run: str, ts: float) -> None:
        """Record that the hub serving `run` was running at `ts` (its heartbeat)."""
        with self._lock:
            self._db.execute("INSERT OR REPLACE INTO alive (run, ts) VALUES (?, ?)", (run, float(ts)))

    def alive_at(self, run: str) -> Optional[float]:
        """The hub's last heartbeat for `run`, or None (none recorded: a new run, or a log from before heartbeats)."""
        with self._lock:
            row = self._db.execute("SELECT ts FROM alive WHERE run = ?", (run,)).fetchone()
        return float(row["ts"]) if row else None

    def latest_run(self) -> Optional[str]:
        with self._lock:
            row = self._db.execute("SELECT run FROM runs ORDER BY started DESC, rowid DESC LIMIT 1").fetchone()
        return row["run"] if row else None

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
                    json.dumps(msg["data"], ensure_ascii=True),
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
        allowed = {"started", "ended", "prompt_tokens", "completion_tokens", "status", "error"} | {
            c for c, _ in MODEL_CALL_COLUMNS}
        keys = [k for k in fields if k in allowed]
        if not keys:
            return
        with self._lock:
            self._db.execute(
                "UPDATE model_calls SET " + ", ".join(f"{k} = ?" for k in keys) + " WHERE id = ?",
                [fields[k] for k in keys] + [call_id],
            )

    def model_cost_usd(self, run: str) -> float:
        """What the run's model calls cost so far (Claude only; 0 for oMLX), so a restarted hub keeps its budget."""
        with self._lock:
            row = self._db.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM model_calls WHERE run = ?", (run,)).fetchone()
        return float(row[0])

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
