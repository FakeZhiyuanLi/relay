// The programs one command starts and ends together (see j8.js).
import { spawn } from 'node:child_process'
import { createInterface } from 'node:readline'

/** A line of output, without the control characters that could drive your terminal. */
export function plainLine (line) {
  return line.replace(/[^\P{C}\t]/gu, '')
}

function signalGroup (child, signal) {
  try { process.kill(-child.pid, signal) } catch (error) {
    if (error.code !== 'ESRCH' && error.code !== 'EPERM') throw error // EPERM: only a finished program is left in it
  }
}

/** Each program is a group of its own, apart from your terminal. `stop` ends them all, with force after `killAfterMs`,
 * and from then on nothing new starts. */
export class Processes {
  #running = new Set()
  #stopping = false

  constructor (killAfterMs = 5000) {
    this.killAfterMs = killAfterMs
    this.stop = this.stop.bind(this)
  }

  /** Starts one. Its `ended` resolves with its exit code, also when something it left behind still holds its output. */
  start (command, args, options) {
    this.check()
    const child = spawn(command, args, { ...options, detached: true, stdio: ['ignore', 'pipe', 'pipe'] })
    this.#running.add(child)
    child.ended = new Promise(resolve => {
      child.once('error', error => { child.problem = error.message; resolve(1) })
      child.once('exit', code => {
        signalGroup(child, 'SIGKILL')
        const done = () => { clearTimeout(timer); child.stdout.destroy(); child.stderr.destroy(); resolve(code ?? 1) }
        const timer = setTimeout(done, 500)
        child.once('close', done)
      })
    }).finally(() => this.#running.delete(child))
    return child
  }

  stop () {
    if (this.#stopping) return
    this.#stopping = true
    for (const child of this.#running) signalGroup(child, 'SIGTERM')
    setTimeout(() => { for (const child of this.#running) signalGroup(child, 'SIGKILL') }, this.killAfterMs).unref()
  }

  check () {
    if (this.#stopping) throw new Error('stopped')
  }

  async end () {
    this.stop()
    await Promise.all([...this.#running].map(child => child.ended))
  }
}

/** Shows what it prints; `seen` gets each line of its standard output too. */
export function show (child, seen = () => {}) {
  createInterface({ input: child.stdout }).on('line', line => { console.log(plainLine(line)); seen(line) })
  createInterface({ input: child.stderr }).on('line', line => console.error(plainLine(line)))
}
