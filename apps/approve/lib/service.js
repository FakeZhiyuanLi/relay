// What the page asks for. The backend uses it on acdev 1.x; on j8 the page does (see ../j8/).
import { answer, approval, Refused } from './request.js'
import { buildView } from './view.js'

export async function currentView (hub) {
  const state = await hub.state()
  return buildView(state, await hub.messages(state.run))
}

/** Sends what the person confirmed. `kind` is "approve" or "answer". */
export async function send (kind, hub, asked) {
  const state = await hub.state() // checked against the hub as it is now, not as the page last saw it
  if (asked.run !== state.run) throw new Refused('the hub started another run: read the new plan first')
  await hub.send(kind, (kind === 'approve' ? approval : answer)(state, asked))
}
