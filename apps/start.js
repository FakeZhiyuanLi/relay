#!/usr/bin/env node
// Builds relay's desktop with Tabby in it and runs it with the approval app.
//   node start.js --tabby PATH/tabby-acde-v1.0.238-acde.2.tar.gz [--headless]
import { spawn, spawnSync } from 'node:child_process'
import { existsSync, rmSync } from 'node:fs'
import { homedir } from 'node:os'
import { delimiter, dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { parseArgs } from 'node:util'

import { addTabby, RELEASE } from './desktop/tabby.js'

const here = dirname(fileURLToPath(import.meta.url))
const { values } = parseArgs({ options: { tabby: { type: 'string' }, headless: { type: 'boolean', default: false } } })
const fail = message => { console.error(`relay apps: ${message}`); process.exit(1) }
if (!values.tabby || !existsSync(values.tabby)) fail(`give Tabby's release: --tabby PATH/${RELEASE}`)

const env = { ...process.env, PATH: [process.env.PATH, join(homedir(), '.acdev', 'bin')].join(delimiter) }
const run = (command, args, cwd) => {
  const { status, error } = spawnSync(command, args, { cwd, env, stdio: 'inherit' })
  if (error?.code === 'ENOENT') fail(`${command} is not installed`)
  if (status !== 0) fail(`${command} ${args.join(' ')} failed`)
}

for (const project of ['approve', 'desktop']) {
  if (!existsSync(join(here, project, 'node_modules'))) run('npm', ['ci', '--no-audit', '--no-fund'], join(here, project))
}
const out = join(here, 'desktop', 'out')
rmSync(out, { recursive: true, force: true })
run('acdev', ['build', '--out', out], join(here, 'desktop'))
try { addTabby(values.tabby, out) } catch (error) { fail(error.message) }
const session = spawn('acdev', ['dev', join(here, 'approve'), out, ...(values.headless ? ['--headless'] : [])], { cwd: here, env, stdio: 'inherit' })
for (const signal of ['SIGINT', 'SIGTERM']) process.on(signal, () => session.kill(signal))
session.on('exit', code => process.exit(code ?? 1))
