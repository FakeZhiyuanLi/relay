// The hub's HTTP API, as relay/hub.py answers it: messages, state, approve, answer and actions. What only a real day needs is in
// live_server.js: the model queue, LabMon facts, the console and report pages, the event stream.
//
// `POST /practice` replaces what the simulation does to a hub in its own process: it sets the clock, posts for the
// scripted agents, ticks. Only the practice day has its token (made for each day, never written to a file).
import { ChannelClosed } from './channel.js';
import { InvalidMessage, maybe_int, public_view } from './protocol.js';
import { DECISION_HELPS, help_decisions, snapshot } from './rules.js';
import { machine_results } from './results.js';
import { dumps, get, has, is_dict, loads, obj, strip, truthy } from './py.js';

const MAX_WAIT_S = 30.0;
export const DRIVER = 'practice day';

export class Server {
  /** `open(op)` makes a channel for the op "open" (replays only; else null). */
  constructor({ host, channel, clock, tokens, driver, page_origin = null, open = null }) {
    Object.assign(this, { host, channel, clock, page_origin, open });
    this.tokens = [...Object.entries(tokens.agents).map(([name, t]) => [t, name]), [tokens.person, 'person'],
      [tokens.console, 'console'], [tokens.app, 'app'], [driver, DRIVER]].filter(([t]) => t);
    this.rows = [];
    this.waiting = []; // long polls: {id, headers, who, after, until}
  }

  /** Answer requests until the process ends. */
  async serve() {
    for (;;) {
      const now = this.host.mono();
      const until = this.next_deadline();
      const text = await this.host.next(until === Infinity ? -1 : Math.max(0, until - now));
      if (text !== null) this.handle(JSON.parse(text));
      this.wake();
    }
  }

  /** When something has to be done even if no request comes (by the host's mono()). */
  next_deadline() {
    return Math.min(Infinity, ...this.waiting.map((w) => w.until));
  }

  /** Answer the long polls that have messages now, or whose time is over. */
  wake() {
    const now = this.host.mono();
    this.waiting = this.waiting.filter((w) => {
      let waits = false;
      this.guard(w, 'GET /messages', () => {
        const msgs = this.channel.last_id > w.after || now >= w.until ? this.channel.read(w.who, w.after) : [];
        waits = !msgs.length && now < w.until;
        if (!waits) this.messages(w, msgs);
      });
      return waits;
    });
  }

  handle(req) {
    this.guard(req, `${req.method} ${req.target.split('?')[0]}`, () => this.route(req));
  }

  /** One request's failure is an answer to that request, and never the end of the hub. */
  guard(req, name, work) {
    try {
      work();
    } catch (e) {
      if (e instanceof ChannelClosed) return this.send(req, 503, { error: e.message });
      this.failed(req, name, e);
    }
  }

  failed(req, name, e) {
    this.host.warn(`relay: ${name} failed: ${e.stack || e}`);
    this.send(req, 500, { error: 'internal error' });
  }

  send(req, status, payload) {
    this.answer(req, status, 'application/json; charset=utf-8', dumps(payload));
  }

  answer(req, status, type, body, more = {}) {
    const headers = { 'Content-Type': type, 'Cache-Control': 'no-store', ...more };
    if (this.from_page(req)) Object.assign(headers, { 'Access-Control-Allow-Origin': req.headers.origin, Vary: 'Origin' });
    this.host.reply(req.id, status, JSON.stringify(headers), body);
  }

  /** The approval app's j8 build asks from its page: that one origin may, with a token as always. */
  from_page(req) {
    return this.page_origin !== null && get(req.headers, 'origin') === this.page_origin;
  }

  who(req) {
    const header = get(req.headers, 'authorization');
    if (header !== null && header.startsWith('Bearer ')) {
      const given = strip(header.slice(7));
      for (const [token, who] of this.tokens) if (this.host.same(token, given)) return who;
    }
    this.send(req, 401, { error: 'missing or unknown token' });
    return null;
  }

