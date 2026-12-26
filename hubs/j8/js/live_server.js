// The hub of a real patch day (relay/hub.py Hub and its handler): server.js on the real clock, with timeouts, the model queue,
// LabMon's facts, the console, the report and the event stream. What needs another program (Claude, LabMon, the report's page)
// is the helper's (relay/hub_helper.py); everything that decides something is here.
import { ModelQueue } from './models.js';
import { public_view, maybe_int } from './protocol.js';
import { AWAITING_CHECK, DOWN, FAILED } from './rules.js';
import { DRIVER, Server } from './server.js';
import { dumps, loads, mget } from './py.js';

const TICK_MS = 1000, KEEP_ALIVE_MS = 15000, MAX_EVENT_STREAMS = 8;
const PAGES = ['/', '/console', '/console.js'];

export class LiveServer extends Server {
  /** `start`: {tokens, driver, model, pages: {html, js, csp}}. */
  constructor({ host, channel, start }) {
    super({ host, channel, clock: null, tokens: start.tokens, driver: start.driver });
    this.pages = start.pages;
    this.models = new ModelQueue({ cfg: start.model, store: channel.store, run: channel.run, ask: (text) => host.helper(text), now: channel.clock, mono: () => host.mono() });
    this.streams = []; // {id, who, after, quiet_until}
    this.tick_at = host.mono() + TICK_MS;
  }

  next_deadline() {
    return Math.min(super.next_deadline(), this.models.deadline(), this.tick_at, ...this.streams.map((s) => s.quiet_until));
  }

  wake() {
    const now = this.host.mono();
    if (now >= this.tick_at) {
      this.tick_at = now + TICK_MS;
      try {
        this.channel.tick(); // before the long polls, so that they see a timeout at once
      } catch (e) { // keep ticking; the error is visible in the hub's output
        this.host.warn(`relay: tick failed: ${e.stack || e}`);
      }
    }
    this.models.expire(now);
    super.wake();
    this.streams = this.streams.filter((s) => this.feed(s, now));
  }

  /** Send an event stream what it has not had; false once its reader is gone. */
  feed(s, now) {
    let text = '';
    if (this.channel.last_id > s.after) {
      for (let msgs; (msgs = this.channel.read(s.who, s.after)).length;) {
        for (const m of msgs) text += `id: ${m.id}\nevent: message\ndata: ${dumps(public_view(m, this.reasoning_for(s.who)))}\n\n`;
        s.after = msgs[msgs.length - 1].id;
      }
    }
    if (!text && now < s.quiet_until) return true;
    s.quiet_until = now + KEEP_ALIVE_MS;
    return this.host.push(s.id, text || ': keep-alive\n\n');
  }

  /** 0 for an agent in the middle of a change, or whose check others wait for; else 1. */
  priority(agent) {
    const st = this.channel.referee.state;
    if ([DOWN, AWAITING_CHECK, FAILED].includes(mget(st.phase, agent))) return 0;
    return Array.from(st.check_requests.values()).some((r) => r.open && r.checker === agent) ? 0 : 1;
  }

  get(req, path, query) {
    if (PAGES.includes(path)) return this.page(req, path);
    if (!path.startsWith('/facts/') && path !== '/report' && path !== '/events') return super.get(req, path, query);
    const who = this.who(req);
    if (who === null) return;
    if (who === DRIVER) return this.send(req, 403, { error: "the starting program's token only closes the hub" });
    if (who === 'app') return this.send(req, 403, { error: "the app's token reads only the state and the messages" });
    if (path.startsWith('/facts/')) {
      const machine = path.slice('/facts/'.length);
      if (!this.channel.cfg.names.includes(machine)) return this.send(req, 404, { error: `unknown machine ${machine}` });
      return this.from_helper(req, { op: 'facts', machine }, (r) => this.send(req, 200, r.facts));
    }
    const reader = ['person', 'console'].includes(who);
    if (path === '/report') {
      if (!reader) return this.send(req, 403, { error: 'the report is for the person and the console' });
      return this.from_helper(req, { op: 'report' }, (r) => this.answer(req, 200, 'text/html; charset=utf-8', r.page));
    }
    if (!reader) return this.send(req, 403, { error: 'the event stream is for the person and the console' });
    if (this.streams.length >= MAX_EVENT_STREAMS) return this.send(req, 429, { error: 'too many event streams' });
    this.host.stream(req.id, 200, JSON.stringify({ 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-store' }));
    this.streams.push({ id: req.id, who, after: maybe_int(query.get('after') || '0') || 0, quiet_until: this.host.mono() + KEEP_ALIVE_MS });
  }

  /** The console page and its script; no token needed (the data calls need one). */
  page(req, path) {
    if (path === '/') return this.answer(req, 302, 'text/plain', '', { Location: '/console' });
    const script = path === '/console.js';
    this.answer(req, 200, `text/${script ? 'javascript' : 'html'}; charset=utf-8`, script ? this.pages.js : this.pages.html,
      { 'Content-Security-Policy': this.pages.csp, 'X-Content-Type-Options': 'nosniff', 'Referrer-Policy': 'no-referrer' });
  }

  from_helper(req, question, done) {
    this.host.helper(JSON.stringify(question)).then((text) => {
      const r = text === null ? { error: 'the helper has ended' } : loads(text);
      if (r.error !== undefined) throw new Error(r.error);
      done(r);
    }).catch((e) => this.failed(req, question.op, e));
  }

  state(who) {
    const st = super.state(who);
    st.model_waiting = this.models.line.length;
    if (['person', 'console'].includes(who)) st.model_spend = this.models.view();
    return st;
  }

  model(req, who, payload) {
    this.models.call(who, this.priority(who), payload).then(([status, answer]) => this.send(req, status, answer)).catch((e) => this.failed(req, 'POST /model', e));
  }

  /** The program that started this hub may close it, and nothing else: no more messages, and a last heartbeat. */
  practice(op) {
    if (op.op !== 'close') throw new Error(`no ${op.op} on a real day`);
    this.channel.close();
    return { ok: null };
  }
}
