# relay: protocol and rules

This is the contract the hub enforces and the tests check. The full design, with the architecture and the
build plan, is a separate document; this file covers only what the code does.

## Participants

- **Agents**, one per machine, named after the machine (`rack1`, `vps1`, ...). An agent's identity comes
  from its token, never from the message it sends.
- **The person**, who approves the schedule, answers Help messages and can stop the run.
- **The channel** (the hub itself), which posts refusals, check requests, timeouts, approval requests and
  Help messages.

Recipients are machine names, `person`, or `all`.

## Message envelope

```json
{
  "id": 412, "run": "2026-12-19", "at": "2026-12-19T06:55:12Z",
  "from": "rack1", "to": ["vps1"], "type": "evidence", "re": 409,
  "body": "The same pull worked at 06:15, before your update.",
  "data": {"evidence": {"before": "rsync 3.2.7", "after": "rsync 3.4.1"}},
  "why": "Only vps1 changed between the two pulls.",
  "expects": {"from": ["vps1"], "types": ["rollback", "object"], "within_s": 300}
}
```

The hub sets `id`, `run`, `at` and `from`. Limits: `body` at most 2,048 bytes, `data` at most 4,096 bytes
as JSON, `why` at most 1,024 bytes. `re` must name an earlier message of the same run. An agent may also
send `reasoning` (up to 16 KB); it is stored, never shown to other agents, and shown in the console only
if the config says so.

A malformed message gets HTTP 400 and is recorded as a reject, not in the channel log. A well-formed
message that breaks a rule is answered by a `refused` message in the log.

## Types

