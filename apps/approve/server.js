// The app's backend. It reads the hub and builds commands; it never approves or answers anything itself.
import { readFileSync, statSync } from 'node:fs'
import { homedir } from 'node:os'
import { join } from 'node:path'

import { answerCommand, approveCommand, checkSettings, RefusedCommand } from './lib/command.js'
import { Hub, HubProblem } from './lib/hub.js'
import { buildView } from './lib/view.js'

const SETTINGS = join(homedir(), '.config', 'relay', 'approve-app.json')
let loaded = null // { stamp, settings, hub }

/** The settings, read again whenever the file changes. */
function connection () {
  let info
  try { info = statSync(SETTINGS) } catch {
    throw new HubProblem(`Not set up yet: ${SETTINGS} is missing. Write it with \`relay app-config\` on the hub machine.`)
  }
  if (info.mode & 0o077) throw new HubProblem(`${SETTINGS} holds a token and other users can read it. Run: chmod 600 ${SETTINGS}`)
  const stamp = `${info.mtimeMs}-${info.ino}`
  if (loaded?.stamp !== stamp) {
    let settings
    try { settings = checkSettings(JSON.parse(readFileSync(SETTINGS, 'utf8'))) } catch (error) {
      throw new HubProblem(`${SETTINGS} is not valid: ${error instanceof RefusedCommand ? error.message : 'it is not JSON'}`)
    }
    loaded = { stamp, settings, hub: new Hub(settings) }
  }
  return loaded
}

async function answer (request) {
  const { pathname } = new URL(request.url)
  const { settings, hub } = connection()
  if (request.method === 'GET' && pathname === '/api/view') {
    const state = await hub.state()
    return Response.json(buildView(state, await hub.messages(state.run)))
  }
  if (request.method === 'POST' && (pathname === '/api/approve' || pathname === '/api/answer')) {
    const asked = await request.json().catch(() => null)
    if (!asked || typeof asked !== 'object') throw new RefusedCommand('the request is not JSON')
    const state = await hub.state() // checked against the hub as it is now, not as the page last saw it
    if (asked.run !== state.run) throw new RefusedCommand('the hub started another run: read the new plan first')
    const build = pathname === '/api/approve' ? approveCommand : answerCommand
    return Response.json({ command: build(settings, state, asked) })
  }
  return Response.json({ error: 'not found' }, { status: 404 })
}

export default {
  async fetch (request) {
    try { return await answer(request) } catch (error) {
      if (error instanceof RefusedCommand) return Response.json({ error: error.message }, { status: 409 })
      if (error instanceof HubProblem) return Response.json({ error: error.message }, { status: 503 })
      console.error(error)
      return Response.json({ error: 'The app hit an unexpected problem; its log has the details.' }, { status: 500 })
    }
  }
}
