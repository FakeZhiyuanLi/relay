// The commands the app hands to Tabby. Everything in them is either checked here or quoted, because the plan and the
// help texts come from language models.

const HOST = /^[A-Za-z0-9][A-Za-z0-9._@-]*$/
const PATH = /^[~/][A-Za-z0-9._/~ -]*$/
const NAME = /^[A-Za-z0-9][A-Za-z0-9._-]*$/
// Any control character (a newline above all) could submit or change the typed line. The last ranges reorder or hide text.
const UNSAFE_TEXT = /[\p{Cc}\u2028\u2029\u200b-\u200f\u202a-\u202e\u2066-\u2069]/u
const MAX_TEXT = 500

export class RefusedCommand extends Error {}

function check (ok, message) {
  if (!ok) throw new RefusedCommand(message)
}

/** One POSIX shell word, whatever the text holds. */
export function quote (text) {
  return /^[A-Za-z0-9_@%+=:,./-]+$/.test(text) ? text : `'${text.replaceAll("'", "'\\''")}'`
}

/** A path as one shell word, with a leading ~/ left for the shell that runs it. */
function quotePath (path) {
  return path.startsWith('~/') ? `~/${quote(path.slice(2))}` : quote(path)
}

export function checkSettings (settings) {
  check(settings && typeof settings === 'object', 'the settings are not a JSON object')
  const { hub, token, ssh = '', dir, config } = settings
  let url
  try { url = new URL(hub) } catch { throw new RefusedCommand('"hub" is not a URL') }
  check(url.protocol === 'http:' || url.protocol === 'https:', '"hub" is not an http URL')
  check(typeof token === 'string' && token.length >= 16, '"token" is missing')
  check(ssh === '' || (typeof ssh === 'string' && HOST.test(ssh)), '"ssh" is not a host name')
  check(typeof dir === 'string' && PATH.test(dir), '"dir" is not a plain path')
  check(typeof config === 'string' && PATH.test(config), '"config" is not a plain path')
  return { hub: url.origin, token, ssh, dir, config }
}

function relayCommand (settings, state, words) {
  // --run: versions and help ids start again in every run, and a command can sit in Tabby for a long time.
  check(typeof state.run === 'string' && NAME.test(state.run), 'the run has an unusual name: use relay in a terminal')
  const all = [...words, '--run', state.run]
  const local = `cd ${quotePath(settings.dir)} && python3 -m relay --config ${quotePath(settings.config)} ${all.map(quote).join(' ')}`
  return settings.ssh ? `ssh ${settings.ssh} ${quote(local)}` : local
}

/** `relay approve`, for the version the hub waits on right now. */
export function approveCommand (settings, state, { version, allowReboot = [] }) {
  check(!state.stopped, 'this run was stopped')
  check(!state.approved, `version ${state.approved} is already approved`)
  check(Number.isInteger(version) && version === state.approve_requested && version === state.version,
    'the plan changed since you looked at it: read the new one first')
  check(Array.isArray(allowReboot) && new Set(allowReboot).size === allowReboot.length, 'the reboot list is not valid')
  const blocked = new Set(state.reboot_blocked ?? [])
  for (const machine of allowReboot) {
    check(blocked.has(machine) && NAME.test(machine), 'only a machine whose reboot is blocked can be allowed one')
  }
  return relayCommand(settings, state, ['approve', String(version), ...(allowReboot.length ? ['--allow-reboot', allowReboot.join(',')] : [])])
}

function answerText (text) {
  check(!text.trim().startsWith('-'), 'an answer cannot start with a dash') // relay would read it as an option
  return text.trim()
}

/** `relay answer`, for a help that is still open. */
export function answerCommand (settings, state, { help, decision = null, allowReboot = false, text = '' }) {
  check(!state.stopped, 'this run was stopped')
  const open = (state.helps ?? []).find(h => h.id === help)
  check(Number.isInteger(help) && open, 'this help is no longer open')
  check(typeof text === 'string' && text.length <= MAX_TEXT && !UNSAFE_TEXT.test(text),
    `an answer is one line of at most ${MAX_TEXT} characters`)
  const words = ['answer', String(help)]
  if (decision !== null) {
    check((open.decisions ?? []).includes(decision), 'this help does not take that decision')
    words.push(text.trim() || `The person decided: ${decision}.`, '--decision', decision)
  } else if (allowReboot === true) {
    check(open.reason === 'agent' && (open.guests ?? []).length > 0, 'this help does not ask for a reboot')
    words.push(...(text.trim() ? [answerText(text)] : []), '--allow-reboot')
  } else {
    check(text.trim() !== '', 'write an answer first')
    words.push(answerText(text))
  }
  return relayCommand(settings, state, words)
}