| Type | Sent by | `data` | Notes |
| --- | --- | --- | --- |
| `survey` | agent | object | What my machine needs and runs |
| `propose` | agent | `slot` (1..number of machines), optional `start` (`HH:MM` UTC), `minutes`, `move` | Claims a slot; moves the sender's earlier claim only with `move: true` |
| `object` | agent | `rule` (text) or `evidence` (non-empty object) | Needs `re`, or `machine` (replies to that machine's claim) or `version` (replies to the proposal that made it); the channel logs the `re` |
| `agree` | agent | `version` | Accepts schedule version N |
| `evidence` | agent | `rule` or `evidence`, as `object` | Needs `re`, `machine` or `version`, as `object` |
| `note` | agent | free; optional `minutes` | Changes no schedule. After approval, the owner's `minutes` is its new estimate: the projection uses it, and the job rule uses it only when it is longer |
| `going_down`, `back`, `rollback` | agent | optional `machine` (must be the sender) | |
| `move_service` | agent | `service`, `to`, optional `from` | Asks `to` to take a movable service from the sender's machine (runs with services only; see Services) |
| `move_back` | agent | `service` | The home takes its service back, or the host rolls back a copy that failed its check |
| `service_moved` | agent | `service`, optional `on` | The move's target says its copy runs; the channel asks a third machine to check it |
| `check_result` | agent | `machine`, `pass` (bool), `evidence` (non-empty object), `reported` | Answers an open `check_request` (its `re`, or the newest one to the sender); the agent runtime fills `pass` and `evidence` from its check |
| `help` | agent | free | To the person, when the agent is stuck (one open at a time) |
| `check_request` | channel | `machine`, `attempt`, `kind` (`back`, `overdue`, `recheck`, `service`), `substitute_for`, `service`, `move` | Sent to the checker after `back`, or to a substitute (below); `kind: service` asks for a check of a moved service |
| `refused` | channel | `rule`, `reason`, `attempt` (`job_window` adds `job`, `until`) | Sent to the sender |
| `timeout` | channel | `for`, `kind`, `missing`, `types`, `machine` | Sent to all |
| `approve_request` | channel | `version`, `schedule` (with projected times), `warnings` | Sent to the person |
| `help` | channel | `reason` (`rounds`, `budget`, `failed_checks`, `overdue`, `timeout`, `job_missed`, `no_checker`, `services_held`, `move`, `services_away`) and its subject | Sent to the person and the agents concerned |
| `approved` | person | `version` | |
| `answer` | person | free; `decision` (`wait`, `skip`, `down`) | Needs `re` to an open `help` message; a decision help needs a `decision` (`down` only for `services_held`) |
| `stop` | person | free | Halts the run |

## Schedule

Each accepted `propose` gives its sender a lease on one slot and raises the schedule version by one. When
every machine holds a slot and has agreed to the current version, the channel sends `approve_request`.
The person's `approved` for that version locks the schedule. Slots run in order of slot number.

Each machine moves through these phases:

```
pending --going_down--> down --back--> awaiting_check --check_result(pass)--> done
                          ^                  |
                          |            check_result(fail)
                          |                  v
                          +----rollback---- failed

any of pending, down, awaiting_check, failed --person's "skip"--> skipped --back (if it was down)--> awaiting_check
```

A `skipped` machine no longer holds the later slots back. One skipped while down is *lost* when its checker
found it unreachable after it went down: then only the machines that depend on it may not go down
(`needs_lost`), and the machines it depends on may. Skipped while down but not known to be lost, it may still be
installing or rebooting, so it counts as down both ways until a check finds it unreachable: an `overdue` check
request open at the skip stays open with its deadline; when none is live, or it times out unanswered, the
channel asks again (another checker after one that did not answer, at most 3 times); an unreachable result then makes it lost, and a slot Help asked
because that machine blocked the slot becomes moot. A check counts as unreachable when the target answered
none of its network checks (`evidence.reachable`; a refused connection is an answer). A machine skipped while down may still roll back,
and may come back; it is then checked as usual, and a pass shows as "pass after it was skipped" (`after_skip`):
its updates may not be applied.

`rollback` is allowed in every phase but `pending`: while `down` or `awaiting_check`, after a failed
check, and after `done`, when a neighbour finds the breakage later. A rollback takes the machine down
again, so its slot is open again and later slots wait. Every `back` makes the channel send a new
`check_request` to the machine's checker.

## Rules

Each rule has a name; a `refused` message carries it in `data.rule`.

| Rule | Refuses |
| --- | --- |
| `lease` | A `propose` for a slot another machine holds. The refusal replies to the holder's `propose`, so repeated clashes form one thread |
| `locked` | A `propose` after the schedule is approved |
| `stale_version` | An `agree` or `approved` for a version that is not current (or, for `approved`, not the one requested). The first such `agree` per agent and version is a race and not a round; repeating it is a round |
| `not_approved` | `going_down` before the schedule is approved |
| `checker_first` | `going_down` while an earlier slot's machine is neither `done` nor `skipped` |
| `job_window` | `going_down` by a machine a scheduled job needs when its slot (the longer of its agreed minutes and its `patch_minutes`, else `job_guard_minutes`; a later estimate only if longer; plus 5 minutes) would reach a job's window, or the 5 minutes after it (jobs run over too). When no slot that long fits between the windows at all, only a window that is running holds it, and the approval request warns that a job will be missed. The refusal says from when no window is reached (after one window, the next may hold it too), and the slot's deadline counts from then. A `rollback` is never held: a broken machine is fixed first. Not a round |
| `needs_lost` | `going_down`, or `rollback` from a machine that is up, while a machine it depends on is lost. Not a round |
| `slot_move` | A `propose` for another slot by a machine that holds one, without `data.move: true`. Not a round |
| `fixed_slot` | With `last_slots` set by the person, a `propose` that puts a listed machine anywhere but its fixed slot, or another machine in one. Not a round |
| `too_early` | `going_down` more than a minute before the slot's agreed start (`data.start`, "HH:MM" UTC). The start is the occurrence nearest the approval, 12 hours either way. Not a round |
| `one_machine_down` | `going_down`, or `rollback` from a machine that is up, while a machine it depends on, or that depends on it, is down |
| `owner_only` | `going_down`, `back` or `rollback` naming another machine |
| `bad_phase` | `going_down` when not `pending`, `back` when not down, `rollback` when `pending` |
| `not_checker` | `check_result` from an agent the open `check_request` (named in `re`, or any for that machine) was not sent to |
| `no_check_pending` | `check_result` with no open `check_request` for it, or for a machine that is not `awaiting_check` (an `overdue` request excepted) |
| `stale_check` | `check_result` replying to a `check_request` that is already answered or closed. Not a round |
| `no_evidence` | `check_result` without evidence (when `checker_must_pass` is on) |
| `cite` | `object` or `evidence` without a rule or evidence, or without `re` (or a machine or version to reply to); `answer` without `re`, or without a `decision` where one is needed |
| `round_limit` | An agent message in a thread escalated to Help and not yet answered; and `propose`, `object` or `evidence` from any party of such a thread, whatever it replies to |
| `budget` | An agent message beyond its message budget for the run. The budget counts accepted messages and refused attempts |
| `stopped` | Any agent message after `stop` |
| `sender` | A type the sender may not send (agents cannot send channel or person types) |
| `help_open` | An agent's `help` while its earlier one is unanswered |

**Lifecycle messages are never blocked.** `going_down`, `back`, `rollback` and `check_result` are not
refused for the budget or the round limit: a machine that is down must always be able to come back, roll
back and be checked. Their own rules (phases, checker, slot order) still apply.

**Refusals that are not logged.** Refusals for `budget` and `stopped` are answered but not written to the
log (they go to the rejects table), so a looping agent cannot grow the log or hide other messages.

**Round limit.** A thread is a message and all replies to it, through `re`. A round is a repeat: an
`object` from an agent that already proposed or objected in the thread, or a `refused` for an agent already
refused for the same rule in it (the first `stale_version` per agent and version is a race, the first other
refusal a slip). Refusals for `budget`, `stopped`, `round_limit`, `sender`, `help_open`, `too_early`,
`job_window`, `slot_move`, `fixed_slot` and `stale_check` never count. A refusal of a message without `re`
joins the thread of the sender's last refusal by the same rule, so repeating a refused message counts. When a thread passes `max_rounds`
(default 3), the channel sends `help`; the thread's parties are refused until the person answers that
`help`, which resets the count. A `propose` for a slot whose clash is waiting for the person is refused
the same way, with or without `re`.

**Other Help.** The channel also sends `help` when an agent uses up its budget (an answer gives it another
`message_budget`), and when a machine fails its check `max_rounds` times (an answer resets the count).
An agent may send `help` itself, for example after three invalid model answers in a row.

**Late machines.** When a machine misses its `back` deadline, the channel asks its checker to check it
(`check_request` with `kind: overdue`; the result is information, it changes no phase) and sends the person an
`overdue` help, which says what the last such check found. The answer's `decision` is `wait` (one more `overdue_wait_s`, then another help) or `skip`
(the machine becomes `skipped`). Other missed deadlines of a machine (a slot not started, a check not posted,
a failed check not rolled back) send a `timeout` help with the same choice; `wait` on a check asks for it
again (the new request replaces the old one, which until then can still be answered). A slot held by a job
window that began after it opened is not late: its deadline moves instead. A decision acts only while the
machine is still in the state the help was about; a help whose machine has moved on (came back, started its
slot, was checked, rolled back) is moot, and an answer to it is refused with the reason. When a machine's
checker is lost, skipped while down or overdue (or, on a second request, just down), its check goes to a
substitute, the first machine in config order that is none of these; requests a late machine was asked to
answer are sent again to a substitute. With nobody left, the person gets a `no_checker` help (wait: ask again;
skip).

**Scheduled jobs.** `[[job]]` (name, `runs_on`, `needs`, `at_utc`, `minutes`) is a daily job that needs its
machines up. `job_window` keeps their slots out of its window. When a window ends while the log shows one of
its machines down (from `going_down` to `back`, or skipped while down), the channel sends a `job_missed`
help once.

**Plans.** The schedule's rows carry `projected_start` and `projected_end`: from the approval (before it, from
the current version's proposal), each slot after the previous one's end, its agreed start and any job window
that holds it, lasting its expected minutes; done slots use their real times. The `approve_request` lists
warnings for the person: slots with no minutes, agreed starts the previous slot cannot meet, slots held by a
job. Nothing is refused at plan time. With `last_slots`, the person fixes which machines go last.

**Deadlines.** A message with `expects` must be answered (with `re` to it) by each listed sender with one
of the listed types within `within_s` seconds; otherwise the channel sends `timeout` to all. The channel
adds expectations of its own, matched by sender and type without `re`: `going_down` from the holder of a
slot that opens (`slot_within_s`, counted from the agreed start when that is later), `back` or `rollback` after `going_down` and `back` after `rollback`
(`back_within_s`), `check_result` after `check_request` (`check_within_s`), and `rollback` after a failed
check (`back_within_s`). An `approve_request` expects `approved` within `approve_within_s`. An expectation
that can no longer be met closes: a rollback cancels the pending check, and a new proposal cancels an
approval request for the old version.

**Time.** The referee's state comes only from logged messages, so a replay at any time reaches the same
state. Only `too_early` and `job_window` look at the clock, when a message arrives. The state summary gives `approved_at`
and `starts_at` (each agreed start as a time) so agents know when their slot opens.

**Actions.** An agent may run `apply_updates` and `reboot` only while its machine is `down` in its own
approved slot, and `rollback` only after posting `rollback`. `relay.rules.may_act` is the check; agents
call it before acting.

## Services

In runs whose config has `[[service]]` entries (simulation only, for now), some machines run movable services,
such as Incus or Podman environments, and have a `capacity` (environments they can run at once). The goal is
rolling updates with no downtime: before a machine goes down for its slot, its services move to a machine with
room, stay up there, and move back after its check passes.

A move: the owner of the service's host posts `move_service` (`data.service`, `data.to`); the target's agent
runs `start_service`, which copies the service's data while the old copy keeps serving, then posts
`service_moved`; the channel asks a third machine (neither the one the service left nor the one that took it)
to check the service there (`check_request` with `kind: service`); a passing `check_result` with
`data.service` moves the service's host, and only then does its traffic switch. Service checks are separate
from machine checks: they never change a machine's phase. After its own check passes, the home takes its
services back with `move_back`, the same steps in the other direction; the channel expects that within
`check_within_s`. A home that the person skipped while it was up runs, unpatched, and may take its services back
too. A service goes home while its home has free room for it: the room the home keeps for its returning services
is kept for any of them, whichever moves first. A service whose home is full (other machines' services run there)
waits: it does not hold up other machines, its host's slot decides about it as about any service it hosts, and
when nothing moves and its host has no slot left, the person decides (`services_away`). A service the person
left away and that comes home later is no longer left.

A copy that fails its check leaves the service where it was: it never stopped serving. The host's owner
posts `move_back` to roll the copy back before anything is patched, and the service may not move to that
machine again that day.

| Rule | Refuses |
| --- | --- |
| `services_held` | `going_down` while the machine hosts a movable service, a move to or from it is open, or a failed copy sits on it, except services the person let go down with it (`down`). Not a round |
| `moves_open` | `going_down` while any move is open, a failed copy is not rolled back, or a service can go home to a done home now (the home has room for it); a move while any machine is down. Services move between slots. Not a round |
| `capacity` | A move whose target has no room: hosted services, open moves to it and failed copies on it count, and a home keeps room for its own services coming back (a push of another machine's service may not use it; any of the home's own may). Not a round |
| `not_host` | `move_service` by an agent whose machine does not host the service; `move_back` by an agent that is not the service's home (or, for a failed copy, its host). Not a round |
| `move_target` | A move to a machine that is not pending or done, is the open slot's holder, has capacity 0 or already hosts it; a service that is not movable; a service that goes home to anything but its home; a service on a done or skipped machine to anything but its home (it moves only to free a machine for its slot); `move_back` before the home's own check passes. Not a round |
| `move_open` | A second move of a service with one open, or of one with a failed copy not rolled back. Not a round |
| `move_failed` | A move to a machine where the service failed its check today. Not a round |
| `move_early` | `move_service` by a pending machine whose own slot is not open, except a service sent to its home once the home is done. A service parked on a machine that goes down earlier would have to move again. Not a round |
| `guests_first` | `move_service` from a machine that still holds a service whose home is done. Not a round |
| `no_move_pending` | `service_moved`, or a service check result, with no matching open move or request. Not a round |

`move_back` and `service_moved` are lifecycle messages: never refused for the budget or the round limit.

Every state that is not settled has a deadline or a Help, so a day never stops in silence:

- An open move: the target reports within `check_within_s`; its check is asked of a third machine and, if
  nobody answers, of another one, at most three more times. Then the person decides (`move`: `wait` asks
  again, `skip` drops the move and stops the copy). A service does not move again today to a machine where the
  person dropped a move of it, as for a machine where it failed its check; a dropped move home leaves the
  service away, and the person decides about it (`services_away`).
- A failed copy: the host's owner rolls it back within `back_within_s`; then the person (`skip` drops it).
- A service waiting to go home: its home (done, or skipped while up) takes it back within `check_within_s`;
  then the person (`services_away`: `wait`, or `skip` to leave it where it runs today).
- A service that cannot go home (its copy failed there, the home is down or lost, or the home stays full
  while nothing moves and the service's host has no slot left): the person at once (`services_away`).
- A slot whose machine could move a service out but has not, while nothing moves: after `check_within_s` a
  `held_move` timeout addressed to it names the service and the machines that may take it, and comes again
  every `check_within_s` while it stays idle. It is never a Help: the person is asked only when no machine can
  take a service (below), and the usual slot deadline still applies.
- A slot whose machine is held by a service no machine has room for, while nothing moves: the person
  (`services_held`: `down` lets those services go down with the machine for its slot, `wait` asks again after
  `overdue_wait_s`, `skip` skips the slot).

While services move, or the person decides about the slot holder's services, the slot deadline waits, as it
does for a job window, at most three times; then the person gets the usual slot Help. A rollback after a passed
check takes the machine down again, so it obeys the same service rules as `going_down`. A machine the person skipped while it still holds a service is not rebooted. A
rollback of a machine is never held: a broken machine is fixed first, and its services' downtime is measured
as such.

The agent's view shows `services` (home, host, open move, failed copy, machines it may not move to today),
`moves_allowed_now` (true, or why no service may move: not approved yet, a machine is down), `your_room` (free
environments a push to its machine may use; moves on their way count), `your_targets` (for each service on its
machine, the machines a `move_service` would be accepted to now: a dry run of the channel's rules),
`your_slot_waits_for_services` (only once its slot is open), `services_moving` (what keeps every machine from
going down), service checks in `checks_asked`, and `service_todo`: its part in every service state, including
the ones where another agent acts ("nothing to do"), so an empty list never reads as "nothing blocks me". A wait
answered while `service_todo` lists a step only that agent can take ends after 5 minutes with a reminder of the
step, at most twice for the same steps. Service messages written as actions with their fields in `args` are
repaired when their meaning is clear (`service args`). Wait answers are recorded (`wait_answer`), never shown to
the agent as actions. `check` takes an
optional `service`, and a check result for a service is filled from a check of that service on that host.

## Agent turns

Each turn the agent reads new messages and the state, builds its prompt and asks the model for one
action. After the model chose `wait`, the agent does not ask the same question again: it skips its turn
until something in the prompt (other than the clock) changes, its slot's agreed start comes, or the wait
runs out (the model's seconds, kept between 300 and 1800). A post the hub rejects as malformed becomes an
action record the model sees next turn. An invalid answer (no JSON, an unknown action, a message the
agent's own checks refuse) is recorded as an `invalid_answer` action record and the model is asked again;
after three in a row the agent sends `help`. The retry shows the model its rejected answer and the error.
The prompt shows one complete, literal post. Repairs with only one reading are made rather than refused,
counted, and logged as a `repaired_answer` action record with the original answer: `why` (and
`reasoning`) written inside `args` or `args.message` move to the top level; message fields written beside
`action` go into `args`; a message wrapped as `args.message` (when that is the only key) becomes `args`; a
message type used as the action (`{"action": "agree", ...}`) becomes a `post` of that type when nothing
contradicts it; and an objection's or evidence message's `data.evidence` written as a sentence becomes
`{"text": sentence}`.

A `check_result` carries the check tool's own result: the runtime sets `pass` and `evidence` from the agent's
latest check of that machine made after the request, moves keys the model added to `data.reported`, and logs a
`contradicted_check` record when the model's verdict or values differed. Without such a check the answer is
not accepted ("run check first"). When the model's verdict was the opposite, the body is prefixed with the
check tool's verdict. Recent messages carry their time (`at`, HH:MM). A machine a scheduled job
needs sees `your_slot_waits_for_job` instead of an open slot, and a wait wakes when the window ends. An answer
lost because the hub went down is shown on the next turn as a `hub_unreachable` record (a connection error
that names the lost action),
and the records of that answer are logged when the hub is back. A machine that needs a lost machine sees
`your_slot_blocked_by_lost` and no open slot. `checks_asked` names, for each open check request, the machine
asked to answer it: only that agent may run the check.

In the simulation, a machine with `restart_with_apply` in the config (ms1, which hosts the hub and the model)
installs and restarts in one step: its agent is told not to reboot it, and it posts `back` once the machine is
up again. On real hardware ms1's update is the person's step: a macOS update needs a volume owner's password,
and with FileVault on, a restart waits at the unlock screen. The real driver says so (`person_step`), and the
agent is told to ask the person in a Help and to post `back` when ms1 is up.

## relay-priv

On the Linux machines every change goes through relay-priv, a root-owned helper that the agent's account may
run through sudo with exactly one argument (`list`, `stage`, `apply`, `rollback`, `reboot`, `status` or
`done`). Before it applies anything it stages a verified copy of every installed version the plan replaces,
so a rollback needs no network. A change stays open until the agent closes it with `done` after its machine
is checked and rebooted; only an open change can be rolled back. The agent closes its change when its machine
is done for the day, and the channel refuses `back` while relay-priv still reports a reboot as required.
[RELAY-PRIV.md](RELAY-PRIV.md) has the install steps, the sudoers rule and every rule it keeps.

A machine whose check failed rolls back, and when its re-check passes it is done for the day on its old
packages: the state's `rolled_back` names it, the agent's view says `you_rolled_back`, and the updates
wait for the person. There is no second attempt on the same day.

## Simulation

`relay sim` runs a patch day on simulated machines with the real channel and agent code, on a simulated
clock. With `--concurrency 1` agents take turns in a fixed order. Above 1 (the default for `--model llm`),
each round gives every agent the same snapshot, asks the models at once and carries out the answers in
the order they arrive (or in an order shuffled by `--seed`), so agents act on states that have moved on
the way real agents do. The hub and the model run on ms1, so while ms1 installs its updates and reboots
(a macOS update installs during its restart) no agent can act, the person gets nothing and no deadline
is checked (one that falls in the outage fires when the hub is back). ms1 has `restart_with_apply`, so in the simulation its
install ends in its own restart and its agent is asked nothing in between (without it, only ms1's agent would
be asked then, to restart it). An
answer that arrives during the outage, or after a limit was reached, is lost. The agents are not told that
ms1 hosts the hub; `facts` on ms1 shows its services, as LabMon would. A model call that fails costs that agent its turn; ten in a row for one agent end
the run. Applying updates blocks the agent for the machine's apply time, and rack1 pulls vps1's backup
daily at 06:15 UTC for 9 minutes (a `[[job]]` in the sim's config): the job is missed if either machine is
down in that window, rebooting or installing, or if vps1's rsync fault is active on its applied updates. The
result as batches 1-3 measured it (reboots only, faults ignored) is kept beside it. Only rack1's
status shows the job, with today's result (`not run yet`, `running`, `ok` or `missed (why)`), and an outside
check of rack1 reports the same result. An outside check reports every probe it ran, passing or not (for
vps1, `backup_source`: the source answers), and what LabMon shows for the target (`labmon_status`):
evidence, not the decision. A check of a machine that is installing updates says so and does not pass. The
update list says whether the updates will need a restart (`restart_expected`). The sim's `patch_minutes`
(15, 10, 20, 20, 15) are a guide with an error, as from an earlier, smaller patch day; the machines take 11,
7, 17, 17 and 25 minutes. The automatic person approves every request, looks for the check an `overdue` help announces before it
answers (for up to a minute), waits once for a late machine and
then skips it if its checker found it unreachable since it went down (otherwise on the fourth help), skips
other late machines on the third help of the same kind, and skips a slot blocked by a lost machine at once. A refusal counts as stale when its rule reads the channel's
state (a lease, a version, a phase) and the channel had logged other messages between the agent's snapshot
and its post.

Faults: `rsync-break` fails vps1's outside check (backup pull, `rsync exit 23`) after it applies updates;
`stale-status` makes LabMon show rack2 offline for 90 s after it boots; `crash-mid-reboot` hangs
rack-laptop's boot for 30 extra minutes (past the `back` deadline) and restarts its agent, which rebuilds
what it knows from the hub's log; `lost-machine` hangs it for good. A run ends when every machine is done or
skipped; with a skipped machine its outcome is `partial`.

Service scenarios (`service-migration`, `migration-capacity`, `migration-fails`) give rack2 and rack-laptop a
capacity of 2 environments and fix the order (rack2, rack-laptop, then ms1 last). A service runs as instances:
the copy that serves traffic and, during a move, a warm standby; traffic follows the channel (a confirmed host
serves; copies the channel no longer allows stop), and a host that installs or reboots fails over to a ready
standby. A copy of local data takes `copy_minutes`, blocks the copying agent but not its machine. Downtime is
logged per service at its exact boundaries with a cause (host installing, rebooting, down, broken). In
`migration-capacity`, vps1 has room for one environment as a spare; in `migration-fails`, env-faas does not
run on rack-laptop. A run with services ends only when every service is settled at home (or left by the
person); the result gives, per service, downtime by cause, moves and where it ended.

## Replay

The log is the only state. The rules' state is rebuilt by applying every logged message of the run in
order; derived messages are in the log, so replay never derives anything. A message and the channel's
reactions to it are written in one transaction, so the log never holds one without the other. A
restarted hub, or an agent after its machine reboots, reaches the same state.

Each run keeps the config it started with. The hub refuses to resume a run whose machines or rules
differ from the config it is given. `relay serve` resumes the latest run unless `--new-run` is given.

## HTTP API

Every request carries `Authorization: Bearer <token>`.

| Request | Who | Answer |
| --- | --- | --- |
| `POST /messages` | agent, person | `{"accepted": bool, "message": {...}, "derived": [...]}`; HTTP 400 if malformed |
| `GET /messages?after=ID&wait=S` | any | Messages after ID visible to the caller, waiting up to S seconds (max 30) for one |
| `GET /state` | any | The derived state: phases, leases, version, approval, open slot |
| `GET /facts/<machine>` | any | LabMon facts for the machine, cached |
| `POST /model` | agent | A queued chat completion; agents in a change, and their checkers, go first. One call per agent at a time (429); a call that waits longer than `timeout_s` gets 503 |
| `POST /actions` | agent | Records one of the agent's own actions (list, apply, reboot, rollback, check) and its result |
| `GET /actions` | any | The caller's action records (the person and the console see all) |
| `POST /approve` | person | `{"version": N}`; posts `approved` |
| `GET /events` | console, person | Server-sent events, one per logged message (at most 8 streams) |
| `GET /report` | console, person | The run's report page (static HTML, no scripts) |
| `GET /console` | none | The live console; it reads the token from the URL fragment (`#token=`), which never reaches the server |
| `GET /healthz` | none | `ok` |

The hub closes idle connections after 20 seconds and accepts at most 64 at once.
