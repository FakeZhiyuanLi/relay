// Runs the approval app on acdev 2.x, whose pages run on j8. macOS only, and with a practice day of its own only:
// there any script in a page can read files and start programs as you (0x00-Community/libacde#107). So acdev runs in a
// macOS sandbox (sandbox.js). Each run has a new folder, of which the sandbox may write only `box`: what a page leaves
// behind cannot change a later run.
import { execFileSync } from 'node:child_process'
import { cpSync, existsSync, mkdirSync, mkdtempSync, realpathSync, rmSync, writeFileSync } from 'node:fs'
import { createServer } from 'node:net'
import { homedir, tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

import { plainLine, Processes, show } from './processes.js'
import { ACDEV_SETTINGS, AUTOFILL_SETTING, boxed, sandboxProfile } from './sandbox.js'

const here = dirname(realpathSync(fileURLToPath(import.meta.url)))
const relay = dirname(here)
const PAGE_ORIGIN = 'http://acde.local' // where acdev serves every page from

function freePort () {
  return new Promise((resolve, reject) => {
    const server = createServer().once('error', reject)
    server.listen(0, '127.0.0.1', () => { const { port } = server.address(); server.close(() => resolve(port)) })
  })
}

/** Whether AutoFill is off for acdev's windows; see AUTOFILL_SETTING. */
function autofillIsOff () {
  try {
    return execFileSync('/usr/bin/defaults', ['read', ACDEV_SETTINGS, AUTOFILL_SETTING], { encoding: 'utf8', stdio: ['ignore', 'pipe', 'ignore'] }).trim() === '0'
  } catch { return false }
}

/** Resolves once the practice day's hub listens. */
function listening (day) {
  return new Promise((resolve, reject) => {
    show(day, line => { if (line.includes(' on http://')) resolve() })
    day.ended.then(() => reject(new Error(day.problem ?? 'the practice day did not start')))
  })
}

export async function runOnJ8 ({ acdev: given, scenario, headless, j8Hub }) {
  if (process.platform !== 'darwin') throw new Error('the j8 build runs on macOS only, in its sandbox')
  if (!existsSync(given)) throw new Error(`${given} does not exist`)
  if (!existsSync(join(relay, 'relay', 'practice.py'))) throw new Error(`${relay} is not a copy of relay: the practice day runs from it`)
  if (!headless && !autofillIsOff()) {
    throw new Error('macOS AutoFill is on for acdev, which floods the terminal with errors in the sandbox. Turn it off once on this Mac:\n' +
      `  defaults write ${ACDEV_SETTINGS} ${AUTOFILL_SETTING} -bool false`)
  }
  const acdev = realpathSync(given)
  const run = realpathSync(mkdtempSync(join(tmpdir(), 'relay-j8-')))
  const [app, appOut, practice, box] = ['app', 'app-out', 'practice', 'box'].map(part => join(run, part))
  for (const folder of [app, join(box, 'home'), join(box, 'tmp')]) mkdirSync(folder, { recursive: true, mode: 0o700 })

  const processes = new Processes()
  for (const signal of ['SIGINT', 'SIGTERM', 'SIGHUP']) process.on(signal, processes.stop)
  for (const output of [process.stdout, process.stderr]) output.on('error', processes.stop) // nobody reads it any more
  try {
    const port = await freePort()
    const devtools = process.env.RELAY_J8_DEVTOOLS === '1'
    // Not the practice day's folder: it holds the tokens of the agents and the person.
    const limits = { home: realpathSync(homedir()), read: [appOut, acdev], port, devtools }
    const env = {
      HOME: join(box, 'home'), TMPDIR: join(box, 'tmp'), PATH: '/usr/bin:/bin:/usr/sbin:/sbin',
      LANG: 'en_US.UTF-8', ACDEV_NO_UPDATE_CHECK: '1',
      ...(headless ? { ACDE_HEADLESS: '1' } : {}), ...(devtools ? { ACDE_DEV: join(box, 'dev.sock') } : {})
    }
    /** For the builds: nothing of a page runs yet, so these may write the whole folder. */
    const build = async (...args) => {
      const child = processes.start(...boxed(sandboxProfile({ ...limits, write: [run] }), [acdev, ...args]), { cwd: box, env })
      let output = ''
      for (const stream of [child.stdout, child.stderr]) stream.on('data', data => { output += data })
      const code = await child.ended
      processes.check()
      if (code !== 0) throw new Error(`acdev ${args[0]} failed: ${child.problem ?? output.trim().split('\n').map(plainLine).join('\n')}`)
      return output.trim()
    }
    const version = await build('--version')
    if (!version.startsWith('acdev 2.')) throw new Error(`${given} is ${version}; the j8 build needs acdev 2.x (tested with 2.2.1 and 2.2.2)`)

    // The app: the same page and logic, with j8/api.js in place of the backend.
    for (const part of ['index.html', 'icon.svg', 'lib', 'src']) cpSync(join(here, 'approve', part), join(app, 'web', part), { recursive: true })
    cpSync(join(here, 'approve', 'j8', 'acde.config.jsonc'), join(app, 'acde.config.jsonc'))
    cpSync(join(here, 'approve', 'j8', 'api.js'), join(app, 'web', 'src', 'api.js'))
    writeFileSync(join(app, 'package.json'), '{ "name": "relay-approve", "private": true, "type": "module" }\n')
    await build('build', app, '--web-root', 'web', '--out', appOut)

    const day = processes.start('python3', ['-u', '-m', 'relay', 'practice', '--scenario', scenario, '--listen', `127.0.0.1:${port}`,
      '--dir', practice, '--page-origin', PAGE_ORIGIN, ...(j8Hub ? ['--j8-hub'] : [])], { cwd: relay })
    await listening(day)
    execFileSync('python3', ['-m', 'relay', '--config', join(practice, 'relay.toml'), 'app-config', '--out', join(appOut, 'web', 'settings.json')],
      { cwd: relay, stdio: ['ignore', 'ignore', 'inherit'] })
    if (devtools) console.log(`relay apps: acdev's debugger is on, at ${env.ACDE_DEV}`)
    console.log(`relay apps: running on ${version}, whose pages run on j8. Close the window to end the practice day.`)
    const session = processes.start(...boxed(sandboxProfile({ ...limits, write: [box], only: acdev }), [acdev, 'runtime', 'app', appOut]), { cwd: box, env })
    show(session)
    day.ended.then(processes.stop)
    return await session.ended
  } finally {
    await processes.end()
    // Not `box`: a program the page left behind could still be swapping its folders. macOS clears it within days.
    for (const folder of [app, appOut, practice]) rmSync(folder, { recursive: true, force: true })
  }
}
