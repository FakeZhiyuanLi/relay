import assert from 'node:assert/strict'
import { test } from 'node:test'

import { buildView } from '../lib/view.js'

const state = {
  run: 'practice-1', stopped: false, approved: null, version: 5, approve_requested: 5, phases: { rack2: 'pending', vps1: 'pending' },
  schedule: [{ slot: 1, machine: 'rack2' }, { slot: 2, machine: 'vps1' }], reboot_blocked: ['rack2'], allow_reboot: [], helps: []
}
const messages = [
  { id: 3, type: 'approve_request', data: { version: 4, machines: { rack2: { updates: 1 } } } },
  { id: 9, type: 'approve_request', data: { version: 5, warnings: ['w'], machines: { rack2: { updates: 485, projected: '05:30-06:00', guests: ['env-a'] } } } }]

test('shows the request for the version that waits, not an older one', () => {
  const view = buildView(state, messages)
  assert.equal(view.status, 'approve')
  assert.equal(view.practice, true)
  assert.deepEqual([view.slots[0].updates, view.slots[0].time, view.slots[0].blocked, view.slots[0].guests], [485, '05:30-06:00', true, ['env-a']])
  assert.equal(view.slots[1].updates, null) // unknown stays unknown
})

test('a plan the agents replaced is not offered for approval', () => {
  const view = buildView({ ...state, version: 6 }, messages)
  assert.deepEqual([view.status, view.version, view.slots[0].known], ['negotiating', null, false])
})

test('a failed update list is not shown as zero updates', () => {
  const machines = { rack2: { updates: 0, reboot_expected: false, list_error: 'apt: no lock' } }
  const [slot] = buildView(state, [{ id: 1, type: 'approve_request', data: { version: 5, machines } }]).slots
  assert.deepEqual([slot.updates, slot.reboot, slot.problems], [null, null, ['Its update list failed: apt: no lock']])
})

test('follows the day to its end', () => {
  const at = changes => buildView({ ...state, ...changes }, messages).status
  assert.equal(at({ approve_requested: null }), 'negotiating')
  assert.equal(at({ approved: 5 }), 'running')
  assert.equal(at({ approved: 5, phases: { rack2: 'done', vps1: 'skipped' } }), 'finished')
  assert.equal(at({ stopped: true }), 'stopped')
})

test('a help carries its text and its choices', () => {
  const helps = [{ id: 12, reason: 'overdue', machine: 'rack2', decisions: ['wait', 'skip'] }]
  const [help] = buildView({ ...state, helps }, [...messages, { id: 12, type: 'help', from: 'channel', body: 'rack2 is late' }]).helps
  assert.deepEqual(help, { id: 12, machine: 'rack2', from: 'channel', body: 'rack2 is late', decisions: ['wait', 'skip'], reboot: false })
})

test('a machine that needs a look is never shown as simply done or skipped', () => {
  const shown = (results, changes = {}) => {
    const view = buildView({ ...state, approved: 5, phases: { rack2: 'done', vps1: 'skipped' }, results, ...changes }, messages)
    return [...view.slots.map(s => s.progress.text), view.attention]
  }
  assert.deepEqual(shown({ rack2: 'done', vps1: 'skipped' }), ['Done', 'Skipped today', []])
  for (const result of ['after_skip', 'rolled_back', 'rollback_failed', 'rollback_closed', 'rollback_impossible', 'lost', 'skipped_down', 'failed']) {
    const [text, , attention] = shown({ rack2: result, vps1: 'skipped' })
    assert.notEqual(text, 'Done')
    assert.notEqual(text, result) // every code has its words
    assert.deepEqual(attention, ['rack2'])
  }
  assert.deepEqual(shown({ rack2: 'done', vps1: 'skipped' }, { down_since: { vps1: 1 } }).slice(1), ['Skipped after its update began', ['vps1']])
  assert.equal(shown({ rack2: 'down', vps1: 'pending' }, { down_reason: { rack2: 'rollback' } })[0], 'Going back to its old versions')
  assert.deepEqual(shown({ rack2: 'down', vps1: 'pending' }, { stopped: true }), ['Was not finished when the run stopped', 'Not started', ['rack2']])
})

test('after approval the times are the hub\'s current ones, and only for machines still to finish', () => {
  const schedule = [{ slot: 1, machine: 'rack2', projected_start: '05:30', projected_end: '06:00' }, { slot: 2, machine: 'vps1', projected_start: '05:50', projected_end: '06:20' }]
  assert.equal(buildView({ ...state, schedule }, messages).slots[0].time, '05:30-06:00')
  const { slots } = buildView({ ...state, schedule, approved: 5, phases: { rack2: 'done', vps1: 'down' } }, messages)
  assert.deepEqual(slots.map(s => s.time), [null, '05:50-06:20'])
})

test('a dry run is named, and a machine without a slot is still listed', () => {
  const facts = { rack2: { dry_run: true }, vps1: { dry_run: false } }
  assert.deepEqual(buildView({ ...state, survey_facts: facts }, messages).modes, { dry: ['rack2'], real: ['vps1'], all: 2 })
  // A machine that has not said is in neither list.
  assert.deepEqual(buildView({ ...state, survey_facts: { rack2: { dry_run: true } } }, messages).modes, { dry: ['rack2'], real: [], all: 2 })
  const view = buildView({ ...state, schedule: state.schedule.slice(0, 1) }, messages)
  assert.deepEqual([view.slots[1].machine, view.slots[1].slot], ['vps1', null])
})
