// The options of start.js: a practice day asked for must never open the real hub's app instead.
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

const start = fileURLToPath(new URL('../start.js', import.meta.url))
const said = (...options) => {
  const { status, stderr } = spawnSync(process.execPath, [start, ...options], { encoding: 'utf8', timeout: 10000 })
  return [status, stderr.trim()]
}

test('a scenario without acdev 2.x is refused', () => {
  assert.deepEqual(said('--scenario', 'lost-machine'), [1, 'relay apps: --scenario is for a practice day on j8: give --j8 PATH/acdev too'])
  assert.deepEqual(said('--j8', '', '--scenario', 'lost-machine'), [1, 'relay apps: give acdev 2.x: --j8 PATH/acdev'])
})

test('an unknown option is refused', () => {
  const [status, text] = said('--tabby', 'x')
  assert.equal(status, 1)
  assert.match(text, /^relay apps: Unknown option '--tabby'/)
})
