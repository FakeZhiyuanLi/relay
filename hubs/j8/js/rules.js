// The channel's rules: the referee (port of relay/rules.py, in its order; the long reasons are in the Python).
//
// State is derived only from logged messages, in order (`Referee.apply`). `check`, `react` and `due` never change it;
// the caller logs what they return and applies it, so a replay of a run's log rebuilds the same state.
//
// Load this module before services.js: services.js uses it inside its functions only, but `Referee` extends
// `ServiceRules` as soon as this module runs.
import {
  truthy, is_dict, is_str, is_int, is_num, get, has, mget, sorted, min_by, len, head, split_ws, str, deepcopy, equal,
  obj, floordiv, mod, int, pad2, utc, strip,
} from './py.js';
import { AGENT_TYPES, ALL, CHANNEL, PERSON, PERSON_TYPES, InvalidMessage, has_evidence, maybe_int, utc_iso } from './protocol.js';
import {
  SERVICE_HELPS, SERVICE_RACE_RULES, SERVICE_RULES, SERVICE_TIMEOUTS, SERVICE_TYPES, ServiceRules, init_service_state,
} from './services.js';

export { ALL, CHANNEL, PERSON };

export const PENDING = 'pending', DOWN = 'down', AWAITING_CHECK = 'awaiting_check', FAILED = 'failed', DONE = 'done';
// The person released the machine's slot: the day goes on without it. It may still come back and be checked.
export const SKIPPED = 'skipped';

// Never refused for the budget or the round limit: a machine (or a service) must always be able to come back.
export const LIFECYCLE = ['going_down', 'back', 'rollback', 'check_result', 'move_back', 'service_moved'];
// Negotiation messages a party of an escalated thread may not send until the person answers.
export const NEGOTIATION = ['propose', 'object', 'evidence', 'note'];
export const START_GRACE_S = 60.0; // going_down up to a minute before the agreed start is on time
export const MAX_HOLD_MINUTES = 720; // a slot length used for job windows is capped, so a hold always ends
export const JOB_MARGIN_S = 300; // a slot must end this long before a job window, and start this long after
// A hub that was not running for less than this (a quick restart) posts no `resumed` and moves no deadline.
export const RESUME_MIN_GAP_S = 60;
// Survey data keys the agent runtime fills from its machine's latest list_updates (its code, not its model).
export const SURVEY_FACT_KEYS = ['updates', 'reboot_required', 'restart_expected', 'manager', 'guests', 'guests_unknown',
  'list_error', 'priv_error', 'priv', 'dry_run', 'system_pending'];
// relay-priv transaction states that still own the machine: an apply record that left one opened a change.
export const OPEN_STATES = ['applying', 'applied', 'rolling_back', 'rollback_failed'];

// Managers whose changes go through relay-priv, which refuses the reboot while containers or VMs run.
export const GUEST_MANAGERS = ['apt', 'dnf'];
export const ALLOW_FILE = '/var/lib/relay-priv/allow-reboot';

/** `${a}|${b}`: the key of open_helps and last_refusal (a Python tuple there), None as "None". */
const pair = (a, b) => `${str(a)}|${str(b)}`;
/** The two parts of such a key, as text. Only the first part is sure to have no "|". */
const unpair = (key) => { const i = key.indexOf('|'); return [key.slice(0, i), key.slice(i + 1)]; };
/** Plain JSON data from the state: Maps become objects, Sets sorted arrays, everything copied. */
function plain(v) {
  if (v instanceof Map) return obj(Array.from(v, ([k, x]) => [k, plain(x)]));
  if (v instanceof Set) return sorted(v);
  if (Array.isArray(v)) return v.map(plain);
  if (is_dict(v)) return obj(Object.keys(v).map((k) => [k, plain(v[k])]));
  return v;
}
const SPAN0 = [null, null]; // proj.get(m, (None, None)); never changed

// T1, the guests texts (one wording for the brief, relay status, the console and the agent): only the person's
// allowance lifts a guests block (K1).
/** R-dry-allow: what a dry run tells the person about a reboot that guests block. (Options object: three optionals.) */
export function dry_allow_text({ version = 'N', machines = 'M', help_id = 'HELP_ID' } = {}) {
  return `dry run: allow it with relay approve ${str(version)} --allow-reboot ${str(machines)} (before approval) or `
    + `relay answer ${str(help_id)} --allow-reboot (after approval). Do not stop any guest and do not create the `
    + 'allow-reboot file in a dry run.';
}

/** How every guests text names a machine's guests: a string as given, else up to three and how many more. */
export function guest_names(guests) {
  if (is_str(guests)) return guests;
  const g = Array.isArray(guests) ? guests.map(str) : [];
  return g.length ? _guest_names(g) : 'guests unknown';
}

// Every real text that names the touch also names its removal (relay-priv deletes the file only when it used it).
export const REMOVE_ALLOW_FILE = `sudo rm -f ${ALLOW_FILE}`;

/** The T1 sentences of a real run about relay-priv's root file. */
export function allow_file_text(where = 'M') {
  return 'Either stop the guests before its slot (then no file is needed), or keep them running and, as root on '
    + `${str(where)}, run touch ${ALLOW_FILE} before its slot. Remove it after the day if it was not used: `
    + `${REMOVE_ALLOW_FILE}.`;
}

/** How the person allows the reboot: with approve before approval, after it with the answer to the agent's help. */
function _allow_how(machine, version, approved, help_id) {
  if (approved) return `Allow it with: relay answer ${str(help_id)} --allow-reboot (approve is no longer possible).`;
  return `Allow it at approval: relay approve ${str(version)} --allow-reboot ${str(machine)}.`;
}

/** A real run's text for a reboot that running guests block. (Options object: five optionals.) */
export function real_allow_text({ machine = 'M', guests = 'G', version = 'N', approved = false, help_id = 'HELP_ID' } = {}) {
  const how = _allow_how(machine, version, approved, help_id);
  return `Reboot blocked by running guests on ${str(machine)} (${guest_names(guests)}). ${how} ${allow_file_text(machine)}`;
}

/** A real run's text when the latest list shows no guest running but the survey's still block. (Options object.) */
export function stopped_allow_text({ machine = 'M', guests = 'G', version = 'N', approved = false, help_id = 'HELP_ID' } = {}) {
  const how = _allow_how(machine, version, approved, help_id);
  return `Reboot blocked by guests on ${str(machine)} seen at the survey (${guest_names(guests)}); the latest list shows `
    + `none running, so no allow-reboot file is needed. ${how}`;
}

/** T1, the one source of the guests texts, by mode (dry), moment (approved) and stopped. (Options object.) */
export function guests_text({ machine = 'M', guests = 'G', version = 'N', dry = false, approved = false,
  help_id = 'HELP_ID', stopped = false } = {}) {
  if (dry) {
    return `Reboot blocked by running guests on ${str(machine)} (${guest_names(guests)}); `
      + dry_allow_text({ version, machines: machine, help_id });
  }
  if (stopped) return stopped_allow_text({ machine, guests, version, approved, help_id });
  return real_allow_text({ machine, guests, version, approved, help_id });
}

/** Before approval, when guests block more than one machine (the brief and the console). */
export function one_approval_text(version = 'N', machines = 'M') {
  const names = is_str(machines) ? machines : machines.join(',');
  return `One approval allows them all: relay approve ${str(version)} --allow-reboot ${names}.`;
}

export const DRY_ALLOW_TEXT = dry_allow_text();

/** R-guests: whether a machine's running guests block its reboot (apt/dnf, not allowed, and a change or an unknown). */
export function guests_block_reboot(facts, allowed) {
  if (truthy(allowed) || !truthy(get(facts, 'guests')) || !GUEST_MANAGERS.includes(get(facts, 'manager'))) return false;
  if (get(facts, 'reboot_required') === true || truthy(get(facts, 'list_error'))) return true;
  for (const k of ['updates', 'pending', 'count']) {
    const n = get(facts, k);
    if (is_int(n)) return n > 0;
  }
  return true; // no count: unknown blocks
}

/** Whether an apply_updates action record may have changed its machine. */
export function apply_opened_change(rec) {
  if (truthy(get(rec, 'ok'))) return true;
  const res = is_dict(get(rec, 'result')) ? rec.result : {};
  if (get(res, 'ok') === true || get(res, 'changed') === true || get(res, 'error') === 'transaction_open') return true;
  const txn = get(res, 'txn');
  const states = [get(res, 'state'), ...(is_dict(txn) ? [get(txn, 'state')] : [])];
  return states.some((x) => is_str(x) && OPEN_STATES.includes(x));
}

// Helps whose answer must carry a decision the channel acts on.
export const DECISION_HELPS = ['overdue', 'timeout', 'no_checker', 'condition', ...Object.keys(SERVICE_HELPS)];
/** The decisions the person can give to a help of this reason. */
export const help_decisions = (reason) => (reason === 'condition' ? ['confirmed', 'skip'] : get(SERVICE_HELPS, reason, ['wait', 'skip']));
export const DECISIONS = ['wait', 'skip', 'down'];
export const MAX_REASKS = 3; // overdue checks the channel asks for after a skip while down before it leaves it to the person

/** time.strftime("%H:%M") and ("%H:%M:%S") of the UTC time t. */
export function _hhmm(t) {
  const u = utc(t);
  return `${u.hh}:${u.mm}`;
}

export function _hhmmss(t) {
  const u = utc(t);
  return `${u.hh}:${u.mm}:${u.ss}`;
}

/** A macOS survey's system_pending (its softwareupdate labels), or null: not macOS, or not known. */
export function _system_pending(facts) {
  const v = get(facts, 'system_pending');
  if (get(facts, 'manager') !== 'macos' || !is_int(v) || v < 0) return null;
  return v;
}

/** '7 min', or '1 h 05 min' from an hour. */
export function _minutes(seconds) {
  const mins = floordiv(Math.max(0, int(seconds)), 60);
  return mins < 60 ? `${mins} min` : `${floordiv(mins, 60)} h ${pad2(mod(mins, 60))} min`;
}

/** The text on one line, cut to `limit` code points. */
export function _short(text, limit = 120) {
  text = split_ws(str(text)).join(' ');
  return len(text) <= limit ? text : head(text, limit - 3) + '...';
}

/** Up to `first` of a machine's guests, and how many more there are. */
export function _guest_names(guests, first = 3) {
  const out = guests.slice(0, first).map((g) => _short(g, 60)).join(', ');
  return out + (guests.length > first ? `, +${guests.length - first} more` : '');
}

// How the approval brief names minutes_source() in its lines.
const _MINUTES_FROM = { guard: 'job guard', patch_minutes: 'patch_minutes', agreed: 'agreed', estimate: "owner's estimate" };
export const BRIEF_MAX = 4000; // the approve_request body; the full brief is always in its data

/** An agreed start "HH:MM" (UTC) as a time: the one nearest to the approval, within 12 hours either way. */
export function resolve_start(hhmm, approved_ts) {
  const [h, m] = hhmm.split(':').map(maybe_int); // as int(): also the digits of other scripts
  const t = approved_ts - mod(approved_ts, 86400) + h * 3600 + m * 60;
  return min_by([t - 86400, t, t + 86400], (c) => Math.abs(c - approved_ts));
}

/** The job's windows [start, end] on the day before, the day of and the day after `around`. */
export function job_windows(job, around) {
  const [h, m] = job.at_utc.split(':').map(maybe_int);
  const day = around - mod(around, 86400);
  const out = [];
  for (const d of [-1, 0, 1]) {
    const start = day + d * 86400 + h * 3600 + m * 60;
    out.push([start, start + job.minutes * 60]);
  }
  return out;
}

/** The latest-ending job window (with its margin) a slot of `dur` seconds from `now` reaches, or null. */
function _one_hold(cfg, machine, dur, now) {
  let best = null;
  for (const job of cfg.jobs) {
    if (!job.machines.includes(machine)) continue;
    for (const [start, w_end] of job_windows(job, now)) {
      const end = w_end + JOB_MARGIN_S; // jobs run over too
      if (start < now + dur && end > now && (best === null || end > best[2])) best = [job.name, start, end];
    }
  }
  return best;
}

/** A job that `machine` must stay up for and that a slot of `minutes` (plus a margin) starting `now` would reach:
 *  [job name, window start, until], or null. `until`: the first time from which such a slot reaches no window. */
export function job_hold(cfg, machine, minutes, now) {
  const dur = Math.min(Math.max(1, minutes), MAX_HOLD_MINUTES) * 60 + JOB_MARGIN_S;
  const first = _one_hold(cfg, machine, dur, now);
  if (first === null) return null;
  let until = first[2];
  let fits = false;
  for (let i = 0; i < 20; i++) {
    const nxt = _one_hold(cfg, machine, dur, until);
    if (nxt === null) {
      fits = true;
      break;
    }
    until = nxt[2];
  }
  // No slot this long fits between the windows: hold only through a window that is running now.
  if (!fits) return _one_hold(cfg, machine, 1, now);
  return [first[0], first[1], until];
}

/** Whether a slot of `minutes` (plus margins) fits between the job windows `machine` is needed for. */
export function slot_fits(cfg, machine, minutes, now) {
  const dur = Math.min(Math.max(1, minutes), MAX_HOLD_MINUTES) * 60 + JOB_MARGIN_S;
  let t = now;
  for (let i = 0; i < 21; i++) {
    const nxt = _one_hold(cfg, machine, dur, t);
    if (nxt === null) return true;
    t = nxt[2];
  }
  return false;
}

