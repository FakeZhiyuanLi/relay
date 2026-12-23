import assert from 'node:assert/strict'
import { afterEach, test } from 'node:test'

const SETTINGS = { hub: 'http://127.0.0.1:9', token: 'console-token-0123456789', ssh: '', dir: '/r', config: '/r/relay.toml' }
const STATE = { run: 'practice-1', version: 1, approve_requested: 1, approved: null, stopped: false, phases: {}, helps: [], schedule: [] }
const real = globalThis.fetch
let state = STATE
let asked = []

globalThis.fetch = async (url, options) => {
  if (String(url).endsWith('/settings.json')) return Response.json(SETTINGS)
  asked.push([String(url), options.method ?? 'GET', options.headers.Authorization])
  return Response.json(String(url).includes('/messages') ? { messages: [] } : state)
}
afterEach(() => { state = STATE; asked = [] })
const api = await import('../j8/api.js')

test('the page only reads the hub, with the console token', async () => {
  assert.equal(await api.command('approve', { run: 'practice-1', version: 1 }),
    'cd /r && python3 -m relay --config /r/relay.toml approve 1 --run practice-1')
  assert.deepEqual(asked, [['http://127.0.0.1:9/state', 'GET', `Bearer ${SETTINGS.token}`]])
})

test('a command is refused once the hub started another run', async () => {
  state = { ...STATE, run: 'practice-2' }
  await assert.rejects(api.command('approve', { run: 'practice-1', version: 1 }), /another run/)
})

test('a run that is not a practice day is refused', async () => {
  state = { ...STATE, run: '20261223T000000Z' }
  await assert.rejects(api.view(), /practice days only/)
})

test.after(() => { globalThis.fetch = real })
