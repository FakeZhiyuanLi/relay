// The append-only SQLite log, in the Python hub's format (relay/store.py): `relay report` and Python's Store read what
// this hub wrote. `db` is {sql(query, params) -> {rows, last_id}, script(text)}; main.js makes it from the host.
import { dumps, loads, truthy } from './py.js';

const SCHEMA = `
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT NOT NULL, at TEXT NOT NULL, ts REAL NOT NULL, sender TEXT NOT NULL,
  recipients TEXT NOT NULL, type TEXT NOT NULL, re INTEGER, body TEXT NOT NULL, data TEXT NOT NULL, why TEXT NOT NULL,
  expects TEXT, reasoning TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_run ON messages (run, id);
CREATE TABLE IF NOT EXISTS rejects (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT NOT NULL, at TEXT NOT NULL, sender TEXT NOT NULL, error TEXT NOT NULL,
  excerpt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS actions (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT NOT NULL, agent TEXT NOT NULL, at TEXT NOT NULL, ts REAL NOT NULL,
  record TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS actions_run ON actions (run, agent, id);
CREATE TABLE IF NOT EXISTS model_calls (
  id INTEGER PRIMARY KEY AUTOINCREMENT, run TEXT NOT NULL, agent TEXT NOT NULL, priority INTEGER NOT NULL, queued REAL NOT NULL,
  started REAL, ended REAL, prompt_tokens INTEGER, completion_tokens INTEGER, status TEXT NOT NULL, error TEXT, model TEXT,
  cache_read_tokens INTEGER, cache_write_tokens INTEGER, cost_usd REAL
);
CREATE TABLE IF NOT EXISTS runs (run TEXT PRIMARY KEY, started TEXT NOT NULL, config TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS alive (run TEXT PRIMARY KEY, ts REAL NOT NULL);
`;
const CALL_FIELDS = ['started', 'ended', 'prompt_tokens', 'completion_tokens', 'status', 'error', 'model', 'cache_read_tokens',
  'cache_write_tokens', 'cost_usd'];
const COLUMNS = 'id, run, at, ts, sender, recipients, type, re, body, data, why, expects, reasoning';

export class Store {
  constructor(db) {
    this.db = db;
    this.depth = 0;
    db.script('PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL;' + SCHEMA);
  }

  /** Group writes: all are kept or none. */
  transaction(fn) {
    if (this.depth) {
      this.depth++;
      try { return fn(); } finally { this.depth--; }
    }
    this.db.script('BEGIN IMMEDIATE');
    this.depth = 1;
    let out;
    try {
      out = fn();
    } catch (e) {
      this.depth = 0;
      this.db.script('ROLLBACK');
      throw e;
    }
    this.depth = 0;
    this.db.script('COMMIT');
    return out;
  }

  append_action(run, agent, at, ts, record) {
    return this.db.sql('INSERT INTO actions (run, agent, at, ts, record) VALUES (?, ?, ?, ?, ?)',
      [run, agent, at, ts, dumps(record)]).last_id;
  }

  actions(run, agent = null) {
    const { rows } = this.db.sql('SELECT id, agent, at, ts, record FROM actions WHERE run = ?'
      + (agent === null ? '' : ' AND agent = ?') + ' ORDER BY id', agent === null ? [run] : [run, agent]);
    return rows.map(([id, who, at, ts, record]) => Object.assign(loads(record), { id, agent: who, at, ts }));
  }

  /** Create the run if it is new. Returns the config text it was started with. */
  ensure_run(run, started, config_text) {
    this.db.sql('INSERT OR IGNORE INTO runs (run, started, config) VALUES (?, ?, ?)', [run, started, config_text]);
    const { rows } = this.db.sql('SELECT config FROM runs WHERE run = ?', [run]);
    return rows.length ? rows[0][0] : config_text;
  }

  set_alive(run, ts) {
    this.db.sql('INSERT OR REPLACE INTO alive (run, ts) VALUES (?, ?)', [run, ts]);
  }

  alive_at(run) {
    const { rows } = this.db.sql('SELECT ts FROM alive WHERE run = ?', [run]);
    return rows.length ? rows[0][0] : null;
  }

  append(run, at, ts, msg) {
    const { last_id } = this.db.sql(`INSERT INTO messages (run, at, ts, sender, recipients, type, re, body, data, why, expects,
      reasoning) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)`, [run, at, ts, msg.from, dumps(msg.to), msg.type, msg.re, msg.body,
      dumps(msg.data), msg.why, truthy(msg.expects) ? dumps(msg.expects) : null, msg.reasoning || '']);
    return { ...msg, id: last_id, run, at, ts };
  }

  messages(run, after = 0, limit = null) {
    const { rows } = this.db.sql(`SELECT ${COLUMNS} FROM messages WHERE run = ? AND id > ? ORDER BY id`
      + (limit ? ' LIMIT ?' : ''), limit ? [run, after, limit] : [run, after]);
    return rows.map(([id, r, at, ts, sender, to, type, re, body, data, why, expects, reasoning]) => ({ id, run: r, at, ts,
      from: sender, to: JSON.parse(to), type, re, body, data: loads(data), why,
      expects: expects ? JSON.parse(expects) : null, reasoning }));
  }

  model_call_start(run, agent, priority, queued) {
    return this.db.sql("INSERT INTO model_calls (run, agent, priority, queued, status) VALUES (?, ?, ?, ?, 'queued')", [run, agent, priority, queued]).last_id;
  }

  model_call_update(id, fields) {
    const keys = CALL_FIELDS.filter((k) => fields[k] !== undefined);
    this.db.sql(`UPDATE model_calls SET ${keys.map((k) => `${k} = ?`).join(', ')} WHERE id = ?`, [...keys.map((k) => fields[k]), id]);
  }

  /** What the run's model calls cost so far, so a hub that serves it again keeps its budget. */
  model_cost_usd(run) {
    return this.db.sql('SELECT COALESCE(SUM(cost_usd), 0) FROM model_calls WHERE run = ?', [run]).rows[0][0];
  }

  reject(run, at, sender, error, excerpt) {
    this.db.sql('INSERT INTO rejects (run, at, sender, error, excerpt) VALUES (?, ?, ?, ?, ?)',
      [run, at, sender, Array.from(error).slice(0, 500).join(''), excerpt.slice(0, 500)]);
  }
}
