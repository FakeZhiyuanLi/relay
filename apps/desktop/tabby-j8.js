// What Tabby's release needs to run on j8 (acdev 2.2.1 and 2.2.2, j8 0.6.3). Remove each part once acdev no longer needs it.
import { parseSync } from 'vite'

// Tabby takes more than the 256 MB a page gets by default.
const HEAP_MB = 2048

// j8 has no WebAssembly yet (0x00-Community/j8#70). Tabby's inline images load a module at start, and nothing else does.
// This lets the start go on and fails when an image is drawn.
const NO_WEBASSEMBLY = `globalThis.WebAssembly ??= (() => {
  const no = () => { throw new Error('WebAssembly is not available in this runtime') }
  return { Module: class {}, Instance: class { constructor () { no() } }, Memory: class { constructor () { no() } }, instantiate: async () => no(), compile: async () => no() }
})();
`

// Tabby's translations write their text again on every redraw. On j8, acdev's own page code then queues work through the
// page's patched Promise, Tabby's framework takes that for new work and redraws, and so on without end.
const TRANSLATED_TEXT = 'setContent(node, content) {'

function parse (source, name) {
  const { program, errors } = parseSync(name, source, { lang: 'js', sourceType: 'unambiguous', preserveParens: true })
  if (errors.length) throw new Error(`${name}: ${errors[0].message}`)
  return program
}

/** j8 before 0.7.1 loses `this` in `(object.method)(…)`, which webpack writes (0x00-Community/j8#163).
 * Blanks those parentheses; offsets stay the same. */
export function unwrapCalls (source, name = 'source.js') {
  const blanks = []
  const visit = node => {
    if (!node || typeof node !== 'object') return
    if (Array.isArray(node)) { node.forEach(visit); return }
    const callee = node.type === 'CallExpression' ? node.callee : node.type === 'TaggedTemplateExpression' ? node.tag : null
    let inner = callee
    while (inner?.type === 'ParenthesizedExpression') inner = inner.expression
    if (inner !== callee && inner.type === 'MemberExpression') {
      // `({}.a)()` and `(function () {}.a)()` mean something else without the parentheses.
      if (/^(\{|function\b|class\b|let\b|async\b)/.test(source.slice(inner.start))) throw new Error(`${name}: cannot unwrap the call at ${inner.start}`)
      blanks.push([callee.start, inner.start], [inner.end, callee.end])
    }
    for (const key in node) visit(node[key])
  }
  visit(parse(source, name))
  if (blanks.length === 0) return source
  let out = ''
  let at = 0
  for (const [start, end] of blanks.sort((a, b) => a[0] - b[0])) {
    out += source.slice(at, start) + source.slice(start, end).replace(/[()\r\n]/g, ' ')
    at = end
  }
  out += source.slice(at)
  parse(out, name)
  return out
}

/** One of Tabby's scripts, as j8 can run it. */
export function script (source, path) {
  const unwrapped = unwrapCalls(source, path)
  if (path.endsWith('tabby-terminal/dist/index.js')) return NO_WEBASSEMBLY + unwrapped
  if (!path.endsWith('tabby-core/dist/index.js')) return unwrapped
  if (unwrapped.split(TRANSLATED_TEXT).length !== 2) throw new Error(`This Tabby build is not the one the j8 changes were written for: ${TRANSLATED_TEXT}`)
  return unwrapped.replace(TRANSLATED_TEXT, `${TRANSLATED_TEXT} if (this.getContent(node) === content) return;`)
}

/** Tabby's manifest entry. Its backend needs Node.js and serves its own SSH client, which relay does not use. */
export function app ({ backend, ...rest }) {
  return { ...rest, heapMb: HEAP_MB }
}
