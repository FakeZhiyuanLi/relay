// Takes the place of src/api.js in the j8 build. A backend on acdev 2.x has no network, so the page reads the hub
// itself, with the settings `apps/j8.js` wrote for this practice day.
import { checkSettings } from '../lib/command.js'
import { Hub, HubProblem } from '../lib/hub.js'
import { commandFor, currentView } from '../lib/service.js'

let connection = null

async function connect () {
  if (!connection) {
    const settings = checkSettings(await (await fetch(new URL('../settings.json', import.meta.url))).json())
    connection = { settings, hub: new Hub(settings) }
  }
  return connection
}

export async function view () {
  const now = await currentView((await connect()).hub)
  // On acdev 2.x any script in a page can use the whole computer (0x00-Community/libacde#107).
  if (!now.practice) throw new HubProblem('The j8 build is for practice days only.')
  return now
}

export async function command (kind, asked) {
  const { settings, hub } = await connect()
  return commandFor(kind, settings, hub, asked)
}
