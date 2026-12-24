// Turns the hub's state and its newest approval request into what the page shows.

const FINAL = new Set(['done', 'skipped'])
const UNFINISHED = new Set(['down', 'awaiting_check', 'failed'])

/** Whether the hub takes an approval now. A proposal after the request replaces the plan until the agents ask again. */
const waits = state => !state.approved && Number.isInteger(state.approve_requested) && state.approve_requested === state.version

function status (state) {
  if (state.stopped) return 'stopped'
  if (state.approved) return Object.values(state.phases).every(p => FINAL.has(p)) ? 'finished' : 'running'
  return waits(state) ? 'approve' : 'negotiating'
}

const RESULTS = { // the hub's result for each machine (relay/report.py, RESULTS), in the page's words
  pending: ['Waiting for its turn', ''],
  down: ['Updating now', 'now'],
  awaiting_check: ['Being checked by another machine', 'now'],
  failed: ['Its check failed', 'bad'],
  done: ['Done', 'done'],
  after_skip: ['Came back after it was skipped: its updates may be missing', 'bad'],
  rolled_back: ['Went back to its old versions: updates still pending', 'bad'],
  rollback_failed: ['Working, but going back failed: its change is still open', 'bad'],
  rollback_closed: ['Working; going back failed and you finished it by hand', 'bad'],
  rollback_impossible: ['Working, but it could not go back: the new versions stay', 'bad'],
  lost: ['Skipped while down: it could not be reached', 'bad'],
  skipped_down: ['Skipped while down: it has not reported back', 'bad'],
  skipped: ['Skipped today', '']
}

/** What a machine is doing, as [text, kind]. "bad" means it needs a look, also after the day. */
function progress (state, machine) {
  const result = state.results?.[machine] ?? state.phases[machine]
  if (state.stopped && UNFINISHED.has(result)) return ['Was not finished when the run stopped', 'bad']
  if (state.stopped && result === 'pending') return ['Not started', '']
  if (result === 'down' && state.down_reason?.[machine] === 'rollback') return ['Going back to its old versions', 'bad']
  if (result === 'skipped' && state.down_since?.[machine]) return ['Skipped after its update began', 'bad']
  return RESULTS[result] ?? [String(result), '']
}

/** The machines whose agents say they only rehearse, and those that say they do not. */
function modes (state) {
  const that = dry => Object.keys(state.phases).filter(m => state.survey_facts?.[m]?.dry_run === dry)
  return { dry: that(true), real: that(false), all: Object.keys(state.phases).length }
}

export function buildView (state, messages) {
  const now = status(state)
  const version = state.approved ?? (waits(state) ? state.approve_requested : null)
  const request = messages.findLast(m => m.type === 'approve_request' && m.data?.version === version)
  const brief = request?.data?.machines ?? {}
  const allowed = new Set(state.allow_reboot ?? [])
  const blocked = new Set(state.reboot_blocked ?? [])
  const helps = new Map(messages.filter(m => m.type === 'help').map(m => [m.id, m]))
  const scheduled = new Set(state.schedule.map(row => row.machine))
  const rows = [...state.schedule, ...Object.keys(state.phases).filter(m => !scheduled.has(m)).map(machine => ({ slot: null, machine }))]

  /** Before approval the request's time; after it the hub's current one, for a machine that is not finished. */
  const time = (row, facts) => {
    if (now === 'approve') return facts.projected ?? null
    if (now !== 'running' || FINAL.has(state.phases[row.machine])) return null
    return row.projected_start && row.projected_end ? `${row.projected_start}-${row.projected_end}` : null
  }

  const slots = rows.map(row => {
    const facts = brief[row.machine] ?? {}
    const [text, kind] = progress(state, row.machine)
    return {
      slot: row.slot,
      machine: row.machine,
      done: state.phases[row.machine] === 'done' && kind !== 'bad',
      progress: { text, kind },
      production: facts.production === true,
      time: time(row, facts),
      opens: facts.opens ?? null,
      known: row.machine in brief,
      // After a failed list, a count or "no restart" is not the machine's truth.
      updates: facts.list_error ? null : facts.updates ?? null,
      reboot: facts.list_error && !facts.reboot_expected ? null : facts.reboot_expected ?? null,
      problems: [
        facts.list_error && `Its update list failed: ${facts.list_error}`,
        facts.priv_error && `Its update tool reported a problem: ${facts.priv_error}`,
        facts.guests_unknown?.length && `Its containers could not all be checked: ${facts.guests_unknown.join(', ')}`
      ].filter(Boolean),
      // Worked out for the times in the request, so they say nothing once the day runs.
      overlaps: now !== 'approve' ? [] : (facts.job_overlaps ?? []).map(j => `${j.job} ${j.window} UTC${j.needs_machine ? ', which needs this machine' : ''}`),
      blocked: blocked.has(row.machine) && !allowed.has(row.machine),
      guests: Array.isArray(facts.guests) ? facts.guests.map(String) : []
    }
  })
  return {
    run: state.run,
    practice: String(state.run).startsWith('practice-'),
    modes: modes(state),
    status: now,
    version,
    slots,
    attention: slots.filter(s => s.progress.kind === 'bad').map(s => s.machine),
    warnings: request?.data?.warnings ?? [],
    services: Object.entries(state.services ?? {}).map(([name, s]) => ({ name, home: s.home, host: s.host })),
    helps: (state.stopped ? [] : state.helps ?? []).map(h => ({
      id: h.id,
      machine: h.machine ?? null,
      from: helps.get(h.id)?.from ?? null,
      body: helps.get(h.id)?.body ?? '',
      decisions: h.decisions ?? [],
      reboot: h.reason === 'agent' && (h.guests ?? []).length > 0
    }))
  }
}
