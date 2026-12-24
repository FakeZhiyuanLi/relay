// The page itself, clicked through on a tiny stand-in for the browser's document.
import assert from 'node:assert/strict'
import { mock, test } from 'node:test'

mock.timers.enable({ apis: ['setTimeout'] })

class Node {
  constructor (tag) { Object.assign(this, { tag, children: [], hidden: false, disabled: false, value: '', on: {}, own: '' }) }
  get textContent () { return this.own + this.children.map(c => c.textContent ?? c).join('') }
  set textContent (text) { this.own = text; this.children = [] }
  append (...nodes) { for (const n of nodes) { if (n instanceof Node) n.parent = this; this.children.push(n) } }
  prepend (node) { node.parent = this; this.children.unshift(node) }
  replaceChildren (...nodes) { this.children = []; this.append(...nodes) }
  remove () { this.parent.children = this.parent.children.filter(c => c !== this) }
  addEventListener (kind, run) { this.on[kind] = run }
  setAttribute () {}
  focus () { document.activeElement = this }
  click () { assert.ok(!this.hidden, `${this.textContent} is hidden`); if (!this.disabled) this.on.click?.() }
  all (tag) { return this.children.flatMap(c => c instanceof Node ? [...(c.tag === tag ? [c] : []), ...c.all(tag)] : []) }
}
const parts = new Map()
globalThis.document = {
  createElement: tag => new Node(tag),
  getElementById: id => parts.get(id) ?? parts.set(id, new Node('div')).get(id)
}
const at = id => document.getElementById(id)

const PLAN = { run: 'day-1', version: 5, status: 'approve', practice: false, modes: { dry: [], real: ['rack1'], all: 1 }, attention: [], warnings: [], services: [], helps: [],
  slots: [{ machine: 'rack1', slot: 1, known: true, updates: 1, reboot: true, problems: [], overlaps: [], guests: ['env-a'], blocked: true, progress: { kind: 'wait', text: 'Waiting' } }] }
const HELPS = [{ id: 7, from: 'channel', machine: 'rack2', body: 'late', decisions: ['wait', 'skip'], reboot: false },
  { id: 8, from: 'rack1', machine: 'rack1', body: 'may I restart?', decisions: [], reboot: true }]

let served, sent, reply
globalThis.fetch = async (path, options) => {
  if (path === '/api/view') return Response.json(served)
  sent.push([path, JSON.parse(options.body)])
  return reply()
}
const settle = async () => { for (let i = 0; i < 20; i++) await null; await new Promise(resolve => setImmediate(resolve)) }
const refresh = async () => { mock.timers.tick(1500); await settle() }
const note = () => at('note').textContent
const button = (help, label) => at('helps').children[help].all('button').find(b => b.textContent === label)

async function show (changes) {
  sent = []
  reply = () => Response.json({ sent: true })
  served = { ...PLAN, run: `day-${++show.run}`, ...changes }
  await refresh()
}
show.run = 0
served = PLAN
await import('../src/app.js')
await settle()

test('an approval needs a second click, and not one that comes at once', async () => {
  await show({})
  at('approve').click()
  at('yes').click() // the second half of a double click
  assert.deepEqual(sent, [])
  assert.match(note(), /^Approve plan 5\?/)
  mock.timers.tick(700)
  at('yes').click()
  await settle()
  assert.deepEqual(sent, [['/api/approve', { run: served.run, version: 5, allowReboot: [] }]])
  assert.equal(note(), 'Sent.')
})

test('a new plan, a new run and a changed tick take the question back', async () => {
  await show({})
  for (const change of [async () => { served = { ...served, version: 6 }; await refresh() }, async () => { served = { ...served, run: 'other' }; await refresh() },
    async () => { const [box] = at('plan').all('input'); box.checked = true; box.on.change() }]) {
    at('approve').click()
    assert.equal(at('yes').hidden, false)
    await change()
    assert.equal(at('yes').hidden, true)
    assert.equal(note(), '')
  }
  at('approve').click()
  assert.match(note(), /also lets rack1 restart/)
  assert.deepEqual(sent, [])
})

test('the question names the machine and quotes what will be sent', async () => {
  await show({ status: 'running', helps: HELPS })
  button(0, 'Skip for today').click()
  assert.equal(note(), 'Question 7, rack2: Skip for today?')
  button(1, 'Answer…').click()
  assert.equal(note(), 'Write an answer first.')
  assert.equal(at('yes').hidden, true)
  at('helps').children[1].all('input')[0].value = ' not before 18:00 '
  button(1, 'Answer…').click()
  assert.equal(note(), 'Question 8, rack1: send “not before 18:00”? This does not allow the restart.')
  button(1, 'Allow the restart').click()
  assert.equal(note(), 'Question 8, rack1: allow the restart with its containers running, and say “not before 18:00”?')
  mock.timers.tick(700)
  at('yes').click()
  await settle()
  assert.deepEqual(sent, [['/api/answer', { run: served.run, help: 8, allowReboot: true, text: 'not before 18:00' }]])
})

test('a refusal says not done; no reply says that it is not certain', async () => {
  for (const [answer, expected] of [[() => Response.json({ error: 'the plan changed' }, { status: 409 }), /^Not done: the plan changed$/],
    [() => Response.json({ error: 'no reply', unsure: true }, { status: 502 }), /^It is not certain that this arrived/],
    [() => { throw new TypeError('Load failed') }, /^It is not certain that this arrived/]]) {
    await show({})
    reply = answer
    at('approve').click()
    mock.timers.tick(700)
    at('yes').click()
    await settle()
    assert.match(note(), expected)
  }
})
