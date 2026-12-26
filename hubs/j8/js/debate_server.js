// The hub of a live debate (relay/debate_live.py DebateHub): it waits until every machine's agent has joined with what it
// measured there, opens the debate (debate.js), passes words on and lets the agents think through the model queue.
import { Debate, Refused } from './debate.js';
import { ModelQueue } from './models.js';
import { Server, parse_query, seconds } from './server.js';
import { equal, get, has, is_dict, is_str, len, loads, obj, sorted } from './py.js';

const MAX_WAIT_S = 30.0;

export class DebateServer extends Server {
  /** `start`: {names, model, run, tokens, question, max_body}; `question`: {question, public, max_rounds, machines}. */
  constructor({ host, store, start }) {
    super({ host, channel: null, clock: null, tokens: start.tokens });
    const { names, question, run } = start;
    if (!equal(sorted(Object.keys(question.machines)), sorted(names))) throw new Error(`the question must be about the config's machines: ${names.join(', ')}`);
    const problem = Debate.problem(question.machines);
    if (problem) throw new Error(problem);
    Object.assign(this, { names, question, run, store, max_body: start.max_body, joined: new Map() });
    this.now = () => host.now();
    this.models = new ModelQueue({ cfg: start.model, store, run, ask: (text) => host.helper(text), now: this.now, mono: () => host.mono() });
    this.debate = store.messages(run, 0, 1).length ? new Debate(store, run, this.now) : null; // served again after a stop
  }

  next_deadline() {
    return Math.min(super.next_deadline(), this.models.deadline());
  }

  /** Answer the agents that wait for their turn and have it now, or whose time is over. */
  wake() {
    const now = this.host.mono();
    this.models.expire(now);
    this.waiting = this.waiting.filter((w) => {
      let waits = false;
      this.guard(w, 'GET /debate/turn', () => {
        const turn = this.turn(w.who);
        waits = !turn.over && turn.text === null && now < w.until;
        if (!waits) this.send(w, 200, turn);
      });
      return waits;
    });
  }

  /** What `who` is asked now, or that it has to wait, or that the debate is over. */
  turn(who) {
    const d = this.debate;
    if (d === null) return { over: false, text: null, waiting_for: this.names.filter((m) => !this.joined.has(m)) };
    if (d.outcome !== null) return { over: true, text: d.log[d.log.length - 1].body };
    const text = d.ask(who);
    return text !== null ? { over: false, text, phase: d.phase, round: d.round } : { over: false, text: null, waiting_for: d.must_speak() };
  }

  join(who, facts) {
    if (!Array.isArray(facts) || facts.length > 40 || !facts.every((f) => is_str(f) && f && len(f) <= 1200)) {
      throw new Refused('facts must be a list of at most 40 short texts');
    }
    if (this.debate !== null) return;
    this.joined.set(who, facts);
    if (this.joined.size < this.names.length) return;
    const machines = obj(this.names.map((m) => {
      const known = this.question.machines[m], measured = this.joined.get(m);
      return [m, { ...known, facts: [...measured, ...(get(known, 'facts') || [])], measured: measured.length }];
    }));
    this.debate = Debate.open(this.store, this.run, this.question.question, machines, get(this.question, 'public', ''), get(this.question, 'max_rounds', 3), this.now);
  }

  route(req) {
    const [, path, query = ''] = /^([^?#]*)(?:\?([^#]*))?/.exec(req.target);
    if (req.method !== 'GET' && req.method !== 'POST') return this.send(req, 501, { error: `unsupported method ${req.method}` });
    const who = this.who(req);
    if (who === null) return;
    if (!this.names.includes(who)) return this.send(req, 403, { error: "only the machines' agents take part" });
    if (req.method === 'GET') {
      if (path !== '/debate/turn') return this.send(req, 404, { error: 'not found' });
      const wait = Math.max(0, Math.min(seconds(parse_query(query).get('wait') ?? '0'), MAX_WAIT_S));
      this.waiting.push({ id: req.id, headers: req.headers, who, until: this.host.mono() + wait * 1000 }); // wake() runs right after this
      return;
    }
    let body;
    if (get(req.headers, 'content-length') === null || (has(req, 'problem') && req.problem.includes('larger'))) {
      return this.send(req, 400, { error: `a JSON body of at most ${this.max_body} bytes is required` });
    }
    try {
      if (has(req, 'problem')) throw new SyntaxError(req.problem);
      body = loads(req.body);
    } catch {
      return this.send(req, 400, { error: 'the body is not valid JSON' });
    }
    if (!is_dict(body)) return this.send(req, 400, { error: 'a JSON object is required' });
    if (path === '/model') {
      this.models.call(who, 1, body).then(([status, answer]) => this.send(req, status, answer)).catch((e) => this.failed(req, 'POST /model', e));
      return;
    }
    try {
      if (path === '/debate/join') {
        this.join(who, get(body, 'facts'));
        return this.send(req, 200, { ok: true });
      }
      if (path === '/debate/say') {
        if (this.debate === null) throw new Refused('the debate has not begun');
        this.debate.say(who, get(body, 'answer'));
        return this.send(req, 200, { accepted: true });
      }
    } catch (e) {
      if (e instanceof Refused) return this.send(req, 200, { accepted: false, why: e.message });
      throw e;
    }
    return this.send(req, 404, { error: 'not found' });
  }
}
