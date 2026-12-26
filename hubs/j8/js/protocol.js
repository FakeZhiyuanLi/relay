// Message envelope, types and validation for the relay channel (port of relay/protocol.py).
//
// Validation here is about shape only (fields, types, sizes). Whether a well-formed message is allowed is decided by
// rules.js. The Python file has the long reasons.
import { get, has, head, is_dict, is_int, is_num, is_str, len, lone_surrogate, number_text, repr, sorted, str, truthy, utc,
  utf8_len } from './py.js';

export const AGENT_TYPES = [
  'survey',
  'propose',
  'object',
  'agree',
  'evidence',
  'going_down',
  'back',
  'check_result',
  'rollback',
  'help',
  'note',
  'move_service',
  'move_back',
  'service_moved',
];
export const CHANNEL_TYPES = ['check_request', 'refused', 'timeout', 'approve_request', 'help', 'resumed'];
export const PERSON_TYPES = ['approved', 'answer', 'stop'];
export const ALL_TYPES = Array.from(new Set([...AGENT_TYPES, ...CHANNEL_TYPES, ...PERSON_TYPES]));

export const CHANNEL = 'channel';
export const PERSON = 'person';
export const APP = 'app'; // the approval app: reads as the console does, and approves and answers for the person
export const ALL = 'all';

export const BODY_MAX = 2048;
export const DATA_MAX = 4096;
export const WHY_MAX = 1024;
export const REASONING_MAX = 16384;
export const WITHIN_MIN_S = 5;
export const WITHIN_MAX_S = 86400;
export const MAX_DEPTH = 8;

// Python's \d is any Unicode decimal digit, and its $ also matches before a final newline.
const _HHMM = /^([01]\p{Nd}|2[0-3]):[0-5]\p{Nd}\n?$/u;

/** A message is malformed. The text says what is wrong, for the sender to fix. */
export class InvalidMessage extends Error {
  constructor(message) {
    super(message);
    this.name = 'InvalidMessage';
  }
}

/** A time as "2026-12-15T10:20:30Z". */
export function utc_iso(ts) {
  const t = utc(ts);
  return `${t.date}T${t.hh}:${t.mm}:${t.ss}Z`;
}

/** How deep lists and objects are nested, counted up to one level past MAX_DEPTH. */
function _depth(value, level = 0) {
  if (level > MAX_DEPTH) return level;
  const dict = is_dict(value);
  if (!dict && !Array.isArray(value)) return level;
  const inner = dict ? Object.keys(value).map((k) => value[k]) : value;
  if (inner.length === 0) return level + 1;
  let most = 0;
  for (const v of inner) most = Math.max(most, _depth(v, level + 1));
  return most;
}

/** The UTF-8 length of json.dumps(value, separators=(",", ":"), ensure_ascii=False); null for a lone surrogate. */
function _json_len(value) {
  if (value === null || value === true) return 4;
  if (value === false) return 5;
  if (typeof value === 'number') return number_text(value).length;
  if (typeof value === 'string') return lone_surrogate(value) ? null : utf8_len(JSON.stringify(value));
  const list = Array.isArray(value);
  const keys = list ? value : Object.keys(value);
  let n = 2 + Math.max(0, keys.length - 1); // the brackets and the commas
  for (const k of keys) {
    if (!list) {
      const kn = _json_len(k);
      if (kn === null) return null;
      n += kn + 1;
    }
    const vn = _json_len(list ? k : value[k]);
    if (vn === null) return null;
    n += vn;
  }
  return n;
}

/** The size of a value as JSON text in bytes; refuses deep nesting and text that is not Unicode. */
function _size(name, value) {
  if (_depth(value) > MAX_DEPTH) throw new InvalidMessage(`${name} is nested deeper than ${MAX_DEPTH} levels`);
  const n = _json_len(value);
  if (n === null) throw new InvalidMessage(`${name} is not valid JSON text: UnicodeEncodeError`);
  return n;
}

/** A text field, "" when it is missing, of at most `limit` bytes. */
function _text(name, value, limit) {
  if (value === null) return '';
  if (!is_str(value)) throw new InvalidMessage(`${name} must be a string`);
  if (lone_surrogate(value)) throw new InvalidMessage(`${name} is not valid Unicode text`);
  if (utf8_len(value) > limit) throw new InvalidMessage(`${name} is longer than ${limit} bytes`);
  return value;
}

/** An object with at least one key. */
function _nonempty_dict(value) {
  return is_dict(value) && truthy(value);
}

