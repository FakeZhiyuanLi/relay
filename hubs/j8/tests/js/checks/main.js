// Calls every function of relay:host that needs no HTTP client. The first thing that is wrong throws, which ends the
// process with exit code 1 and the stack. Run by tests/host.rs with {"hello": ...} on stdin and a database path in it.
import host, { startup, listen, next, reply, now, mono, same, sql_open, sql_script, sql, print } from 'relay:host';
import * as all from 'relay:host';
import { late } from './late.js';

const eq = (got, want) => {
  const [g, w] = [JSON.stringify(got), JSON.stringify(want)];
  if (!Object.is(got, want) && g !== w) throw new Error(`got ${g}, not ${w}`);
};
const throws = (f, name, text) => {
  let e = null;
  try { f(); } catch (x) { e = x; }
  if (!(e instanceof Error) || e.name !== name || !e.message.includes(text)) throw new Error(`threw ${e}, not ${name} with ${text}`);
  if (!e.stack.includes('main.js')) throw new Error(`no stack: ${e.stack}`);
};
const rows = (query, ...params) => JSON.parse(sql(query, JSON.stringify(params))).rows;

// The module and top-level await, also in an import.
eq(late, 'late');
eq(Object.keys(all).sort(), ['default', 'exit', 'helper', 'listen', 'mono', 'next', 'now', 'print', 'push', 'reply', 'same', 'sql', 'sql_open', 'sql_script', 'startup', 'stream', 'warn']);
eq(host.sql_open === sql_open, true);
print('ok module');

const config = JSON.parse(startup());
eq(config.hello, 'wörld \u{1f600}');
eq(startup(), startup());
print('ok startup');

const t = now();
eq(t > 1.7e9 && t < 1e11, true);
eq(Array.from({ length: 20 }, () => now()).some((x) => x % 1 !== 0), true);
const m = mono();
eq(m >= 0 && mono() >= m, true);
print('ok clocks');

eq([same('abc', 'abc'), same('', ''), same('é😀', 'é😀')], [true, true, true]);
eq([same('abc', 'abd'), same('abc', 'ab'), same('ab', 'abc'), same('', 'a'), same('a', ''), same('\0', '')], [false, false, false, false, false, false]);
print('ok same');

eq(await next(0), null);
let start = mono();
eq(await next(80), null);
eq(mono() - start >= 80 && mono() - start < 2000, true);
start = mono();
const order = [];
await Promise.all([next(120).then(() => order.push(120)), next(40).then(() => order.push(40)), next(80).then(() => order.push(80))]);
eq(order, [40, 80, 120]);
eq(mono() - start < 2000, true);
for (let i = 0; i < 2000; i++) eq(await next(0), null);
throws(() => next(), 'TypeError', 'needs a number');
reply(12345, 200, '{}', '');
reply(-1, 200, '{}', '');
throws(() => reply(1, 99, '{}', ''), 'Error', '99 is not a status');
throws(() => reply(1, 200, '{"a": 1}', ''), 'Error', 'not a JSON object of strings');
print('ok next and reply');

throws(() => listen('127.0.0.1', -1), 'Error', '-1 is not a port number');
throws(() => listen('127.0.0.1', 1.5), 'Error', 'port');
throws(() => listen('192.0.2.1', 0), 'Error', 'cannot listen on 192.0.2.1:0: ');
eq(listen('127.0.0.1', 0) > 0, true);
throws(() => listen('127.0.0.1', 0), 'Error', 'already listening');
print('ok listen');

throws(() => sql('SELECT 1', '[]'), 'Error', 'no database is open');
throws(() => sql_open('/nowhere/at/all.db'), 'Error', 'unable to open database file');
sql_open(':memory:');
eq(rows('SELECT 1, null, 2.5, ?, ?', true, false), [[1, null, 2.5, 1, 0]]);
sql_open(config.db); // replaces the one in memory
sql_script('PRAGMA journal_mode=WAL; PRAGMA synchronous=NORMAL; CREATE TABLE t (id INTEGER PRIMARY KEY, v, r REAL, u TEXT UNIQUE)');
eq(rows('PRAGMA journal_mode'), [['wal']]);
eq(JSON.parse(sql('INSERT INTO t (v) VALUES (?)', '["x"]')), { rows: [], last_id: 1 });
eq(JSON.parse(sql('INSERT INTO t (v) VALUES (?)', '["y"]')).last_id, 2);
eq(rows('SELECT id, v FROM t ORDER BY id'), [[1, 'x'], [2, 'y']]);
eq(rows('SELECT id FROM t WHERE id > 99'), []);
eq(rows('UPDATE t SET v = v WHERE id = 1 RETURNING v'), [['x']]);

