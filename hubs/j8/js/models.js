// The model queue (relay/hub.py ModelQueue, for Claude): the only way to the model, with one budget for the whole run. The
// call itself is made by the helper program (relay/model_helper.py, with Anthropic's own library), which holds the sign-in;
// this side decides who may ask, when, and whether there is money left, and it keeps the book.
import { get, is_dict, loads, repr, sorted, truthy } from './py.js';

const FIELDS = ['messages', 'max_tokens', 'temperature', 'top_p', 'response_format', 'stop', 'seed'];

export class ModelQueue {
  /** `cfg`: {name, max_tokens, concurrency, timeout_s, budget_usd}; `ask(text)`: a promise of the helper's answer, null when it is gone. */
  constructor({ cfg, store, run, ask, now, mono }) {
    Object.assign(this, { cfg, store, run, ask, now, mono });
    this.spent = store.model_cost_usd(run); // a hub that serves the run again keeps what it has spent
    this.line = []; // calls that wait for a place: {priority, n, until, go}
    this.unpriced = 0; // calls answered by a model without a known price
    this.count = 0;
    this.active = 0;
    this.busy = new Set(); // agents with a call queued or running
  }

  get exhausted() {
    return this.cfg.budget_usd > 0 && this.spent >= this.cfg.budget_usd;
  }

  get budget_spent() {
    return `this run's model budget ($${this.cfg.budget_usd.toFixed(2)}) is spent; the person can raise `
      + '[model] budget_usd and restart the hub (what the run has spent is kept)';
  }

  /** For the person's view of the state. */
  view() {
    return { model: this.cfg.name, spent_usd: Number(this.spent.toFixed(4)), budget_usd: this.cfg.budget_usd, unpriced_calls: this.unpriced };
  }

  /** One agent's call: a promise of [HTTP status, answer]. */
  async call(agent, priority, payload) {
    if (!is_dict(payload) || !Array.isArray(get(payload, 'messages')) || !payload.messages.length) {
      return [400, { error: 'model calls need a non-empty messages list' }];
    }
    const extra = sorted(Object.keys(payload).filter((k) => !FIELDS.includes(k)));
    if (extra.length) return [400, { error: 'unsupported fields: ' + extra.slice(0, 5).map((x) => repr(x).slice(0, 40)).join(', ') }];
    if (this.exhausted) return [503, { error: this.budget_spent }];
    if (this.busy.has(agent)) return [429, { error: 'you already have a model call queued or running' }];
    this.busy.add(agent);
    try {
      return await this._call(agent, priority, payload.messages);
    } finally {
      this.busy.delete(agent);
    }
  }

  async _call(agent, priority, messages) {
    const queued = this.now();
    const id = this.store.model_call_start(this.run, agent, priority, queued);
    if (!await this._place(priority)) {
      this.store.model_call_update(id, { ended: this.now(), status: 'expired', error: 'waited too long in the queue' });
      return [503, { error: 'the model queue is full; try again' }];
    }
    try {
      const started = this.now();
      this.store.model_call_update(id, { started, status: 'running' });
      if (this.exhausted) { // spent while this call waited in the queue
        this.store.model_call_update(id, { ended: this.now(), status: 'error', error: 'budget spent' });
        return [503, { error: this.budget_spent }];
      }
      // The hub decides how Claude runs: the helper has the model and the effort, and max_tokens comes from the config.
      const text = await this.ask(JSON.stringify({ messages, max_tokens: this.cfg.max_tokens }));
      const r = text === null ? { error: 'the model helper has ended' } : loads(text);
      const ended = this.now();
      this.spent += get(r, 'cost', 0); // a refusal or a cut-off answer is billed too
      if (get(r, 'unpriced')) this.unpriced++;
      const book = get(r, 'record') || {};
      if (get(r, 'error') !== null) {
        this.store.model_call_update(id, { ended, status: 'error', error: Array.from(r.error).slice(0, 300).join(''), ...book });
        return [502, { error: Array.from(`Claude: ${r.error}`).slice(0, 300).join('') }];
      }
      const usage = get(r.data, 'usage') || {};
      this.store.model_call_update(id, { ended, status: 'ok', prompt_tokens: get(usage, 'prompt_tokens'),
        completion_tokens: get(usage, 'completion_tokens'), ...book });
      return [200, { response: r.data, queued_ms: Math.trunc((started - queued) * 1000), run_ms: Math.trunc((ended - started) * 1000) }];
    } finally {
      this.active--;
      this._let_in();
    }
  }

  /** A promise of true once the call has its place, or of false when it waited too long. Lower priority numbers go first. */
  _place(priority) {
    return new Promise((go) => {
      this.line.push({ priority, n: this.count++, until: this.mono() + this.cfg.timeout_s * 1000, go });
      this.line.sort((a, b) => a.priority - b.priority || a.n - b.n);
      this._let_in();
    });
  }

  _let_in() {
    while (this.line.length && this.active < this.cfg.concurrency) {
      this.active++;
      this.line.shift().go(true);
    }
  }

  /** When the next waiting call gives up (by mono()); Infinity when none waits. The server's loop calls `expire` then. */
  deadline() {
    return Math.min(Infinity, ...this.line.map((c) => c.until));
  }

  expire(now) {
    const late = this.line.filter((c) => c.until <= now);
    if (!late.length) return;
    this.line = this.line.filter((c) => c.until > now);
    for (const c of late) c.go(false);
  }
}
