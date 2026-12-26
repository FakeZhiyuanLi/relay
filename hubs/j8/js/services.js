// Services that move to another machine during their home's slot, so they stay up: rules for the referee (port of
// relay/services.py, which has the long reasons).
//
// A movable service runs on its `host`. Before the host goes down for its slot, its owner moves the service elsewhere
// (move_service), the target reports it (service_moved) and a third agent checks it there; only a passing check moves
// `host`. Afterwards the home takes its services back with move_back, which also rolls back a copy that failed its
// check. Every state that is not settled has a deadline or a Help for the person.
//
// Modules: this file and rules.js import each other. Load rules.js first (its `extends ServiceRules` needs this class
// at load time; nothing here uses rules.js before a method is called).
import { get, int, is_dict, is_str, mget, set, sorted, str, truthy, utc } from './py.js';
import { InvalidMessage, PERSON } from './protocol.js';
import { MAX_REASKS, Refusal, START_GRACE_S, draft } from './rules.js';

export const SERVICE_TYPES = ['move_service', 'move_back', 'service_moved'];
// Helps about services: the person's decisions for each (a plain object: fixed keys).
export const SERVICE_HELPS = { services_held: ['down', 'wait', 'skip'], move: ['wait', 'skip'], services_away: ['wait', 'skip'] };
export const SERVICE_RULES = new Set(['services_held', 'moves_open', 'capacity', 'not_host', 'move_target', 'move_open',
  'move_failed', 'move_early', 'guests_first', 'no_move_pending', 'planned_down']);
// Rules other agents' messages can change (a refusal may come from a race in a concurrent round).
export const SERVICE_RACE_RULES = new Set(['services_held', 'moves_open', 'capacity', 'move_target', 'move_open',
  'guests_first', 'move_early', 'no_move_pending', 'planned_down']);
// Deadlines of service states: timeout kinds handled here.
export const SERVICE_TIMEOUTS = ['move', 'service_check', 'svc_recheck', 'return', 'stray', 'held', 'away', 'held_move'];
// A slot's deadline waits for moving services this many times; after that the person gets the usual slot Help.
export const MAX_SLOT_HOLDS = 3;

/** The service fields of a new State. */
export function init_service_state(state, cfg) {
  state.svc = new Map(cfg.services.map((s) => [s.name, { home: s.home, host: s.home, size: s.size, movable: s.movable,
    move: null, stray: null, failed_on: [], declined: [], left: false }]));
  state.moves = new Map(); // move id (the move_service or move_back message) -> record
  state.service_checks = new Map(); // check_request id -> {machine, service, checker, move, open}
  state.waivers = new Map(); // machine -> services the person let go down with it in its slot
  state.held_wait = new Map(); // machine -> until when the person asked to wait (no new Help)
  state.away_wait = new Map(); // home -> until when the person asked to wait about services it cannot take back
  state.slot_holds = new Map(); // machine -> how often its slot deadline waited for services
}

// Small readings of the Python that occur many times.
const _slot_of = (s, m) => get(mget(s.claims, m) || {}, 'slot'); // (s.claims.get(m) or {}).get("slot")
const _is_key = (e, id, kind) => e.key[0] === id && e.key[1] === kind; // e.key == (id, kind)

/** time.strftime("%H:%M", time.gmtime(t)), as rules._hhmm. */
const _hhmm = (t) => { const u = utc(t); return `${u.hh}:${u.mm}`; };

/** Base class of Referee: this.state, this.cfg, this.names, this._now and the phases come from rules.js. */
export class ServiceRules {
  // ----------------------------------------------------------------- helpers

  /** Environments the machine can run at once. */
  capacity(m) {
    return this.cfg.machine(m).capacity;
  }

  /** Environments in use on m: services hosted there, open moves to it, and a failed copy not rolled back yet. */
  usage(m) {
    const s = this.state;
    let n = 0;
    for (const v of s.svc.values()) {
      if (!v.movable) continue;
      const mv = v.move ? mget(s.moves, v.move) : null;
      const here = v.host === m || v.stray === m || (mv !== null && mv.to === m);
      n += here ? v.size : 0;
    }
    return n;
  }

  /** Free environments on m. */
  room(m) {
    return this.capacity(m) - this.usage(m);
  }

  /** Room kept for m's own services that will come back (no move of them open yet). */
  home_reserve(m) {
    let n = 0;
    for (const x of this.returning()) if (this.state.svc.get(x).home === m) n += this.state.svc.get(x).size;
    return n;
  }

  /** Room a push to m may use: a home's room for its own services coming back stays theirs. */
  push_room(m) {
    return this.room(m) - this.home_reserve(m);
  }

  /** Room on `to` for this service: one going home may use all of its home's free room. */
  room_for(name, to) {
    if (to === this.state.svc.get(name).home && this.returning().includes(name)) return this.room(to);
    return this.push_room(to);
  }

  /** Movable services that keep m from going down (hosted, moving to or from it, a failed copy), less the waived. */
  held(m) {
    const s = this.state;
    const out = [];
    for (const [name, v] of sorted(s.svc, ([k]) => k)) {
      if (!v.movable || mget(s.waivers, m, []).includes(name)) continue;
      const mv = v.move ? mget(s.moves, v.move) : null;
      if (v.host === m || v.stray === m || (mv !== null && (mv.to === m || mv.from === m))) out.push(name);
    }
    return out;
  }

  /** Machines this service does not move to again today: a failed check there, or a move the person dropped. */
  not_again(name) {
    const v = this.state.svc.get(name);
    return [...v.failed_on, ...v.declined];
  }

  /** Why no service may move now (for everyone), or null. */
  moves_closed() {
    const s = this.state;
    if (s.approved === null) return 'not approved yet';
    const down = this._machines_down();
    if (down.length) return `${down.join(', ')} is down in its slot`;
    return null;
  }

  /** The open slot is m's own. */
  _own_slot_open(m) {
    const s = this.state;
    const slot = _slot_of(s, m);
    return s.approved !== null && slot !== null && this.open_slot() === slot;
  }

  /** Machines a move_service of this service from its host would be accepted to now (a dry run). */
  move_targets(name) {
    const v = this.state.svc.get(name);
    if (!v.movable) return [];
    const out = [];
    const agreed = this.agreed_move(name);
    if (agreed === 'down' && v.host === v.home) return []; // the agreed plan lets it go down with its home: the channel asks the person
    for (const t of this.names) {
      if (t === v.host) continue;
      const probe = { from: v.host, type: 'move_service', re: null, data: { service: name, to: t }, probe: true };
      if (this._check_move_service(probe) === null) out.push(t);
    }
    return out;
  }

