import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { test } from 'node:test'
import { setTimeout as sleep } from 'node:timers/promises'

import { plainLine, Processes } from '../processes.js'

const alive = pid => { try { process.kill(pid, 0); return true } catch { return false } }
const node = code => [process.execPath, ['-e', code]]
const firstLine = child => new Promise(resolve => child.stdout.once('data', data => resolve(String(data).trim())))

test('stop ends a program that ignores it, and nothing starts afterwards', async () => {
  const processes = new Processes(200)
  const child = processes.start(...node("process.on('SIGTERM', () => {}); setInterval(() => {}, 1000); console.log('up')"))
  await firstLine(child)
  processes.stop()
  assert.equal(await child.ended, 1)
  assert.equal(alive(child.pid), false)
  assert.throws(() => processes.start('true', []), /stopped/)
})

test('a program that ended counts as ended, though one it left behind holds its output', async () => {
  const processes = new Processes()
  // The one left behind is in a group of its own, so nothing here can stop it.
  const child = processes.start(...node("const c = require('child_process').spawn('sleep', ['20'], { detached: true, stdio: ['ignore', 1, 2] }); console.log(c.pid); c.unref()"))
  const left = Number(await firstLine(child))
  assert.equal(await Promise.race([child.ended, sleep(5000, 'still waiting')]), 0)
  assert.equal(alive(left), true)
  process.kill(left)
})

test('what stays in the group of a program ends with it', async () => {
  const child = new Processes().start('/bin/sh', ['-c', 'sleep 20 & echo $!'])
  const left = Number(await firstLine(child))
  assert.equal(await child.ended, 0)
  for (let i = 0; i < 50 && alive(left); i++) await sleep(20)
  assert.equal(alive(left), false)
})

test('end waits for all of them', async () => {
  const processes = new Processes()
  const children = [1, 2].map(() => processes.start('sleep', ['20']))
  await processes.end()
  assert.deepEqual(children.map(child => alive(child.pid)), [false, false])
})

test('a program that is not there says so', async () => {
  const child = new Processes().start('/no/such/program', [])
  assert.equal(await child.ended, 1)
  assert.match(child.problem, /ENOENT/)
})

test('output cannot drive your terminal', () => {
  assert.equal(plainLine('a\tb \x1b]52;c;aGk=\x07é\x9b6n\u202e'), 'a\tb ]52;c;aGk=é6n')
  const shown = spawnSync(process.execPath, ['--input-type=module', '-e', `
    import { Processes, show } from ${JSON.stringify(new URL('../processes.js', import.meta.url).href)}
    const child = new Processes().start('/usr/bin/printf', ['one \\\\033]0;x\\\\007\\\\n'])
    show(child)`], { encoding: 'utf8', timeout: 10000 })
  assert.equal(shown.stdout, 'one ]0;x\n')
})
