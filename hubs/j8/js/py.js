// What the port needs of Python's behaviour, where JavaScript's differs.
//
// Conventions of the whole port (see ../README.md): names are the Python names (snake_case), a state dict is a Map
// (a plain object would sort integer-like keys and has inherited names), a record with fixed keys and a message's
// `data` are plain objects, None is null (never undefined in a result).

/** Python's truth: null, undefined, false, 0, "", an empty list, dict (object or Map) or set is false. */
export function truthy(v) {
  if (!v) return false;
  if (typeof v !== 'object') return true;
  if (Array.isArray(v)) return v.length > 0;
  if (v instanceof Map || v instanceof Set) return v.size > 0;
  const proto = Object.getPrototypeOf(v);
  if (proto === Object.prototype || proto === null) return Object.keys(v).length > 0;
  return true;
}

/** isinstance(v, dict), for parsed JSON. */
export const is_dict = (v) => v !== null && typeof v === 'object' && !Array.isArray(v) && !(v instanceof Map) && !(v instanceof Set);
export const is_str = (v) => typeof v === 'string';
/** isinstance(v, int) and not isinstance(v, bool). A JSON 1.0 counts too: JavaScript cannot tell it from 1. */
export const is_int = (v) => typeof v === 'number' && Number.isInteger(v);
export const is_num = (v) => typeof v === 'number' && Number.isFinite(v);

/** dict.get(key, default) for a plain object: own keys only, so "constructor" is not found. */
export function get(obj, key, fallback = null) {
  if (obj === null || obj === undefined || !Object.prototype.hasOwnProperty.call(obj, key)) return fallback;
  const v = obj[key];
  return v === undefined ? fallback : v;
}
/** key in dict, for a plain object. */
export const has = (obj, key) => Object.prototype.hasOwnProperty.call(obj, key);
/** dict.get(key, default) for a Map. */
export function mget(map, key, fallback = null) {
  return map.has(key) ? map.get(key) : fallback;
}

/** Python's order of strings (code points; JavaScript's is by UTF-16 unit), numbers, booleans, and lists of them. */
export function cmp(a, b) {
  if (Array.isArray(a) && Array.isArray(b)) {
    for (let i = 0; i < a.length && i < b.length; i++) {
      const c = cmp(a[i], b[i]);
      if (c) return c;
    }
    return a.length - b.length;
  }
  if (typeof a === 'string' && typeof b === 'string') {
    if (a === b) return 0;
    const x = Array.from(a), y = Array.from(b);
    for (let i = 0; i < x.length && i < y.length; i++) {
      if (x[i] !== y[i]) return x[i].codePointAt(0) - y[i].codePointAt(0);
    }
    return x.length - y.length;
  }
  return a < b ? -1 : a > b ? 1 : 0;
}
/** sorted(items, key=key): a new list, stable. */
export function sorted(items, key = null) {
  const list = Array.from(items);
  return key === null ? list.sort(cmp) : list.map((v) => [key(v), v]).sort((p, q) => cmp(p[0], q[0])).map((p) => p[1]);
}
/** min(items, key=key) and max(...): the first of equals; `fallback` for no items (Python's default=). */
export function min_by(items, key, fallback = undefined) {
  let best, bk, any = false;
  for (const v of items) {
    const k = key(v);
    if (!any || cmp(k, bk) < 0) [best, bk, any] = [v, k, true];
  }
  if (!any && fallback === undefined) throw new Error('min of an empty list');
  return any ? best : fallback;
}
export function max_by(items, key, fallback = undefined) {
  let best, bk, any = false;
  for (const v of items) {
    const k = key(v);
    if (!any || cmp(k, bk) > 0) [best, bk, any] = [v, k, true];
  }
  if (!any && fallback === undefined) throw new Error('max of an empty list');
  return any ? best : fallback;
}

/** len(text) in code points, and text[:n], text[-n:] by code points. */
export const len = (s) => { let n = 0; for (const _ of s) n++; return n; };
export const head = (s, n) => (s.length <= n ? s : Array.from(s).slice(0, n).join(''));
/** str.split() without arguments: on runs of Unicode white space, no empty parts. */
export const split_ws = (s) => s.split(/(?:(?!\ufeff)[\s\x1c-\x1f\x85])+/u).filter((x) => x);

/** str.strip() without arguments. */
export function strip(s) {
  let a = 0, b = s.length;
  while (a < b && SPACE.test(s[a])) a++;
  while (b > a && SPACE.test(s[b - 1])) b--;
  return s.slice(a, b);
}
const SPACE = /(?!\ufeff)[\s\x1c-\x1f\x85]/;