  /** Where the agreed plan sends the service in its home's slot: a machine, "down", or "" when the host decides. */
  agreed_move(name) {
    return this.cfg.services.find((x) => x.name === name)?.move_to ?? '';
  }

  /** The ids of the open moves. */
  open_moves() {
    return sorted(Array.from(this.state.moves).filter(([, mv]) => mv.open).map(([mid]) => mid));
  }

  _machines_down() {
    return sorted(Array.from(this.state.phase).filter(([, p]) => p === 'down').map(([m]) => m));
  }

  /** The home is done, or the person skipped it while it was up: it runs and can take its service back. */
  _home_released_up(home) {
    const s = this.state;
    return s.phase.get(home) === 'done' || (s.phase.get(home) === 'skipped' && !mget(s.skipped_down, home));
  }

  /** The service is away from home and waits there: not moving, no failed copy, not left by the person. */
  _away(name) {
    const v = this.state.svc.get(name);
    return v.movable && v.host !== v.home && !v.left && !v.move && !v.stray;
  }

  /** The service is away and its home is released, up, and not ruled out for it today. */
  _home_open(n) {
    const v = this.state.svc.get(n);
    return this._away(n) && this._home_released_up(v.home) && !this.not_again(n).includes(v.home);
  }

  /** Services away whose home is released and has free room for them now: they go home before anything else. */
  returning() {
    const s = this.state;
    return sorted(Array.from(s.svc).filter(([n, v]) => this._home_open(n) && this.room(v.home) >= v.size).map(([n]) => n));
  }

  /** Services away whose home is released but full (guests run there): they wait. */
  waiting_for_room() {
    const s = this.state;
    return sorted(Array.from(s.svc).filter(([n, v]) => this._home_open(n) && this.room(v.home) < v.size).map(([n]) => n));
  }

  /** Services away whose home is released but cannot take them back: only the person can decide. */
  stuck_away() {
    const s = this.state;
    const out = Array.from(s.svc).filter(([n, v]) => this._away(n)
      && ['done', 'skipped'].includes(s.phase.get(v.home))
      && (this.not_again(n).includes(v.home) || !this._home_released_up(v.home))).map(([n]) => n);
    const full = this.waiting_for_room().filter((n) => ['done', 'skipped'].includes(s.phase.get(s.svc.get(n).host)));
    if (full.length && !this.service_blockers().length) out.push(...full);
    return sorted(out);
  }

  /** What keeps every machine from going down now (moves_open), in words. */
  service_blockers() {
    const s = this.state;
    const out = this.open_moves().map((i) => `${s.moves.get(i).service} is moving to ${s.moves.get(i).to}`);
    for (const [n, v] of sorted(s.svc, ([k]) => k)) {
      if (v.stray) out.push(`${n}'s failed copy on ${v.stray} is not rolled back`);
    }
    for (const n of this.returning()) out.push(`${n} goes home to ${s.svc.get(n).home} first`);
    return out;
  }

  /** Why `to` cannot take the service now, or null. */
  _target_problem(name, to) {
    const s = this.state;
    const v = s.svc.get(name);
    if (!this.names.includes(to)) return `${str(to)} is not a machine of this run`;
    if (to === v.host) return `${name} already runs on ${to}`;
    const p = s.phase.get(to);
    const home_back = to === v.home && this._home_released_up(to);
    if (p !== 'pending' && p !== 'done' && !home_back) {
      return `${to} is ${p}; a service moves only to a machine that is pending or done`;
    }
    const slot = _slot_of(s, to);
    if (p === 'pending' && s.approved !== null && slot !== null && this.open_slot() === slot) {
      return `${to}'s own slot is open: it is about to go down`;
    }
    if (truthy(mget(s.waivers, to)) && p === 'pending') return `${to} goes down with its services in its slot`;
    if (this.capacity(to) === 0) return `${to} runs no movable services (capacity 0)`;
    return null;
  }

  /** Machines that could take the service now (room, phase, not failed there today). */
  targets_for(name) {
    const v = this.state.svc.get(name);
    return this.names.filter((t) => this._target_problem(name, t) === null && this.room_for(name, t) >= v.size
      && !this.not_again(name).includes(t));
  }

  /** The movable services that run on m. */
  hosted(m) {
    return sorted(Array.from(this.state.svc).filter(([, v]) => v.host === m && v.movable).map(([n]) => n));
  }

  /** The movable services of this home that run elsewhere, less those the person left there. */
  services_away(home) {
    const s = this.state;
    return sorted(Array.from(s.svc).filter(([, v]) => v.home === home && v.movable && v.host !== home && !v.left)
      .map(([n]) => n));
  }

  /** Who checks a moved service on `to`: not the machine it left, not the taker, nor one in `avoid` (a list or Set).
   *  The new host's checker first, then config order; null when nobody can. */
  service_checker(frm, to, avoid = []) {
    const s = this.state;
    const skip = new Set([frm, to, ...avoid]);
    const able = (m) => !skip.has(m) && s.phase.get(m) !== 'down' && !s.overdue.has(m)
      && !(s.phase.get(m) === 'skipped' && truthy(mget(s.skipped_down, m)));
    const first = this.cfg.machine(to).checked_by;
    if (able(first)) return first;
    for (const m of this.names) if (able(m)) return m;
    return null;
  }

  /** The services as summary() shows them: a plain object by service name. */
  services_summary() {
    const s = this.state;
    const ret = this.returning(), stuck = this.stuck_away(), waiting = this.waiting_for_room();
    const out = {};
    for (const [name, v] of s.svc) {
      const mv = v.move ? mget(s.moves, v.move) : null;
      set(out, name, {
        home: v.home, host: v.host, size: v.size, movable: v.movable,
        stray: v.stray, left: v.left, failed_on: this.not_again(name),
        returning: ret.includes(name), stuck: stuck.includes(name), waiting_for_room: waiting.includes(name),
        move: mv === null ? null : { id: mv.id, kind: mv.kind, from: mv.from, to: mv.to, moved: mv.moved_id !== null,
          ...(this.cfg.rules.placement_data ? this.move_due(mv) : {}) },
        ...this._service_traits(name),
      });
    }
    return out;
  }