// Refusals for these rules are never part of a disagreement, so they do not count as rounds.
export const _NOT_A_ROUND = new Set(['budget', 'stopped', 'round_limit', 'sender', 'help_open', 'too_early', 'job_window',
  'slot_move', 'fixed_slot', 'stale_check', 'needs_lost', 'notes_first', ...SERVICE_RULES]);

// Rules whose outcome other agents' messages can change, so a refusal can come from a race between agents.
export const RACE_RULES = new Set(['lease', 'stale_version', 'locked', 'one_machine_down', 'round_limit', 'checker_first',
  'stale_check', 'not_checker', ...SERVICE_RACE_RULES]);

/** Why a message is refused. */
export class Refusal {
  constructor(rule, reason, re = null, data = {}) {
    this.rule = rule;
    this.reason = reason;
    this.re = re;
    this.data = data;
  }
}

/** A message somebody waits for, with its deadline. `anchor`: when the deadline started counting (informational). */
export class Expectation {
  constructor(key, waiting, types, deadline, loose, { machine = null, closed = false, anchor = 0.0 } = {}) {
    this.key = key; // [message id, kind]
    this.waiting = waiting; // a Set
    this.types = types;
    this.deadline = deadline;
    this.loose = loose;
    this.machine = machine;
    this.closed = closed;
    this.anchor = anchor;
  }
}

/** The messages that reply to one root, for the round limit. */
export class Thread {
  constructor(root) {
    this.root = root;
    this.rounds = 0;
    this.parties = new Set();
    this.help_id = null;
    this.negotiators = new Set(); // agents that proposed or objected in this thread
  }

  get escalated() {
    return this.help_id !== null;
  }
}

/** Everything the referee knows, from the logged messages only. */
export class State {
  constructor(cfg) {
    const names = cfg.names;
    const each = (value) => new Map(names.map((m) => [m, value()]));
    this.version = 0;
    this.version_msg = new Map(); // schedule version -> the propose that made it
    this.version_ts = new Map();
    this.leases = new Map(); // slot -> machine
    this.claims = new Map(); // machine -> {slot, start, minutes, id, placement?}
    this.agreed = new Map();
    this.approve_requested = null;
    this.approved = null;
    this.approved_ts = null;
    // A helper (patched = false) takes no slot: it is done from the start.
    this.phase = new Map(names.map((m) => [m, cfg.machine(m).patched ? PENDING : DONE]));
    this.down_reason = each(() => null);
    this.check_attempts = each(() => 0);
    this.failed_checks = each(() => 0);
    this.rollbacks = each(() => 0);
    this.sent = each(() => 0);
    this.extra_budget = each(() => 0);
    this.roots = new Map(); // message id -> its thread's root
    this.types = new Map(); // message id -> type
    this.threads = new Map(); // root -> Thread
    // help id -> what it is about: {reason: rounds|budget|failed_checks|agent|overdue|timeout|job_missed, ...}
    this.helps = new Map();
    this.open_helps = new Map(); // `${reason}|${subject}` -> help id, until answered
    this.last_refusal = new Map(); // `${agent}|${rule}` -> id of the last refusal
    // [agent, version] of stale_version refusals: the first is a race and not a round; a repeat is a loop.
    this.stale_seen = [];
    // [thread, agent, rule] of other refusals: the first is a slip and not a round; a repeat is a loop.
    this.refusal_seen = [];
    this.expectations = new Map(); // `${id}:${kind}` -> Expectation
    // check_request id -> {machine, checker, kind: back|overdue|recheck, open}
    this.check_requests = new Map();
    this.overdue = new Map(); // machine -> the timeout that made it overdue (it has not come back)
    this.overdue_checks = new Map(); // machine -> the latest check of it while overdue
    // skipped machine -> "lost" (down, and found unreachable) or "down" (down, not known to be lost); else absent
    this.skipped_down = new Map();
    this.skip_id = new Map(); // machine -> the person's answer that skipped it
    this.down_id = new Map(); // machine -> the going_down or rollback that took it down last
    this.after_skip = []; // machines that came back after the person skipped them (not patched in slot)
    this.moot_helps = new Map(); // help id -> why it no longer applies
    this.timeouts = new Map(); // timeout id -> {kind, machine, for}
    this.down_ts = new Map(); // machine -> its latest going_down or rollback time
    this.done_ts = new Map(); // machine -> the time its check passed
    this.down_spans = each(() => []); // [start, end or null]
    this.estimates = new Map(); // machine -> minutes its owner gave after approval (note)
    this.pinned_starts = new Map(); // machine in rules.pin_starts without an agreed start -> its projected start
    this.survey_facts = new Map(); // machine -> the code-filled facts of its latest survey
    this.allow_reboot = []; // machines the person allowed to reboot with containers or VMs running
    this.jobs_reported = []; // "job|window start" already reported as missed
    this.reboot_blocked = null; // the newest approve_request's data.reboot_blocked
    this.resumed = []; // hub times of the channel's `resumed` messages
    this.notes_key = null; // options mode: the key [id, "notes"] of the expectation of a note from every machine
    this.notes_open_at = null; // when proposals open after the last note; null while open, or if a timeout closed it
    init_service_state(this, cfg);
    this.stopped = false;
    this.first_ts = 0.0;
    this.last_id = 0;
    this.last_ts = 0.0;
  }
}

export class Referee extends ServiceRules {
  constructor(cfg) {
    super();
    this.cfg = cfg;
    this.names = cfg.names;
    this.state = new State(cfg);
    this._now = null;
  }

  // ----------------------------------------------------------------- helpers

  /** Whether the run has a message with this id. */
  knows(msg_id) {
    return this.state.types.has(msg_id);
  }

  /** The root of a message's thread. */
  root_of(msg_id) {
    return mget(this.state.roots, msg_id, msg_id);
  }

  /** How many messages the agent may send. */
  budget_of(agent) {
    return this.cfg.rules.message_budget + mget(this.state.extra_budget, agent, 0);
  }

  /** The machine's slot is over: its check passed (or, without checker_must_pass, it is back). */
  is_done(machine) {
    const phase = this.state.phase.get(machine);
    if (this.cfg.rules.checker_must_pass) return phase === DONE;
    return phase === AWAITING_CHECK || phase === DONE;
  }

  /** The machine's slot no longer holds the later slots back: it is done, or the person skipped it. */
  released(machine) {
    return this.is_done(machine) || this.state.phase.get(machine) === SKIPPED;
  }

  /** The slot that may go down now, once the schedule is approved. */
  open_slot() {
    if (this.state.approved === null) return null;
    for (const [slot, m] of sorted(this.state.leases)) {
      if (!this.released(m)) return slot;
    }
    return null;
  }

  /** The machines that are down. */
  down() {
    return sorted(Array.from(this.state.phase).filter(([, p]) => p === DOWN).map(([m]) => m));
  }

  /** Minutes a machine's slot is expected to take: the longest of agreed, patch_minutes, guard and estimate. */
  expected_minutes(machine) {
    const s = this.state;
    const agreed = get(mget(s.claims, machine), 'minutes') || 0;
    const base = Math.max(agreed, this.cfg.machine(machine).patch_minutes, this.cfg.rules.job_guard_minutes);
    return Math.min(Math.max(base, mget(s.estimates, machine, 0)), MAX_HOLD_MINUTES);
  }

  /** Which input sets expected_minutes: estimate, agreed (an agent's number), patch_minutes or guard. */
  minutes_source(machine) {
    const s = this.state;
    const agreed = get(mget(s.claims, machine), 'minutes') || 0;
    const patch = this.cfg.machine(machine).patch_minutes;
    const guard = this.cfg.rules.job_guard_minutes;
    if (mget(s.estimates, machine, 0) > Math.max(agreed, patch, guard)) return 'estimate';
    if (agreed > Math.max(patch, guard)) return 'agreed';
    return patch >= guard ? 'patch_minutes' : 'guard';
  }

  /** For the projection only: the owner's estimate; options mode: the machine's own minutes without the job guard. */
  projected_minutes(machine) {
    const est = mget(this.state.estimates, machine);
    if (est) return est;
    if (this.cfg.rules.placement_data) {
      const agreed = get(mget(this.state.claims, machine), 'minutes') || 0;
      const mins = this.cfg.machine(machine).patch_minutes || agreed || this.cfg.rules.job_guard_minutes;
      return Math.min(mins, MAX_HOLD_MINUTES);
    }
    return this.expected_minutes(machine);
  }

  /** When each slot is likely to run, from the state alone: a Map machine -> [start, end]. */
  projection() {
    return new Map(Array.from(this.projection_detail(), ([m, p]) => [m, [p.start, p.end]]));
  }

  /** The projection with how each slot got its times: a Map machine -> {opens, start, end, hold}. */
  projection_detail() {
    const s = this.state;
    const base = s.approved_ts !== null ? s.approved_ts : mget(s.version_ts, s.version, s.last_ts);
    const out = new Map();
    let prev_end = base;
    for (const [, m] of sorted(s.leases)) {
      const mins = this.projected_minutes(m);
      const phase = s.phase.get(m);
      if (phase === SKIPPED) {
        out.set(m, { opens: null, start: null, end: null, hold: null });
        continue;
      }
      let hold = null;
      let opens, start, end;
      if (phase !== PENDING && s.down_ts.has(m)) {
        start = opens = s.down_ts.get(m);
        if (phase === DONE && s.done_ts.has(m)) {
          end = s.done_ts.get(m);
        } else if (this.cfg.rules.placement_data && !mget(s.rollbacks, m)) {
          const [opened, held] = this._projected_opening(m, prev_end, base);
          end = Math.max((held !== null ? held[2] : opened) + mins * 60, start + 60);
        } else {
          end = start + mins * 60;
        }
      } else {
        [opens, hold] = this._projected_opening(m, prev_end, base);
        start = hold !== null ? hold[2] : opens;
        end = start + mins * 60;
      }
      out.set(m, { opens, start, end, hold });
      prev_end = Math.max(prev_end, end);
    }
    return out;
  }

  /** Where the projection opens `m`'s slot, and the job hold there or null: [opens, hold]. */
  _projected_opening(m, prev_end, base) {
    const s = this.state;
    let opens = prev_end;
    const agreed = get(mget(s.claims, m), 'start');
    if (agreed) opens = Math.max(opens, resolve_start(agreed, base));
    else if (s.pinned_starts.has(m)) opens = Math.max(opens, s.pinned_starts.get(m));
    return [opens, job_hold(this.cfg, m, this.expected_minutes(m), opens)];
  }

  /** Options mode: each job window `machine` must stay up for, next after `around`, and when a slot waits for it. */
  job_guards(machine, around) {
    const out = [];
    const dur = Math.min(Math.max(1, this.expected_minutes(machine)), MAX_HOLD_MINUTES) * 60 + JOB_MARGIN_S;
    for (const job of this.cfg.jobs) {
      if (!job.machines.includes(machine)) continue;
      const [w0, w1] = min_by(job_windows(job, around).filter((w) => w[1] + JOB_MARGIN_S > around), (w) => w[0]);
      out.push({ job: job.name, window: `${_hhmm(w0)}-${_hhmm(w1)} UTC`,
        held_if_opens_after: `${_hhmm(w0 - dur)} UTC`, waits_until: `${_hhmm(w1 + JOB_MARGIN_S)} UTC` });
    }
    return out;
  }

  /** The schedule's rows, by slot. */
  schedule() {
    const out = [];
    const detail = this.projection_detail();
    const options = this.cfg.rules.placement_data;
    for (const [slot, m] of sorted(this.state.leases)) {
      const c = this.state.claims.get(m);
      const d = mget(detail, m, {});
      const p0 = get(d, 'start'), p1 = get(d, 'end');
      const pin = mget(this.state.pinned_starts, m);
      const row = { slot, machine: m, start: get(c, 'start'), minutes: get(c, 'minutes'),
        projected_start: p0 !== null ? _hhmm(p0) : null,
        projected_end: p1 !== null ? _hhmm(p1) : null,
        pinned_start: pin !== null ? _hhmm(pin) : null };
      if (options) {
        // The minutes the projection used, and whether a job window holds the slot where it is projected to open.
        const hold = get(d, 'hold');
        row.projected_minutes = this.projected_minutes(m);
        row.job_hold = hold !== null ? { job: hold[0], opens: _hhmm(d.opens), until: _hhmm(hold[2]) } : null;
      }
      out.push(row);
    }
    return out;
  }

