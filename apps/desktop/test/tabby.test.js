import assert from 'node:assert/strict'
import { test } from 'node:test'

import { applyFixes, withTabby } from '../tabby.js'

const SOURCE = 'const tab = yield this.terminal.openTab(null, x);\ntab.output$.pipe((0,external_rxjs_.debounceTime)(PROMPT_SETTLE_MS), first())'

test('the fixes apply once, and only to the build they were written for', () => {
  const fixed = applyFixes(SOURCE)
  assert.match(fixed, /ready\$\.toPromise\(\)/)
  assert.throws(() => applyFixes(fixed.replace('this.terminal.openTab', 'this.other')), /not the one/)
  assert.throws(() => applyFixes(''), /not the one/)
})

test('only a printed prompt counts as output', () => {
  const pattern = new RegExp(applyFixes(SOURCE).match(/replace\(\/(.*?)\/g, ''\)/s)[1], 'g')
  const visible = text => text.replace(pattern, '').trim() !== ''
  assert.equal(visible(''), false)
  assert.equal(visible('\x1b[?2004h\x1b]7;file://mac/Users\x07\r\n'), false)
  assert.equal(visible('\x1b[1m\x1b[7m%\x1b[27m me@mac % '), true)
})

test('Tabby joins the desktop and keeps its own capabilities', () => {
  const merged = withTabby({ name: 'd', acde: { desktops: [1], assets: { '/desktop/': ['desktop'] } } },
    { acde: { apps: [{ id: 'tabby', capabilities: { terminal: true } }] } })
  assert.deepEqual(merged.acde.apps, [{ id: 'tabby', capabilities: { terminal: true }, icon: 'utilities-terminal' }])
  assert.deepEqual(Object.keys(merged.acde.assets), ['/desktop/', '/app/tabby/backend/', '/app/tabby/'])
})