  /** The config's public traits of a service (kind, depends_on, colocate), only those that are set. */
  _service_traits(name) {
    const sc = this.cfg.services.find((x) => x.name === name);
    if (sc === undefined) return {};
    const out = {};
    if (sc.kind) out.kind = sc.kind;
    if (truthy(sc.depends_on)) out.depends_on = [...sc.depends_on];
    if (sc.colocate) out.colocate = true;
    if (sc.move_to) out.move_to = sc.move_to;
    return out;
  }

  // ----------------------------------------------------------------- check

  /** The name in data.service if it is a service of this run, else null. */
  _service_of(msg) {
    const name = get(msg.data, 'service');
    return this.state.svc.has(name) ? name : null;
  }

  /** move_service: a Refusal, or null when the host's owner may send the service to data.to now. */
  _check_move_service(msg) {
    const s = this.state;
    const name = msg.data.service, me = msg.from, to = get(msg.data, 'to');
    const v = s.svc.get(name);
    if (s.approved === null) {
      return new Refusal('not_approved', 'services move only after the schedule is approved', msg.re);
    }
    if (v.host !== me) {
      if (v.home === me) {
        let when;
        if (this._home_released_up(me)) {
          const r = this._check_move_back({ from: me, type: 'move_back', re: null, data: { service: name } });
          when = r === null ? 'now: post move_back' : `when it may (${r.reason})`;
        } else {
          when = `only after your own check passes (you are ${s.phase.get(me)})`;
        }
        return new Refusal('not_host', `${name} runs on ${v.host}; ${v.host} sends it with move_service, and `
          + `you take it back with move_back ${when}`, msg.re);
      }
      return new Refusal('not_host', `${name} runs on ${v.host}, not on ${me}; only its host's owner moves it`, msg.re);
    }
    const frm = get(msg.data, 'from');
    if (frm !== null && frm !== v.host) {
      return new Refusal('not_host', `${name} runs on ${v.host}, not on ${str(frm)}`, msg.re);
    }
    if (!v.movable) return new Refusal('move_target', `${name} is not movable: it goes down with ${me}`, msg.re);
    if (v.stray) {
      return new Refusal('move_open', `${name}'s failed copy on ${v.stray} is not rolled back yet: post move_back `
        + `for ${name} first`, msg.re);
    }
    if (v.move) {
      const mv = s.moves.get(v.move);
      return new Refusal('move_open', `${name} already has a move to ${mv.to} open`, msg.re);
    }
    if (this._machines_down().length) {
      return new Refusal('moves_open', `${this._machines_down().join(', ')} is down in its slot; services move `
        + 'between slots', msg.re);
    }
    if (this.returning().includes(name) && to !== v.home) {
      return new Refusal('move_target', `${name} goes home to ${v.home} first (${v.home} takes it back with `
        + 'move_back)', msg.re);
    }
    if (this.released(me) && to !== v.home) {
      return new Refusal('move_target', `${name} stays on ${me} (${s.phase.get(me)}) until ${v.home} takes it back: `
        + 'services move only to free a machine for its slot', msg.re);
    }
    const going_home = to === v.home && this._home_released_up(to);
    if (mget(s.phase, me) === 'pending' && !going_home && !this._own_slot_open(me)) {
      const mine = _slot_of(s, me);
      return new Refusal('move_early', `${me} moves services out when its own slot opens (open slot `
        + `${str(this.open_slot())}, yours ${str(mine)}); a guest goes home once its home is done`, msg.re);
    }
    const start = this.start_at(me), now = this._now;
    if (mget(s.phase, me) === 'pending' && !going_home && !msg.probe && start !== null && now !== null && now < start - START_GRACE_S) {
      // Its agreed start counts for the whole slot, so also for the moves that come before going_down.
      return new Refusal('move_early', `${me}'s slot starts at ${_hhmm(start)} UTC as agreed: its services leave from then on, `
        + `not before; it is ${_hhmm(now)} UTC`, msg.re);
    }
    const why = this._target_problem(name, to);
    if (why) return new Refusal('move_target', why, msg.re);
    const agreed = this.agreed_move(name);
    if (agreed && !['down', to].includes(agreed) && to !== v.home && ![...v.failed_on, ...v.declined].includes(agreed)) {
      return new Refusal('move_target', `the agreed plan sends ${name} to ${agreed}`, msg.re);
    }
    if (v.failed_on.includes(to)) {
      return new Refusal('move_failed', `${name} failed its check on ${to} today; choose another machine`, msg.re);
    }
    if (v.declined.includes(to)) {
      return new Refusal('move_failed', `the person dropped a move of ${name} to ${to} today; choose another machine`,
        msg.re);
    }
    if (this.room_for(name, to) < v.size) {
      const kept = this.home_reserve(to);
      return new Refusal('capacity', `${to} has room for ${Math.max(this.room_for(name, to), 0)} of ${this.capacity(to)} `
        + `environments${kept ? ` (${kept} kept for its own services coming back)` : ''}; `
        + `${name} needs ${v.size}`, msg.re, { room: Math.max(this.room_for(name, to), 0) });
    }
    const guests = this.returning().filter((n) => s.svc.get(n).host === me && n !== name);
    if (guests.length) {
      return new Refusal('guests_first', `${me} still holds ${guests.join(', ')}, whose home is done: it goes home `
        + '(move_back) before you move services out', msg.re);
    }
    return null;
  }

  /** move_back: the home takes its service back, or the host's owner rolls back a copy that failed its check. */
  _check_move_back(msg) {
    const s = this.state;
    const name = msg.data.service, me = msg.from;
    const v = s.svc.get(name);
    if (v.stray) { // a rollback, by the owner of the host the service never left
      if (v.host !== me) {
        return new Refusal('not_host', `${name}'s failed copy on ${v.stray} is rolled back by ${v.host}, `
          + 'where it still runs', msg.re);
      }
      return null;
    }
    if (v.home !== me) {
      if (v.host === me) {
        const probe = { from: me, type: 'move_service', re: null, data: { service: name, to: v.home } };
        const r = this._check_move_service(probe);
        const tail = r === null ? `send it home with move_service (data.service "${name}", data.to "${v.home}")`
          : `it cannot go home now (${r.reason})`;
        return new Refusal('not_host', `move_back is only for ${v.home}, ${name}'s home; you host it: ${tail}`, msg.re);
      }
      return new Refusal('not_host', `only ${v.home}, ${name}'s home, takes it back`, msg.re);
    }
    if (v.host === me) return new Refusal('move_target', `${name} is already at home on ${me}`, msg.re);
    if (v.move) {
      const mv = s.moves.get(v.move);
      return new Refusal('move_open', `${name} already has a move to ${mv.to} open`, msg.re);
    }
    if (this._machines_down().length) {
      return new Refusal('moves_open', `${this._machines_down().join(', ')} is down in its slot; services move `
        + 'between slots', msg.re);
    }
    if (!this._home_released_up(me)) {
      return new Refusal('move_target', `${name} goes back after ${me}'s own check passes (${me} is ${s.phase.get(me)}); `
        + `a passing check of ${name} does not count`, msg.re);
    }
    if (this.not_again(name).includes(me)) {
      return new Refusal('move_failed', `${name} does not move to ${me} again today (its check failed there, or the `
        + 'person dropped that move)', msg.re);
    }
    if (this.room_for(name, me) < v.size) {
      return new Refusal('capacity', `${me} has room for ${Math.max(this.room_for(name, me), 0)} of ${this.capacity(me)} `
        + `environments; ${name} needs ${v.size}`, msg.re, { room: Math.max(this.room_for(name, me), 0) });
    }
    return null;
  }