  /** What the person should know about the current schedule before approving it. */
  warnings() {
    const s = this.state;
    const out = [];
    const base = mget(s.version_ts, s.version, s.last_ts);
    const proj = this.projection();
    let prev = null; // [slot, machine]
    for (const [slot, m] of sorted(s.leases)) {
      const c = s.claims.get(m);
      const [p0] = mget(proj, m, SPAN0);
      const patch = this.cfg.machine(m).patch_minutes;
      if (get(c, 'minutes') === null && !patch) {
        out.push(`slot ${slot} (${m}) gives no minutes; ${this.expected_minutes(m)} assumed`);
      } else if (!patch) {
        out.push(`slot ${slot} (${m}): ${c.minutes} minutes is the agent's guess (no patch_minutes); `
          + `${this.expected_minutes(m)} assumed for job windows`);
      }
      if (get(c, 'start') && prev !== null) {
        const agreed = resolve_start(c.start, base);
        const prev_end = mget(proj, prev[1], SPAN0)[1];
        if (prev_end !== null && prev_end - agreed > 300) {
          out.push(`slot ${slot} (${m}) agreed ${c.start} UTC, but slot ${prev[0]} runs until about ${_hhmm(prev_end)}`);
        }
      }
      if (p0 !== null && s.phase.get(m) === PENDING) {
        let before = (prev !== null ? mget(proj, prev[1], SPAN0)[1] : null) || base;
        if (get(c, 'start')) before = Math.max(before, resolve_start(c.start, base));
        const hold = job_hold(this.cfg, m, this.expected_minutes(m), before);
        if (hold !== null) {
          out.push(`slot ${slot} (${m}) waits for ${hold[0]} until ${_hhmm(hold[2])} UTC`);
        } else if (this.cfg.jobs.length && !slot_fits(this.cfg, m, this.expected_minutes(m), before)) {
          out.push(`slot ${slot} (${m}): no ${this.expected_minutes(m)}-minute slot fits between its job `
            + 'windows, so a job will be missed');
        }
        const near = this.near_job(m, mget(proj, m, SPAN0));
        if (near !== null) {
          out.push(`slot ${slot} (${m}) is projected to end ${_hhmm(near[2])} UTC, ${near[3]} min before `
            + `${near[0]} at ${_hhmm(near[1])} UTC (with ${floordiv(JOB_MARGIN_S, 60)} min to spare): an overrun `
            + `of ${near[3]} min would reach it`);
        }
      }
      prev = [slot, m];
    }
    out.push(...this._survey_warnings());
    return out;
  }

  /** What the machines' code-filled survey facts say the person must fix or know. */
  _survey_warnings() {
    const s = this.state;
    const leased = sorted(s.leases).map(([, m]) => m);
    const order = [...leased, ...this.names.filter((m) => !leased.includes(m))];
    const out = [];
    for (const m of order) {
      const f = mget(s.survey_facts, m) || {};
      if (truthy(get(f, 'priv_error'))) {
        out.push(`${m}: relay-priv did not answer at its survey (${_short(f.priv_error)}); its apply will `
          + 'fail until the person fixes it');
      }
      const priv = is_dict(get(f, 'priv')) ? f.priv : {};
      if (get(priv, 'installed') === false) {
        out.push(`${m}: relay-priv is not installed (a dry run does not need it; the real day does)`);
      } else if (get(priv, 'matches_checkout') === false) {
        const sha = get(priv, 'sha256');
        out.push(`${m}: the installed relay-priv${is_str(sha) ? ` (sha256 ${head(sha, 8)})` : ''} `
          + 'differs from the one relay expects (RELAY_PRIV_SHA256): a --for-real start would be '
          + 'refused');
      }
      const unknown = get(f, 'guests_unknown');
      if (Array.isArray(unknown) && unknown.length) {
        out.push(`${m}: could not tell whether containers or VMs run (${_short(str(unknown[0]))})`);
      }
    }
    return out;
  }

  /** Every job window the projected slot [start, end] overlaps, and whether the job needs the machine. */
  job_overlaps(machine, span) {
    const [p0, p1] = span;
    const out = [];
    if (p0 === null || p1 === null) return out;
    for (const job of this.cfg.jobs) {
      for (const [w0, w1] of job_windows(job, p0)) { // a slot is at most MAX_HOLD_MINUTES: three days cover it
        const lo = Math.max(p0, w0), hi = Math.min(p1, w1);
        if (hi > lo) {
          out.push({ job: job.name, window: `${_hhmm(w0)}-${_hhmm(w1)}`,
            overlap_minutes: int(-floordiv(-(hi - lo), 60)), needs_machine: job.machines.includes(machine) });
        }
      }
    }
    return out;
  }

  /** Whether the machine's slot will restart it, from its survey facts and config. null: unknown. */
  reboot_expected(machine) {
    const f = mget(this.state.survey_facts, machine) || {};
    if (get(f, 'reboot_required') === true) return true; // a reboot is already pending
    let n = get(f, 'updates');
    if (_system_pending(f) !== null) n = _system_pending(f); // macOS: only the system updates restart it
    if (!is_int(n)) return null;
    if (n === 0) return false;
    if (['apt', 'dnf'].includes(get(f, 'manager')) || get(f, 'restart_expected') === true
        || this.cfg.machine(machine).restart_with_apply) return true;
    return get(f, 'manager') === 'macos' ? false : null;
  }

  /** The approve_request's per-slot lines and data, all computed by the channel from logged messages: [lines, data]. */
  approval_brief() {
    const s = this.state;
    const proj = this.projection();
    const lines = [];
    const rows = new Map(); // machine -> its row
    const reboot_words = (r) => (r === true ? 'reboot expected' : r === false ? 'no reboot expected' : 'reboot unknown');
    let prev = null;
    for (const [slot, m] of sorted(s.leases)) {
      const c = s.claims.get(m);
      const [p0, p1] = mget(proj, m, SPAN0);
      const f = mget(s.survey_facts, m) || {};
      const after = prev ? `after ${prev} passes its check` : '';
      let opens;
      if (get(c, 'start')) {
        opens = `at ${c.start} UTC (agreed)` + (after ? `, ${after}` : '');
      } else if (this.cfg.rules.pin_starts.includes(m)) {
        opens = (after ? after + ', not before' : 'at approval, not before') + ' its projected start at approval (pinned)';
      } else {
        opens = prev ? `as soon as ${prev} passes its check: it may start before its projected time`
          : 'as soon as the schedule is approved';
      }
      const updates = is_int(get(f, 'updates')) ? f.updates : null;
      const system = _system_pending(f);
      const brew = system !== null && updates !== null && updates >= system ? updates - system : null;
      const guests = Array.isArray(get(f, 'guests')) ? [...f.guests] : null;
      const reboot = this.reboot_expected(m);
      const allowed = s.allow_reboot.includes(m);
      const row = {
        slot, production: this.cfg.machine(m).production,
        projected: p0 !== null && p1 !== null ? `${_hhmm(p0)}-${_hhmm(p1)}` : null,
        expected_minutes: this.expected_minutes(m), minutes_from: this.minutes_source(m), opens,
        source: truthy(f) ? 'survey' : 'unknown', updates, system_pending: system, brew,
        reboot_expected: reboot,
        guests, guests_unknown: [...(get(f, 'guests_unknown') || [])],
        priv_error: get(f, 'priv_error') || null, allow_reboot: allowed,
        reboot_blocked_by_guests: guests_block_reboot(f, allowed),
        job_overlaps: this.job_overlaps(m, [p0, p1]),
      };
      if (truthy(get(f, 'list_error'))) { // the count above is then not the machine's truth
        row.list_error = _short(str(f.list_error), 80);
      }
      rows.set(m, row);
      let length = `${row.expected_minutes} min (${_MINUTES_FROM[row.minutes_from]})`;
      if (this.cfg.rules.placement_data) {
        // Options mode projects with the machine's own minutes; the job guard still decides job holds.
        row.projected_minutes = this.projected_minutes(m);
        length = `${row.projected_minutes} min projected, ${row.expected_minutes} min for job windows `
          + `(${_MINUTES_FROM[row.minutes_from]})`;
      }
      let text = `Slot ${slot} ${m}${row.production ? ' (production)' : ''}: `
        + `${row.projected ? row.projected + ' UTC' : 'no projection'}, ${length}; opens ${opens}.`;
      if (!truthy(f)) {
        text += ' No survey: updates, reboot and guests unknown.';
      } else {
        const counted = system !== null // macOS: the person installs the system updates; brew is not that step
          ? ` ${system} system updates + ${brew !== null ? brew : 'unknown'} brew, `
          : ` ${updates !== null ? updates : 'Unknown'} updates, `;
        text += counted + reboot_words(reboot);
        if (truthy(get(f, 'list_error'))) text += ` (its list failed: ${_short(str(f.list_error), 80)})`;
        if (truthy(guests)) {
          text += `; guests: ${_guest_names(guests)}` + (allowed ? '; reboot allowed by the person' : '');
          if (!allowed && GUEST_MANAGERS.includes(get(f, 'manager'))) {
            if (!row.reboot_blocked_by_guests) {
              text += ' (nothing to apply and no reboot pending: they do not block it)';
            } else if ((updates === null || truthy(get(f, 'list_error'))) && get(f, 'reboot_required') !== true) {
              text += ' (update count unknown: they block it until the person allows the reboot)';
            }
          }
        }
        text += '.';
      }
      for (const o of row.job_overlaps) {
        text += ` Overlaps ${o.job} ${o.window} UTC by ${o.overlap_minutes} min`
          + `${o.needs_machine ? '' : ` (the job does not need ${m})`}.`;
      }
      lines.push(text);
      prev = m;
    }
    for (const c of this.cfg.conditions) lines.push(`Before ${c.before} starts you will be asked to confirm: ${_short(strip(c.text), 300)}`);
    const prod = Array.from(rows).filter(([, r]) => r.production).map(([m]) => m);
    if (prod.length) {
      lines.push('Production: ' + prod.map((m) => {
        const r = rows.get(m);
        return `${m} slot ${r.slot} ${r.projected || '?'} UTC, ` + reboot_words(r.reboot_expected);
      }).join('; ') + '.');
    }
    const blocked = Array.from(rows).filter(([, r]) => r.reboot_blocked_by_guests).map(([m]) => m);
    if (blocked.length) {
      // T1: only the allowance lifts the block (K1); a dry run is never told to create relay-priv's file.
      const parts = blocked.map((m) => guests_text({ machine: m, guests: rows.get(m).guests, version: s.version,
        dry: get(mget(s.survey_facts, m), 'dry_run') === true }));
      if (blocked.length > 1) parts.push(one_approval_text(s.version, blocked));
      lines.push(parts.join(' '));
    }
    const out = { machines: obj(rows), production: prod, reboot_blocked: blocked };
    const plans = sorted(s.leases).filter(([, m]) => truthy(get(s.claims.get(m), 'placement')))
      .map(([, m]) => [m, s.claims.get(m).placement]);
    if (plans.length) { // only when a propose carried one, so a brief without plans is as it was
      lines.push('Placement plans from the proposals (not binding; each host decides with move_service): '
        + plans.map(([m, p]) => `${m}: ` + sorted(Object.entries(p)).map(([svc, to]) => `${svc} ${to}`).join(', '))
          .join('; ') + '.');
      out.placement = obj(plans);
    }
    return [lines, out];
  }

  /** A job window `machine` must stay up for that its projected slot ends close to:
   *  [job, window start, projected end, minutes of slack], or null. */
  near_job(machine, span) {
    const [p0, p1] = span;
    if (p0 === null || p1 === null) return null;
    const mins = this.expected_minutes(machine);
    for (const job of this.cfg.jobs) {
      if (!job.machines.includes(machine)) continue;
      for (const [w0] of job_windows(job, p1)) {
        const slack = w0 - (p1 + JOB_MARGIN_S);
        if (0 <= slack && slack < mins * 60) return [job.name, w0, p1, int(floordiv(slack, 60))];
      }
    }
    return null;
  }

  /** Machines the person skipped while they were down and their checker could not reach. */
  lost() {
    return sorted(Array.from(this.state.skipped_down).filter(([, k]) => k === 'lost').map(([m]) => m));
  }

  /** Skipped machines that keep this machine from going down. */
  blocked_by(machine) {
    const s = this.state;
    return sorted(new Set([
      ...this.cfg.machine(machine).depends_on.filter((o) => mget(s.skipped_down, o) === 'lost'),
      ...this.cfg.related(machine).filter((o) => mget(s.skipped_down, o) === 'down')]));
  }

  /** The escalated thread the agent is a party of, or null. */
  escalated_for(agent) {
    for (const t of this.state.threads.values()) {
      if (t.escalated && t.parties.has(agent)) return t;
    }
    return null;
  }

  /** The machine a message is about. */
  _machine_of(msg) {
    if (msg.type === 'check_result') return get(msg.data, 'machine');
    return truthy(get(msg.data, 'machine')) ? msg.data.machine : msg.from;
  }

  /** The ids of the open check requests for a machine. */
  open_requests(target) {
    return sorted(Array.from(this.state.check_requests).filter(([, r]) => r.open && r.machine === target).map(([rid]) => rid));
  }

  /** The check_request a check_result answers, and why there is none ("none", "other" or "closed"): [id, why]. */
  request_for(msg) {
    const s = this.state;
    const target = get(msg.data, 'machine');
    const re_id = get(msg, 're');
    if (re_id !== null && s.check_requests.has(re_id) && s.check_requests.get(re_id).machine === target) {
      const req = s.check_requests.get(re_id);
      if (req.checker !== msg.from) return [null, 'other'];
      return req.open ? [re_id, null] : [null, 'closed'];
    }
    const mine = this.open_requests(target).filter((rid) => s.check_requests.get(rid).checker === msg.from);
    if (mine.length) return [mine[mine.length - 1], null];
    return [null, 'none'];
  }

