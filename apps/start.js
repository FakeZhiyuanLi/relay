#!/usr/bin/env node
// Builds relay's approval app and runs it in a window of its own, on acdev 1.x:
//   node start.js [--headless]
// With --j8, runs it on acdev 2.x with a practice day of its own (see j8.js):
//   node start.js --j8 PATH/acdev [--scenario lost-machine] [--j8-hub] [--headless]
// --j8-hub: the practice day's hub runs on j8 too (../hubs/j8).
import { spawn, spawnSync } from 'node:child_process'
import { existsSync } from 'node:fs'
import { homedir } from 'node:os'
import { delimiter, dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { parseArgs } from 'node:util'

const app = join(dirname(fileURLToPath(import.meta.url)), 'approve')
const fail = message => { console.error(`relay apps: ${message}`); process.exit(1) }
let values
try {
  ({ values } = parseArgs({ options: { headless: { type: 'boolean', default: false }, j8: { type: 'string' }, scenario: { type: 'string' }, 'j8-hub': { type: 'boolean', default: false } } }))
} catch (error) { fail(error.message) }
if (values.j8 === '') fail('give acdev 2.x: --j8 PATH/acdev')
if (values['j8-hub'] && values.j8 === undefined) fail('--j8-hub is for a practice day on j8: give --j8 PATH/acdev too')
if (values.scenario !== undefined && values.j8 === undefined) fail('--scenario is for a practice day on j8: give --j8 PATH/acdev too')

if (values.j8) {
  const { runOnJ8 } = await import('./j8.js')
  process.exit(await runOnJ8({ acdev: values.j8, scenario: values.scenario ?? 'clean', headless: values.headless, j8Hub: values['j8-hub'] }).catch(error => fail(error.message)))
}
const env = { ...process.env, PATH: [process.env.PATH, join(homedir(), '.acdev', 'bin')].join(delimiter) }
if (!existsSync(join(app, 'node_modules'))) {
  const { status, error } = spawnSync('npm', ['ci', '--no-audit', '--no-fund'], { cwd: app, env, stdio: 'inherit' })
  if (error || status !== 0) fail('npm ci failed')
}
const session = spawn('acdev', ['dev', ...(values.headless ? ['--headless'] : [])], { cwd: app, env, stdio: 'inherit' })
session.on('error', error => fail(error.code === 'ENOENT' ? 'acdev is not installed' : error.message))
for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => session.kill(signal))
session.on('exit', code => process.exit(code ?? 1))