  /** service_moved: only the taker of an open move reports it, once. */
  _check_service_moved(msg) {
    const s = this.state;
    const name = msg.data.service, me = msg.from;
    const v = s.svc.get(name);
    const mv = v.move ? mget(s.moves, v.move) : null;
    if (mv === null || mv.to !== me) {
      return new Refusal('no_move_pending', `no move of ${name} to ${me} is open`, msg.re);
    }
    if (mv.moved_id !== null) {
      return new Refusal('no_move_pending', `${name} on ${me} was already reported; its check is asked for`, msg.re);
    }
    return null;
  }

  /** check_result of a moved service: only its checker answers an open request, with evidence. */
  _check_service_result(msg) {
    const s = this.state;
    const name = get(msg.data, 'service'), host = get(msg.data, 'machine');
    const [rid, why] = this.service_request_for(msg);
    if (rid === null) {
      if (why === 'closed') {
        return new Refusal('stale_check', `the check of ${name} on ${host} asked in ${msg.re} is already closed`, msg.re);
      }
      if (why === 'other') {
        return new Refusal('not_checker', `the check of ${name} on ${host} was asked of `
          + `${s.service_checks.get(msg.re).checker}, not of you`, msg.re);
      }
      const asked = sorted(new Set(Array.from(s.service_checks.values())
        .filter((r) => r.open && r.service === name && r.machine === host).map((r) => r.checker)));
      if (asked.length) {
        return new Refusal('not_checker', `the check of ${name} on ${host} was asked of ${asked.join(', ')}`, msg.re);
      }
      return new Refusal('no_move_pending', `no check of ${name} on ${host} is asked for`, msg.re);
    }
    if (this.cfg.rules.checker_must_pass && !truthy(get(msg.data, 'evidence'))) {
      return new Refusal('no_evidence', 'a check result must carry data.evidence', msg.re);
    }
    return null;
  }

  /** The service check request a check_result answers, as [id, null] or [null, why]: by re, else the sender's newest
   *  open one for the same service and host. */
  service_request_for(msg) {
    const s = this.state;
    const name = get(msg.data, 'service'), host = get(msg.data, 'machine'), re_id = get(msg, 're');
    if (re_id !== null && s.service_checks.has(re_id)) {
      const r = s.service_checks.get(re_id);
      if (r.service === name && r.machine === host) {
        if (r.checker !== msg.from) return [null, 'other'];
        return r.open ? [re_id, null] : [null, 'closed'];
      }
    }
    const mine = sorted(Array.from(s.service_checks).filter(([, r]) => r.open && r.service === name
      && r.machine === host && r.checker === msg.from).map(([rid]) => rid));
    return mine.length ? [mine[mine.length - 1], null] : [null, 'none'];
  }

  /** going_down: refused while m holds a movable service, any move or failed copy is open, or a released home's service
   *  waits to go home. */
  _check_services_down(m, re_id) {
    const s = this.state;
    if (!s.svc.size) return null;
    const held = this.held(m);
    if (held.length) {
      const moving = held.filter((n) => s.svc.get(n).move || s.svc.get(n).stray);
      const detail = held.map((n) => `${n} (${moving.includes(n) ? 'moving' : 'runs here'})`).join(', ');
      return new Refusal('services_held', `${m} still holds ${detail}. Move each with move_service to a machine in `
        + 'your_targets and wait for its check; if no machine can take one, the channel asks the person',
      re_id, { services: held });
    }
    const blockers = this.service_blockers();
    if (blockers.length) {
      return new Refusal('moves_open', blockers.join('; ') + '. Machines go down only when no service is moving', re_id);
    }
    return null;
  }

  // ----------------------------------------------------------------- planned downs

  /** A host's own help with data.reason "services_held" that names its services (a non-empty list of names). */
  is_planned_down(msg) {
    const data = is_dict(get(msg, 'data')) ? msg.data : {};
    const names = get(data, 'services');
    return get(msg, 'type') === 'help' && this.names.includes(get(msg, 'from')) && get(data, 'reason') === 'services_held'
      && Array.isArray(names) && names.length > 0 && names.every(is_str);
  }

  /** A planned down is asked by the host whose own slot is open, about services it hosts that are not moving, while the
   *  person is not deciding about its services already. Throws InvalidMessage for an unknown service. */
  _check_planned_down(msg) {
    const s = this.state;
    const me = msg.from, names = msg.data.services;
    if (!s.svc.size) return new Refusal('sender', 'this run has no services to move');
    const unknown = names.filter((n) => !s.svc.has(n));
    if (unknown.length) {
      throw new InvalidMessage(`data.services names no service of this run: ${unknown.join(', ')} `
        + `(${sorted(s.svc.keys()).join(', ')})`);
    }
    if (s.phase.get(me) !== 'pending' || !this._own_slot_open(me)) {
      const mine = _slot_of(s, me);
      return new Refusal('planned_down', `${me} asks to let its services go down when its own slot is open `
        + `(open slot ${str(this.open_slot())}, yours ${str(mine)}; ${me} is ${s.phase.get(me)})`, msg.re);
    }
    const hid = mget(s.open_helps, `services_held|${me}:held`);
    if (hid !== null) {
      return new Refusal('help_open', `the person is already deciding about ${me}'s services (help ${hid})`, hid);
    }
    const bad = [];
    for (const n of names) {
      const v = s.svc.get(n);
      if (v.host !== me) bad.push(`${n} runs on ${v.host}, not on ${me}`);
      else if (!v.movable) bad.push(`${n} is not movable: it goes down with ${me} anyway`);
      else if (v.move || v.stray) bad.push(`${n} has a move or a failed copy open`);
      else if (mget(s.waivers, me, []).includes(n)) bad.push(`the person already let ${n} go down with ${me}`);
    }
    if (bad.length) return new Refusal('planned_down', bad.join('; '), msg.re);
    const until = mget(s.held_wait, me, 0);
    if (this._now !== null && this._now < until) {
      return new Refusal('planned_down', `the person asked to wait about ${me}'s services until ${_hhmm(until)} UTC`,
        msg.re);
    }
    return null;
  }