/** True when the text has a surrogate without its partner: Python cannot encode it as UTF-8. */
export const lone_surrogate = (s) => /[\ud800-\udbff](?![\udc00-\udfff])|(?<![\ud800-\udbff])[\udc00-\udfff]/.test(s);
/** len(text.encode("utf-8")). */
export function utf8_len(s) {
  let n = 0;
  for (const c of s) {
    const p = c.codePointAt(0);
    n += p < 0x80 ? 1 : p < 0x800 ? 2 : p < 0x10000 ? 3 : 4;
  }
  return n;
}

/** repr(value) of a str, number, bool, None, list or dict. */
export function repr(v) {
  if (v === null || v === undefined) return 'None';
  if (v === true) return 'True';
  if (v === false) return 'False';
  if (typeof v === 'number') return Number.isFinite(v) ? number_text(v) : Number.isNaN(v) ? 'nan' : v > 0 ? 'inf' : '-inf';
  if (Array.isArray(v)) return '[' + v.map(repr).join(', ') + ']';
  if (typeof v === 'object') return '{' + Object.keys(v).map((k) => repr(k) + ': ' + repr(v[k])).join(', ') + '}';
  const q = v.includes("'") && !v.includes('"') ? '"' : "'";
  let out = q;
  for (const c of v) {
    const p = c.codePointAt(0);
    if (c === q || c === '\\') out += '\\' + c;
    else if (c === '\n') out += '\\n';
    else if (c === '\r') out += '\\r';
    else if (c === '\t') out += '\\t';
    else if (p < 0x20 || p === 0x7f) out += '\\x' + p.toString(16).padStart(2, '0');
    else if (p >= 0x80 && /[\p{C}\p{Z}]/u.test(c)) {
      out += p < 0x100 ? '\\x' + p.toString(16).padStart(2, '0')
        : p < 0x10000 ? '\\u' + p.toString(16).padStart(4, '0') : '\\U' + p.toString(16).padStart(8, '0');
    } else out += c;
  }
  return out + q;
}
/** str(value), as an f-string shows it. */
export const str = (v) => (typeof v === 'string' ? v : repr(v));

/** copy.deepcopy of plain data (objects, lists, Maps, Sets). */
export function deepcopy(v) {
  if (v === null || typeof v !== 'object') return v;
  if (Array.isArray(v)) return v.map(deepcopy);
  if (v instanceof Map) return new Map(Array.from(v, ([k, x]) => [k, deepcopy(x)]));
  if (v instanceof Set) return new Set(v);
  const out = {};
  for (const k of Object.keys(v)) set(out, k, deepcopy(v[k]));
  return out;
}
/** out[key] = value, also for the key "__proto__". */
export function set(out, key, value) {
  if (key === '__proto__') Object.defineProperty(out, key, { value, writable: true, enumerable: true, configurable: true });
  else out[key] = value;
  return out;
}
/** a == b for plain data. */
export function equal(a, b) {
  if (a === b) return true;
  if (a === null || b === null || typeof a !== 'object' || typeof b !== 'object' || Array.isArray(a) !== Array.isArray(b)) return false;
  if (Array.isArray(a)) return a.length === b.length && a.every((x, i) => equal(x, b[i]));
  const ka = Object.keys(a);
  return ka.length === Object.keys(b).length && ka.every((k) => has(b, k) && equal(a[k], b[k]));
}
/** A Map, or an iterable of pairs, as a plain object, for a result that becomes JSON. */
export function obj(entries) {
  const out = {};
  for (const [k, v] of entries) set(out, String(k), v);
  return out;
}

/** Python's a // b and a % b (toward minus infinity). */
export const floordiv = (a, b) => Math.floor(a / b);
export const mod = (a, b) => { const r = a % b; return r !== 0 && (r < 0) !== (b < 0) ? r + b : r; };
/** int(x): toward zero. */
export const int = (x) => Math.trunc(x);
export const pad2 = (n) => String(n).padStart(2, '0');

/** repr(float), without the ".0" of a whole one, which JavaScript cannot tell from an int. */
export function number_text(v) {
  if (!Number.isFinite(v)) return Number.isNaN(v) ? 'NaN' : v > 0 ? 'Infinity' : '-Infinity';
  if (Number.isInteger(v)) return Math.abs(v) < 1e21 ? String(v) : BigInt(v).toString();
  if (Math.abs(v) >= 1e-4) return String(v);
  return v.toExponential().replace(/e-(\d)$/, 'e-0$1');
}

