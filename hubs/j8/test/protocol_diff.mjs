// The JavaScript side of protocol_diff.py: reads cases (one JSON value per line) on stdin, writes each result.
import { readFileSync } from 'node:fs';
import { InvalidMessage, maybe_int, normalize, utc_iso } from '../js/protocol.js';

// An infinite number (1e999 in JSON text) has no JSON form: shown as a text, as the Python side does.
const show = (v) => JSON.stringify(v, (_, x) => (typeof x === 'number' && !Number.isFinite(x) ? `<${x}>` : x === undefined ? '<undefined>' : x));

const out = [];
for (const line of readFileSync(0, 'utf8').split('\n')) {
  if (!line) continue;
  const [kind, ...a] = JSON.parse(line);
  let r;
  try {
    r = { ok: kind === 'normalize' ? normalize(...a) : kind === 'maybe_int' ? maybe_int(...a) : utc_iso(...a) };
  } catch (e) {
    r = e instanceof InvalidMessage ? { invalid: e.message } : { crash: String(e && e.stack) };
  }
  out.push(show(r));
}
process.stdout.write(out.join('\n') + '\n');
