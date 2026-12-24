// Starts the hub on j8. The practice day (relay/practice_j8.py) starts the program and writes one line of JSON to it:
// {config, config_text, run, db, now, tokens, driver, listen: [host, port], page_origin}, or {replay: true, ...} for the
// checks that replay recorded calls (test/replay.py). It prints {"port": n} once it listens.
import * as host from 'relay:host';
import { Channel } from './channel.js';
import { Config } from './config.js';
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
if (!start.replay) {
  host.sql_open(start.db);
  channel = channel_for(start, new Store(db));
  channel.resume();
}
const server = new Server({ host, channel, clock, tokens: start.tokens, driver: start.driver, page_origin: start.page_origin ?? null,
  open: start.replay ? open : null });
host.print(JSON.stringify({ port: host.listen(start.listen[0], start.listen[1]) }));
await server.serve();
