import assert from 'node:assert/strict'
import { execFileSync } from 'node:child_process'
import { test } from 'node:test'

import { answerCommand, approveCommand, checkSettings, quote, RefusedCommand } from '../lib/command.js'

const settings = checkSettings({ hub: 'http://127.0.0.1:8191', token: 'x'.repeat(32), ssh: 'ms1', dir: '~/code/relay', config: '/tmp/a dir/relay.toml' })
const state = {
  run: 'day-1', stopped: false, approved: null, version: 5, approve_requested: 5, reboot_blocked: ['rack1', 'rack2'],
  helps: [{ id: 7, reason: 'overdue', machine: 'rack2', decisions: ['wait', 'skip'] },
    { id: 8, reason: 'agent', machine: 'rack1', guests: ['env-a'] }, { id: 9, reason: 'agent', machine: 'vps1' }]
}

/** The words a real shell makes of a command, with ssh, cd and python3 replaced by a printer. */
function words (command) {
  const show = 'show () { for w in "$@"; do printf "%s\\0" "$w"; done; }; cd () { :; }; python3 () { show "$@"; }; '
  const script = `${show} ssh () { shift; eval "$1"; }; ${command}`
  return execFileSync('/bin/sh', ['-c', script], { encoding: 'utf8' }).split('\0').slice(0, -1)
}

test('approves the version the hub waits on', () => {
  assert.equal(approveCommand(settings, state, { version: 5 }),
    "ssh ms1 'cd ~/code/relay && python3 -m relay --config '\\''/tmp/a dir/relay.toml'\\'' approve 5 --run day-1'")
  assert.deepEqual(words(approveCommand(settings, state, { version: 5, allowReboot: ['rack1', 'rack2'] })),
    ['-m', 'relay', '--config', '/tmp/a dir/relay.toml', 'approve', '5', '--allow-reboot', 'rack1,rack2', '--run', 'day-1'])
})

test('refuses another version, a finished approval and machines that are not blocked', () => {
  for (const asked of [{ version: 4 }, { version: '5' }, { version: 5, allowReboot: ['vps1'] },
    { version: 5, allowReboot: ['rack1', 'rack1'] }, { version: 5, allowReboot: 'rack1' }]) {
    assert.throws(() => approveCommand(settings, state, asked), RefusedCommand, JSON.stringify(asked))
  }
  assert.throws(() => approveCommand(settings, { ...state, approved: 5 }, { version: 5 }), RefusedCommand)
  assert.throws(() => approveCommand(settings, { ...state, stopped: true }, { version: 5 }), RefusedCommand)
  assert.throws(() => approveCommand(settings, { ...state, run: "a' b" }, { version: 5 }), RefusedCommand)
  assert.throws(() => approveCommand(settings, { ...state, version: 6 }, { version: 5 }), RefusedCommand)
  const odd = { ...state, reboot_blocked: ['x;id'] }
  assert.throws(() => approveCommand(settings, odd, { version: 5, allowReboot: ['x;id'] }), RefusedCommand)
})

test('an answer reaches relay as the exact text, through both shells', () => {
  for (const text of ["it's fine", '$(touch /tmp/x) `id` "q" \\ !! ; | & > <', "'; id; '", 'été ✓']) {
    assert.equal(words(answerCommand(settings, state, { help: 9, text }))[6], text)
    assert.equal(words(answerCommand({ ...settings, ssh: '' }, state, { help: 9, text }))[6], text)
  }
})

test('an answer that could submit or disguise the line is refused', () => {
  for (const text of ['a\nb', 'a\rb', 'a\u001b[A', 'a\tb', '\u0015rm', 'a\u202eb', 'a\u200bb', 'x'.repeat(501), '', '  ', '--decision skip']) {
    assert.throws(() => answerCommand(settings, state, { help: 9, text }), RefusedCommand, JSON.stringify(text))
  }
})

test('a help takes only what the hub lists for it', () => {
  assert.deepEqual(words(answerCommand(settings, state, { help: 7, decision: 'skip' })).slice(4),
    ['answer', '7', 'The person decided: skip.', '--decision', 'skip', '--run', 'day-1'])
  assert.deepEqual(words(answerCommand(settings, state, { help: 8, allowReboot: true })).slice(4), ['answer', '8', '--allow-reboot', '--run', 'day-1'])
  assert.deepEqual(words(answerCommand(settings, state, { help: 8, allowReboot: true, text: 'after the backup' })).slice(4),
    ['answer', '8', 'after the backup', '--allow-reboot', '--run', 'day-1'])
  for (const asked of [{ help: 8, allowReboot: true, text: '-x' }, { help: 7, decision: 'down' }, { help: 9, decision: 'wait' }, { help: 9, allowReboot: true },
    { help: 7, allowReboot: true }, { help: 99, text: 'hello' }, { help: '7', decision: 'skip' }]) {
    assert.throws(() => answerCommand(settings, state, asked), RefusedCommand, JSON.stringify(asked))
  }
})

test('settings that could add words to a command are refused', () => {
  const good = { hub: 'http://h:1', token: 'x'.repeat(16), ssh: 'ms1', dir: '/a', config: '/b' }
  for (const bad of [{ ssh: '-oProxyCommand=id' }, { ssh: 'ms1; id' }, { dir: '/a;id' }, { config: 'relay.toml\nid' }, { hub: 'file:///etc' }, { token: '' }]) {
    assert.throws(() => checkSettings({ ...good, ...bad }), RefusedCommand, JSON.stringify(bad))
  }
})

test('quote leaves plain words alone', () => { assert.equal(quote('rack1,rack2'), 'rack1,rack2') })
