// The sandbox around the j8 build. macOS only.
import assert from 'node:assert/strict'
import { spawn, spawnSync } from 'node:child_process'
import { mkdirSync, mkdtempSync, realpathSync, rmSync, writeFileSync } from 'node:fs'
import { createServer } from 'node:net'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { after, test } from 'node:test'

import { ACDEV_SETTINGS, sandboxProfile } from '../sandbox.js'

const root = realpathSync(mkdtempSync(join(tmpdir(), 'relay-j8-test-')))
after(() => rmSync(root, { recursive: true, force: true }))
const mac = { skip: process.platform !== 'darwin' }
const home = join(root, 'home "q"')
const relay = join(home, 'relay')
const run = join(root, 'run')
const app = join(run, 'app')
const box = join(run, 'box')
for (const folder of [relay, app, join(run, 'practice'), box]) mkdirSync(folder, { recursive: true })
for (const file of [join(home, 'secret'), join(relay, 'HANDOFF.md'), join(app, 'own'), join(run, 'practice', 'tokens.json'), join(root, 'other-app')]) writeFileSync(file, 'text')
const profileFor = (port, more) => sandboxProfile({ home, write: [box], read: [app], port, ...more })
const runs = (profile, ...command) => spawnSync('/usr/bin/sandbox-exec', ['-p', profile, ...command], { timeout: 10000, cwd: box }).status === 0
const listen = async () => {
  const server = createServer(socket => socket.end())
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve))
  after(() => server.close())
  return server.address().port
}

test('a page reads and writes its own folder only', mac, () => {
  const allowed = (...command) => runs(profileFor(9), ...command)
  assert.equal(allowed('/bin/cat', join(app, 'own')), true)
  assert.equal(allowed('/usr/bin/touch', join(box, 'new')), true)
  for (const hidden of [join(home, 'secret'), join(relay, 'HANDOFF.md'), join(run, 'practice', 'tokens.json'), join(root, 'other-app')]) assert.equal(allowed('/bin/cat', hidden), false, hidden)
  for (const folder of ['/private/tmp', '/private/var/tmp', '/Users']) assert.equal(allowed('/bin/ls', folder), false, folder)
  for (const kept of [join(app, 'own'), join(run, 'new'), join(relay, 'HANDOFF.md'), join(root, 'other-app')]) assert.equal(allowed('/usr/bin/touch', kept), false, kept)
  assert.equal(allowed('/bin/mv', box, join(run, 'moved')), false)
})

test('a page reaches the practice day and nothing else on the network', mac, async () => {
  const [day, other] = [await listen(), await listen()]
  const allowed = (...command) => runs(profileFor(day), ...command)
  assert.equal(allowed('/usr/bin/nc', '-z', '127.0.0.1', String(day)), true)
  assert.equal(allowed('/usr/bin/nc', '-z', '127.0.0.1', String(other)), false)
  const perl = code => ['/usr/bin/perl', '-MSocket', '-e', code]
  const bind = address => perl(`socket(S, PF_INET, SOCK_STREAM, 0); bind(S, sockaddr_in(0, inet_aton("${address}"))) && listen(S, 1) or exit 1`)
  const [command, ...rest] = bind('127.0.0.1')
  assert.equal(spawnSync(command, rest).status, 0) // it works outside the sandbox
  for (const address of ['127.0.0.1', '0.0.0.0']) assert.equal(allowed(...bind(address)), false, address)
  assert.equal(runs(profileFor(day, { devtools: true }), ...bind('127.0.0.1')), true)
})

test('a page cannot open or signal other programs, or read their settings and keys', mac, async () => {
  const allowed = (...command) => runs(profileFor(9), ...command)
  const script = join(box, 'out.command')
  writeFileSync(script, '#!/bin/sh\n', { mode: 0o755 })
  assert.equal(allowed('/usr/bin/open', '-g', script), false)
  assert.equal(allowed('/bin/launchctl', 'submit', '-l', 'relay.j8.test', '--', '/usr/bin/true'), false)
  assert.equal(allowed('/usr/bin/security', 'list-keychains'), false)
  for (const settings of [['com.apple.dock'], ['com.apple.finder'], ['-g']]) assert.equal(allowed('/usr/bin/defaults', 'read', ...settings), false, settings[0])
  assert.equal(allowed('/usr/bin/defaults', 'write', ACDEV_SETTINGS, 'relayTest', '1'), false)
  const other = spawn('/bin/sleep', ['30'])
  after(() => other.kill())
  assert.equal(allowed('/bin/kill', '-0', String(other.pid)), false)
})

// Only where acdev has settings: the test does not change yours.
const acdevHasSettings = process.platform === 'darwin' && spawnSync('/usr/bin/defaults', ['read', ACDEV_SETTINGS]).status === 0
test('acdev reads its own settings', { skip: !acdevHasSettings }, () => {
  assert.equal(runs(profileFor(9), '/usr/bin/defaults', 'read', ACDEV_SETTINGS), true)
})

test('a page cannot start another program', mac, () => {
  const profile = profileFor(9, { only: '/bin/echo' })
  assert.equal(runs(profile, '/bin/echo'), true)
  for (const command of ['/bin/sh', '/bin/launchctl', '/usr/bin/osascript']) assert.equal(runs(profile, command), false, command)
  assert.equal(runs(profileFor(9, { only: '/bin/sh' }), '/bin/sh', '-c', '/bin/echo'), false)
})

test('a page cannot type into your terminal', mac, () => {
  // Inside a terminal (script makes one), as start.js runs: a program in the sandbox tries to reach that terminal.
  const probe = join(root, 'probe.mjs')
  writeFileSync(probe, `
    import { spawnSync } from 'node:child_process'
    import { Processes } from ${JSON.stringify(new URL('../processes.js', import.meta.url).href)}
    import { boxed } from ${JSON.stringify(new URL('../sandbox.js', import.meta.url).href)}
    const terminal = spawnSync('/usr/bin/tty', { stdio: ['inherit', 'pipe', 'inherit'], encoding: 'utf8' }).stdout.trim()
    const child = new Processes().start(...boxed(${JSON.stringify(profileFor(9))}, ['/bin/sh', '-c',
      '[ -c "$0" ] && echo found; (: < /dev/tty) 2>&- && echo CONTROLS; (: > "$0") 2>&- && echo WRITES; (: < "$0") 2>&- && echo READS; echo ended', terminal]), { cwd: ${JSON.stringify(box)} })
    child.stdout.on('data', data => process.stdout.write('got ' + data))`)
  const { stdout } = spawnSync('/usr/bin/script', ['-q', '/dev/null', process.execPath, probe], { stdio: ['ignore', 'pipe', 'pipe'], encoding: 'utf8', timeout: 10000 })
  assert.match(stdout, /found/)
  assert.match(stdout, /ended/)
  assert.doesNotMatch(stdout, /CONTROLS|WRITES|READS/)
})
