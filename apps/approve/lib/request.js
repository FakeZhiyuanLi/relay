// What the app sends to the hub. The hub checks it all again; the checks here give the page a clear reason first.

// Control characters, and those that reorder or hide text: relay shows answers in terminals too.
const UNSAFE_TEXT = /[\p{Cc}\u2028\u2029\u200b-\u200f\u202a-\u202e\u2066-\u2069]/u
const MAX_TEXT = 500

export class Refused extends Error {}

function check (ok, message) {
  if (!ok) throw new Refused(message)
}

export function checkSettings (settings) {
  check(settings && typeof settings === 'object', 'the settings are not a JSON object')
  const { hub, token } = settings
  let url
  try { url = new URL(hub) } catch { throw new Refused('"hub" is not a URL') }
  check(url.protocol === 'http:' || url.protocol === 'https:', '"hub" is not an http URL')
  check(typeof token === 'string' && token.length >= 16, '"token" is missing')
  return { hub: url.origin, token }
}

/** An approval of the version the hub waits on right now. */
export function approval (state, { version, allowReboot = [] }) {
  check(!state.stopped, 'this run was stopped')
  check(!state.approved, `version ${state.approved} is already approved`)
  check(Number.isInteger(version) && version === state.approve_requested && version === state.version,
    'the plan changed since you looked at it: read the new one first')
  check(Array.isArray(allowReboot) && new Set(allowReboot).size === allowReboot.length, 'the restart list is not valid')
  const blocked = new Set(state.reboot_blocked ?? [])
  check(allowReboot.every(machine => blocked.has(machine)), 'only a machine whose restart is blocked can be allowed one')
  return { run: state.run, version, ...(allowReboot.length ? { allow_reboot: allowReboot } : {}) }
}

/** An answer to a help that is still open. */
export function answer (state, { help, decision = null, allowReboot = false, text = '' }) {
  check(!state.stopped, 'this run was stopped')
  const open = (state.helps ?? []).find(h => h.id === help)
  check(Number.isInteger(help) && open, 'this question is no longer open')
  check(typeof text === 'string' && text.length <= MAX_TEXT, `an answer has at most ${MAX_TEXT} characters`)
  check(!UNSAFE_TEXT.test(text), 'the answer has a hidden character, such as a tab or a joined emoji: type it as plain text')
  const body = text.trim()
  const sent = { run: state.run, help }
  if (decision !== null) {
    check((open.decisions ?? []).includes(decision), 'this question does not take that decision')
    return { ...sent, body: body || `The person decided: ${decision}.`, decision }
  }
  if (allowReboot === true) {
    check(open.reason === 'agent' && (open.guests ?? []).length > 0, 'this question does not ask for a restart')
    return { ...sent, body: body || 'reboot allowed', allow_reboot: true }
  }
  check(body !== '', 'write an answer first')
  return { ...sent, body }
}