  /** Who should check `target` next: its configured checker, or a substitute when that one cannot. null: nobody. */
  checker_now(target, first_try = true, avoid = null) {
    const s = this.state;
    const first = this.cfg.machine(target).checked_by;
    const able = (m) => m !== target && m !== avoid && s.phase.get(m) !== DOWN && !s.overdue.has(m)
      && !(s.phase.get(m) === SKIPPED && mget(s.skipped_down, m));
    if (able(first) || (first_try && s.phase.get(first) === DOWN && !s.overdue.has(first))) return first;
    for (const m of this.names) if (able(m)) return m;
    return null;
  }

  /** The agreed start ("HH:MM" UTC) of a machine's slot as a time, or its pinned start, or null. */
  start_at(machine) {
    const s = this.state;
    const c = mget(s.claims, machine);
    if (s.approved_ts === null) return null;
    if (!get(c, 'start')) return mget(s.pinned_starts, machine);
    return resolve_start(c.start, s.approved_ts);
  }

  /** For an objection or evidence with no re: the message it is about (by data.machine, else data.version). */
  resolve_re(msg) {
    if (!['object', 'evidence'].includes(msg.type) || msg.re !== null) return msg.re;
    const s = this.state;
    const data = msg.data;
    const m = get(data, 'machine');
    if (is_str(m) && s.claims.has(m)) return s.claims.get(m).id;
    const v = get(data, 'version');
    if (is_int(v) && s.version_msg.has(v)) return s.version_msg.get(v);
    return null;
  }

  // ------------------------------------------------------------------- check

  /** A Refusal if `msg` (normalized, not yet logged) breaks a rule, else null. `now`: when it arrives; without it
   *  rules about times are not checked. Throws InvalidMessage for an unknown `re`, machine or service. */
  check(msg, now = null) {
    this._now = now;
    const s = this.state;
    const sender = msg.from;
    const mtype = msg.type;
    const data = msg.data;
    const re_id = msg.re;
    if (re_id !== null && !this.knows(re_id)) throw new InvalidMessage(`re names no message of this run: ${re_id}`);
    if (mtype === 'check_result' && !this.names.includes(get(data, 'machine'))) {
      throw new InvalidMessage('data.machine is not a machine of this run');
    }
    if (['going_down', 'back', 'rollback'].includes(mtype) && ![null, ...this.names].includes(get(data, 'machine'))) {
      throw new InvalidMessage('data.machine is not a machine of this run');
    }
    if (SERVICE_TYPES.includes(mtype) || (['check_result', 'check_request'].includes(mtype) && get(data, 'service') !== null)) {
      if (!truthy(s.svc)) return new Refusal('sender', 'this run has no services to move');
      if (!s.svc.has(get(data, 'service'))) {
        throw new InvalidMessage(`data.service is not a service of this run (${sorted(s.svc.keys()).join(', ')})`);
      }
      if (mtype === 'move_service' && !this.names.includes(get(data, 'to'))) {
        throw new InvalidMessage('data.to is the machine that takes the service; it must be a machine of this run');
      }
    }

    const is_agent = this.names.includes(sender);
    if (is_agent && !AGENT_TYPES.includes(mtype)) return new Refusal('sender', `agents cannot send ${mtype}`);
    if (sender === PERSON && !PERSON_TYPES.includes(mtype)) {
      return new Refusal('sender', `the person sends only ${PERSON_TYPES.join(', ')}`);
    }
    if (!is_agent && sender !== PERSON) return new Refusal('sender', `${sender} cannot post`);

    if (is_agent) {
      if (s.stopped) return new Refusal('stopped', 'the run was stopped', re_id);
      if (mtype === 'help') return this._check_agent_help(msg);
      if (!LIFECYCLE.includes(mtype)) {
        if (s.sent.get(sender) >= this.budget_of(sender)) {
          return new Refusal('budget', `you have used your budget of ${this.budget_of(sender)} messages`, re_id);
        }
        if (re_id !== null) {
          const t = mget(s.threads, this.root_of(re_id));
          if (t !== null && t.escalated) {
            return new Refusal('round_limit',
              `this thread went past ${this.cfg.rules.max_rounds} rounds and waits for the person's answer`, t.help_id);
          }
        }
        if (NEGOTIATION.includes(mtype)) {
          const t = this.escalated_for(sender);
          if (t !== null) {
            return new Refusal('round_limit',
              "your disagreement waits for the person's answer; do not reopen it elsewhere", t.help_id);
          }
        }
      }
    }

    const handler = this['_check_' + mtype]; // mtype is one of ALL_TYPES (normalize)
    return handler ? handler.call(this, msg) : null;
  }

  /** An agent's own help: to the person, one at a time; a planned down has its own rules. */
  _check_agent_help(msg) {
    if (!msg.to.includes(PERSON)) return new Refusal('cite', 'a help message must be addressed to person');
    if (this.is_planned_down(msg)) return this._check_planned_down(msg);
    const open = pair('agent', msg.from);
    if (this.state.open_helps.has(open)) {
      return new Refusal('help_open', 'your earlier help message is still waiting for the person', this.state.open_helps.get(open));
    }
    return null;
  }

  /** An objection names what it objects to and cites a rule or data. */
  _check_object(msg) {
    if (msg.re === null) {
      return new Refusal('cite', 'an objection must reply (re) to the message it objects to, or name the machine '
        + '(data.machine) or schedule version (data.version) it objects to');
    }
    const rule = get(msg.data, 'rule');
    if (!(is_str(rule) && split_ws(rule).length) && !has_evidence(msg.data)) {
      return new Refusal('cite', 'an objection must cite a rule (data.rule) or data (data.evidence)', msg.re);
    }
    return null;
  }

  /** Evidence names the claim it supports and cites a rule or data. */
  _check_evidence(msg) {
    if (msg.re === null) {
      return new Refusal('cite', 'evidence must reply (re) to the claim it supports, or name data.machine or data.version');
    }
    const rule = get(msg.data, 'rule');
    if (!(is_str(rule) && split_ws(rule).length) && !has_evidence(msg.data)) {
      return new Refusal('cite', 'evidence must cite a rule (data.rule) or data (data.evidence)', msg.re);
    }
    return null;
  }

  /** The person's answer goes to an open help that still applies, with a decision where one is needed. */
  _check_answer(msg) {
    const s = this.state;
    if (msg.re === null || mget(s.types, msg.re) !== 'help') {
      return new Refusal('cite', 'an answer must reply (re) to a help message', msg.re);
    }
    if (!Array.from(s.open_helps.values()).includes(msg.re)) {
      if (s.moot_helps.has(msg.re)) {
        return new Refusal('cite', `help ${msg.re} no longer applies: ${s.moot_helps.get(msg.re)}`, msg.re);
      }
      return new Refusal('cite', `help ${msg.re} is already answered`, msg.re);
    }
    const info = mget(s.helps, msg.re) || {};
    const reason = get(info, 'reason');
    if (get(msg.data, 'allow_reboot') === true && reason !== 'agent') {
      return new Refusal('cite', "data.allow_reboot answers a help from a machine's agent: it allows that machine's "
        + 'reboot while containers or VMs run', msg.re);
    }
    const allowed = help_decisions(reason);
    if (DECISION_HELPS.includes(reason) && !allowed.includes(get(msg.data, 'decision'))) {
      return new Refusal('cite', 'this help needs a decision: data.decision ' + allowed.map((d) => `"${d}"`).join(' or '), msg.re);
    }
    if (DECISION_HELPS.includes(reason) && !this._help_current(info)) {
      const m = get(info, 'machine');
      return new Refusal('cite', `help ${msg.re} no longer applies: ${str(m)} is ${str(mget(s.phase, m))} now`, msg.re);
    }
    return null;
  }

  /** Slots the person fixed in the config (`last_slots`): a Map machine -> slot, the last slots in order. */
  fixed_slots() {
    const fixed = this.cfg.rules.last_slots;
    const first = this.cfg.slotted.length - fixed.length + 1;
    return new Map(fixed.map((m, i) => [m, first + i]));
  }

  /** Options mode, while the channel takes no propose: [machines whose note is missing, when proposals open at the
   *  latest or null]; [[], time] in the grace after the last note; null once proposals are open and in guided mode. */
  notes_window(now = null) {
    const s = this.state;
    if (!this.cfg.rules.placement_data) return null;
    if (s.last_id === 0) return [sorted(this.names), null];
    const e = s.notes_key !== null ? mget(s.expectations, `${s.notes_key[0]}:${s.notes_key[1]}`) : null;
    if (e !== null && !e.closed) return [sorted(e.waiting), e.deadline];
    if (s.notes_open_at !== null && (now === null ? s.last_ts : now) < s.notes_open_at) return [[], s.notes_open_at];
    return null;
  }

  /** A claim of a slot: not once approved, not before the notes, not a fixed or held slot, a move only on purpose. */
  _check_propose(msg) {
    const s = this.state;
    if (s.approved !== null) {
      return new Refusal('locked', `schedule version ${s.approved} is approved; it no longer changes`, msg.re);
    }
    const notes = this.notes_window(this._now);
    if (notes !== null) {
      // A propose that is the run's first message opens the window with its refusal (logged now).
      const until = notes[1] !== null ? notes[1] : (this._now || 0.0) + this.cfg.rules.notes_within_s;
      let why;
      if (notes[0].length) {
        why = 'in this run slots are claimed only after every machine has posted a note (its facts, or that '
          + `it has nothing to share); no note yet from ${notes[0].join(', ')}; proposals open at `
          + `${_hhmmss(until)} UTC at the latest`;
      } else {
        why = 'in this run slots are claimed only after every machine has posted a note and every agent '
          + 'could read the last one; every machine has posted its note; proposals open at '
          + `${_hhmmss(until)} UTC`;
      }
      return new Refusal('notes_first', why + '; send the propose again once claims_wait_for_notes is null', msg.re);
    }
    const slot = msg.data.slot;
    const me = msg.from;
    if (!this.cfg.slotted.includes(me)) {
      return new Refusal('owner_only', `${me} is a helper: it is not patched in this run and takes no slot`, msg.re);
    }
    if (slot > this.cfg.slotted.length) return new Refusal('cite', `this run has slots 1 to ${this.cfg.slotted.length}`, msg.re);
    const fixed = this.fixed_slots();
    if (truthy(fixed)) {
      if (fixed.has(me) && slot !== fixed.get(me)) {
        return new Refusal('fixed_slot', `the person fixed ${me}'s slot: slot ${fixed.get(me)}`, msg.re);
      }
      const owner = Array.from(fixed).find(([, x]) => x === slot);
      if (!fixed.has(me) && owner !== undefined) {
        return new Refusal('fixed_slot', `the person fixed slot ${slot} for ${owner[0]}`, msg.re);
      }
    }
    const start = this.cfg.machine(me).start;
    if (start && get(msg.data, 'start') !== start) {
      return new Refusal('fixed_start', `the agreed plan starts ${me} at ${start} UTC: propose with data.start "${start}"`, msg.re);
    }
    const holder = mget(s.leases, slot);
    if (holder !== null && holder !== me) {
      const claim_id = s.claims.get(holder).id;
      const t = mget(s.threads, this.root_of(claim_id));
      if (t !== null && t.escalated) {
        return new Refusal('round_limit', `the clash over slot ${slot} waits for the person's answer`, t.help_id);
      }
      return new Refusal('lease', `slot ${slot} is held by ${holder}`, claim_id);
    }
    const old = mget(s.claims, me);
    if (old !== null && old.slot !== slot && mget(s.leases, old.slot) === me && get(msg.data, 'move') !== true) {
      return new Refusal('slot_move',
        `you hold slot ${old.slot}; to move to slot ${slot}, send the same propose with data.move true `
        + '(a note changes nothing, if you only meant to say something)', msg.re);
    }
    return null;
  }

  /** An agree names the current version. */
  _check_agree(msg) {
    const v = msg.data.version;
    if (v !== this.state.version) {
      return new Refusal('stale_version', `the schedule is at version ${this.state.version}, not ${v}`, msg.re);
    }
    return null;
  }

  /** The person approves once, the version the channel asked about, while it is current. */
  _check_approved(msg) {
    const s = this.state;
    const v = msg.data.version;
    if (s.approved !== null) return new Refusal('locked', `version ${s.approved} is already approved`, msg.re);
    if (s.approve_requested === null || v !== s.approve_requested || v !== s.version) {
      return new Refusal('stale_version',
        `approval was requested for version ${str(s.approve_requested)}; the schedule is at ${s.version}`, msg.re);
    }
    return null;
  }

  /** A machine's lifecycle messages come from its own agent. */
  _owner(msg) {
    const target = get(msg.data, 'machine');
    if (target !== null && target !== msg.from) {
      return new Refusal('owner_only', `only ${target}'s own agent may send ${msg.type} for it`, msg.re);
    }
    return null;
  }

  /** No related machine is down, or was skipped while down in a way that keeps this one up. */
  _one_down(machine, re_id) {
    if (!this.cfg.rules.one_machine_down) return null;
    const s = this.state;
    // A machine skipped while down but not known to be lost may still be installing: it counts as down, both ways.
    const clash = this.cfg.related(machine).filter((o) => s.phase.get(o) === DOWN);
    if (clash.length) {
      return new Refusal('one_machine_down',
        `${sorted(new Set(clash)).join(', ')} is down and depends on or is needed by ${machine}`, re_id);
    }
    const held = this.cfg.related(machine).filter((o) => mget(s.skipped_down, o) === 'down');
    if (held.length) {
      return new Refusal('needs_lost', `${held.join(', ')} was skipped while down and may still be installing or `
        + `rebooting; ${machine} depends on it or is needed by it, so it may not go down `
        + `until it comes back. The person decides about ${machine}'s slot`, re_id);
    }
    // A lost machine keeps the machines that need it from going down; those it needs can do nothing more to it.
    const lost = this.blocked_by(machine);
    if (lost.length) {
      return new Refusal('needs_lost', `${lost.join(', ')} was skipped while down and is lost for today; ${machine} `
        + `needs it, so it may not go down. The person decides about ${machine}'s slot`, re_id);
    }
    return null;
  }

