// The page. Everything the hub or a model wrote goes in as text, never as HTML.
import { open } from 'acde:open'

const REFRESH_MS = 1500
const byId = id => document.getElementById(id)
const DECISIONS = { wait: 'Wait longer', skip: 'Skip for today', down: 'Let its services go down' }

let view = null
let drawnPlan = ''
let noteHelp = null // the question the note is about
const helpCards = new Map() // help id -> its card, kept while it is open so a half-typed answer survives
const allowed = new Set() // machines whose reboot the person ticked, for the version on screen

function el (tag, className, text) {
  const node = document.createElement(tag)
  if (className) node.className = className
  if (text !== undefined) node.textContent = text
  return node
}

const plural = (n, word) => `${n} ${word}${n === 1 ? '' : 's'}`

function headline () {
  const done = `${view.slots.filter(s => s.done).length} of ${view.slots.length} machines done.`
  const look = view.attention.length ? ` Needs a look: ${view.attention.join(', ')}.` : ''
  const waiting = view.helps.length ? ` ${plural(view.helps.length, 'question')} for you.` : ''
  return {
    negotiating: ['The agents are working out a plan', 'You will be asked to approve it here.'],
    approve: [`Approve plan ${view.version}?`, 'The agents agreed on this order. Nothing changes until you approve.'],
    running: ['The plan is approved and running', done + look + waiting],
    finished: ['The day is finished', done + look],
    stopped: ['This run was stopped', 'No agent will do anything more.' + look]
  }[view.status]
}

/** Which kind of day this is, when it is not a real one. */
function rehearsal () {
  if (view.practice) return 'Practice day: no real machine is touched. '
  const { dry, real, all } = view.modes
  if (dry.length === 0) return ''
  if (dry.length === all) return 'Dry run: nothing is installed or restarted. '
  return `Dry run on ${dry.join(', ')}. ${real.length ? `Real on ${real.join(', ')}. ` : ''}`
}

/** Asks the backend for the command, then has Tabby type it. Tabby never presses Enter. */
async function stage (path, body, title) {
  setNote('Opening Tabby…', body.help)
  try {
    const answer = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ run: view.run, ...body }) })
    const { command, error } = await answer.json()
    if (!answer.ok) throw new Error(error)
    await open('tabby', { kind: 'run', command, title })
    setNote('Sent to Tabby. Read the command there, then press Enter to go ahead. If it is not there, press the button again.', body.help)
  } catch (error) {
    setNote(`Not sent: ${error.message}`, body.help)
  }
}

function setNote (text, help = null) { noteHelp = help; byId('note').textContent = text }

function slotCard (slot) {
  const card = el('div', 'card slot')
  card.append(el('div', 'number', slot.slot === null ? '–' : String(slot.slot)))
  const facts = el('div', 'facts')
  facts.append(el('div', 'name', slot.machine + (slot.production ? ' (production)' : '')))
  const updates = slot.updates === null ? 'updates unknown' : plural(slot.updates, 'update')
  const reboot = slot.reboot === null ? 'restart unknown' : slot.reboot ? 'restarts' : 'no restart'
  if (slot.known) facts.append(el('div', 'detail', [slot.time && `${view.status === 'approve' ? '' : 'Expected '}${slot.time} UTC`, updates, reboot].filter(Boolean).join(' · ')))
  for (const text of slot.problems) facts.append(el('div', 'warn', `${text}.`))
  if (slot.opens && view.status === 'approve') facts.append(el('div', 'detail', `Starts ${slot.opens}.`))
  for (const text of slot.overlaps) facts.append(el('div', 'warn', `Overlaps ${text}.`))
  if (slot.blocked && view.status === 'approve') {
    const label = el('label', 'allow')
    const box = el('input')
    box.type = 'checkbox'
    box.checked = allowed.has(slot.machine)
    box.addEventListener('change', () => { box.checked ? allowed.add(slot.machine) : allowed.delete(slot.machine) })
    label.append(box, ` Allow it to restart while ${slot.guests.join(', ') || 'its containers'} ${slot.guests.length === 1 ? 'is' : 'are'} running`)
    facts.append(el('div', 'warn', 'It will not update unless you allow this:'), label)
  }
  card.append(facts)
  if (view.status !== 'approve') {
    card.append(el('div', `phase ${slot.progress.kind}`, slot.progress.text))
  }
  return card
}