  /** The services of a planned down that still run on m and are not moving (not let go down yet). */
  _still_planned(m, names) {
    const s = this.state;
    return names.filter((n) => s.svc.has(n) && s.svc.get(n).host === m && !s.svc.get(n).move
      && !s.svc.get(n).stray && !mget(s.waivers, m, []).includes(n));
  }

  /** A service's copy time in seconds from the config (copy_minutes; 0 for a stateless one). */
  _copy_s(name) {
    const sc = this.cfg.services.find((x) => x.name === name);
    return sc !== undefined && sc.data === 'local' ? sc.copy_minutes * 60 : 0;
  }

  /** Options mode: the open moves to `to` whose copy is not reported yet, asked before message `before` (all of them
   *  when null), oldest first. */
  _queued_on(to, before) {
    return sorted(this.state.moves, ([mid]) => mid)
      .filter(([mid, mv]) => mv.open && mv.to === to && mv.moved_id === null && ['push', 'back'].includes(mv.kind)
        && (before === null || mid < before))
      .map(([, mv]) => mv);
  }

  /** Options mode: when an open move's service_moved is due, and the copies queued before it on the taker. */
  move_due(mv) {
    const e = mget(this.state.expectations, `${mv.id}:move`);
    let due = null;
    if (e !== null && !e.closed && mv.moved_id === null) {
      const u = utc(e.deadline);
      due = `${u.hh}:${u.mm}:${u.ss} UTC`;
    }
    return { due, queued_after: this._queued_on(mv.to, mv.id).map((q) => q.service) };
  }

  /** The services an open planned down of m names: the person is deciding whether they go down with m. */
  asked_down(m) {
    const s = this.state;
    const hid = mget(s.open_helps, `services_held|${m}:held`);
    const info = hid !== null ? mget(s.helps, hid) || {} : {};
    return truthy(get(info, 'planned')) ? [...(get(info, 'services') || [])] : [];
  }

  /** What a planned down is about: the subject of the channel's services_held Help for that machine, marked planned. */
  planned_down_subject(msg) {
    const m = msg.from;
    return { reason: 'services_held', subject: `${m}:held`, machine: m, kind: 'held', timeout: null,
      blocked: false, services: [...msg.data.services], move: null, planned: true };
  }

  /** A machine the person skipped while it was up may reboot only if it holds no movable service. */
  may_reboot_skipped(m) {
    return !this.held(m).length;
  }

  // ----------------------------------------------------------------- apply

  /** The state changes of a logged service message, service check request or service check result. */
  _apply_service(msg) {
    const s = this.state;
    const mid = msg.id, mtype = msg.type, data = msg.data;
    const name = get(data, 'service');
    if (mtype === 'move_back' && s.svc.get(name).stray) {
      const v = s.svc.get(name); // rollback: the copy is dropped, the service never left its host
      s.moves.set(mid, { id: mid, service: name, kind: 'rollback', from: v.stray, to: v.host,
        moved_id: null, check_id: null, reasks: 0, open: false, result: 'rolled_back',
        asked_ts: msg.ts, by: msg.from });
      v.stray = null;
      this._close((e) => e.key[1] === 'stray' && e.machine === name);
      this._close_helps(name, ['stray'], `${name}'s copy was rolled back`);
    } else if (mtype === 'move_service' || mtype === 'move_back') {
      const v = s.svc.get(name);
      const to = mtype === 'move_service' ? data.to : v.home;
      s.moves.set(mid, { id: mid, service: name, kind: mtype === 'move_service' ? 'push' : 'back',
        from: v.host, to, moved_id: null, check_id: null, reasks: 0, open: true,
        result: null, asked_ts: msg.ts, by: msg.from });
      v.move = mid;
      this._moot_away_helps(v.home);
      let within = this.cfg.rules.check_within_s;
      if (this.cfg.rules.placement_data) {
        // Options mode: the taker copies one service at a time, so the copies queued on it come first.
        for (const q of this._queued_on(to, mid)) within += this._copy_s(q.service);
      }
      this._expect(msg, 'move', new Set([to]), ['service_moved'], within, name, false);
    } else if (mtype === 'service_moved') {
      const v = s.svc.get(name);
      const mv = s.moves.get(v.move);
      mv.moved_id = mid;
      this._close((e) => _is_key(e, mv.id, 'move'));
      if (this.cfg.rules.placement_data) {
        // The taker has finished this copy: each move still queued on it gets check_within_s from now at least.
        const until = msg.ts + this.cfg.rules.check_within_s;
        for (const q of this._queued_on(mv.to, null)) {
          for (const e of s.expectations.values()) {
            if (!e.closed && _is_key(e, q.id, 'move') && e.deadline < until) {
              e.deadline = until;
              e.anchor = msg.ts;
            }
          }
        }
      }
      this._close_helps(name, ['move'], `${mv.to} reported ${name} running`);
    } else if (mtype === 'check_request') {
      s.service_checks.set(mid, { machine: data.machine, service: name, checker: msg.to.length ? msg.to[0] : '',
        move: get(data, 'move'), open: true });
      const mv = mget(s.moves, get(data, 'move'));
      if (mv !== null) {
        // One check at a time: a re-ask replaces the earlier request, and counts.
        for (const [rid, r] of s.service_checks) {
          if (rid !== mid && r.open && r.move === mv.id) {
            r.open = false;
            this._close((e) => e.key[0] === rid);
          }
        }
        if (mv.check_id !== null) mv.reasks += 1;
        mv.check_id = mid;
        this._close((e) => _is_key(e, mv.id, 'svc_recheck'));
      }
    } else if (mtype === 'check_result') {
      const [rid] = this.service_request_for(msg);
      const req = rid !== null ? mget(s.service_checks, rid) : null;
      if (req === null) return;
      req.open = false;
      this._close((e) => e.key[0] === rid);
      const mv = mget(s.moves, req.move);
      const v = s.svc.get(name);
      if (mv === null || !mv.open) return;
      mv.open = false;
      v.move = null;
      this._close((e) => e.key[0] === mv.id);
      this._close_helps(name, ['move'], `${name}'s move was checked`);
      if (truthy(get(data, 'pass'))) {
        mv.result = 'moved';
        v.host = mv.to;
        if (v.host === v.home) v.left = false; // home after all: the person's "leave it" no longer applies
      } else {
        mv.result = 'failed';
        v.failed_on.push(mv.to);
        v.stray = mv.to;
        // The rollback is expected from the owner of the host the service never left.
        this._expect(msg, 'stray', new Set([v.host]), ['move_back'], this.cfg.rules.back_within_s, name, false);
      }
    }
  }

