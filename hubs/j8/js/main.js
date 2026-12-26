// Starts the hub on j8. The practice day (relay/practice_j8.py) starts the program and writes one line of JSON to it:
// {config, config_text, run, db, now, tokens, driver, listen: [host, port], page_origin}, or {replay: true, ...} for the
// checks that replay recorded calls (test/replay.py), or {debate: question, names, model, run, db, tokens, listen, max_body} for a
// live debate (relay/debate_j8.py), or {live: true, config, config_text, run, db, tokens, driver, model, pages, listen} for a real
// patch day (relay/hub_j8.py). It prints {"port": n} once it listens.
import * as host from 'relay:host';
import { Channel } from './channel.js';
import { Config } from './config.js';
import { DebateServer } from './debate_server.js';
import { LiveServer } from './live_server.js';
import { Server } from './server.js';
import { Store } from './store.js';
import { seed } from './seed.js';

const db = {
  sql: (query, params) => JSON.parse(host.sql(query, JSON.stringify(params))),
  script: (text) => host.sql_script(text),
};
const start = JSON.parse(host.startup());
const clock = { now: start.now };
const channel_for = ({ config, run, config_text }, store) => new Channel(new Config(config), store, run, () => clock.now, config_text);

function open(op, rows) {
  host.sql_open(':memory:');
  const store = new Store(db);
  seed(db, rows, op.sequence);
  return channel_for(op, store);
}

let channel = null;
if (!start.replay && !start.debate && !start.live) {
  host.sql_open(start.db);
  channel = channel_for(start, new Store(db));
  channel.resume();
}
let server;
if (start.debate) {
  host.sql_open(start.db);
  server = new DebateServer({ host, store: new Store(db), start: { ...start, question: start.debate } });
} else if (start.live) {
  host.sql_open(start.db);
  const offset = start.clock_offset ?? 0; // for tests that need a fixed day
  channel = new Channel(new Config(start.config), new Store(db), start.run, () => host.now() + offset, start.config_text);
  server = new LiveServer({ host, channel, start });
} else {
  server = new Server({ host, channel, clock, tokens: start.tokens, driver: start.driver, page_origin: start.page_origin ?? null,
    open: start.replay ? open : null });
}
const port = host.listen(start.listen[0], start.listen[1], start.max_body ?? 64 * 1024);
// A run served again: its deadlines move by the time no hub ran, before the first tick and before any request is taken (they wait
// in the host's queue), and only once the port is ours.
const more = start.live ? { last_id: channel.last_id, resumed: channel.resume() } : {};
host.print(JSON.stringify({ port, ...more }));
await server.serve();