  /** going_down: approved, pending, the slot is open, its start has come, no job window, no services, one down. */
  _check_going_down(msg) {
    const r = this._owner(msg);
    if (r) return r;
    const s = this.state;
    const m = msg.from;
    if (s.approved === null) return new Refusal('not_approved', 'the schedule is not approved yet', msg.re);
    if (!s.claims.has(m)) return new Refusal('not_approved', 'you hold no slot in the approved schedule', msg.re);
    if (s.phase.get(m) !== PENDING) return new Refusal('bad_phase', `${m} is ${s.phase.get(m)}, not pending`, msg.re);
    const my_slot = s.claims.get(m).slot;
    const waiting = sorted(s.leases).filter(([slot, o]) => slot < my_slot && !this.released(o)).map(([, o]) => o);
    if (waiting.length) {
      return new Refusal('checker_first',
        `slot ${my_slot} opens after ${waiting.join(', ')} pass${waiting.length === 1 ? 'es' : ''} its check`, msg.re);
    }
    const unmet = this.unconfirmed(m);
    if (unmet.length) {
      return new Refusal('condition', `the person has not confirmed what must be true before ${m} starts: `
        + unmet.map(([i]) => _short(this.cfg.conditions[i].text, 120)).join('; '), unmet[0][1]);
    }
    const start = this.start_at(m);
    const now = this._now;
    if (start !== null && now !== null && now < start - START_GRACE_S) {
      const agreed = get(s.claims.get(m), 'start');
      return new Refusal('too_early',
        (agreed ? `slot ${my_slot} starts at ${agreed} UTC as agreed`
          : `slot ${my_slot} was approved to start at ${_hhmm(start)} UTC (its projection, pinned for ${m})`)
        + `; it is ${_hhmm(now)} UTC`, msg.re);
    }
    if (now !== null) {
      const mins = this.expected_minutes(m);
      const hold = job_hold(this.cfg, m, mins, now);
      if (hold !== null) {
        const [name, w0, w1] = hold;
        const job = this.cfg.jobs.find((j) => j.name === name);
        return new Refusal('job_window',
          `${job.runs_on}'s ${name} runs ${_hhmm(w0)}-${_hhmm(w0 + job.minutes * 60)} UTC and needs ${job.machines.join(', ')} up; `
          + `a ${mins}-minute slot starting now (plus ${floordiv(JOB_MARGIN_S, 60)} min to spare on each side) would reach it. `
          + `Go down from ${_hhmm(w1)} UTC`, msg.re, { job: name, until: w1 });
      }
    }
    return this._check_services_down(m, msg.re) || this._one_down(m, msg.re);
  }

  /** The conditions before m's slot that the person has not confirmed yet: [index in the config, help id]. */
  unconfirmed(m) {
    const helps = this.state.open_helps;
    return this.cfg.conditions.map((c, i) => [i, c.before === m ? mget(helps, pair('condition', `${m}:condition-${i}`)) : null])
      .filter(([, h]) => h !== null);
  }

  /** back: the machine is down, or was skipped while down. */
  _check_back(msg) {
    const r = this._owner(msg);
    if (r) return r;
    const p = this.state.phase.get(msg.from);
    if (p === SKIPPED && mget(this.state.skipped_down, msg.from)) return null; // it is checked as usual
    if (p !== DOWN) return new Refusal('bad_phase', `${msg.from} is ${p}, not down`, msg.re);
    return null;
  }

  /** rollback: the machine changed something; from up it takes the machine down, so going_down's rules hold. */
  _check_rollback(msg) {
    const r = this._owner(msg);
    if (r) return r;
    const m = msg.from;
    const p = this.state.phase.get(m);
    if (p === PENDING || (p === SKIPPED && !this.state.down_ts.has(m))) {
      return new Refusal('bad_phase', `${m} is ${p}: it changed nothing to roll back`, msg.re);
    }
    if (p !== DOWN) return this._check_services_down(m, msg.re) || this._one_down(m, msg.re);
    return null;
  }

  /** A check result answers an open request to its sender, with evidence. */
  _check_check_result(msg) {
    const s = this.state;
    if (get(msg.data, 'service') !== null) return this._check_service_result(msg);
    const target = msg.data.machine;
    const [rid, why] = this.request_for(msg);
    if (rid === null) {
      if (why === 'closed') {
        return new Refusal('stale_check', `check request ${msg.re} for ${target} is already closed`, msg.re);
      }
      if (why === 'other') {
        const other = s.check_requests.get(msg.re).checker;
        return new Refusal('not_checker', `check request ${msg.re} for ${target} was sent to ${other}, not to you`, msg.re);
      }
      const asked = this.open_requests(target).map((r) => s.check_requests.get(r).checker);
      if (asked.length) {
        return new Refusal('not_checker', `${target}'s check was asked of ${sorted(new Set(asked)).join(', ')}`, msg.re);
      }
      return new Refusal('no_check_pending', `no check of ${target} is asked for (${target} is ${s.phase.get(target)})`, msg.re);
    }
    if (s.check_requests.get(rid).kind !== 'overdue' && s.phase.get(target) !== AWAITING_CHECK) {
      return new Refusal('no_check_pending', `${target} is ${s.phase.get(target)}, not awaiting a check`, msg.re);
    }
    if (this.cfg.rules.checker_must_pass && !has_evidence(msg.data)) {
      return new Refusal('no_evidence', 'a check result must carry data.evidence', msg.re);
    }
    return null;
  }

  // ------------------------------------------------------------------- apply

