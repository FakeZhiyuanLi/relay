// Takes the place of src/api.js in the j8 build. A backend on acdev 2.x has no network, so the page asks the hub
// itself, with the settings `apps/j8.js` wrote for this practice day.
import { Hub, HubProblem } from '../lib/hub.js'
import { checkSettings } from '../lib/request.js'
import * as service from '../lib/service.js'

let hub = null

async function connect () {
  hub ??= new Hub(checkSettings(await (await fetch(new URL('../settings.json', import.meta.url))).json()))
  return hub
}

/** On acdev 2.x any script in a page can use the whole computer (0x00-Community/libacde#107). */
function practiceOnly (run) {
  if (!String(run).startsWith('practice-')) throw new HubProblem('The j8 build is for practice days only.')
}

export async function view () {
  const now = await service.currentView(await connect())
  practiceOnly(now.run)
  return now
}

export async function send (kind, asked) {
  practiceOnly(asked.run)
  await service.send(kind, await connect(), asked)
}