/** An integer (not true or false). */
const _int = is_int;

/** sorted(set(value) - set(known)): the keys of an object that are not known. */
const _extra = (value, known) => sorted(Object.keys(value).filter((k) => !known.includes(k)));

const _KNOWN = ['to', 'type', 're', 'body', 'data', 'why', 'expects', 'reasoning', 'from', 'id', 'run', 'at'];

/** Check a submitted message and return it in canonical form, without id, run and at.
 *  `sender` comes from the caller's token, `participants` are the machine names of the run; `placement_data` (options
 *  mode) also checks a note's forecast, offer and plan and a propose's placement. Throws InvalidMessage. */
export function normalize(raw, sender, participants, placement_data = false) {
  if (!is_dict(raw)) throw new InvalidMessage('a message must be a JSON object');
  const extra = _extra(raw, _KNOWN);
  if (extra.length) {
    throw new InvalidMessage('unknown fields: ' + extra.slice(0, 5).map((x) => head(repr(x), 40)).join(', '));
  }
  if (has(raw, 'from') && raw.from !== null && raw.from !== sender) {
    throw new InvalidMessage(`from must be your own name (${sender}) or left out`);
  }

  const machines = Array.from(participants);
  const mtype = get(raw, 'type');
  if (!ALL_TYPES.includes(mtype)) throw new InvalidMessage('type must be one of: ' + ALL_TYPES.join(', '));

  let to = get(raw, 'to', [ALL]);
  if (is_str(to)) to = [to];
  if (!Array.isArray(to) || !to.length || to.length > 16 || !to.every(is_str)) {
    throw new InvalidMessage('to must be a non-empty list of names');
  }
  const allowed_to = new Set([...machines, PERSON, ALL]);
  const bad = to.filter((t) => !allowed_to.has(t));
  if (bad.length) {
    throw new InvalidMessage('unknown recipients: ' + bad.slice(0, 5).map((b) => head(repr(b), 40)).join(', '));
  }
  to = sorted(new Set(to));

  const re_id = get(raw, 're');
  if (re_id !== null && (!_int(re_id) || re_id < 1)) throw new InvalidMessage('re must be a message id');

  const body = _text('body', get(raw, 'body'), BODY_MAX);
  const why = _text('why', get(raw, 'why'), WHY_MAX);
  const reasoning = _text('reasoning', get(raw, 'reasoning'), REASONING_MAX);

  let data = get(raw, 'data', {});
  if (data === null) data = {};
  if (!is_dict(data)) throw new InvalidMessage('data must be an object');
  if (_size('data', data) > DATA_MAX) throw new InvalidMessage(`data is larger than ${DATA_MAX} bytes`);

  let expects = get(raw, 'expects');
  if (expects !== null) expects = _expects(expects, machines);

  _check_data(mtype, data, machines.length, machines, placement_data);

  return {
    from: sender,
    to,
    type: mtype,
    re: re_id,
    body,
    data,
    why,
    expects,
    reasoning,
  };
}

/** The answer a message asks for: {from, types, within_s}, checked and sorted. */
function _expects(value, machines) {
  if (!is_dict(value)) throw new InvalidMessage('expects must be an object');
  _size('expects', value);
  const senders = get(value, 'from');
  const types = get(value, 'types');
  const within = get(value, 'within_s');
  if (!Array.isArray(senders) || !senders.length || !senders.every(is_str)) {
    throw new InvalidMessage('expects.from must be a non-empty list of names');
  }
  const bad = senders.filter((s) => !machines.includes(s) && s !== PERSON);
  if (bad.length) throw new InvalidMessage('expects.from has unknown names: ' + bad.join(', '));
  if (!Array.isArray(types) || !types.length || !types.every((t) => ALL_TYPES.includes(t))) {
    throw new InvalidMessage('expects.types must be a non-empty list of message types');
  }
  if (!_int(within) || !(WITHIN_MIN_S <= within && within <= WITHIN_MAX_S)) {
    throw new InvalidMessage(`expects.within_s must be an integer from ${WITHIN_MIN_S} to ${WITHIN_MAX_S}`);
  }
  const extra = _extra(value, ['from', 'types', 'within_s']);
  if (extra.length) throw new InvalidMessage('unknown fields in expects: ' + extra.join(', '));
  return { from: sorted(new Set(senders)), types: sorted(new Set(types)), within_s: within };
}