  /** Update the state with a logged message (it has id and ts). */
  apply(msg) {
    const s = this.state;
    const mid = msg.id, mtype = msg.type, sender = msg.from, data = msg.data;
    if (mid <= s.last_id) throw new Error(`message ${mid} applied out of order`);
    if (s.last_id === 0) {
      s.first_ts = msg.ts;
      if (this.cfg.rules.placement_data) {
        // notes_first: no propose until every machine has posted a note, or until the deadline (a timeout).
        this._expect(msg, 'notes', new Set(this.names), ['note'], this.cfg.rules.notes_within_s, null);
        s.notes_key = [mid, 'notes'];
      }
    }
    s.last_id = mid;
    s.last_ts = Math.max(s.last_ts, msg.ts);
    s.types.set(mid, mtype);
    const root = msg.re !== null ? this.root_of(msg.re) : mid;
    s.roots.set(mid, root);

    // The budget counts every attempt: accepted messages and refused ones.
    if (this.names.includes(sender)) {
      s.sent.set(sender, s.sent.get(sender) + 1);
    } else if (mtype === 'refused') {
      for (const x of msg.to) {
        if (s.sent.has(x)) {
          s.sent.set(x, s.sent.get(x) + 1);
          s.last_refusal.set(pair(x, get(data, 'rule')), mid);
        }
      }
    }

    let t = mget(s.threads, root);
    if (t === null) {
      t = new Thread(root);
      s.threads.set(root, t);
    }
    if (this.names.includes(sender)) t.parties.add(sender);
    if (mtype === 'refused') for (const x of msg.to) if (this.names.includes(x)) t.parties.add(x);
    // A round is a repeat: an objection from an agent that already proposed or objected in this thread, or a
    // refusal of an agent already refused for the same rule in it. A first objection or slip is not a loop.
    let counts = false;
    if (mtype === 'object') {
      counts = t.negotiators.has(sender);
    } else if (mtype === 'refused' && !_NOT_A_ROUND.has(get(data, 'rule')) && msg.to.length && this.names.includes(msg.to[0])) {
      const agent = msg.to[0];
      if (get(data, 'rule') === 'stale_version') {
        const attempt = get(data, 'attempt') || {};
        const key = [agent, get(get(attempt, 'data') || {}, 'version')];
        counts = s.stale_seen.some((k) => equal(k, key));
        if (!counts) s.stale_seen.push(key);
      } else {
        const key = [root, agent, get(data, 'rule')];
        counts = s.refusal_seen.some((k) => equal(k, key));
        if (!counts) s.refusal_seen.push(key);
      }
    }
    if (['object', 'propose'].includes(mtype) && this.names.includes(sender)) t.negotiators.add(sender);
    if (counts && !t.escalated) t.rounds += 1;

    const notes = s.notes_key !== null ? mget(s.expectations, `${s.notes_key[0]}:${s.notes_key[1]}`) : null;
    const notes_open = notes !== null && !notes.closed;
    this._satisfy(msg);
    if (notes_open && notes.closed) {
      // notes_first: this note was the last one missing. Proposals open a grace after it.
      s.notes_open_at = msg.ts + this.cfg.rules.notes_grace_s;
    }

    if (mtype === 'propose') {
      const old = mget(s.claims, sender);
      if (old !== null && mget(s.leases, old.slot) === sender) s.leases.delete(old.slot);
      s.leases.set(data.slot, sender);
      const claim = { slot: data.slot, start: get(data, 'start'), minutes: get(data, 'minutes'), id: mid };
      s.claims.set(sender, claim);
      // A placement plan (not binding; options mode only, where its shape was checked): the brief shows it.
      if (has(data, 'placement') && this.cfg.rules.placement_data) claim.placement = { ...data.placement };
      s.version += 1;
      s.version_msg.set(s.version, mid);
      s.version_ts.set(s.version, msg.ts);
      // An approval request for an older version can no longer be answered.
      this._close((e) => e.types.includes('approved'));
    } else if (mtype === 'agree') {
      s.agreed.set(sender, data.version);
    } else if (mtype === 'survey' && this.names.includes(sender)) {
      const facts = {};
      for (const k of SURVEY_FACT_KEYS) if (has(data, k)) facts[k] = deepcopy(data[k]);
      s.survey_facts.set(sender, facts);
    } else if (mtype === 'approve_request') {
      s.approve_requested = data.version;
      if (Array.isArray(get(data, 'reboot_blocked'))) s.reboot_blocked = data.reboot_blocked.map(str);
    } else if (mtype === 'approved') {
      s.approved = data.version;
      s.approved_ts = msg.ts;
      for (const m of get(data, 'allow_reboot') || []) {
        if (this.names.includes(m) && !s.allow_reboot.includes(m)) s.allow_reboot.push(m);
      }
      const proj = this.projection();
      for (const m of this.cfg.rules.pin_starts) {
        if (s.claims.has(m) && !get(s.claims.get(m), 'start') && mget(proj, m, SPAN0)[0] !== null) {
          s.pinned_starts.set(m, proj.get(m)[0]);
        }
      }
      this._expect_open_slot(msg);
    } else if (mtype === 'going_down') {
      s.phase.set(sender, DOWN);
      s.down_reason.set(sender, 'going_down');
      s.down_ts.set(sender, msg.ts);
      s.down_id.set(sender, mid);
      s.overdue_checks.delete(sender);
      s.down_spans.get(sender).push([msg.ts, null]);
      this._close_helps(sender, ['slot'], `${sender} started its slot`);
      this._expect(msg, 'down', new Set([sender]), ['back', 'rollback'], this.cfg.back_within_s(sender), sender);
    } else if (mtype === 'back') {
      if (s.phase.get(sender) === SKIPPED && !s.after_skip.includes(sender)) s.after_skip.push(sender);
      s.phase.set(sender, AWAITING_CHECK);
      s.down_reason.set(sender, null);
      s.skipped_down.delete(sender);
      s.overdue_checks.delete(sender);
      const spans = s.down_spans.get(sender);
      if (spans.length && spans[spans.length - 1][1] === null) spans[spans.length - 1][1] = msg.ts;
      s.overdue.delete(sender);
      this._close_requests(sender, () => true);
      this._close_helps(sender, null, `${sender} came back`);
      this._close((e) => e.machine === sender && (e.types.includes('check_result') || ['down', 'rollback'].includes(e.key[1])));
    } else if (SERVICE_TYPES.includes(mtype)
        || (['check_request', 'check_result'].includes(mtype) && get(data, 'service') !== null)) {
      this._apply_service(msg);
    } else if (mtype === 'check_request') {
      const target = data.machine;
      const kind = get(data, 'kind', 'back');
      if (kind !== 'overdue') s.check_attempts.set(target, s.check_attempts.get(target) + 1);
      if (kind === 'recheck') this._close_requests(target, () => true);
      if (kind === 'overdue') {
        // The newest overdue check replaces older ones: a checker answers one, not each re-ask.
        this._close_requests(target, (r) => r.kind === 'overdue');
      }
      s.check_requests.set(mid, { machine: target, checker: msg.to.length ? msg.to[0] : '', kind, open: true });
    } else if (mtype === 'check_result') {
      const target = data.machine;
      const [rid] = this.request_for(msg);
      const req = rid !== null ? mget(s.check_requests, rid) : null;
      if (req !== null) {
        req.open = false;
        this._close((e) => e.key[0] === rid);
      }
      if (req !== null && req.kind === 'overdue') {
        // Information for the person: the machine has not come back, so there is nothing to judge yet.
        const seen = { id: mid, pass: truthy(get(data, 'pass')), reachable: get(get(data, 'evidence') || {}, 'reachable') };
        s.overdue_checks.set(target, seen);
        if (s.phase.get(target) === SKIPPED && mget(s.skipped_down, target) === 'down'
            && seen.reachable === false && mid > mget(s.down_id, target, 0)) {
          s.skipped_down.set(target, 'lost'); // skipped before its check came in; now known to be gone
          this._close_requests(target, () => true);
          // A slot help asked because this machine blocked the slot no longer applies: the slot may start, so it
          // gets a fresh deadline.
          let mooted = false;
          for (const [key, hid] of Array.from(s.open_helps)) {
            const info = mget(s.helps, hid) || {};
            if (get(info, 'kind') === 'slot' && truthy(get(info, 'blocked')) && !this._help_current(info)) {
              s.open_helps.delete(key);
              s.moot_helps.set(hid, `${target} is lost, so ${str(get(info, 'machine'))} may go down`);
              mooted = true;
            }
          }
          if (mooted) this._expect_open_slot(msg);
        }
      } else if (truthy(data.pass)) {
        s.phase.set(target, DONE);
        s.done_ts.set(target, msg.ts);
        this._close_helps(target, ['check'], `${target}'s check was posted`);
        this._expect_open_slot(msg);
      } else {
        s.phase.set(target, FAILED);
        s.failed_checks.set(target, s.failed_checks.get(target) + 1);
        this._close_helps(target, ['check'], `${target}'s check was posted`);
        this._expect(msg, 'failed', new Set([target]), ['rollback'], this.cfg.back_within_s(target), target);
      }
    } else if (mtype === 'rollback') {
      s.phase.set(sender, DOWN);
      s.down_reason.set(sender, 'rollback');
      s.rollbacks.set(sender, s.rollbacks.get(sender) + 1);
      s.down_ts.set(sender, msg.ts);
      s.down_id.set(sender, mid);
      s.overdue.delete(sender);
      s.overdue_checks.delete(sender);
      this._close_helps(sender, ['down', 'rollback', 'failed'], `${sender} is rolling back`);
      s.skipped_down.delete(sender); // rolling back from skipped: it is down again, in its own right
      const spans = s.down_spans.get(sender);
      if (!(spans.length && spans[spans.length - 1][1] === null)) spans.push([msg.ts, null]);
      // A check of the old change is moot; the next `back` asks for a new one.
      this._close_requests(sender, () => true);
      this._close((e) => e.machine === sender && e.types.includes('check_result'));
      this._close((e) => e.key[1] === 'slot');
      this._close((e) => e.machine === sender && ['down', 'rollback'].includes(e.key[1])); // one back deadline at a time
      this._expect(msg, 'rollback', new Set([sender]), ['back'], this.cfg.back_within_s(sender), sender);
    } else if (mtype === 'help') {
      const info = this._help_subject(msg, root);
      const hd = is_dict(get(msg, 'data')) ? msg.data : {};
      if (get(info, 'reason') === 'agent' && Array.isArray(get(hd, 'guests')) && hd.guests.length) {
        // The guests the agent's gate named (code-filled), so relay status names the same ones as the help.
        info.guests = hd.guests.slice(0, 20).map((g) => head(str(g), 60));
        info.guests_stopped = get(hd, 'guests_stopped') === true;
      }
      s.helps.set(mid, info);
      if (this.names.includes(sender) && s.phase.get(sender) === DOWN) {
        // A down machine that asks the person waits for them: its back deadline starts again from the Help.
        this._move_back_deadline(sender, msg.ts);
      }
      if (info.reason === 'job_missed') s.jobs_reported.push(info.subject);
      s.open_helps.set(pair(info.reason, info.subject), mid);
      if (['rounds', 'agent'].includes(info.reason)) {
        const ht = mget(s.threads, info.thread);
        if (ht !== null && ht.help_id === null) ht.help_id = mid;
      }
    } else if (mtype === 'answer') {
      const info = mget(s.helps, msg.re);
      if (info !== null && info.reason === 'agent' && get(data, 'allow_reboot') === true
          && !s.allow_reboot.includes(info.subject)) {
        // The person allows the reboot of the machine whose agent asked, with its containers or VMs running.
        s.allow_reboot.push(info.subject);
      }
      if (info !== null && mget(s.open_helps, pair(info.reason, info.subject)) === msg.re) {
        s.open_helps.delete(pair(info.reason, info.subject));
        if (info.reason === 'agent' && mget(s.phase, info.subject) === DOWN) this._move_back_deadline(info.subject, msg.ts);
        const ht = mget(s.threads, get(info, 'thread', -1));
        if (ht !== null && ht.help_id === msg.re) {
          ht.help_id = null;
          ht.rounds = 0;
        }
        if (info.reason === 'budget') {
          s.extra_budget.set(info.subject, s.extra_budget.get(info.subject) + this.cfg.rules.message_budget);
        }
        if (info.reason === 'failed_checks') s.failed_checks.set(info.subject, 0);
        if (DECISION_HELPS.includes(info.reason)) this._decide(msg, info);
      }
    } else if (mtype === 'timeout') {
      const e = mget(s.expectations, `${data.for}:${data.kind}`);
      if (e !== null) e.closed = true;
      const m = get(data, 'machine');
      let tkind = this._timeout_kind(data);
      if (SERVICE_TIMEOUTS.includes(data.kind)) tkind = data.kind;
      else if (s.service_checks.has(data.for)) tkind = 'service_check';
      const rec = { kind: tkind, machine: m, for: data.for };
      s.timeouts.set(mid, rec);
      if (s.phase.has(m) && ['down', 'rollback'].includes(data.kind) && s.phase.get(m) === DOWN) s.overdue.set(m, mid);
      if (rec.kind === 'slot' && s.phase.has(m) && s.phase.get(m) === PENDING) {
        const hold = job_hold(this.cfg, m, this.expected_minutes(m), msg.ts);
        if (hold === null && this.services_blocking_slot(m)) {
          // Waiting for services to move (or for the person's decision on them): not late either, a few times.
          rec.held = true;
          s.slot_holds.set(m, mget(s.slot_holds, m, 0) + 1);
          this._expect(msg, 'slot', new Set([m]), ['going_down'], this.cfg.rules.slot_within_s, m);
        } else if (hold === null) {
          // A slot Help from before that no longer applies would hide this one: it is moot, the timeout asks afresh.
          const key = pair('timeout', `${m}:slot`);
          const hid = mget(s.open_helps, key);
          if (hid !== null && !this._help_current(mget(s.helps, hid) || {})) {
            s.open_helps.delete(key);
            s.moot_helps.set(hid, `${m}'s slot changed`);
          }
        } else {
          // Held by a job window that began after the slot opened: not late, its deadline moves.
          rec.held = true;
          this._expect(msg, 'slot', new Set([m]), ['going_down'], int(hold[2] - msg.ts + this.cfg.rules.slot_within_s), m);
        }
      }
    } else if (mtype === 'refused') {
      const attempt = get(data, 'attempt') || {};
      const info = get(attempt, 'type') === 'answer' ? mget(s.helps, get(attempt, 're')) : null;
      if (info !== null && DECISION_HELPS.includes(get(info, 'reason')) && msg.to.includes(PERSON)
          && mget(s.open_helps, pair(info.reason, info.subject)) === get(attempt, 're')
          && !this._help_current(info)) {
        // The person answered a help whose machine has moved on: the help is closed as moot.
        s.open_helps.delete(pair(info.reason, info.subject));
        const m = get(info, 'machine');
        s.moot_helps.set(attempt.re, `${str(m)} is ${str(mget(s.phase, m))} now`);
      }
      if (get(data, 'rule') === 'job_window' && truthy(get(data, 'until')) && msg.to.length) {
        // The holder may not start before the job's window ends: its slot deadline starts from there.
        const holder = msg.to[0];
        if (s.claims.has(holder) && mget(s.phase, holder) === PENDING) {
          this._close((e) => e.key[1] === 'slot');
          const within = int(Math.max(0.0, data.until - msg.ts) + this.cfg.rules.slot_within_s);
          this._expect(msg, 'slot', new Set([holder]), ['going_down'], within, holder);
        }
      }
    } else if (mtype === 'note') {
      const mins = get(data, 'minutes');
      if (s.approved !== null && is_int(mins) && [PENDING, DOWN].includes(mget(s.phase, sender))) s.estimates.set(sender, mins);
    } else if (mtype === 'resumed' && sender === CHANNEL) {
      // The hub serves the run again after data.gap_s seconds: every open deadline moves later by exactly that.
      s.resumed.push(msg.ts);
      const gap = get(data, 'gap_s');
      if (is_num(gap) && gap > 0) {
        for (const e of s.expectations.values()) if (!e.closed) e.deadline += gap;
      }
    } else if (mtype === 'stop') {
      s.stopped = true;
      this._close(() => true);
    }

    this._sync_service_deadlines(msg);

    if (truthy(get(msg, 'expects'))) {
      const ex = msg.expects;
      const loose = sender === CHANNEL && get(data, 'kind') !== 'service'; // a service check answers its own request
      const machine = loose ? get(data, 'machine') : null;
      this._expect(msg, 'expects', new Set(ex.from), [...ex.types], ex.within_s, machine, loose);
    }
  }

  /** What a timeout was about: down, rollback, slot, failed, check, or other (approval, agents' own). */
  _timeout_kind(data) {
    const kind = get(data, 'kind');
    if (['down', 'rollback', 'slot', 'failed'].includes(kind)) return kind;
    if (kind === 'expects' && equal(get(data, 'types'), ['check_result']) && truthy(get(data, 'machine'))) return 'check';
    return 'other';
  }

  /** The person's decision on an overdue or timeout help. It acts only while the help is current. */
  _decide(msg, info) {
    const s = this.state;
    const m = get(info, 'machine');
    const decision = get(msg.data, 'decision');
    const kind = get(info, 'kind');
    if (has(SERVICE_HELPS, get(info, 'reason'))) {
      if (!this._help_current(info)) return;
      if (this._decide_service(msg, info)) return;
    }
    if (!s.phase.has(m) || !DECISIONS.includes(decision) || !this._help_current(info)) return;
    if (decision === 'skip') {
      const was_down = s.phase.get(m) === DOWN;
      if (was_down) {
        const seen = mget(s.overdue_checks, m) || {};
        // Lost only when its checker found it unreachable after it went down; else it counts as down.
        s.skipped_down.set(m,
          get(seen, 'reachable') === false && get(seen, 'id', 0) > mget(s.down_id, m, 0) ? 'lost' : 'down');
      }
      s.phase.set(m, SKIPPED);
      s.skip_id.set(m, msg.id);
      for (const [i, h] of this.unconfirmed(m)) { // nothing left to confirm
        s.open_helps.delete(pair('condition', `${m}:condition-${i}`));
        s.moot_helps.set(h, `${m} is skipped today`);
      }
      s.overdue.delete(m);
      // An open overdue check of a machine skipped while down stays open: it can still show the machine is lost.
      this._close_requests(m, (r) => !(was_down && r.kind === 'overdue'));
      const kept = new Set(Array.from(s.check_requests).filter(([, r]) => r.open && r.machine === m).map(([rid]) => rid));
      this._close((e) => e.machine === m && !kept.has(e.key[0]));
      this._expect_open_slot(msg);
      return;
    }
    const within = this.cfg.rules.overdue_wait_s;
    if (kind === 'down' || kind === 'rollback') {
      this._expect(msg, 'down', new Set([m]), ['back', 'rollback'], within, m);
    } else if (kind === 'slot') {
      this._expect(msg, 'slot', new Set([m]), ['going_down'], int(this._slot_deadline(m, msg.ts, within) - msg.ts), m);
    } else if (kind === 'failed') {
      this._expect(msg, 'failed', new Set([m]), ['rollback'], within, m);
    }
    // check: react posts a new check_request
  }

  /** Whether the machine (or service) is still in the state the help was about. */
  _help_current(info) {
    const s = this.state;
    const m = get(info, 'machine');
    const kind = get(info, 'kind');
    const p = mget(s.phase, m);
    if (kind === 'down' || kind === 'rollback') return p === DOWN && mget(s.overdue, m) === get(info, 'timeout');
    if (kind === 'slot') {
      // Asked because the slot was blocked, and it no longer is.
      if (truthy(get(info, 'blocked')) && !this.blocked_by(m).length) return false;
      return p === PENDING && s.approved !== null && this.open_slot() === get(mget(s.claims, m), 'slot');
    }
    if (kind === 'failed') return p === FAILED;
    if (kind === 'check') return p === AWAITING_CHECK;
    if (get(info, 'reason') === 'condition') return p === PENDING;
    return truthy(this._help_current_service(info));
  }

  /** An overdue check of the machine is asked for and its deadline has not passed. */
  _overdue_live(machine) {
    const s = this.state;
    const live = new Set();
    for (const e of s.expectations.values()) if (!e.closed && e.types.includes('check_result')) live.add(e.key[0]);
    return this.open_requests(machine).some((r) => s.check_requests.get(r).kind === 'overdue' && live.has(r));
  }