  route(req) {
    const [, path, query = ''] = /^([^?#]*)(?:\?([^#]*))?/.exec(req.target);
    if (req.method === 'OPTIONS') {
      const ok = this.from_page(req);
      return this.answer(req, ok ? 204 : 403, 'text/plain', '', ok
        ? { 'Access-Control-Allow-Methods': 'GET, POST', 'Access-Control-Allow-Headers': 'Authorization, Content-Type' } : {});
    }
    if (req.method === 'GET') return this.get(req, path, parse_query(query));
    if (req.method === 'POST') return this.post(req, path);
    return this.send(req, 501, { error: `unsupported method ${req.method}` });
  }

  get(req, path, query) {
    if (path === '/healthz') return this.answer(req, 200, 'text/plain', 'ok\n');
    const who = this.who(req);
    if (who === null) return;
    if (who === DRIVER) return this.send(req, 403, { error: "the practice day's token is for POST /practice" });
    if (who === 'app' && !['/messages', '/state'].includes(path)) {
      return this.send(req, 403, { error: "the app's token reads only the state and the messages" });
    }
    if (path === '/messages') {
      const after = maybe_int(query.get('after') || '0') || 0;
      const wait = Math.max(0, Math.min(seconds(query.get('wait') ?? '0'), MAX_WAIT_S));
      // wake() runs right after this and answers at once when there is something, or no wait was asked for.
      this.waiting.push({ id: req.id, headers: req.headers, who, after, until: this.host.mono() + wait * 1000 });
    } else if (path === '/state') this.send(req, 200, this.state(who));
    else if (path === '/actions') this.send(req, 200, { actions: this.channel.actions(who) });
    else this.send(req, 404, { error: 'not found' });
  }

  messages(req, msgs) {
    this.send(req, 200, { messages: msgs.map((m) => public_view(m, this.reasoning_for(req.who))), last_id: this.channel.last_id });
  }

  reasoning_for(who) {
    return ['person', 'console'].includes(who) && this.channel.cfg.reasoning === 'full';
  }

  state(who) {
    const st = this.channel.state();
    st.model_waiting = 0; // no model on a practice day
    st.down_spans = this.channel.down_spans();
    for (const h of st.helps) {
      if (DECISION_HELPS.includes(h.reason)) h.decisions = [...help_decisions(h.reason)];
    }
    if (['person', 'console', 'app'].includes(who)) st.results = machine_results(this.channel.store, this.channel.run, st);
    return st;
  }

  post(req, path) {
    const who = this.who(req);
    if (who === null) return;
    if (get(req.headers, 'content-length') === null) return this.send(req, 400, { error: 'a JSON body with Content-Length is required' });
    if (has(req, 'problem')) return this.send(req, 400, { error: req.problem }); // the host could not read the body
    let payload;
    try {
      payload = loads(req.body);
    } catch {
      return this.send(req, 400, { error: 'the body is not valid JSON' });
    }
    if (who === DRIVER) {
      return path === '/practice' ? this.send(req, 200, this.practice(payload)) : this.send(req, 404, { error: 'not found' });
    }
    try {
      if (path === '/messages') return this.post_message(req, who, payload);
      if (path === '/approve' || path === '/answer') return this.decide(req, path, who, payload);
      if (path === '/actions') {
        if (!this.channel.cfg.names.includes(who)) return this.send(req, 403, { error: 'only agents record actions' });
        return this.send(req, 200, this.channel.log_action(who, payload));
      }
      if (path === '/model') {
        return this.channel.cfg.names.includes(who) ? this.model(req, who, payload) : this.send(req, 403, { error: 'only agents call the model' });
      }
    } catch (e) {
      if (e instanceof InvalidMessage) return this.send(req, 400, { error: e.message });
      throw e;
    }
    return this.send(req, 404, { error: 'not found' });
  }

  model(req) {
    return this.send(req, 501, { error: 'a practice day has no model' });
  }

  post_message(req, who, payload) {
    if (who === 'console') return this.send(req, 403, { error: 'the console token is read-only' });
    if (who === 'app') return this.send(req, 403, { error: "the app's token only approves and answers" });
    const { accepted, message, derived } = this.channel.post(payload, who);
    const full = this.reasoning_for(who);
    return this.send(req, 200, { accepted, message: public_view(message, full), derived: derived.map((m) => public_view(m, full)) });
  }

  /** The person's approval or answer, with their own token or the app's. */
  decide(req, path, who, payload) {
    if (!['person', 'app'].includes(who)) {
      return this.send(req, 403, { error: `only the person ${path === '/approve' ? 'approves' : 'answers'}` });
    }
    const asked = is_dict(payload) ? payload : {};
    // Schedule versions and help ids start again in every run, so the app always names the run it shows.
    if ((who === 'app' || has(asked, 'run')) && get(asked, 'run') !== this.channel.run) {
      return this.send(req, 409, { error: `this is for another run; the hub serves ${this.channel.run}` });
    }
    let msg;
    if (path === '/approve') msg = approved(asked);
    else if (answers(asked)) msg = answer(asked);
    else return this.send(req, 400, { error: 'an answer is {"run", "help", "body"}, and "decision" or "allow_reboot"' });
    const { accepted, message } = this.channel.post(msg, 'person');
    return this.send(req, accepted ? 200 : 409, { accepted, message: public_view(message) });
  }

  /** One step of the simulation: {"op", "now", ...} -> {"ok": result} or {"error": {"type", "text"}}. */
  practice(op) {
    this.clock.now = op.now;
    const ch = this.channel;
    try {
      switch (op.op) {
        // Replays only. A log to start with can be larger than one request may be, so its rows come before it.
        case 'rows': if (this.open) { this.rows.push(op); return { ok: null }; } break;
        case 'open': if (this.open) { this.channel = this.open(op, this.rows.splice(0)); return { ok: null }; } break;
        case 'post': return { ok: ch.post(op.raw, op.who) };
        case 'tick': return { ok: ch.tick() };
        case 'resume': return { ok: ch.resume() };
        case 'read': return { ok: ch.read(op.who, op.after, op.limit) };
        case 'state': return { ok: ch.state() };
        case 'log_action': return { ok: ch.log_action(op.who, op.record) };
        case 'actions': return { ok: ch.actions(op.who) };
        case 'close': ch.close(); return { ok: null };
        case 'snapshot': return { ok: snapshot(ch.referee) };
        case 'view': return { ok: view(ch) };
      }
    } catch (e) {
      if (e instanceof InvalidMessage) return { error: { type: 'InvalidMessage', text: e.message } };
      if (e instanceof ChannelClosed) return { error: { type: 'ChannelClosed', text: e.message } };
      throw e;
    }
    throw new Error(`unknown practice op ${op.op}`);
  }
}

/** What the simulation reads of the referee besides the state summary (simrun.py). */
function view({ referee }) {
  const s = referee.state;
  return { last_id: s.last_id, stopped: s.stopped, phase: obj(s.phase), rollbacks: obj(s.rollbacks), svc: obj(s.svc), moves: obj(s.moves),
    waivers: obj(s.waivers), notes_open_at: s.notes_open_at, services_settled: referee.services_settled(),
    deadlines: Array.from(s.expectations.values()).filter((e) => !e.closed).map((e) => e.deadline) };
}

/** urllib.parse.parse_qs, the first value of each name, for names and values that matter here (ASCII ones). */
export function parse_query(query) {
  const out = new Map();
  const text = (s) => {
    try {
      return decodeURIComponent(s.replaceAll('+', ' '));
    } catch {
      return '\ufffd'; // not a number, whatever it is
    }
  };
  for (const part of query.split('&')) {
    const at = part.indexOf('=');
    if (at < 0 || at === part.length - 1) continue; // no value
    const name = text(part.slice(0, at));
    if (!out.has(name)) out.set(name, text(part.slice(at + 1)));
  }
  return out;
}

/** float(text), and 0 for what it refuses. */
export function seconds(text) {
  const t = strip(text).toLowerCase();
  if (/^\+?inf(inity)?$/.test(t)) return Infinity;
  return /^[+-]?(\d+(_\d+)*(\.(\d+(_\d+)*)?)?|\.\d+(_\d+)*)(e[+-]?\d+(_\d+)*)?$/.test(t) ? Number(t.replaceAll('_', '')) : 0;
}

function approved(asked) {
  const msg = { type: 'approved', to: ['all'], data: { version: get(asked, 'version') } };
  if (truthy(get(asked, 'body'))) msg.body = asked.body;
  if (get(asked, 'allow_reboot') !== null) msg.data.allow_reboot = asked.allow_reboot;
  return msg;
}

/** An answer closes its question for good, so nothing may get lost on the way: a text, and no unknown field. */
function answers(asked) {
  const body = get(asked, 'body');
  return truthy(body) && (typeof body !== 'string' || strip(body) !== '')
    && Object.keys(asked).every((k) => ['run', 'help', 'body', 'decision', 'allow_reboot'].includes(k));
}

function answer(asked) {
  const data = {};
  for (const k of ['decision', 'allow_reboot']) if (get(asked, k) !== null) data[k] = asked[k];
  return { type: 'answer', to: ['all'], re: get(asked, 'help'), body: get(asked, 'body'), data };
}