export const SURVEY_GUESTS_MAX = 20; // the runtime keeps at most this many guest names
export const SURVEY_TEXT_MAX = 300; // one guest name, unknown-guest reason or error text in a survey

/** A list of at most `limit` short texts. */
function _str_list(value, limit) {
  return Array.isArray(value) && value.length <= limit
    && value.every((x) => is_str(x) && len(x) <= SURVEY_TEXT_MAX);
}

/** The shapes of the survey keys the agent runtime fills from its list_updates (rules.SURVEY_FACT_KEYS). */
function _check_survey(data) {
  const given = (k) => get(data, k) !== null; // `k in data and data[k] is not None`
  if (given('updates') && (!_int(data.updates) || data.updates < 0)) {
    throw new InvalidMessage('data.updates must be the number of pending updates (an integer, 0 or more)');
  }
  if (given('system_pending') && (!_int(data.system_pending) || data.system_pending < 0)) {
    throw new InvalidMessage('data.system_pending must be the number of pending system updates (an integer, 0 or '
      + 'more) or null');
  }
  for (const k of ['reboot_required', 'restart_expected', 'dry_run']) {
    if (given(k) && typeof data[k] !== 'boolean') throw new InvalidMessage(`data.${k} must be true or false`);
  }
  for (const k of ['guests', 'guests_unknown']) {
    if (has(data, k) && !_str_list(data[k], SURVEY_GUESTS_MAX)) {
      throw new InvalidMessage(`data.${k} must be a list of at most ${SURVEY_GUESTS_MAX} texts`);
    }
  }
  for (const k of ['manager', 'list_error', 'priv_error']) {
    if (given(k) && (!is_str(data[k]) || len(data[k]) > SURVEY_TEXT_MAX)) {
      throw new InvalidMessage(`data.${k} must be text`);
    }
  }
  if (given('priv') && !is_dict(data.priv)) throw new InvalidMessage('data.priv must be an object');
}

// Placement data: what an agent may share in a note, and a non-binding placement plan. Shapes only.
export const DOWN = 'down'; // a placement: the service goes down with its home in its slot (a planned down)
export const PLACEMENT_MAX = 32; // services in one placement or forecast
export const POINTS_MAX = 200; // points in one forecast line
export const OFFER_KEYS = ['room', 'cpu', 'own_load', 'cpu_free', 'runtimes'];
export const RUNTIMES_MAX = 16;

/** A finite number (not true or false). */
const _number = is_num;

/** [["HH:MM", value], ...]: values by UTC time. */
function _check_points(name, value, what) {
  if (!Array.isArray(value) || !(1 <= value.length && value.length <= POINTS_MAX)
      || !value.every((p) => Array.isArray(p) && p.length === 2 && is_str(p[0]) && _HHMM.test(p[0])
        && _number(p[1]) && p[1] >= 0)) {
    throw new InvalidMessage(`${name} must be a list of ["HH:MM", ${what}] points (UTC; ${what} 0 or more; `
      + `at most ${POINTS_MAX})`);
  }
}

/** An object of 1 to PLACEMENT_MAX entries, keyed by service names. */
function _check_names(name, value, what) {
  if (!is_dict(value) || !truthy(value) || Object.keys(value).length > PLACEMENT_MAX) {
    throw new InvalidMessage(`${name} must be an object of 1 to ${PLACEMENT_MAX} ${what}`);
  }
  if (!Object.keys(value).every((k) => k !== '')) throw new InvalidMessage(`${name} must be keyed by service names`);
}

/** {service: machine or "down"}: where each service goes while its home is patched (not binding). */
function _check_placement(name, value, machines) {
  _check_names(name, value, 'services');
  const allowed = new Set([...machines, DOWN]);
  const bad = sorted(Object.keys(value).filter((k) => !is_str(value[k]) || !allowed.has(value[k])));
  if (bad.length) {
    throw new InvalidMessage(`${name} maps each service to a machine of this run or "down" (${bad.slice(0, 5).join(', ')})`);
  }
}

/** {service: points} or {service: {"users": points, "load_per_100": n}}: users of each service by UTC time. */
function _check_forecast(value) {
  _check_names('data.forecast', value, 'services');
  for (const svc of Object.keys(value)) {
    const f = value[svc];
    if (is_dict(f)) {
      const extra = _extra(f, ['users', 'load_per_100']);
      if (extra.length) throw new InvalidMessage(`data.forecast.${svc} takes users and load_per_100 only`);
      if (has(f, 'load_per_100') && (!_number(f.load_per_100) || f.load_per_100 < 0)) {
        throw new InvalidMessage(`data.forecast.${svc}.load_per_100 must be a number, 0 or more`);
      }
      _check_points(`data.forecast.${svc}.users`, get(f, 'users'), 'users');
    } else {
      _check_points(`data.forecast.${svc}`, f, 'users');
    }
  }
}