  /** Close the machine's open check requests that `pred` picks, and their deadlines. */
  _close_requests(machine, pred) {
    for (const [rid, r] of this.state.check_requests) {
      if (r.open && r.machine === machine && pred(r)) {
        r.open = false;
        this._close((e) => e.key[0] === rid);
      }
    }
  }

  /** Decision helps about a machine whose state has moved on are moot (of the given kinds; null: all). */
  _close_helps(machine, kinds, why) {
    const s = this.state;
    for (const [key, hid] of Array.from(s.open_helps)) {
      const [reason, subject] = unpair(key);
      const about = subject.split(':');
      if (DECISION_HELPS.includes(reason) && about[0] === machine && (kinds === null || kinds.includes(about[1]))) {
        s.open_helps.delete(key);
        s.moot_helps.set(hid, why);
      }
    }
  }

  /** What a help is about: its reason, its subject and what the reason needs. */
  _help_subject(msg, root) {
    const data = msg.data;
    if (this.is_planned_down(msg)) return this.planned_down_subject(msg);
    if (this.names.includes(msg.from)) return { reason: 'agent', subject: msg.from, thread: root };
    const reason = get(data, 'reason', 'rounds');
    if (reason === 'budget') return { reason: 'budget', subject: data.agent };
    if (reason === 'failed_checks') return { reason: 'failed_checks', subject: data.machine };
    if (DECISION_HELPS.includes(reason)) {
      return { reason, subject: `${data.machine}:${data.kind}`, machine: data.machine,
        kind: data.kind, timeout: get(data, 'timeout'), blocked: truthy(get(data, 'blocked_by')),
        services: get(data, 'services'), move: get(data, 'move') };
    }
    if (reason === 'job_missed') return { reason: 'job_missed', subject: data.key };
    return { reason: 'rounds', subject: str(data.thread), thread: data.thread };
  }

  /** When a slot opens, its holder is expected to start (going_down) in time. */
  _expect_open_slot(msg) {
    const slot = this.open_slot();
    if (slot === null) return;
    const holder = this.state.leases.get(slot);
    if (this.state.phase.get(holder) === PENDING) {
      this._close((e) => e.key[1] === 'slot');
      // Expected by its agreed start, not by when it opened; a job window that holds it moves the start.
      const start = this.start_at(holder);
      const begin = Math.max(msg.ts, start !== null ? start : msg.ts);
      const deadline = this._slot_deadline(holder, begin, this.cfg.rules.slot_within_s);
      this._expect(msg, 'slot', new Set([holder]), ['going_down'], int(deadline - msg.ts), holder);
    }
  }

  /** When a slot that may start at `begin` is late: `within` later, moved past every job window that holds it. */
  _slot_deadline(holder, begin, within) {
    const mins = this.expected_minutes(holder);
    const dur = Math.min(mins, MAX_HOLD_MINUTES) * 60 + JOB_MARGIN_S;
    let deadline = begin + within;
    if (!slot_fits(this.cfg, holder, mins, begin)) return deadline; // no job window can be avoided: late as usual
    for (let i = 0; i < 20; i++) {
      let moved = deadline;
      for (const job of this.cfg.jobs) {
        if (!job.machines.includes(holder)) continue;
        for (const [w0, w1] of [...job_windows(job, begin), ...job_windows(job, begin + 86400)]) {
          if (w0 < moved + dur && w1 + JOB_MARGIN_S > begin) moved = Math.max(moved, w1 + JOB_MARGIN_S + within);
        }
      }
      if (moved === deadline) break;
      deadline = moved;
    }
    return deadline;
  }

  /** The open back deadline of a down machine ends no earlier than back_within_s after `base` (not once overdue). */
  _move_back_deadline(machine, base) {
    if (this.state.overdue.has(machine)) return;
    const until = base + this.cfg.back_within_s(machine);
    for (const e of this.state.expectations.values()) {
      if (!e.closed && e.machine === machine && ['down', 'rollback'].includes(e.key[1]) && e.deadline < until) {
        e.deadline = until;
        e.anchor = base;
      }
    }
  }

  /** Expect one of `types` from each of `waiting` within `within_s` of the message. */
  _expect(msg, kind, waiting, types, within_s, machine, loose = true) {
    if (this.state.stopped) return;
    this.state.expectations.set(`${msg.id}:${kind}`, new Expectation([msg.id, kind], new Set(waiting), types,
      msg.ts + within_s, loose, { machine, anchor: msg.ts }));
  }

  /** Close the open expectations that `pred` picks. */
  _close(pred) {
    for (const e of this.state.expectations.values()) if (!e.closed && pred(e)) e.closed = true;
  }

  /** A message meets the expectations that wait for its sender and type. */
  _satisfy(msg) {
    const sender = msg.from, mtype = msg.type;
    for (const e of this.state.expectations.values()) {
      if (e.closed || !e.waiting.has(sender) || !e.types.includes(mtype)) continue;
      if (e.loose) {
        // A service check is not a check of its host machine.
        if (mtype === 'check_result' && get(msg.data, 'service') !== null) continue;
        if (e.machine !== null && this._machine_of(msg) !== e.machine) continue;
      } else if (msg.re !== e.key[0]) {
        continue;
      }
      e.waiting.delete(sender);
      if (!e.waiting.size) e.closed = true;
    }
  }

  // ------------------------------------------------------------------- react

  /** The channel's `refused` message for a refusal. */
  refusal_message(msg, refusal) {
    const attempt = { type: msg.type, re: msg.re, data: msg.data, body: head(msg.body, 2000) };
    let re_id = refusal.re;
    if (re_id === null) {
      // Repeated refusals of the same kind form one thread, so a loop reaches the round limit.
      re_id = mget(this.state.last_refusal, pair(msg.from, refusal.rule));
    }
    return draft('refused', [msg.from], {
      body: `Refused (${refusal.rule}): ${refusal.reason}.`,
      re: re_id,
      data: { rule: refusal.rule, reason: refusal.reason, attempt, ...refusal.data },
    });
  }

  /** A check_request to the machine's checker or a substitute; a help to the person when nobody can check it. */
  _check_request(target, re_id, kind, body, avoid = null) {
    const s = this.state;
    const checker = this.checker_now(target, kind === 'back', avoid);
    if (checker === null) {
      return draft('help', [PERSON], { body: `Nobody is left to check ${target}: every other machine is down or lost. `
        + 'Answer with data.decision "wait" (ask again) or "skip" (its slot is released unchecked).',
      re: re_id, data: { reason: 'no_checker', machine: target, kind: 'check' } });
    }
    const data = { machine: target, attempt: s.check_attempts.get(target) + (kind === 'overdue' ? 0 : 1), kind };
    const first = this.cfg.machine(target).checked_by;
    if (checker !== first) {
      data.substitute_for = first;
      body += ` ${first}, its checker, cannot: you check it instead.`;
    }
    if (kind === 'overdue') data.overdue = true;
    return draft('check_request', [checker], { body, re: re_id, data,
      expects: { from: [checker], types: ['check_result'], within_s: this.cfg.rules.check_within_s } });
  }

  /** Messages the channel posts in reply to a logged and applied message. */
  react(msg) {
    const s = this.state;
    const out = [];
    const mtype = msg.type;
    if (s.stopped) return out;
    if (mtype === 'back') {
      const m = msg.from;
      out.push(this._check_request(m, msg.id, 'back',
        `${m} is back. Check it from outside and post check_result with evidence.`));
    }
    if (mtype === 'timeout') out.push(...this._react_timeout(msg));
    if (mtype === 'approved') { // asked at once, so there is time to make them true
      this.cfg.conditions.forEach((c, i) => out.push(draft('help', [PERSON, c.before], {
        re: msg.id,
        body: `Before ${c.before} starts: ${strip(c.text)} Answer with data.decision "confirmed" once this is so, or "skip" `
          + `to leave ${c.before} out today. ${c.before} does not start before.`,
        data: { reason: 'condition', machine: c.before, kind: `condition-${i}` },
      })));
    }
    if (truthy(s.svc)) out.push(...this._react_service(msg, out.some((d) => d.type === 'help')));
    if (mtype === 'answer') {
      const info = mget(s.helps, msg.re) || {};
      const m = get(info, 'machine');
      const decision = get(msg.data, 'decision');
      const decides = DECISION_HELPS.includes(get(info, 'reason'));
      if (decides && get(info, 'kind') === 'check' && decision === 'wait'
          && s.phase.has(m) && s.phase.get(m) === AWAITING_CHECK) {
        out.push(this._check_request(m, msg.id, 'recheck',
          `${m} still waits for its check. Check it from outside and post check_result with evidence.`));
      }
      if (decides && decision === 'skip' && s.phase.has(m) && s.phase.get(m) === SKIPPED) {
        out.push(...this._reroute(m, msg.id));
        if (mget(s.skipped_down, m) === 'down' && !this._overdue_live(m) && this.checker_now(m, false) !== null) {
          out.push(this._check_request(m, msg.id, 'overdue',
            `${m} was skipped while down. Check it from outside and post check_result: if it is `
            + 'unreachable it counts as lost, and the machines it holds back can go on.'));
        }
      }
    }
    if (mtype === 'agree' && s.approved === null && s.approve_requested !== s.version) {
      if (s.leases.size === this.cfg.slotted.length && this.cfg.slotted.every((m) => mget(s.agreed, m) === s.version)) {
        const warnings = this.warnings();
        const [lines, brief] = this.approval_brief();
        let body = [`All ${this.cfg.slotted.length} agents agreed on schedule version ${s.version}.`, ...lines,
          ...(warnings.length ? [`Note: ${warnings.join('; ')}.`] : [])].join('\n');
        if (len(body) > BRIEF_MAX) {
          body = head(body, BRIEF_MAX - 60) + '... (the rest is in data.machines and data.warnings)';
        }
        out.push(draft('approve_request', [PERSON], {
          body,
          data: { version: s.version, schedule: this.schedule(), warnings, ...brief },
          expects: { from: [PERSON], types: ['approved'], within_s: this.cfg.rules.approve_within_s },
        }));
      }
    }
    const root = s.roots.get(msg.id);
    const t = mget(s.threads, root);
    if (t !== null && !t.escalated && t.rounds > this.cfg.rules.max_rounds && mtype !== 'help') {
      const parties = sorted(t.parties);
      out.push(draft('help', [PERSON, ...parties], {
        body: `A thread between ${parties.join(', ') || 'agents'} is still open after ${t.rounds} rounds.`,
        re: root,
        data: { reason: 'rounds', thread: root, rounds: t.rounds, parties },
      }));
    }
    // An agent that has used its budget can only make its own lifecycle moves: ask the person.
    for (const x of [msg.from, ...msg.to]) {
      if (this.names.includes(x) && s.sent.get(x) >= this.budget_of(x) && !s.open_helps.has(pair('budget', x))) {
        if (!out.some((d) => d.type === 'help' && get(d.data, 'agent') === x)) {
          out.push(draft('help', [PERSON, x], {
            body: `${x} has used its budget of ${this.budget_of(x)} messages. An answer gives it ${this.cfg.rules.message_budget} more.`,
            data: { reason: 'budget', agent: x, sent: s.sent.get(x) },
          }));
        }
      }
    }
    if (mtype === 'check_result' && !truthy(get(msg.data, 'pass'))) {
      const m = msg.data.machine;
      if (s.phase.get(m) === FAILED && s.failed_checks.get(m) >= this.cfg.rules.max_rounds
          && !s.open_helps.has(pair('failed_checks', m))) {
        out.push(draft('help', [PERSON, m, this.cfg.machine(m).checked_by], {
          body: `${m} failed its check ${s.failed_checks.get(m)} times.`,
          re: msg.id,
          data: { reason: 'failed_checks', machine: m, fails: s.failed_checks.get(m) },
        }));
      }
    }
    return out;
  }