function helpCard (help) {
  const card = el('div', 'card help')
  card.append(el('h2', '', `Question ${help.id}${help.from ? ` from ${help.from === 'channel' ? 'the hub' : help.from}` : ''}`), el('p', 'body', help.body))
  const choices = el('div', 'choices')
  const input = help.decisions.length ? null : el('input')
  const send = (label, extra) => {
    const button = el('button', '', label)
    button.type = 'button'
    button.addEventListener('click', () => stage('/api/answer', { help: help.id, ...extra() }, `relay: answer ${help.id}`))
    choices.append(button)
  }
  for (const decision of help.decisions) send(DECISIONS[decision] ?? decision, () => ({ decision }))
  if (help.reboot) send('Allow the restart', () => ({ allowReboot: true, text: input.value }))
  if (input) {
    input.type = 'text'
    input.maxLength = 500
    input.setAttribute('aria-label', `Your answer to question ${help.id}`)
    choices.prepend(input)
    send('Answer in Tabby', () => ({ text: input.value }))
  }
  card.append(choices)
  return card
}

function drawHelps () {
  const open = new Set(view.helps.map(h => h.id))
  for (const [id, card] of helpCards) if (!open.has(id)) { card.remove(); helpCards.delete(id) }
  if (noteHelp !== null && !open.has(noteHelp)) setNote('')
  for (const help of view.helps) {
    if (helpCards.has(help.id)) continue
    const card = helpCard(help)
    helpCards.set(help.id, card)
    byId('helps').append(card)
  }
}

function draw () {
  const [title, summary] = headline()
  byId('title').textContent = title
  byId('summary').textContent = rehearsal() + summary
  drawHelps()
  byId('review').hidden = view.status !== 'approve'
  byId('footer').hidden = view.status !== 'approve' && view.helps.length === 0
  const plan = JSON.stringify([view.status, view.version, view.warnings, view.slots, view.services])
  if (plan === drawnPlan) return // leave the focus where it is
  drawnPlan = plan
  const warnings = view.status === 'approve' ? view.warnings.map(w => el('div', 'card warn', w)) : []
  const services = view.services.map(s => el('div', 'detail', `${s.name} runs on ${s.host}${s.host === s.home ? '' : ` (its home is ${s.home})`}`))
  byId('plan').replaceChildren(...warnings, ...view.slots.map(slotCard), ...(services.length ? [el('h2', '', 'Services'), ...services] : []))
}

async function refresh () {
  try {
    const answer = await fetch('/api/view', { cache: 'no-store' })
    const next = await answer.json()
    if (!answer.ok) throw new Error(next.error)
    if (view && view.run !== next.run) { byId('helps').replaceChildren(); helpCards.clear() }
    if (view && (view.run !== next.run || view.version !== next.version || view.status !== next.status)) { allowed.clear(); drawnPlan = ''; setNote('') }
    view = next
    draw()
    byId('problem').hidden = true
    byId('review').disabled = false
  } catch (error) {
    byId('problem').textContent = error.message
    byId('problem').hidden = false
    byId('review').disabled = true
    if (!view) byId('title').textContent = 'Not connected to relay'
  } finally {
    setTimeout(refresh, REFRESH_MS)
  }
}

byId('review').addEventListener('click', () => stage('/api/approve', { version: view.version, allowReboot: [...allowed] }, `relay: approve plan ${view.version}`))
refresh()