/** What a machine can give: room, cpu units, its own load by time, free cpu by time span, the kinds it runs. */
function _check_offer(value) {
  if (!is_dict(value) || !truthy(value)) {
    throw new InvalidMessage('data.offer must be a non-empty object: ' + OFFER_KEYS.join(', '));
  }
  const extra = _extra(value, OFFER_KEYS);
  if (extra.length) {
    throw new InvalidMessage('data.offer takes only ' + OFFER_KEYS.join(', ') + ` (not ${extra.slice(0, 5).join(', ')})`);
  }
  if (has(value, 'room') && (!_int(value.room) || value.room < 0)) {
    throw new InvalidMessage('data.offer.room must be the number of free environments (an integer, 0 or more)');
  }
  if (has(value, 'cpu') && (!_number(value.cpu) || value.cpu <= 0)) {
    throw new InvalidMessage("data.offer.cpu must be the machine's cpu units (a number above 0)");
  }
  if (has(value, 'own_load')) _check_points('data.offer.own_load', value.own_load, 'cpu units');
  if (has(value, 'cpu_free')) {
    const spans = value.cpu_free;
    if (!Array.isArray(spans) || spans.length > POINTS_MAX
        || !spans.every((x) => Array.isArray(x) && x.length === 3
          && x.slice(0, 2).every((t) => is_str(t) && _HHMM.test(t)) && _number(x[2]) && x[2] >= 0)) {
      throw new InvalidMessage('data.offer.cpu_free must be a list of ["HH:MM", "HH:MM", cpu units] spans (UTC)');
    }
  }
  if (has(value, 'runtimes')) {
    const rts = value.runtimes;
    if (!Array.isArray(rts) || rts.length > RUNTIMES_MAX || new Set(rts.map(str)).size !== rts.length
        || !rts.every((r) => is_str(r) && r !== '' && len(r) <= 64)) {
      throw new InvalidMessage(`data.offer.runtimes must be a list of at most ${RUNTIMES_MAX} distinct names`);
    }
  }
}

/** A note's optional placement data: forecast, offer and plan. A note without them is free. */
function _check_note_shapes(data, machines) {
  if (has(data, 'forecast')) _check_forecast(data.forecast);
  if (has(data, 'offer')) _check_offer(data.offer);
  if (has(data, 'plan')) _check_placement('data.plan', data.plan, machines);
}