  /** A missed deadline of a machine: ask its checker to look and ask the person to decide, wait or skip. */
  _react_timeout(msg) {
    const s = this.state;
    const info = mget(s.timeouts, msg.id) || {};
    const kind = get(info, 'kind'), m = get(info, 'machine');
    if (SERVICE_TIMEOUTS.includes(kind)) return this._react_service_timeout(msg, info);
    if (!['down', 'rollback', 'slot', 'failed', 'check'].includes(kind) || !s.phase.has(m)) return [];
    const out = [];
    const mins = int(floordiv(msg.ts - mget(s.down_ts, m, msg.ts), 60));
    const wait_min = floordiv(this.cfg.rules.overdue_wait_s, 60);
    if (truthy(get(info, 'held'))) return [];
    let body;
    if (kind === 'down' || kind === 'rollback') {
      if (s.phase.get(m) !== DOWN) return [];
      out.push(...this._reroute(m, msg.id));
      const went = _hhmm(mget(s.down_ts, m, msg.ts));
      out.push(this._check_request(m, msg.id, 'overdue',
        `${m} went down at ${went} UTC and has not come back after ${mins} min. `
        + 'Check it from outside and post check_result; an unreachable result is expected and accepted.'));
      const seen = mget(s.overdue_checks, m);
      let found = '';
      if (seen && get(seen, 'reachable') === false) {
        found = `The last check (message ${seen.id}) found it unreachable. `;
      } else if (seen && get(seen, 'reachable') === true) {
        found = `The last check (message ${seen.id}) reached it, but it has not posted back. `;
      } else if (seen) {
        found = `The last check (message ${seen.id}) did not say whether it was reachable. `;
      }
      body = `${m} went down at ${went} UTC and has not come back after ${mins} min. `
        + `${found}Its checker is asked to check it again. Answer with data.decision "wait" (${wait_min} `
        + 'more minutes) or "skip" (its slot is released; it can still come back and be checked).';
    } else if (kind === 'slot') {
      if (s.phase.get(m) !== PENDING || this.open_slot() !== get(mget(s.claims, m), 'slot')) return [];
      const lost = this.blocked_by(m);
      if (lost.length) {
        body = `${m}'s slot is open, but ${lost.join(', ')} was skipped while down (${lost.join(', ')} is lost, or may `
          + `still come back), and ${m} may not go down while it is. Answer with data.decision "skip" `
          + `(${m} is not patched today) or "wait".`;
      } else {
        body = `${m}'s slot is open but it has not started. Answer with data.decision "wait" `
          + `(${wait_min} more minutes) or "skip" (it is not patched today).`;
      }
    } else if (kind === 'failed') {
      if (s.phase.get(m) !== FAILED) return [];
      body = `${m} failed its check and has not rolled back. Answer with data.decision "wait" `
        + `(${wait_min} more minutes) or "skip" (its slot is released as it is).`;
    } else {
      if (s.phase.get(m) === SKIPPED && mget(s.skipped_down, m) === 'down') {
        // Skipped while down, and its overdue check went unanswered: ask again, a substitute if need be.
        const silent = get(mget(s.check_requests, get(info, 'for')), 'checker');
        const asked = Array.from(s.check_requests).filter(([rid, r]) => r.machine === m && r.kind === 'overdue'
          && rid > mget(s.skip_id, m, 0));
        if (this._overdue_live(m) || asked.length >= MAX_REASKS) return []; // its related slots' Helps reach the person
        if (this.checker_now(m, false, silent) === null) return [];
        return [this._check_request(m, msg.id, 'overdue',
          `${m} was skipped while down and its last check was not posted. Check it from outside and post `
          + 'check_result: if it is unreachable it counts as lost, and the machines it holds back can go on.', silent)];
      }
      if (s.phase.get(m) !== AWAITING_CHECK) return [];
      body = `${m} is back but its check was not posted in time. Answer with data.decision "wait" (the check `
        + 'is asked for again) or "skip" (its slot is released unchecked).';
    }
    const reason = kind === 'down' || kind === 'rollback' ? 'overdue' : 'timeout';
    if (!s.open_helps.has(pair(reason, `${m}:${kind}`))) {
      const data = { reason, machine: m, kind, timeout: msg.id };
      if (kind === 'slot' && this.blocked_by(m).length) data.blocked_by = this.blocked_by(m);
      out.push(draft('help', [PERSON], { body, re: msg.id, data }));
    }
    return out;
  }

  /** Open check requests that a lost or late machine was asked to answer go to a substitute. */
  _reroute(lost, re_id) {
    const s = this.state;
    const out = [];
    for (const [, r] of sorted(s.check_requests, ([rid]) => rid)) {
      if (r.open && r.checker === lost && r.kind !== 'overdue' && mget(s.phase, r.machine) === AWAITING_CHECK) {
        out.push(this._check_request(r.machine, re_id, 'recheck',
          `${r.machine} waits for its check. Check it from outside and post check_result with evidence.`));
      }
    }
    return out;
  }

  /** The channel's `resumed` message for a hub that serves this run again after it was not running from `since` (null:
   *  the last message) to `now`, or null: nothing to resume, or an outage shorter than RESUME_MIN_GAP_S. */
  resumed_draft(now, since = null) {
    const s = this.state;
    const open_ = sorted(Array.from(s.expectations.values()).filter((e) => !e.closed), (e) => [e.deadline, e.key]);
    if (!s.last_id || s.stopped || !open_.length) return null;
    const prev = s.last_ts;
    since = since === null ? prev : since;
    const gap_s = int(Math.max(0.0, now - since));
    if (gap_s < RESUME_MIN_GAP_S) return null;
    const late = open_.filter((e) => e.deadline <= now);
    const moved = open_.slice(0, 6).map((e) => `${e.key[1]}${e.machine ? ` (${e.machine})` : ''}`).join(', ');
    let body = `The hub resumed this run at ${_hhmm(now)} UTC; it was last running at ${_hhmm(since)} UTC, so it was `
      + `not running for ${_minutes(gap_s)} (its last message was at ${_hhmm(prev)} UTC). Each open deadline `
      + `moves ${_minutes(gap_s)} later, so time the hub was not running makes nobody overdue: `
      + `${moved}${open_.length > 6 ? ', ...' : ''}.`;
    if (late.length) body += ` ${late.length} of them would have passed while the hub was not running.`;
    return draft('resumed', [PERSON], { body,
      data: { at: utc_iso(now), previous_last_ts: prev, gap_s,
        deadlines: open_.slice(0, 20).map((e) => ({ for: e.key[0], kind: e.key[1], machine: e.machine })),
        would_have_passed: late.length } });
  }

  /** Timeouts for expectations whose deadline has passed, and jobs a down machine made miss. */
  due(now) {
    const s = this.state;
    if (s.stopped) return [];
    const out = [];
    for (const e of sorted(s.expectations.values(), (x) => [x.deadline, x.key])) {
      if (e.closed || e.deadline > now) continue;
      const missing = sorted(e.waiting);
      let special = truthy(s.svc) ? this.service_timeout_draft(e) : null; // [to, body] or null
      if (equal(s.notes_key, e.key)) {
        special = [[ALL], `No note from ${missing.join(', ')} by ${_hhmm(e.deadline)} UTC: slots may be claimed now (propose).`];
      }
      out.push(draft('timeout', special ? special[0] : [ALL], {
        body: special ? special[1]
          : e.machine && !missing.includes(e.machine)
            ? `No ${e.types.join(' or ')} about ${e.machine} from ${missing.join(', ')} in time.`
            : `No ${e.types.join(' or ')} from ${missing.join(', ')} in time.`,
        re: e.key[0],
        data: { for: e.key[0], kind: e.key[1], missing, types: [...e.types], machine: e.machine },
      }));
    }
    out.push(...this._missed_jobs(now));
    return out;
  }

  /** A job whose window has ended while a machine it needs was down, by the log (going_down to back). */
  _missed_jobs(now) {
    const s = this.state;
    const out = [];
    if (!s.first_ts) return out;
    for (const job of this.cfg.jobs) {
      for (const [w0, w1] of job_windows(job, now)) {
        const key = `${job.name}|${_hhmm(w0)}|${int(floordiv(w0, 86400))}`;
        if (w1 > now || w0 < s.first_ts || s.jobs_reported.includes(key)) continue;
        const down = job.machines.filter((m) => mget(s.down_spans, m, []).some(([a, b]) => a < w1 && (b === null || b > w0)));
        if (down.length) {
          out.push(draft('help', [PERSON, ...job.machines], {
            body: `${job.runs_on}'s ${job.name} (${_hhmm(w0)}-${_hhmm(w1)} UTC) was missed: `
              + `${down.join(', ')} was down during it.`,
            data: { reason: 'job_missed', job: job.name, key, down } }));
        }
      }
    }
    return out;
  }

  // ------------------------------------------------------------------- views

  /** The state as the agents see it, as plain JSON data. `now` only decides whether the notes' grace has passed. */
  summary(now = null) {
    const s = this.state;
    const options = this.cfg.rules.placement_data;
    const by_name = (value) => obj(this.names.map((m) => [m, value(m)]));
    const out = {
      version: s.version,
      schedule: this.schedule(),
      agreed: obj(s.agreed),
      approve_requested: s.approve_requested,
      approved: s.approved,
      open_slot: this.open_slot(),
      fixed_slots: obj(this.fixed_slots()),
      phases: obj(s.phase),
      down_reason: obj(s.down_reason),
      down: this.down(),
      check_attempts: obj(s.check_attempts),
      failed_checks: obj(s.failed_checks),
      rollbacks: obj(s.rollbacks),
      // Done, but on the old packages: rolled back and the re-check passed. Its updates stay pending.
      rolled_back: sorted(this.names.filter((m) => s.phase.get(m) === DONE && s.rollbacks.get(m) > 0)),
      skipped: sorted(this.names.filter((m) => s.phase.get(m) === SKIPPED)),
      lost: this.lost(),
      skipped_down: obj(s.skipped_down),
      after_skip: [...s.after_skip],
      helps: sorted(s.open_helps.values()).map((h) => {
        const info = mget(s.helps, h) || {};
        const row = { id: h };
        for (const k of ['reason', 'machine', 'kind', 'guests', 'guests_stopped', 'planned']) if (has(info, k)) row[k] = info[k];
        // An agent's help names its machine too (T1); a planned down names its services.
        if (get(info, 'reason') === 'agent') row.machine = info.subject;
        if (truthy(get(info, 'planned'))) row.services = [...info.services];
        return row;
      }),
      overdue: obj(s.overdue),
      overdue_checks: plain(s.overdue_checks),
      check_requests: sorted(s.check_requests, ([rid]) => rid).filter(([, r]) => r.open)
        .map(([rid, r]) => ({ id: rid, machine: r.machine, checker: r.checker, kind: r.kind })),
      sent: obj(s.sent),
      budget: this.cfg.rules.message_budget,
      budgets: by_name((m) => this.budget_of(m)),
      help_open: sorted(s.open_helps.values()),
      expecting: Array.from(s.expectations.values()).filter((e) => !e.closed)
        .map((e) => ({ for: e.key[0], kind: e.key[1], from: sorted(e.waiting), types: [...e.types], deadline: e.deadline })),
      stopped: s.stopped,
    };
    const starts = this.cfg.machines.filter((m) => m.start).map((m) => [m.name, m.start]);
    if (starts.length) out.fixed_starts = obj(starts);
    if (this.cfg.helpers.length) out.helpers = [...this.cfg.helpers];
    if (options) {
      // Who has not posted a note yet, and when proposals open at the latest (null once open).
      const nw = this.notes_window(now);
      out.notes_window = nw !== null ? { waiting_for: nw[0], until: nw[1] } : null;
    }
    if (truthy(s.svc)) {
      out.services = this.services_summary();
      out.service_checks = sorted(s.service_checks, ([rid]) => rid).filter(([, r]) => r.open)
        .map(([rid, r]) => ({ id: rid, machine: r.machine, service: r.service, checker: r.checker }));
      out.room = obj(this.names.filter((m) => this.capacity(m) > 0).map((m) => [m, Math.max(0, this.push_room(m))]));
      out.services_settled = this.services_settled();
      out.moves_closed = this.moves_closed();
      out.targets = obj(Array.from(s.svc).filter(([, v]) => v.movable).map(([n]) => [n, this.move_targets(n)]));
      out.waivers = obj(Array.from(s.waivers, ([m, v]) => [m, [...v]]));
      out.service_blockers = this.service_blockers();
    }
    out.last_id = s.last_id;
    out.approved_at = s.approved_ts;
    out.starts_at = obj(this.names.map((m) => [m, this.start_at(m)]).filter(([, t]) => t !== null));
    out.pinned_starts = obj(s.pinned_starts);
    // Tool facts the agents' code put in their surveys, and the machines allowed to reboot with guests.
    out.survey_facts = plain(s.survey_facts);
    out.allow_reboot = [...s.allow_reboot];
    out.reboot_blocked = s.reboot_blocked !== null ? [...s.reboot_blocked] : null;
    out.resumed = [...s.resumed];
    // The hub's time and message id of each machine's latest going_down or rollback.
    out.down_since = obj(s.down_ts);
    out.down_msg = obj(s.down_id);
    out.expected_minutes = by_name((m) => this.expected_minutes(m));
    if (options) {
      out.slot_minutes = by_name((m) => this.projected_minutes(m));
      // From the run's first message, not the clock: the state never changes just because time passes.
      out.job_guards = s.last_id
        ? obj(this.names.map((m) => [m, this.job_guards(m, s.first_ts)]).filter(([, g]) => g.length)) : {};
    }
    return out;
  }
}

/** Every field of the referee's state, as plain data, to compare a live state with a replayed one. */
export function snapshot(referee) {
  const s = referee.state;
  const out = {};
  for (const k of Object.keys(s)) {
    let v = s[k];
    if (k === 'threads') {
      v = new Map(Array.from(v, ([r, t]) => [r, { rounds: t.rounds, parties: sorted(t.parties), help_id: t.help_id,
        negotiators: sorted(t.negotiators) }]));
    } else if (k === 'expectations') {
      v = new Map(Array.from(v, ([key, e]) => [key, { waiting: sorted(e.waiting), types: [...e.types], deadline: e.deadline,
        loose: e.loose, machine: e.machine, closed: e.closed }]));
    }
    out[k] = plain(v); // open_helps and last_refusal already have their `${a}|${b}` keys
  }
  return out;
}

/** A message of the channel, before it has an id. (Options object for body, re, data, expects and sender.) */
export function draft(mtype, to, { body = '', re = null, data = null, expects = null, sender = CHANNEL } = {}) {
  return {
    from: sender,
    to: sorted(new Set(to)),
    type: mtype,
    re,
    body,
    data: truthy(data) ? data : {},
    why: '',
    expects,
    reasoning: '',
  };
}