  /** A services_away Help whose services no longer wait (one is moving, or all are home) is moot. */
  _moot_away_helps(home) {
    const s = this.state;
    const key = `services_away|${home}:away`;
    const hid = mget(s.open_helps, key);
    if (hid !== null && !this._help_current_service(mget(s.helps, hid) || {})) {
      s.open_helps.delete(key);
      s.moot_helps.set(hid, 'its services are moving or home');
    }
  }

  /** After every message (the end of apply): the return deadlines of released homes, and the deadline that wakes the
   *  open slot's machine when it could move a service out and nothing moves. */
  _sync_service_deadlines(msg) {
    const s = this.state;
    if (!s.svc.size) return;
    // A home whose services the person is deciding about gets no new deadline until then.
    const homes = new Set(this.returning().map((n) => s.svc.get(n).home)
      .filter((h) => !s.open_helps.has(`services_away|${h}:away`)));
    for (const e of s.expectations.values()) {
      if (!e.closed && e.key[1] === 'return' && !homes.has(e.machine)) e.closed = true;
    }
    const have = new Set();
    for (const e of s.expectations.values()) if (!e.closed && e.key[1] === 'return') have.add(e.machine);
    for (const home of sorted(Array.from(homes).filter((h) => !have.has(h)))) {
      this._expect(msg, 'return', new Set([home]), ['move_back'], this.cfg.rules.check_within_s, home, false);
    }
    const [idle, begin] = this._idle_holder(msg.ts);
    for (const e of s.expectations.values()) {
      if (!e.closed && e.key[1] === 'held_move' && e.machine !== idle) e.closed = true;
    }
    if (idle && !Array.from(s.expectations.values()).some((e) => !e.closed && e.key[1] === 'held_move')) {
      // From the agreed start, if it is still to come: the wake comes check_within_s after the slot may begin.
      const within = int(begin - msg.ts) + this.cfg.rules.check_within_s;
      this._expect(msg, 'held_move', new Set([idle]), ['move_service'], within, idle, false);
    }
  }

  /** [the open slot's pending machine, when its slot may begin] if nothing moves, no lost or skipped machine keeps it
   *  up and a service it hosts could move out now; else [null, ts]. */
  _idle_holder(ts) {
    const s = this.state;
    const slot = s.approved !== null ? this.open_slot() : null;
    const m = slot !== null ? mget(s.leases, slot) : null;
    if (m === null || mget(s.phase, m) !== 'pending' || this.service_blockers().length || this.blocked_by(m).length) {
      return [null, ts];
    }
    const start = this.start_at(m);
    const begin = start !== null ? Math.max(ts, start - START_GRACE_S) : ts;
    if (!this._could_move_out(m).length) return [null, ts];
    return [m, begin];
  }

  /** The services m hosts that could move out now, less those its open planned down names. */
  _could_move_out(m) {
    const s = this.state, asked = this.asked_down(m);
    return this.held(m).filter((n) => s.svc.get(n).host === m && !asked.includes(n) && this.move_targets(n).length > 0);
  }

  /** [recipients, text] of a service deadline's timeout when they differ from the generic ones, else null. */
  service_timeout_draft(e) {
    if (e.key[1] !== 'held_move') return null;
    const m = e.machine;
    if (this.cfg.rules.service_guidance === 'options') { // options mode names no machine and no service order
      return [[m], `${m}'s slot is open and no service is moving: move each service in `
        + 'your_slot_waits_for_services out with move_service (the order is yours to choose; '
        + 'your_targets lists the machines that may take each) or ask the person to let it go down '
        + 'with your machine, then post going_down.'];
    }
    const steps = this._could_move_out(m).map((n) => `${n} to one of ${this.move_targets(n).join(', ')}`);
    return [[m], `${m}'s slot is open and no service is moving: move each service out with move_service `
      + `(${steps.join('; ') || 'see service_todo'}), then post going_down.`];
  }

  /** The person gave up on an open move: it closes, and that machine is not asked again today. (`why` is unused, as in
   *  the Python.) */
  _cancel_move(name, why) {
    const s = this.state;
    const v = s.svc.get(name);
    if (v.move) {
      const mv = s.moves.get(v.move);
      mv.open = false;
      mv.result = 'cancelled';
      if (!v.declined.includes(mv.to)) v.declined.push(mv.to);
      for (const [rid, r] of s.service_checks) {
        if (r.open && r.move === mv.id) {
          r.open = false;
          this._close((e) => e.key[0] === rid);
        }
      }
      this._close((e) => e.key[0] === mv.id);
      v.move = null;
    }
  }

  // ----------------------------------------------------------------- react

  /** The check_request for a moved copy, or null when nobody can check it. */
  _service_check_request(mv, re_id, avoid = []) {
    const name = mv.service;
    const checker = this.service_checker(mv.from, mv.to, avoid);
    if (checker === null) return null;
    return draft('check_request', [checker], {
      body: `${name} now runs on ${mv.to} (moved from ${mv.from}). Check it there from outside: `
        + `check with args {"target": "${mv.to}", "service": "${name}"}, then post check_result `
        + `with data.machine "${mv.to}" and data.service "${name}".`,
      re: re_id, data: { machine: mv.to, service: name, kind: 'service', move: mv.id },
      expects: { from: [checker], types: ['check_result'], within_s: this.cfg.rules.check_within_s },
    });
  }

  /** A check of the moved copy, or a Help when nobody is left to check it. */
  _ask_check(mv, re_id, avoid = []) {
    const req = this._service_check_request(mv, re_id, avoid);
    if (req !== null) return req;
    return this._move_help(mv, re_id, `Nobody is left to check ${mv.service} on ${mv.to}.`);
  }

