#!/usr/bin/env node
// Builds relay's desktop with Tabby in it and runs it with the approval app.
//   node start.js --tabby PATH/tabby-acde-v1.0.238-acde.2.tar.gz [--headless]
// With --j8, runs it on acdev 2.x with a practice day of its own (see j8.js):
//   node start.js --tabby PATH/… --j8 PATH/acdev [--scenario lost-machine] [--headless]
import { spawn, spawnSync } from 'node:child_process'
import { existsSync, rmSync } from 'node:fs'
import { homedir } from 'node:os'
import { delimiter, dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { parseArgs } from 'node:util'

import { addTabby, RELEASE } from './desktop/tabby.js'

const here = dirname(fileURLToPath(import.meta.url))
const { values } = parseArgs({ options: { tabby: { type: 'string' }, headless: { type: 'boolean', default: false }, j8: { type: 'string' }, scenario: { type: 'string' } } })
const fail = message => { console.error(`relay apps: ${message}`); process.exit(1) }
if (!values.tabby || !existsSync(values.tabby)) fail(`give Tabby's release: --tabby PATH/${RELEASE}`)
if (values.j8 === '') fail('give acdev 2.x: --j8 PATH/acdev')
if (values.scenario !== undefined && values.j8 === undefined) fail('--scenario is for a practice day on j8: give --j8 PATH/acdev too')

const env = { ...process.env, PATH: [process.env.PATH, join(homedir(), '.acdev', 'bin')].join(delimiter) }
const run = (command, args, cwd) => {
  const { status, error } = spawnSync(command, args, { cwd, env, stdio: 'inherit' })
  if (error?.code === 'ENOENT') fail(`${command} is not installed`)
  if (status !== 0) fail(`${command} ${args.join(' ')} failed`)
}

for (const project of ['approve', 'desktop']) {
  if (!existsSync(join(here, project, 'node_modules'))) run('npm', ['ci', '--no-audit', '--no-fund'], join(here, project))
}
if (values.j8) {
  const { runOnJ8 } = await import('./j8.js') // after npm ci: it uses the desktop's build tools
  process.exit(await runOnJ8({ acdev: values.j8, tabby: values.tabby, scenario: values.scenario ?? 'clean', headless: values.headless }).catch(error => fail(error.message)))
}
const out = join(here, 'desktop', 'out')
rmSync(out, { recursive: true, force: true })
run('acdev', ['build', '--out', out], join(here, 'desktop'))
try { addTabby(values.tabby, out) } catch (error) { fail(error.message) }
const session = spawn('acdev', ['dev', join(here, 'approve'), out, ...(values.headless ? ['--headless'] : [])], { cwd: here, env, stdio: 'inherit' })
for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => session.kill(signal))
session.on('exit', code => process.exit(code ?? 1))
