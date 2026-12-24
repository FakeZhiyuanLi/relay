// Each machine's result code for the approval app: report.py's machine_result, machine_results and _rollback_state.
import { get, has, is_dict, set, truthy } from './py.js';

const RESULTS = ['after_skip', 'rollback_failed', 'rollback_closed', 'rollback_impossible', 'rolled_back', 'done', 'failed',
  'down', 'awaiting_check', 'lost', 'skipped_down', 'skipped', 'pending'];
const ROLLBACK_BACK_CHANGES = { rolled_back: 'rolled_back', rollback_failed: 'failed', rollback_impossible: 'impossible' };
const AFTER_ROLLBACK = { failed: 'rollback_failed', closed_by_person: 'rollback_closed', impossible: 'rollback_impossible' };

function machine_result(phase, after_skip, rollbacks, rollback, skipped_down) {
  if (phase === 'done') {
    if (after_skip) return 'after_skip';
    return get(AFTER_ROLLBACK, rollback || '') || (rollbacks ? 'rolled_back' : 'done');
  }
  if (phase === 'skipped') return get({ lost: 'lost', down: 'skipped_down' }, skipped_down || '', 'skipped');
  return RESULTS.includes(phase) ? phase : 'pending';
}

/** The codes for a state summary. */
export function machine_results(store, run, state) {
  const out = {};
  for (const [name, phase] of Object.entries(state.phases)) {
    const rollbacks = get(state.rollbacks, name, 0);
    let rollback = null;
    if (phase === 'done' && rollbacks) {
      const backs = store.messages(run).filter((m) => m.type === 'back' && m.from === name);
      rollback = rollback_state(store, run, name, backs);
    }
    set(out, name, machine_result(phase, state.after_skip.includes(name), rollbacks, rollback, get(state.skipped_down, name)));
  }
  return out;
}

/** How the machine's last real rollback ended, from its agent's own records, else from its newest back. */
function rollback_state(store, run, name, backs) {
  let state = null, closed = false;
  for (const r of store.actions(run, name)) {
    const res = is_dict(r.result) ? r.result : {};
    const ok = get(res, 'ok', true) !== false;
    if (r.action === 'close_change') {
      if (state === 'failed' && truthy(r.ok) && ok) closed = true;
      continue;
    }
    if (r.action !== 'rollback' || truthy(res.dry_run) || res.error === 'nothing_to_roll_back') continue;
    closed = false;
    if (truthy(res.person_step)) state = 'impossible';
    else state = truthy(get(r, 'ok', true)) && ok ? 'rolled_back' : 'failed';
  }
  if (state === 'failed' && closed) return 'closed_by_person';
  if (state !== null) return state;
  for (const { data } of [...backs].reverse()) {
    if (data.facts_from === 'relay records' && data.dry_run !== true && has(ROLLBACK_BACK_CHANGES, data.change)) {
      return ROLLBACK_BACK_CHANGES[data.change];
    }
  }
  return null;
}