  /** What the channel posts about services after a logged message; `asked`: a help is already among the reactions. */
  _react_service(msg, asked = false) {
    const s = this.state;
    const out = [];
    const mtype = msg.type, data = msg.data;
    if (mtype === 'service_moved') {
      const v = s.svc.get(data.service);
      out.push(this._ask_check(s.moves.get(v.move), msg.id));
    }
    if (mtype === 'answer') {
      const info = mget(s.helps, msg.re) || {};
      if (get(info, 'reason') === 'move' && get(msg.data, 'decision') === 'wait') {
        const mv = mget(s.moves, get(info, 'move'));
        const live = new Set();
        for (const e of s.expectations.values()) if (!e.closed && e.key[1] === 'expects') live.add(e.key[0]);
        if (mv !== null && mv.open && mv.moved_id !== null && !Array.from(s.service_checks)
          .some(([rid, r]) => r.move === mv.id && r.open && live.has(rid))) {
          const req = this._service_check_request(mv, msg.id);
          if (req !== null) out.push(req);
        }
      }
    }
    if (!asked && !out.some((d) => d.type === 'help')) {
      // Whenever nothing is moving, a slot holder that no machine can relieve goes to the person, and so do services
      // that cannot go home (unless the person said wait about them).
      const slot = this.open_slot();
      const holder = slot !== null ? mget(s.leases, slot) : null;
      let h = this._held_help(holder, msg.id, get(msg, 'ts'));
      if (h !== null) out.push(h);
      h = this._stuck_help(msg.id, get(msg, 'ts'));
      if (h !== null) out.push(h);
    }
    return out;
  }

  /** The Help for the open slot's machine held by a service that no machine has room for while nothing is moving, or
   *  null. */
  _held_help(m, re_id, ts = null) {
    const s = this.state;
    if (m === null || !s.phase.has(m) || s.phase.get(m) !== 'pending' || s.approved === null) return null;
    if (this.open_slot() !== _slot_of(s, m)) return null;
    const held = this.held(m);
    if (!held.length || this.service_blockers().length) return null; // that changes where there is room
    const stuck = held.filter((n) => !this.targets_for(n).length);
    if (!stuck.length || s.open_helps.has(`services_held|${m}:held`)) return null;
    if (ts !== null && ts < mget(s.held_wait, m, 0)) return null; // the person said wait
    return draft('help', [PERSON], {
      re: re_id,
      body: `${m}'s slot is open, but no machine can take ${this._why_stuck(stuck)}. Answer with data.decision `
        + `"down" (${stuck.join(', ')} go${stuck.length === 1 ? 'es' : ''} down with ${m} during its slot), `
        + `"wait" (try again later) or "skip" (${m} is not patched today).`,
      data: { reason: 'services_held', machine: m, kind: 'held', services: stuck },
    });
  }

  /** Each service with why no machine can take it: no room, or a machine ruled out for it today. */
  _why_stuck(names) {
    const s = this.state;
    const parts = [];
    for (const n of names) {
      const out = this.not_again(n);
      const failed = out.filter((t) => s.svc.get(n).failed_on.includes(t));
      const why = [];
      if (failed.length) why.push(`its copy failed its check on ${failed.join(', ')} today`);
      const dropped = out.filter((t) => !failed.includes(t));
      if (dropped.length) why.push(`the person dropped its move to ${dropped.join(', ')}`);
      parts.push(why.length ? `${n} (${why.join('; ')}; no other machine has room)` : `${n} (no machine has room)`);
    }
    return parts.join(', ');
  }

  /** The Help for services whose home cannot take them back (the first home by name), or null. */
  _stuck_help(re_id, ts = null) {
    const s = this.state;
    const by_home = new Map();
    for (const n of this.stuck_away()) {
      const h = s.svc.get(n).home;
      if (!by_home.has(h)) by_home.set(h, []);
      by_home.get(h).push(n);
    }
    for (const [home, names] of sorted(by_home, ([h]) => h)) {
      if (s.open_helps.has(`services_away|${home}:away`)) continue;
      if (ts !== null && ts < mget(s.away_wait, home, 0)) continue;
      const where = names.map((n) => `${n} on ${s.svc.get(n).host}`).join(', ');
      const full = names.filter((n) => this.waiting_for_room().includes(n));
      const why = full.length ? ` (${home} is full: ${this.hosted(home).filter((g) => s.svc.get(g).home !== home).join(', ')} `
        + 'run there and cannot move)' : '';
      return draft('help', [PERSON], {
        re: re_id,
        body: `${home} cannot take back ${where} today${why}. Answer with data.decision "skip" (they `
          + 'stay where they run today) or "wait" (ask again later).',
        data: { reason: 'services_away', machine: home, kind: 'away', services: names },
      });
    }
    return null;
  }

  /** The Help about an open move that goes no further. */
  _move_help(mv, re_id, why) {
    return draft('help', [PERSON], {
      re: re_id,
      body: `${why} Answer with data.decision "wait" (ask again) or "skip" (the move of ${mv.service} `
        + `to ${mv.to} is dropped; it stays on ${mv.from}).`,
      data: { reason: 'move', machine: mv.service, kind: 'move', move: mv.id },
    });
  }