// Text: every control character, every code point in steps, the ends of each UTF-8 length.
let text = '';
for (let c = 0; c < 0x300; c++) text += String.fromCodePoint(c);
for (let c = 0x300; c <= 0x10ffff; c += 97) if (c < 0xd800 || c > 0xdfff) text += String.fromCodePoint(c);
text += '\u2028\u2029\ufeff\uffff\u{10000}\u{10f800}\u{10ffff}"\\\r\n';
for (const s of [text, '', '\0', 'null', '😀'.repeat(3), "'; DROP TABLE t; --"]) {
  sql('UPDATE t SET v = ? WHERE id = 1', JSON.stringify([s]));
  const [[back, type]] = rows('SELECT v, typeof(v) FROM t WHERE id = 1');
  if (back !== s || type !== 'text') throw new Error(`the text came back wrong: ${JSON.stringify(s).slice(0, 80)}`);
}
throws(() => sql('SELECT ?', JSON.stringify(['\ud800'])), 'Error', 'half a surrogate pair');

// Numbers: the value and SQLite's type.
for (const [x, type] of [[0, 'integer'], [-1, 'integer'], [2 ** 31, 'integer'], [2 ** 53 - 1, 'integer'], [-(2 ** 53 - 1), 'integer'],
  [2 ** 53, 'real'], [2 ** 60, 'real'], [1e21, 'real'], [1800000000.25, 'real'], [1735689600.123456, 'real'], [0.1, 'real'], [-1.5e-7, 'real'],
  [5e-324, 'real'], [Number.MAX_VALUE, 'real'], [1 / 3, 'real']]) {
  sql('UPDATE t SET v = ? WHERE id = 1', JSON.stringify([x]));
  eq(rows('SELECT v, typeof(v) FROM t WHERE id = 1'), [[x, type]]);
}
sql('UPDATE t SET r = ? WHERE id = 1', '[1800000000]');
eq(rows('SELECT r, typeof(r) FROM t WHERE id = 1'), [[1800000000, 'real']]);
eq(sql('SELECT 9223372036854775807, 9007199254740993, 1e999, 5.0', '[]').startsWith('{"rows": [[9223372036854775807, 9007199254740993, 1e999, 5.0]]'), true);

// Errors, with SQLite's own words.
throws(() => sql('SELEC 1', '[]'), 'Error', 'near "SELEC": syntax error');
throws(() => sql('SELECT * FROM missing', '[]'), 'Error', 'no such table: missing');
throws(() => sql('SELECT ?', '[]'), 'Error', 'Wrong number of parameters');
throws(() => sql('SELECT 1; SELECT 2', '[]'), 'Error', 'Multiple statements');
throws(() => sql('SELECT 1', '{}'), 'Error', 'not a JSON array');
throws(() => sql("SELECT x'00'", '[]'), 'Error', 'BLOB');
throws(() => sql("SELECT CAST(x'ff' AS TEXT)", '[]'), 'Error', 'not valid UTF-8');
sql('UPDATE t SET u = ? WHERE id = 1', '["one"]');
throws(() => sql('UPDATE t SET u = ? WHERE id = 2', '["one"]'), 'Error', 'UNIQUE constraint failed: t.u');
throws(() => sql_script('SELECT 1; NONSENSE'), 'Error', 'near "NONSENSE": syntax error');

// Transactions.
const before = rows('SELECT * FROM t');
sql_script('BEGIN IMMEDIATE');
sql('INSERT INTO t (v) VALUES (?)', '["gone"]');
sql('UPDATE t SET v = 7', '[]');
eq(rows('SELECT count(*) FROM t'), [[3]]);
sql_script('ROLLBACK');
eq(rows('SELECT * FROM t'), before);
throws(() => sql_script('ROLLBACK'), 'Error', 'no transaction is active');
sql_script('BEGIN IMMEDIATE; INSERT INTO t (v) VALUES (8); COMMIT');
eq(rows('SELECT count(*) FROM t'), [[3]]);
print('ok sql');

// The rest of the engine that the host depends on: a promise rejected and handled later in the same turn is no error.
const p = Promise.reject(new Error('handled'));
await p.catch(() => {});
print('done é😀');
