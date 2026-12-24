// The channel: the log plus the referee (relay/channel.py). `post` is the only way a message enters the log. j8 runs one
// piece of JavaScript at a time, so where the Python holds a lock there is nothing to hold here; a long poll is the
// server's (server.js), so `read` never waits.
import { InvalidMessage, normalize, utc_iso, visible_to } from './protocol.js';
import { Referee, apply_opened_change } from './rules.js';
import { dumps, is_dict, is_str, mget, obj, set, truthy } from './py.js';

// Refusals that are answered but not logged, so a looping agent cannot grow the log without limit.
const UNLOGGED_RULES = ['budget', 'stopped'];
const ALIVE_EVERY_S = 30.0; // the hub's heartbeat is written at most this often

export class ChannelClosed extends Error {}

export class Channel {
  constructor(cfg, store, run, clock, config_text = '') {
    this.cfg = cfg;
    this.store = store;
    this.run = run;
    this.clock = clock;
    this.closed = false;
    this.alive_written = null;
    const stored = store.ensure_run(run, utc_iso(clock()), config_text);
    // The Python compares the two configs' rules; a practice day always starts a new run, so text will do here.
    if (stored && config_text && stored !== config_text) throw new Error(`run ${run} was started with another config`);
    this.applies = new Map(); // agent -> its apply_updates records that may have opened a change
    for (const rec of store.actions(run)) this._index_action(rec.agent, rec.ts, rec);
    this.referee = this._replay();
  }

  _index_action(who, ts, rec) {
    if (rec.action !== 'apply_updates' || !apply_opened_change(rec)) return;
    if (!this.applies.has(who)) this.applies.set(who, []);
    this.applies.get(who).push({ action: rec.id, ts, at: utc_iso(ts), ok: truthy(rec.ok) });
  }

  /** Machines down for their slot whose agent already ran an apply_updates since that going_down. */
  applied_in_slot() {
    const st = this.referee.state, out = {};
    for (const [m, recs] of this.applies) {
      if (mget(st.phase, m) !== 'down' || mget(st.down_reason, m) !== 'going_down') continue;
      const since = mget(st.down_ts, m, 0.0);
      const mine = recs.find((r) => r.ts >= since);
      if (mine !== undefined) set(out, m, mine);
    }
    return out;
  }

  _replay() {
    const ref = new Referee(this.cfg);
    for (const msg of this.store.messages(this.run)) ref.apply(msg);
    return ref;
  }

  get last_id() {
    return this.referee.state.last_id;
  }

  _log(msg) {
    const ts = this.clock();
    const logged = this.store.append(this.run, utc_iso(ts), ts, msg);
    this.referee.apply(logged);
    return logged;
  }

  /** Log `msg` and every reaction in one transaction. On failure nothing is kept. */
  _log_with_reactions(msg) {
    try {
      return this.store.transaction(() => {
        const out = [this._log(msg)];
        for (let i = 0; i < out.length; i++) for (const d of this.referee.react(out[i])) out.push(this._log(d));
        return out;
      });
    } catch (e) {
      this.referee = this._replay(); // it may hold messages the database rolled back
      throw e;
    }
  }

  _reject(sender, error, raw) {
    this.store.reject(this.run, utc_iso(this.clock()), sender, error, raw === null ? '' : dumps(raw).slice(0, 500));
  }

  /** Submit a message. Returns {accepted, message, derived}; throws InvalidMessage for a malformed one. */
  post(raw, sender) {
    if (this.closed) throw new ChannelClosed('the hub is shutting down');
    let msg, refusal;
    try {
      msg = normalize(raw, sender, this.cfg.names, this.cfg.rules.placement_data);
      msg.re = this.referee.resolve_re(msg);
      refusal = this.referee.check(msg, this.clock());
    } catch (e) {
      if (e instanceof InvalidMessage) this._reject(sender, e.message, raw);
      throw e;
    }
    if (refusal !== null && UNLOGGED_RULES.includes(refusal.rule)) {
      this._reject(sender, `refused (${refusal.rule}): ${refusal.reason}`, raw);
      const note = { ...this.referee.refusal_message(msg, refusal), id: null, run: this.run, at: utc_iso(this.clock()) };
      return { accepted: false, message: note, derived: [] };
    }
    const logged = this._log_with_reactions(refusal === null ? msg : this.referee.refusal_message(msg, refusal));
    return { accepted: refusal === null, message: logged[0], derived: logged.slice(1) };
  }

  heartbeat(force = false) {
    const now = this.clock();
    if (force || this.alive_written === null || !(now >= this.alive_written && now - this.alive_written < ALIVE_EVERY_S)) {
      this.store.set_alive(this.run, now);
      this.alive_written = now;
    }
  }

  /** Post timeouts for missed deadlines, and record the heartbeat. */
  tick() {
    if (this.closed) return [];
    const out = [];
    for (const d of this.referee.due(this.clock())) out.push(...this._log_with_reactions(d));
    this.heartbeat();
    return out;
  }

  not_running_since() {
    const alive = this.store.alive_at(this.run), last = this.referee.state.last_ts;
    return alive === null ? last : Math.max(alive, last);
  }

  /** Log `resumed` when the run is served again after the hub was not running for a while. */
  resume() {
    if (this.closed) return null;
    const d = this.referee.resumed_draft(this.clock(), this.not_running_since());
    const res = d === null ? null : this._log_with_reactions(d)[0];
    this.heartbeat(true);
    return res;
  }

  /** Messages after `after` that `who` may see: the first page that has any. */
  read(who, after = 0, limit = 500) {
    for (;;) {
      const rows = this.store.messages(this.run, after, limit);
      const found = rows.filter((m) => visible_to(m, who));
      if (found.length || rows.length < limit) return found;
      after = rows[rows.length - 1].id;
    }
  }

  close() {
    if (!this.closed) this.heartbeat(true);
    this.closed = true;
  }

  state() {
    return { ...this.referee.summary(this.clock()), run: this.run, tool: { applied_in_slot: this.applied_in_slot() } };
  }

  log_action(who, record) {
    if (!this.cfg.names.includes(who)) throw new InvalidMessage('only agents record actions');
    if (!is_dict(record) || !is_str(record.action)) throw new InvalidMessage('an action record needs an action');
    if (dumps(record).length > 8192) throw new InvalidMessage('an action record is larger than 8 KB');
    const ts = this.clock();
    const id = this.store.append_action(this.run, who, utc_iso(ts), ts, record);
    this._index_action(who, ts, { ...record, id });
    return { id };
  }

  actions(who) {
    return this.store.actions(this.run, who === 'person' || who === 'console' ? null : who);
  }

  /** Each machine's down spans by the hub's clock (hub.py down_spans). */
  down_spans() {
    return obj(Array.from(this.referee.state.down_spans, ([m, spans]) => [m, spans.map((sp) => [...sp])]));
  }
}
