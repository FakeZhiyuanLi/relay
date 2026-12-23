// What the page asks for, answered from the hub. The backend uses it on acdev 1.x; on j8 the page does (see ../j8/).
import { answerCommand, approveCommand, RefusedCommand } from './command.js'
import { buildView } from './view.js'

export async function currentView (hub) {
  const state = await hub.state()
  return buildView(state, await hub.messages(state.run))
}

/** The command for Tabby. `kind` is "approve" or "answer". */
export async function commandFor (kind, settings, hub, asked) {
  const state = await hub.state() // checked against the hub as it is now, not as the page last saw it
  if (asked.run !== state.run) throw new RefusedCommand('the hub started another run: read the new plan first')
  return (kind === 'approve' ? approveCommand : answerCommand)(settings, state, asked)
}
