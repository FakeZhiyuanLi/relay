import assert from 'node:assert/strict'
import { afterEach, test } from 'node:test'

const SETTINGS = { hub: 'http://127.0.0.1:9', token: 'app-token-0123456789' }
const STATE = { run: 'practice-1', version: 1, approve_requested: 1, approved: null, stopped: false, phases: {}, helps: [], schedule: [] }
const real = globalThis.fetch
let state = STATE
let asked = []

globalThis.fetch = async (url, options) => {
  if (String(url).endsWith('/settings.json')) return Response.json(SETTINGS)
  asked.push([String(url), options.method, options.headers.Authorization, options.body])
  return Response.json(String(url).includes('/messages') ? { messages: [] } : state)
}
afterEach(() => { state = STATE; asked = [] })
const api = await import('../j8/api.js')

test('the page approves with the app\'s own token, after a fresh look at the hub', async () => {
  await api.send('approve', { run: 'practice-1', version: 1 })
  const token = `Bearer ${SETTINGS.token}`
  assert.deepEqual(asked, [['http://127.0.0.1:9/state', 'GET', token, undefined],
    ['http://127.0.0.1:9/approve', 'POST', token, '{"run":"practice-1","version":1}']])
})

test('nothing is sent once the hub started another run', async () => {
  state = { ...STATE, run: 'practice-2' }
  await assert.rejects(api.send('approve', { run: 'practice-1', version: 1 }), /another run/)
  assert.ok(asked.every(([, method]) => method === 'GET'))
})

test('a run that is not a practice day is refused', async () => {
  state = { ...STATE, run: '20261223T000000Z' }
  await assert.rejects(api.view(), /practice days only/)
  asked = []
  await assert.rejects(api.send('approve', { run: state.run, version: 1 }), /practice days only/)
  assert.deepEqual(asked, [])
})

test.after(() => { globalThis.fetch = real })