/** The shapes of `data` that each message type needs. */
function _check_data(mtype, data, machine_count, machines = [], placement_data = false) {
  const minutes_bad = (m) => m !== null && (!_int(m) || !(1 <= m && m <= 1440));
  if (mtype === 'propose') {
    const slot = get(data, 'slot');
    if (!_int(slot) || !(1 <= slot && slot <= machine_count)) {
      throw new InvalidMessage(`propose needs data.slot, an integer from 1 to ${machine_count}`);
    }
    const start = get(data, 'start');
    if (start !== null && placement_data) { // options mode: no agreed start
      throw new InvalidMessage('data.start is not taken in this run: a slot opens when the earlier slots pass '
        + '(leave start out)');
    }
    if (start !== null && (!is_str(start) || !_HHMM.test(start))) {
      throw new InvalidMessage('data.start must be HH:MM (UTC)');
    }
    if (minutes_bad(get(data, 'minutes'))) throw new InvalidMessage('data.minutes must be an integer from 1 to 1440');
    if (placement_data && has(data, 'placement')) _check_placement('data.placement', data.placement, machines);
  } else if (mtype === 'agree' || mtype === 'approved') {
    if (!_int(get(data, 'version')) || data.version < 1) {
      throw new InvalidMessage(`${mtype} needs data.version, the schedule version`);
    }
    if (mtype === 'approved' && has(data, 'allow_reboot')) {
      const allow = data.allow_reboot, names = new Set(machines);
      if (!Array.isArray(allow) || !allow.every(is_str) || new Set(allow).size !== allow.length
          || allow.some((m) => !names.has(m))) {
        throw new InvalidMessage('data.allow_reboot must be a list of distinct machine names');
      }
    }
  } else if (mtype === 'check_result') {
    if (!is_str(get(data, 'machine'))) throw new InvalidMessage('check_result needs data.machine');
    if (typeof get(data, 'pass') !== 'boolean') throw new InvalidMessage('check_result needs data.pass, true or false');
    if (has(data, 'evidence') && !is_dict(data.evidence)) throw new InvalidMessage('data.evidence must be an object');
  } else if (mtype === 'going_down' || mtype === 'back' || mtype === 'rollback') {
    const machine = get(data, 'machine');
    if (machine !== null && !is_str(machine)) throw new InvalidMessage('data.machine must be a name');
  } else if (mtype === 'object' || mtype === 'evidence') {
    if (has(data, 'evidence') && !is_dict(data.evidence)) throw new InvalidMessage('data.evidence must be an object');
    if (has(data, 'rule') && !is_str(data.rule)) throw new InvalidMessage('data.rule must be text');
    if (has(data, 'version') && (!_int(data.version) || data.version < 1)) {
      throw new InvalidMessage('data.version must be a schedule version');
    }
  } else if (mtype === 'survey') {
    _check_survey(data);
  } else if (mtype === 'note') {
    if (minutes_bad(get(data, 'minutes'))) throw new InvalidMessage('data.minutes must be an integer from 1 to 1440');
    if (placement_data) _check_note_shapes(data, machines);
  } else if (mtype === 'help') {
    if (get(data, 'reason') === 'services_held') { // a planned down (from a host) or the channel's own
      const names = get(data, 'services');
      if (!Array.isArray(names) || !names.length || names.length > 16 || new Set(names.map(str)).size !== names.length
          || !names.every((n) => is_str(n) && n !== '')) {
        throw new InvalidMessage('a help with data.reason "services_held" needs data.services, a list of the '
          + 'distinct services to let go down');
      }
    }
  } else if (mtype === 'answer') {
    if (![null, 'wait', 'skip', 'down', 'confirmed'].includes(get(data, 'decision'))) {
      throw new InvalidMessage('data.decision must be "wait", "skip", "down" or "confirmed"');
    }
    if (get(data, 'allow_reboot') !== null && typeof data.allow_reboot !== 'boolean') {
      throw new InvalidMessage('data.allow_reboot must be true or false');
    }
  } else if (mtype === 'move_service' || mtype === 'move_back' || mtype === 'service_moved') {
    if (!is_str(get(data, 'service')) || data.service === '') {
      throw new InvalidMessage(`${mtype} needs data.service, the service's name`);
    }
    if (mtype === 'move_service' && !is_str(get(data, 'to'))) {
      throw new InvalidMessage('move_service needs data.to, the machine that takes the service '
        + "(the envelope's to only lists who reads the message)");
    }
    for (const k of ['from', 'on']) {
      if (has(data, k) && !is_str(data[k])) throw new InvalidMessage(`data.${k} must be a machine name`);
    }
  }
}

/** The data carries a non-empty evidence object. */
export function has_evidence(data) {
  return _nonempty_dict(get(data, 'evidence'));
}

/** A logged message as callers see it. */
export function public_view(msg, with_reasoning = false) {
  const out = {};
  for (const k of ['id', 'run', 'at', 'from', 'to', 'type', 're', 'body', 'data', 'why', 'expects']) out[k] = msg[k];
  if (with_reasoning && truthy(get(msg, 'reasoning'))) out.reasoning = msg.reasoning;
  return out;
}

/** Whether `who` may read a logged message. */
export function visible_to(msg, who) {
  if ([PERSON, 'console', APP].includes(who)) return true;
  return msg.from === who || msg.to.includes(ALL) || msg.to.includes(who);
}

const _INT = /^[\t-\r \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]*([+-]?)(\p{Nd}+(?:_\p{Nd}+)*)[\t-\r \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000]*$/u;

/** int(text) of a query value, or null: spaces around it, a sign, single "_" between digits and any Unicode decimal
 *  digits are taken, as Python does. */
export function maybe_int(value) {
  if (value === null || value === '') return null;
  const m = _INT.exec(value);
  if (m === null) return null;
  let digits = '';
  for (const c of m[2]) {
    if (c === '_') continue;
    let d = 0; // decimal digits come in runs of ten that start at zero
    while (/\p{Nd}/u.test(String.fromCodePoint(c.codePointAt(0) - 1 - d))) d++;
    digits += d % 10;
  }
  const n = Number(digits);
  return m[1] === '-' && n !== 0 ? -n : n;
}
