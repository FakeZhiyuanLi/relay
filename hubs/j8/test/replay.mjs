// Replays recorded channel calls (record.py, fuzz.py) on the JavaScript hub in Node, in this process:
//   node hubs/j8/test/replay.mjs DIR [--first] [--part i/n]
// Stops a file at its first difference; `python3 hubs/j8/test/explain.py FILE INDEX` shows what Python answers there.
import { createHash } from 'node:crypto';
import { readFileSync, readdirSync, writeFileSync } from 'node:fs';
import { DatabaseSync } from 'node:sqlite';
import { join } from 'node:path';
import { gunzipSync } from 'node:zlib';
import { Channel } from '../js/channel.js';
import { Config } from '../js/config.js';
import { cmp } from '../js/py.js';
import { seed } from '../js/seed.js';
import { Server } from '../js/server.js';
import { Store } from '../js/store.js';

function canonical(v) {
  if (v === undefined) return '"<undefined>"';
  if (v instanceof Map || v instanceof Set) return '"<not plain data>"';
  if (v === null || typeof v !== 'object') return typeof v === 'string' ? quote(v) : JSON.stringify(v);
  if (Array.isArray(v)) return '[' + v.map(canonical).join(',') + ']';
  return '{' + Object.keys(v).sort(cmp).map((k) => quote(k) + ':' + canonical(v[k])).join(',') + '}';
}
const quote = (s) => JSON.stringify(s).replace(/[\u0080-\uffff]/g, (c) => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));
const digest = (v) => createHash('sha256').update(canonical(v)).digest('hex').slice(0, 20);

export function database() {
  const db = new DatabaseSync(':memory:');
  return {
    script: (text) => db.exec(text),
    sql(query, params) {
      const st = db.prepare(query);
      st.setReturnArrays(true);
      if (st.columns().length) return { rows: st.all(...params), last_id: 0 };
      return { rows: [], last_id: Number(st.run(...params).lastInsertRowid) };
    },
    close: () => db.close(),
  };
}

/** The server's practice ops, without HTTP. */
export function hub() {
  const clock = { now: 0 };
  let db = null;
  const open = (op, rows) => {
    db?.close();
    db = database();
    const store = new Store(db);
    seed(db, rows, op.sequence);
    return new Channel(new Config(op.config), store, op.run, () => clock.now, op.config_text);
  };
  return new Server({ host: { warn: console.error }, channel: null, clock, tokens: { agents: {} }, driver: 'x', open });
}

const [dir, ...flags] = process.argv.slice(2);
if (dir && process.argv[1] === import.meta.filename) {
  const part = flags.find((f) => f.startsWith('--part'))?.split('=')[1]?.split('/').map(Number) ?? [0, 1];
  const files = (dir.endsWith('.gz') ? [dir] : readdirSync(dir).filter((f) => f.endsWith('.gz')).sort().map((f) => join(dir, f)))
    .filter((_, i) => i % part[1] === part[0]);
  const server = hub();
  let calls = 0, bad = 0;
  const kinds = new Map();
  for (const file of files) {
    const [first, ...ops] = gunzipSync(readFileSync(file)).toString().trim().split('\n').map((l) => JSON.parse(l));
    let at = -1, out;
    try {
      for (const [table, rows] of Object.entries(first.rows)) server.practice({ op: 'rows', now: first.now, table, rows });
      server.practice({ ...first, op: 'open' });
      for (at = 0; at < ops.length; at++) {
        out = undefined;
        out = server.practice(ops[at]);
        calls++;
        if (digest(out) !== ops[at].want) throw new Error('another result');
      }
    } catch (e) {
      bad++;
      const op = ops[at] ?? {};
      const kind = `${op.op} ${op.raw?.type ?? ''}: ${e.message === 'another result' ? e.message : (e.stack ?? String(e)).split('\n').slice(0, 2).join(' ')}`;
      if (!kinds.has(kind)) kinds.set(kind, []);
      kinds.get(kind).push(`${file} ${at}`);
      if (flags.includes('--first')) {
        writeFileSync('/tmp/relay-j8-got.json', JSON.stringify(out ?? null));
        break;
      }
    }
  }
  for (const [kind, where] of [...kinds].sort((a, b) => b[1].length - a[1].length)) console.log(`${where.length} x ${kind}\n    ${where.slice(0, 2).join('\n    ')}`);
  console.log(`${files.length} channels, ${calls} calls: ${bad ? `${bad} channels differ` : 'all the same'}`);
  process.exit(bad ? 1 : 0);
}
