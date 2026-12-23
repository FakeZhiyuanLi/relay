// The backend against a fake hub, with its settings in a temporary home.
import assert from 'node:assert/strict'
import { chmodSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { after, before, beforeEach, test } from 'node:test'

const TOKEN = 'console-token-0123456789'
const home = mkdtempSync(join(tmpdir(), 'relay-approve-'))
process.env.HOME = home
const { default: app } = await import('../server.js')

const file = join(home, '.config/relay/approve-app.json')
const seen = []
let state, messages, port
const hub = createServer((request, response) => {
  seen.push({ method: request.method, url: request.url })
  const send = (code, body) => { response.writeHead(code, { 'Content-Type': 'application/json' }); response.end(JSON.stringify(body)) }
  if (request.headers.authorization !== `Bearer ${TOKEN}`) return send(401, { error: 'no' })
  if (request.url === '/state') return send(200, state)
  const from = Number(new URL(request.url, 'http://hub').searchParams.get('after'))
  send(200, { messages: messages.filter(m => m.id > from).slice(0, 500) })
})

const settings = changes => {
  mkdirSync(join(home, '.config/relay'), { recursive: true })
  writeFileSync(file, JSON.stringify({ hub: `http://127.0.0.1:${port}`, token: TOKEN, ssh: 'hubhost', dir: '/r', config: '/r/relay.toml', ...changes }))
  chmodSync(file, 0o600)
}
const call = async (path, body) => {
  const response = await app.fetch(new Request(`http://app${path}`, body ? { method: 'POST', body: JSON.stringify(body) } : {}))
  return { status: response.status, body: await response.json() }
}

before(() => new Promise(resolve => hub.listen(0, '127.0.0.1', () => { port = hub.address().port; resolve() })))
after(() => { hub.close(); rmSync(home, { recursive: true, force: true }) })
beforeEach(() => {
  seen.length = 0
  state = { run: 'day-1', version: 5, approve_requested: 5, approved: null, stopped: false, phases: { rack2: 'pending' },
    schedule: [{ slot: 1, machine: 'rack2' }], reboot_blocked: ['rack2'], allow_reboot: [], helps: [] }
  messages = [{ id: 4, type: 'approve_request', data: { version: 5, machines: { rack2: { updates: 3, guests: ['env-a'] } } } }]
  settings({})
})

test('a blocked restart is offered, and allowed only when ticked', async () => {
  const { body } = await call('/api/view')
  assert.equal(body.slots[0].blocked, true)
  assert.deepEqual(body.slots[0].guests, ['env-a'])
  const plain = await call('/api/approve', { run: 'day-1', version: 5, allowReboot: [] })
  assert.equal(plain.body.command, "ssh hubhost 'cd /r && python3 -m relay --config /r/relay.toml approve 5 --run day-1'")
  const ticked = await call('/api/approve', { run: 'day-1', version: 5, allowReboot: ['rack2'] })
  assert.match(ticked.body.command, /approve 5 --allow-reboot rack2 --run day-1'$/)
})

test('a page that shows an old plan or an old run gets no command', async () => {
  state.version = 6 // replaced after the request: the hub would refuse 5
  assert.equal((await call('/api/approve', { run: 'day-1', version: 5 })).status, 409)
  state.approve_requested = 6
  assert.equal((await call('/api/approve', { run: 'day-1', version: 5 })).status, 409)
  state.run = 'day-2'
  assert.equal((await call('/api/approve', { run: 'day-1', version: 6 })).status, 409)
})

test('the backend only reads the hub, and the page never sees the token', async () => {
  const answers = [await call('/api/view'), await call('/api/approve', { run: 'day-1', version: 5 })]
  assert.ok(seen.length > 0)
  assert.ok(seen.every(r => r.method === 'GET'))
  assert.ok(!JSON.stringify(answers).includes(TOKEN))
})

test('a new run starts with a clean view', async () => {
  await call('/api/view')
  state = { ...state, run: 'day-2', version: 2, approve_requested: 2 }
  messages = [{ id: 1, type: 'approve_request', data: { version: 2, machines: { rack2: { updates: 77 } } } }]
  assert.equal((await call('/api/view')).body.slots[0].updates, 77)
})

test('a question from far down a long log comes with its text the first time', async () => {
  messages = Array.from({ length: 1200 }, (_, i) => ({ id: i + 1, type: 'note' }))
  messages.push({ id: 1201, type: 'help', from: 'rack2', body: 'Help me' })
  state = { ...state, run: 'day-3', helps: [{ id: 1201, reason: 'agent', machine: 'rack2' }] }
  assert.equal((await call('/api/view')).body.helps[0].body, 'Help me')
})

test('problems are explained, not hidden', async () => {
  chmodSync(file, 0o644)
  assert.match((await call('/api/view')).body.error, /chmod 600/)
  settings({ token: 'another-token-0123456789' })
  assert.match((await call('/api/view')).body.error, /refused the token/)
  settings({ hub: 'http://127.0.0.1:1' })
  assert.match((await call('/api/view')).body.error, /does not answer/)
  rmSync(file)
  assert.match((await call('/api/view')).body.error, /Not set up yet/)
})
