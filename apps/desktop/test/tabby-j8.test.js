import assert from 'node:assert/strict'
import { test } from 'node:test'

import { withTabby } from '../tabby.js'
import * as changes from '../tabby-j8.js'

const { script: scriptForJ8, unwrapCalls } = changes

test('a method call in parentheses keeps its object', () => {
  assert.equal(unwrapCalls('(a.b)(1)'), ' a.b (1)')
  assert.equal(unwrapCalls('() => { return (\n a.b)(1) }'), '() => { return    a.b (1) }') // a new line would end the return
  assert.equal(unwrapCalls('x = ((r(/* (x) */ 3).extend))({ i: [(c.d)`t`] })').replaceAll(' ', ''), 'x=r(/*(x)*/3).extend({i:[c.d`t`]})')
  assert.equal(unwrapCalls('const f = () => { return(a[b])(1) }'), 'const f = () => { return a[b] (1) }')
})

test('calls that mean something else are left alone', () => {
  for (const same of ['(0, a.b)(1)', '(function () {})()', '(() => 1)()', '(a?.b)(1)', 'if (a.b) (c)(1)', '"(a.b)(1)"']) assert.equal(unwrapCalls(same), same)
  assert.throws(() => unwrapCalls('({ a () {} }.a)()'), /cannot unwrap/)
  assert.throws(() => unwrapCalls('(a.b'), /source\.js/)
})

test('only the terminal plugin gets the WebAssembly stand-in, which fails when used', async () => {
  assert.equal(scriptForJ8('a()', 'tabby/plugins/tabby-ssh/dist/index.js'), 'a()')
  const script = scriptForJ8('new globalThis.WebAssembly.Module()', 'tabby/plugins/tabby-terminal/dist/index.js')
  const page = {}
  new Function('globalThis', script)(page)
  const wasm = page.WebAssembly
  assert.throws(() => new wasm.Instance(), /not available/)
  await assert.rejects(wasm.instantiate(), /not available/)
})

test('translated text is written only when it changes', () => {
  const core = 'tabby/plugins/tabby-core/dist/index.js'
  const Text = new Function(`${scriptForJ8('class T { getContent(node) { return node.text }\n setContent(node, content) { node.text = content; node.writes++ } }', core)}; return T`)()
  const node = { text: 'Close', writes: 0 }
  new Text().setContent(node, 'Close')
  assert.equal(node.writes, 0)
  new Text().setContent(node, 'Open')
  assert.deepEqual(node, { text: 'Open', writes: 1 })
  assert.throws(() => scriptForJ8('a()', core), /not the one/)
})

test('on j8 Tabby has more memory and no backend', () => {
  const merged = withTabby({ acde: { assets: {} } }, { acde: { apps: [{ id: 'tabby', capabilities: { terminal: true }, backend: { entry: 'x' } }] } }, changes)
  assert.deepEqual(merged.acde.apps, [{ id: 'tabby', capabilities: { terminal: true }, icon: 'utilities-terminal', heapMb: 2048 }])
  assert.deepEqual(Object.keys(merged.acde.assets), ['/app/tabby/backend/', '/app/tabby/'])
})