/** json.dumps(value, ensure_ascii=True) with Python's default separators. With a stack of its own: an agent may send a
 * list that is nested deeper than j8's stack. */
export function dumps(value) {
  let out = '';
  const open = []; // the lists and objects around the current place: {v, keys, i}, keys null for a list
  const put = (v) => {
    if (v === null || v === undefined) out += 'null';
    else if (typeof v === 'string') out += quote(v);
    else if (typeof v === 'number') out += number_text(v);
    else if (typeof v === 'boolean') out += String(v);
    else {
      const keys = Array.isArray(v) ? null : Object.keys(v);
      out += keys ? '{' : '[';
      open.push({ v, keys, i: 0 });
    }
  };
  put(value);
  while (open.length) {
    const top = open[open.length - 1], { v, keys } = top;
    if (top.i === (keys ?? v).length) {
      out += keys ? '}' : ']';
      open.pop();
      continue;
    }
    if (top.i) out += ', ';
    const k = keys ? keys[top.i] : top.i;
    top.i++;
    if (keys) out += quote(k) + ': ';
    put(v[k]);
  }
  return out;
}
const quote = (s) => JSON.stringify(s).replace(/[\u007f-\uffff]/g, (c) => '\\u' + c.charCodeAt(0).toString(16).padStart(4, '0'));

/** time.strftime of the UTC time `ts` (seconds, floored as time.gmtime does): utc_iso, _hhmm and _hhmmss use it. */
export function utc(ts) {
  const d = new Date(Math.floor(ts) * 1000);
  return { date: d.getUTCFullYear() + '-' + pad2(d.getUTCMonth() + 1) + '-' + pad2(d.getUTCDate()),
    hh: pad2(d.getUTCHours()), mm: pad2(d.getUTCMinutes()), ss: pad2(d.getUTCSeconds()) };
}

/** json.loads(text), with two things that JSON.parse does not do. It takes the words NaN, Infinity and -Infinity, as
 * Python does (the log has them too: dumps writes them). And a surrogate without its partner ("\\ud800") stays one: j8
 * 0.7.1's JSON.parse gives U+FFFD for it, so the hub would take a text that Python refuses. Both are rare; they are
 * replaced by a mark that the text does not have, and the marks by what they stand for in the result. */
export function loads(text) {
  if (!/\\u[dD][89a-fA-F]|NaN|Infinity/.test(text)) return JSON.parse(text);
  let code = 0xe000;
  const used = (c) => text.includes(String.fromCharCode(c)) || new RegExp('\\\\u' + c.toString(16), 'i').test(text);
  while (used(code)) code++;
  const mark = String.fromCharCode(code), nan = mark + 'NaN';
  let quoted = false, marks = false;
  const marked = text.replace(SPECIAL, (all, hex) => {
    if (all === '"') quoted = !quoted;
    else if (hex !== undefined) {
      marks = true;
      return mark + hex;
    } else if (!quoted && all === 'NaN') {
      marks = true;
      return `"${nan}"`;
    } else if (!quoted && all.endsWith('Infinity')) return all[0] === '-' ? ' -1e999 ' : ' 1e999 ';
    return all;
  });
  const back = new RegExp(mark + '([0-9a-fA-F]{4})', 'g');
  const restore = (v) => {
    if (v === nan) return NaN;
    if (typeof v === 'string') return v.replace(back, (_, hex) => String.fromCharCode(parseInt(hex, 16)));
    if (v === null || typeof v !== 'object') return v;
    if (Array.isArray(v)) return v.map(restore);
    const out = {};
    for (const k of Object.keys(v)) {
      if (k.includes(mark)) throw new SyntaxError('a name in the JSON is not valid Unicode text'); // j8 cannot hold it
      set(out, k, restore(v[k]));
    }
    return out;
  };
  return marks ? restore(JSON.parse(marked)) : JSON.parse(marked);
}
// A quote, a whole pair of escaped surrogates, one alone (captured), any other escaped character, or a word.
const SPECIAL = /"|\\(?:u[dD][89abAB][0-9a-fA-F]{2}\\u[dD][c-fC-F][0-9a-fA-F]{2}|u([dD][89a-fA-F][0-9a-fA-F]{2})|[^])|-?Infinity|NaN/g;