  /** What the channel posts after the timeout of a service deadline (info: State.timeouts' entry). */
  _react_service_timeout(msg, info) {
    const s = this.state;
    const kind = get(info, 'kind');
    const out = [];
    if (kind === 'move') {
      const mv = mget(s.moves, get(info, 'for'));
      if (mv !== null && mv.open && mv.moved_id === null && !s.open_helps.has(`move|${mv.service}:move`)) {
        out.push(this._move_help(mv, msg.id, `${mv.to} has not reported ${mv.service} running (service_moved) in time.`));
      }
    } else if (kind === 'service_check' || kind === 'svc_recheck') {
      const req = kind === 'service_check' ? mget(s.service_checks, get(info, 'for')) : null;
      const mv = req !== null ? mget(s.moves, req.move) : mget(s.moves, get(info, 'for'));
      if (mv !== null && mv.open && (kind === 'svc_recheck' || mv.check_id === get(info, 'for'))) {
        if (mv.reasks < MAX_REASKS) {
          const nxt = this._service_check_request(mv, msg.id, req !== null ? [req.checker] : []);
          if (nxt !== null) return [nxt];
        }
        if (!s.open_helps.has(`move|${mv.service}:move`)) {
          out.push(this._move_help(mv, msg.id, `Nobody checked ${mv.service} on ${mv.to} in time.`));
        }
      }
    } else if (kind === 'stray') {
      const name = get(info, 'machine');
      const v = mget(s.svc, name);
      if (v !== null && v.stray && !s.open_helps.has(`move|${name}:stray`)) {
        out.push(draft('help', [PERSON], {
          re: msg.id,
          body: `${name}'s copy on ${v.stray} failed its check and ${v.host} has not rolled it `
            + 'back (move_back). Answer with data.decision "skip" (the channel drops the copy) '
            + 'or "wait".',
          data: { reason: 'move', machine: name, kind: 'stray' },
        }));
      }
    } else if (kind === 'return') {
      const home = get(info, 'machine');
      const away = this.returning().filter((n) => s.svc.get(n).home === home);
      if (away.length && !s.open_helps.has(`services_away|${home}:away`)) {
        out.push(draft('help', [PERSON], {
          re: msg.id,
          body: `${home} has not taken back ${away.join(', ')}. Answer with data.decision "wait" `
            + '(more time) or "skip" (they stay where they are today).',
          data: { reason: 'services_away', machine: home, kind: 'away', services: away },
        }));
      }
    } else if (kind === 'held') {
      const h = this._held_help(get(info, 'machine'), msg.id, msg.ts);
      if (h !== null) out.push(h);
    } else if (kind === 'away') {
      const h = this._stuck_help(msg.id, msg.ts);
      if (h !== null) out.push(h);
    }
    return out;
  }

  /** The person's decision on a service help. True if it was one. */
  _decide_service(msg, info) {
    const s = this.state;
    const rules = this.cfg.rules;
    const reason = get(info, 'reason'), decision = get(msg.data, 'decision'), kind = get(info, 'kind');
    if (reason === 'services_held') {
      const m = info.machine;
      if (decision === 'down') {
        let names = get(info, 'services') || [];
        if (truthy(get(info, 'planned'))) names = this._still_planned(m, names); // only those still on the machine
        s.waivers.set(m, sorted(new Set([...mget(s.waivers, m, []), ...names])));
        return true;
      }
      if (decision === 'wait') {
        s.held_wait.set(m, msg.ts + rules.overdue_wait_s);
        this._expect(msg, 'held', new Set([m]), ['going_down'], rules.overdue_wait_s, m, false);
        return true;
      }
      return false; // skip goes through the usual path (the slot is skipped)
    }
    if (reason === 'move' && kind === 'stray') {
      const name = info.machine;
      if (decision === 'skip') {
        s.svc.get(name).stray = null;
        this._close((e) => e.key[1] === 'stray' && e.machine === name);
      } else {
        this._expect(msg, 'stray', new Set([s.svc.get(name).host]), ['move_back'], rules.overdue_wait_s, name, false);
      }
      return true;
    }
    if (reason === 'move') {
      const name = info.machine;
      const mv = mget(s.moves, get(info, 'move'));
      if (decision === 'skip') {
        this._cancel_move(name, 'the person dropped the move');
      } else if (mv !== null && mv.open && mv.moved_id === null) {
        this._close((e) => _is_key(e, mv.id, 'move'));
        this._expect({ id: mv.id, ts: msg.ts }, 'move', new Set([mv.to]), ['service_moved'], rules.overdue_wait_s, name,
          false);
      } else if (mv !== null && mv.open) {
        mv.reasks = 0; // the person wants it asked again; react asks, or retries after a wait
        if (this.service_checker(mv.from, mv.to) === null) {
          this._expect({ id: mv.id, ts: msg.ts }, 'svc_recheck', new Set([mv.to]), ['check_result'],
            rules.overdue_wait_s, name, false);
        }
      }
      return true;
    }
    if (reason === 'services_away') {
      const names = get(info, 'services') || [];
      if (decision === 'skip') {
        for (const n of names) {
          if (s.svc.has(n) && s.svc.get(n).host !== s.svc.get(n).home) s.svc.get(n).left = true;
        }
      } else if (names.some((n) => this.stuck_away().includes(n))) {
        const home = info.machine;
        s.away_wait.set(home, msg.ts + rules.overdue_wait_s);
        this._expect(msg, 'away', new Set([home]), ['move_back'], rules.overdue_wait_s, home, false);
      } else {
        const home = info.machine;
        this._close((e) => e.key[1] === 'return' && e.machine === home);
        this._expect(msg, 'return', new Set([home]), ['move_back'], rules.overdue_wait_s, home, false);
      }
      return true;
    }
    return false;
  }

  /** Whether a service help still applies; null when it is not a service help. */
  _help_current_service(info) {
    const s = this.state;
    const kind = get(info, 'kind');
    if (kind === 'held') {
      const m = get(info, 'machine');
      // A planned down applies while one of the services it names still runs on the machine, not moving.
      const held = truthy(get(info, 'planned')) ? this._still_planned(m, info.services) : this.held(m);
      return mget(s.phase, m) === 'pending' && this.open_slot() === _slot_of(s, m) && held.length > 0;
    }
    if (kind === 'move') {
      const v = mget(s.svc, get(info, 'machine'));
      return Boolean(v && v.move && v.move === get(info, 'move'));
    }
    if (kind === 'stray') {
      const v = mget(s.svc, get(info, 'machine'));
      return Boolean(v && v.stray);
    }
    if (kind === 'away') {
      return (get(info, 'services') || []).some((n) => s.svc.has(n) && s.svc.get(n).host !== s.svc.get(n).home
        && !s.svc.get(n).left && !s.svc.get(n).move);
    }
    return null;
  }

  /** The slot holder waits for services (anything moving or going home, or the person's decision on its own services):
   *  its slot deadline waits too, at most MAX_SLOT_HOLDS times. */
  services_blocking_slot(m) {
    const s = this.state;
    if (mget(s.slot_holds, m, 0) >= MAX_SLOT_HOLDS) return false;
    return s.svc.size > 0 && (this.service_blockers().length > 0 || s.open_helps.has(`services_held|${m}:held`)
      || mget(s.held_wait, m, 0) > s.last_ts);
  }

  /** No move or failed copy is open, and every movable service is at home (or the person left it away). */
  services_settled() {
    const s = this.state;
    return !this.open_moves().length && Array.from(s.svc.values())
      .every((v) => !v.stray && (v.host === v.home || v.left || !v.movable));
  }
}
