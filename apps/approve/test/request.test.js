import assert from 'node:assert/strict'
import { test } from 'node:test'

import { answer, approval, checkSettings, Refused } from '../lib/request.js'

const state = {
  run: 'day-1', stopped: false, approved: null, version: 5, approve_requested: 5, reboot_blocked: ['rack1', 'rack2'],
  helps: [{ id: 7, reason: 'overdue', machine: 'rack2', decisions: ['wait', 'skip'] },
    { id: 8, reason: 'agent', machine: 'rack1', guests: ['env-a'] }, { id: 9, reason: 'agent', machine: 'vps1' }]
}

test('approves the version the hub waits on', () => {
  assert.deepEqual(approval(state, { version: 5 }), { run: 'day-1', version: 5 })
  assert.deepEqual(approval(state, { version: 5, allowReboot: ['rack1', 'rack2'] }), { run: 'day-1', version: 5, allow_reboot: ['rack1', 'rack2'] })
})

test('refuses another version, a finished approval and machines that are not blocked', () => {
  for (const asked of [{ version: 4 }, { version: '5' }, { version: 5, allowReboot: ['vps1'] },
    { version: 5, allowReboot: ['rack1', 'rack1'] }, { version: 5, allowReboot: 'rack1' }]) {
    assert.throws(() => approval(state, asked), Refused, JSON.stringify(asked))
  }
  for (const changed of [{ approved: 5 }, { stopped: true }, { version: 6 }]) {
    assert.throws(() => approval({ ...state, ...changed }, { version: 5 }), Refused, JSON.stringify(changed))
  }
})

test('an answer is one plain line, sent as written', () => {
  for (const text of ["it's fine", '$(touch /tmp/x) `id` "q" \\ !!', '--decision skip', 'été ✓']) {
    assert.deepEqual(answer(state, { help: 9, text: ` ${text} ` }), { run: 'day-1', help: 9, body: text })
  }
  for (const text of ['a\nb', 'a\u001b[A', 'a\tb', 'a\u202eb', 'a\u200bb', 'x'.repeat(501), '', '  ', null]) {
    assert.throws(() => answer(state, { help: 9, text }), Refused, JSON.stringify(text))
  }
})

test('a question takes only what the hub lists for it', () => {
  assert.deepEqual(answer(state, { help: 7, decision: 'skip' }), { run: 'day-1', help: 7, body: 'The person decided: skip.', decision: 'skip' })
  assert.deepEqual(answer(state, { help: 8, allowReboot: true, text: 'after the backup' }), { run: 'day-1', help: 8, body: 'after the backup', allow_reboot: true })
  assert.equal(answer(state, { help: 8, allowReboot: true }).body, 'reboot allowed')
  for (const asked of [{ help: 7, decision: 'down' }, { help: 9, decision: 'wait' }, { help: 9, allowReboot: true },
    { help: 7, allowReboot: true }, { help: 99, text: 'hello' }, { help: '7', decision: 'skip' }]) {
    assert.throws(() => answer(state, asked), Refused, JSON.stringify(asked))
  }
  assert.throws(() => answer({ ...state, stopped: true }, { help: 7, decision: 'skip' }), Refused)
})

test('settings need a web address and a token', () => {
  const good = { hub: 'http://h:1/x', token: 'x'.repeat(16) }
  assert.deepEqual(checkSettings({ ...good, ssh: 'old' }), { hub: 'http://h:1', token: good.token })
  for (const bad of [{ hub: 'file:///etc' }, { hub: 'h' }, { token: '' }]) assert.throws(() => checkSettings({ ...good, ...bad }), Refused, JSON.stringify(bad))
})
