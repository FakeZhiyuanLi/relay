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
| `survey` | agent | object; the runtime fills `updates`, `reboot_required`, `restart_expected`, `manager`, `guests`, `guests_unknown`, `list_error`, `priv_error`, `priv`, `dry_run`, `system_pending` (macOS: the softwareupdate labels among `updates`; null when the listing failed) | What my machine needs and runs. The channel checks only the types of those keys (see Facts the runtime fills) |
| `propose` | agent | `slot` (1..number of machines), optional `start` (`HH:MM` UTC; refused in options mode), `minutes`, `move`, `placement` (options mode: a placement plan, see Services, Placement data) | Claims a slot; moves the sender's earlier claim only with `move: true`. A `placement` binds nobody: in options mode the approval brief shows it |
| `object` | agent | `rule` (text) or `evidence` (non-empty object) | Needs `re`, or `machine` (replies to that machine's claim) or `version` (replies to the proposal that made it); the channel logs the `re` |
| `agree` | agent | `version` | Accepts schedule version N |
| `evidence` | agent | `rule` or `evidence`, as `object` | Needs `re`, `machine` or `version`, as `object` |
| `note` | agent | free; optional `minutes`; in options mode optional placement data `forecast`, `offer`, `plan` (shapes in Services, Placement data) | Changes no schedule. After approval, the owner's `minutes` is its new estimate: the projection uses it, and the job rule uses it only when it is longer. The channel never reads the placement data |
| `going_down`, `back`, `rollback` | agent | optional `machine` (must be the sender); the runtime fills `back` data from the agent's records | |
| `move_service` | agent | `service`, `to`, optional `from` | Asks `to` to take a movable service from the sender's machine (runs with services only; see Services) |
| `move_back` | agent | `service` | The home takes its service back, or the host rolls back a copy that failed its check |
| `service_moved` | agent | `service`, optional `on` | The move's target says its copy runs; the channel asks a third machine to check it |
| `check_result` | agent | `machine`, `pass` (bool), `evidence` (non-empty object), `reported` | Answers an open `check_request` (its `re`, or the newest one to the sender); the agent runtime fills `pass` and `evidence` from its check |
| `help` | agent | free; a planned down: `reason: "services_held"` and `services` (distinct services of this run) | To the person, when the agent is stuck (one open at a time). A planned down asks the person to let the named services, which the sender's machine runs, go down with it in its open slot (see Services) |
| `check_request` | channel | `machine`, `attempt`, `kind` (`back`, `overdue`, `recheck`, `service`), `substitute_for`, `service`, `move` | Sent to the checker after `back`, or to a substitute (below); `kind: service` asks for a check of a moved service |
| `refused` | channel | `rule`, `reason`, `attempt` (`job_window` adds `job`, `until`) | Sent to the sender |
| `timeout` | channel | `for`, `kind`, `missing`, `types`, `machine` | Sent to all |
| `approve_request` | channel | `version`, `schedule` (with projected times), `warnings`, `machines`, `production`, `reboot_blocked`, and `placement` ({machine: its propose's placement}) only when a proposal carried one | Sent to the person; the body is the approval brief (see Plans), with one more line for the placement plans when there are any |
| `help` | channel | `reason` (`rounds`, `budget`, `failed_checks`, `overdue`, `timeout`, `job_missed`, `no_checker`, `services_held`, `move`, `services_away`) and its subject | Sent to the person and the agents concerned |
| `approved` | person | `version`, optional `allow_reboot` (distinct machine names) | `allow_reboot` names the machines that may reboot while containers or VMs run (see Guests) |
| `answer` | person | free; `decision` (`wait`, `skip`, `down`); optional `allow_reboot` (a bool) | Needs `re` to an open `help` message; a decision help needs a `decision` (`down` only for `services_held`). `allow_reboot: true` is accepted only re a help from a machine's agent, and allows that machine's reboot with guests (`cite` otherwise) |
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
| `job_window` | `going_down` by a machine a scheduled job needs when its slot (its expected minutes: the longest of its agreed minutes, its `patch_minutes` and `job_guard_minutes`, a floor; a later estimate only if longer; plus 5 minutes) would reach a job's window, or the 5 minutes after it (jobs run over too). When no slot that long fits between the windows at all, only a window that is running holds it, and the approval request warns that a job will be missed. The refusal says from when no window is reached (after one window, the next may hold it too), and the slot's deadline counts from then. A `rollback` is never held: a broken machine is fixed first. Not a round |
| `needs_lost` | `going_down`, or `rollback` from a machine that is up, while a machine it depends on is lost. Not a round |
| `slot_move` | A `propose` for another slot by a machine that holds one, without `data.move: true`. Not a round |
| `notes_first` | Options mode only: a `propose` before every machine has posted a `note` in the run, until `notes_within_s` (default 120 s) after the run's first message (then the channel's `timeout` of kind `notes` opens the proposals), and in the `notes_grace_s` (default 5 s) after the last note. See Services, Options mode. Not a round |
| `fixed_slot` | With `last_slots` set by the person, a `propose` that puts a listed machine anywhere but its fixed slot, or another machine in one. Not a round |
| `too_early` | `going_down` more than a minute before the slot's agreed start (`data.start`, "HH:MM" UTC), or, for a machine in `pin_starts` with no agreed start, before its pinned start (see Plans). The start is the occurrence nearest the approval, 12 hours either way. Not a round |
| `one_machine_down` | `going_down`, or `rollback` from a machine that is up, while a machine it depends on, or that depends on it, is down |
| `owner_only` | `going_down`, `back` or `rollback` naming another machine |
| `bad_phase` | `going_down` when not `pending`, `back` when not down, `rollback` when `pending` |
| `not_checker` | `check_result` from an agent the open `check_request` (named in `re`, or any for that machine) was not sent to |
| `no_check_pending` | `check_result` with no open `check_request` for it, or for a machine that is not `awaiting_check` (an `overdue` request excepted) |
| `stale_check` | `check_result` replying to a `check_request` that is already answered or closed. Not a round |
| `no_evidence` | `check_result` without evidence (when `checker_must_pass` is on) |
| `cite` | `object` or `evidence` without a rule or evidence, or without `re` (or a machine or version to reply to); `answer` without `re`, or without a `decision` where one is needed, or with `allow_reboot: true` re a help that no machine's agent posted |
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
`job_window`, `slot_move`, `fixed_slot`, `stale_check`, `needs_lost`, `notes_first` and the service rules never count. A refusal of a message without `re`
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
that holds it, lasting its expected minutes; done slots use their real times. Nothing is refused at plan time.
With `last_slots`, the person fixes which machines go last.

*Expected minutes.* A slot is expected to take `max(agreed minutes, patch_minutes, job_guard_minutes)`;
`job_guard_minutes` is a floor, so an agent's short guess never shortens the slot the job rule and the projection
use. The owner's later estimate (a `note` with `minutes` after approval) lengthens it only; the projection uses
it either way. The value is capped at 12 hours, so a hold always ends. `minutes_from` says which input set it
(`guard`, `patch_minutes`, `agreed` or `estimate`). In options mode the projection (only) uses the machine's own
`patch_minutes` instead (Services, Options mode, "Slot times"); the job rule keeps the expected minutes.

*Pinned starts.* A slot with no agreed start opens as soon as the slot before it passes its check, which can be
well before the time the person approved. For machines in `rules.pin_starts` (the example config pins ms1,
whose install the person does at the console) the channel pins such a slot at the approval to its projected
start: `going_down` before it is refused `too_early`, the slot deadline counts from it, and the schedule row
shows `pinned_start`. A pinned slot still waits for the slot before it.

*Warnings.* The approval request warns about: slots whose minutes are only the agent's guess (no
`patch_minutes`), with the length assumed for job windows; slots projected to end close to a job's window;
agreed starts the previous slot cannot meet; slots held by a job, and jobs that will be missed; a survey whose
relay-priv did not answer (its apply will fail), a dry run's relay-priv that is missing or differs from the
expected sha256 (`RELAY_PRIV_SHA256`); and machines whose agent could not tell whether containers or VMs run
(`guests_unknown` only warns).

*The approval brief.* The `approve_request` body is built by the channel from the logged messages only (the
code-filled survey facts, the person's `allow_reboot`, the projection and the config), never from what agents
wrote. Its first line says which version all agents agreed on; then one line per slot: its projected window,
its expected minutes and where they come from, how it opens (as soon as the schedule is approved, after the
previous slot's check, at an agreed or pinned time), its updates and whether a reboot is expected (for a macOS
survey with `system_pending`, "N system updates + M brew": the person's console step installs only the system
updates, and only they decide the reboot), list errors, running guests, and every job window it overlaps (with the minutes, and whether the job needs that
machine). Then the production machines with their slots and reboots, the machines whose reboot is blocked by
guests with the steps that allow it, and the warnings. A machine without a survey shows `unknown`. The body is
capped at 4,000 characters; the data is never cut. `data.machines` has one row per machine (`slot`,
`production`, `projected`, `expected_minutes`, `minutes_from`, `opens`, `source`, `updates`, `system_pending`
and `brew` (macOS; else null), `reboot_expected`,
`guests`, `guests_unknown`, `priv_error`, `allow_reboot`, `reboot_blocked_by_guests`, `job_overlaps`),
`data.production` lists the production machines and `data.reboot_blocked` the Linux machines with running guests
that have updates to apply, an unknown update count or already need a reboot, and whose reboot the person has
not allowed (the rule in Guests: `rules.guests_block_reboot`). The steps it gives depend on the machine's survey fact `dry_run` (no `touch` in a dry run). `reboot_blocked` is
information: the agent's gate (see Guests) is the hard stop. Agents never see the brief, and are told not to
claim overlaps, reboots or job-window avoidance in their own messages: the channel computes them.

**Deadlines.** A message with `expects` must be answered (with `re` to it) by each listed sender with one
of the listed types within `within_s` seconds; otherwise the channel sends `timeout` to all. The channel
adds expectations of its own, matched by sender and type without `re`: `going_down` from the holder of a
slot that opens (`slot_within_s`, counted from the agreed start when that is later), `back` or `rollback` after `going_down` and `back` after `rollback`
(`back_within_s`), `check_result` after `check_request` (`check_within_s`), and `rollback` after a failed
check (`back_within_s`). A `[[machine]]` may set its own `back_within_s`, which replaces `[rules] back_within_s`
for that machine's back deadlines (after `going_down`, `rollback`, a failed check, its Help and the person's
answer); the example config gives ms1 5400 s, because its console install can download and prepare for longer
than 45 minutes before it restarts. An `approve_request` expects `approved` within `approve_within_s`. An expectation
that can no longer be met closes: a rollback cancels the pending check, and a new proposal cancels an
approval request for the old version.

A down machine that asks the person waits for them: its agent's `help` while it is down moves its back deadline
to at least `back_within_s` (the machine's own, if it sets one) after the help, and the person's answer to that
help moves it again to `back_within_s` after the answer. The deadline only moves later and is never removed, so a machine that dies
after its help still goes overdue; a machine that is already overdue keeps its `overdue` help. On ms1's person
step this means the overdue reaction comes only if the person stays silent for `back_within_s` after the help,
or the machine does not come back within `back_within_s` of the answer. Any agent help while down extends the
deadline, including the runtime's own help after invalid answers.

**Hub restarts.** ms1 hosts the hub, so the hub is not running while ms1 restarts for its own update, and
nobody can post meanwhile. The hub records a heartbeat for its run in the store (table `alive`, not a channel
message): each tick writes the time at most every 30 s (`ALIVE_EVERY_S`), as do the resume and a clean stop. When
`relay serve` starts on an existing run (`Hub.serve` calls `Channel.resume()` after it binds the port, before
the first tick and before it takes any message), the channel measures how long the hub was not running:
`gap_s = R - since`, where R is now and `since` is the later of the last heartbeat and the last message (a log
from before heartbeats has none: then the last message). It logs a `resumed` message only if `gap_s` is at
least 60 s (`RESUME_MIN_GAP_S`), the run has messages, is not stopped and has at least one open deadline. A
quicker restart posts nothing and moves nothing, so repeated restarts never keep a lost machine from going
overdue. Only the channel may post `resumed` (an agent's or the person's is refused, rule `sender`), and it goes
to the person only, so agents never see it and no long poll wakes for it. Applying it moves every deadline open
at R later by exactly `data.gap_s`: `deadline += gap_s`. Nothing else changes: an expectation's `anchor` stays,
and a slot that waits for an agreed start, a pinned start, a job window or a service's held move keeps its
distance to that wall-clock time plus the outage, never the whole wait again. The heartbeat is up to 30 s old,
so the shift can include up to 30 s of running time. Applying works from the logged data, so a replay reaches the
same state. Its data has `at`, `previous_last_ts` (the last message before R), `gap_s`, the open `deadlines`
and `would_have_passed` (how many had passed by R). The state keeps `resumed` (the times), shown by `relay
status`, the console ("hub resumed") and the report's log. The simulator does not post it.

**Time.** The referee's state comes only from logged messages, so a replay at any time reaches the same
state. Only `too_early` and `job_window` look at the clock, when a message arrives. The state summary gives `approved_at`
and `starts_at` (each agreed or pinned start as a time) so agents know when their slot opens.

**Actions.** An agent may run `apply_updates` and `reboot` only while its machine is `down` in its own
approved slot, and `rollback` only after posting `rollback`. `relay.rules.may_act` is the check; agents
call it before acting.

*One apply per slot.* A second `apply_updates` in the same slot is refused: relay-priv would answer
`transaction_open`. The check reads action records, not messages. The hub indexes every `apply_updates` record
that opened a change (ok, changed, `transaction_open`, or a transaction state in `applying`, `applied`,
`rolling_back`, `rollback_failed`) since the machine's last `going_down`; `GET /state` shows it as
`tool.applied_in_slot`, which is not part of the replayed state. The agent also checks its own records, so a
record that never reached the hub still counts. An apply that failed without changing anything may be retried,
and after a rollback the machine posts `back` with its old packages (no second attempt that day).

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
| `planned_down` | A planned down (an agent's `help` with `reason: "services_held"`) from a machine that is not pending in its own open slot, naming a service it does not run, one that is not movable, has a move or failed copy open or is already let go down, or while the person's `wait` on its services lasts. Unknown service names are malformed. A second one while the person decides about its services is `help_open`. Not a round |

`move_back` and `service_moved` are lifecycle messages: never refused for the budget or the round limit.

Every state that is not settled has a deadline or a Help, so a day never stops in silence:

- An open move: the target reports within `check_within_s` (in options mode plus the copies queued before it on
  the target: Services, Options mode, "Move deadlines"); its check is asked of a third machine and, if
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
- A planned down: the slot holder may itself ask the person to let some of its services go down with it,
  although a machine has room for them (a plan that keeps the room for a busier service, say). It is its own
  `help` with `reason: "services_held"` and `services`, the same subject as the channel's Help above: one open
  at a time per machine, the same decisions (`down` lets the services it names, if they still run there and are
  not moving, go down with the machine; `wait`; `skip`), and the slot deadline waits for the answer as for the
  channel's. It no longer applies (the answer is refused) once none of those services runs there unmoved. The
  state's `helps` marks it `planned` and lists its `services`; the simulated person answers it `down`, and the
  analyzer counts it apart. While it is open the services it names get no `held_move` timeout (and the
  host's `service_todo` says the person decides about them), so the host is never told to move what it asked
  to let go down; after `wait` the timeout comes again. Only a help that lists its services (a non-empty list
  of names) is a planned down: an older log's agent help with that reason and no list replays as the agent's
  ordinary help. The person answers with `relay answer HELP "..." --decision down` (or `wait`, `skip`).

While services move, or the person decides about the slot holder's services, the slot deadline waits, as it
does for a job window, at most three times; then the person gets the usual slot Help. A rollback after a passed
check takes the machine down again, so it obeys the same service rules as `going_down`. A machine the person skipped while it still holds a service is not rebooted. A
rollback of a machine is never held: a broken machine is fixed first, and its services' downtime is measured
as such.

A `[[service]]` may also say what it runs on (`kind`, for example `"incus"`; empty: anything), which services
it needs (`depends_on`, other services, no circles) and whether it should run next to them (`colocate`, which
needs `depends_on`). The channel's rules never read them; they are public facts the state's `services` and the
agent's view show, each only when it is set, so a config without them shows exactly what it showed before.

The agent's view shows `services` (home, host, open move, failed copy, machines it may not move to today, and
the set traits above),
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

*Options mode* (`[rules] service_guidance = "options"`, which needs `[[service]]` entries: config validation
refuses it without them; the default `"guided"` is everything above, byte for byte). The channel's rules are the
same but two (a propose takes no `start`, and no propose before the notes, below); what the agents read changes,
so that nothing hands out the answer:

- **Notes first** (rule `notes_first`; docs/PLACEMENT-DESIGN.md, "Round 2"). The slot order changes the cost, so
  it is decided after the facts are shared, not by the first claim: the channel refuses every `propose` until each
  machine has posted at least one `note` in the run (to anyone; any body: a machine with nothing to share says
  so). The run's first message opens the window: the channel logs nothing for it, but keeps an expectation
  (`expecting`, kind `notes`, from the machines whose note is missing, types `note`) with the deadline
  `[rules] notes_within_s` (default 120 s) later. When every machine has posted a note it closes, and proposals
  open `[rules] notes_grace_s` (default 5 s) after that last note (`State.notes_open_at`, the note's ts plus the
  grace): a propose decided before the closing note was read arrives in the same instant (a simulated round) or
  within the grace, and is refused, not taken. At the deadline the channel posts a `timeout` of kind `notes` to all
  ("No note from X by HH:MM UTC: slots may be claimed now") and proposals open at once (the timeout brings no
  facts), so a silent agent holds the day for at most that long. A propose that is the run's first message is
  refused too (its refusal opens the window). The refusal names the missing machines (or says every note is in),
  the time proposals open ("HH:MM:SS UTC"), and ends "send the propose again once claims_wait_for_notes is null";
  the options prompt says a propose refused by notes_first is the one refusal to send again unchanged. The state
  carries `notes_window`: `{"waiting_for": [machines], "until": deadline or null (before the first message)}` while
  it is open, `{"waiting_for": [], "until": the end of the grace}` in the grace, null after, and absent in guided
  mode; the agent's view shows it as `claims_wait_for_notes` (`{"from": [...], "until": "HH:MM:SS UTC"}`, or null).
  Every other message goes through as before, and the window never reopens (a note after the timeout starts no
  grace). Nothing is replayed differently: the window follows from the logged messages (the first message's time,
  the notes, the timeout) and the clock (`Referee.summary(now)` and the check compare the grace's end with the
  channel's time; without a time, the log's last message time), and the resume rule moves its deadline like any
  other. The simulation's clock jumps to the grace's end when nothing else happens (`_next_deadline`).
- **Slot times** (docs/PLACEMENT-DESIGN.md, "Round 2", Step 2). The projection gives each pending slot its
  machine's `patch_minutes` (the placement configs set what each slot takes in that scenario, moves out and guests
  going home included), else the agreed minutes, else `job_guard_minutes`; an owner's later estimate still wins.
  The job rule is unchanged: a slot is held for a job window with its expected minutes (the guard is a floor), and
  the projection applies that hold where the slot is projected to open. Options mode adds to each schedule row
  `projected_minutes` and `job_hold` (null, or `{"job", "opens": HH:MM, "until": HH:MM}`: projected to open at
  `opens`, the slot's `going_down` waits until `until`, which is its `projected_start`); to the state
  `slot_minutes` ({machine: minutes}) and `job_guards` ({machine: [{"job", "window": "HH:MM-HH:MM UTC",
  "held_if_opens_after": "HH:MM UTC", "waits_until": "HH:MM UTC"}]}, the next window after the run's first
  message for each machine a job needs; from the log only, so the state does not change as time passes); and to
  the agent's view `slot_times`, a list of `{"machine", "minutes", "job_guard"}` in a seeded rotation. The approval
  brief's slot line reads "N min projected, M min for job windows (source)", and its row gains
  `projected_minutes`. Nothing ranks a slot or a machine. Guided rows, state and brief are as before.
  Since the review: as `patch_minutes` runs from the slot's opening (moves out included), a slot that went down
  (first attempt) keeps its projected end at its projected opening plus those minutes (after any job hold there),
  and at least a minute after its `going_down`; guided mode, and a slot after a rollback, end the minutes after the
  latest `going_down` or `rollback`. The options view replaces `your_expected_minutes` (the guard's length) with
  `your_slot_minutes` (the slot's projected length, `slot_minutes`) and `your_job_guard_minutes` (the length only
  the job rule uses); the options prompt says which is which. Guided keeps `your_expected_minutes`.
- **Move deadlines.** A taker copies one service at a time, so a move's `service_moved` is due `check_within_s`
  plus the config copy minutes of the moves still open to the same taker that were asked before it (copies not
  reported yet); when the taker reports one of them, each move still queued on it is due no earlier than
  `check_within_s` after that report. The state's `services.X.move` adds `due` ("HH:MM:SS UTC", null once
  reported) and `queued_after` (the services queued before it on the taker). The referee knows no copy factor, so a
  single slow remote copy (vps1 copies x3) can still time out: only the queue is counted.

- `service_todo` keeps every forced step (checks, rollbacks, taking a copy asked of you, going home, the person
  deciding), but for the services the slot holder places it has one line that names no machine and no order:
  "before going_down, place X, Y (the order is yours to choose): for each, choose a machine from your_targets and
  post move_service ..., or ask the person to let it go down with you (help with data.reason "services_held" and
  data.services)" (with one service: "place X: choose a machine ..."). The order can change the cost, so the line
  never calls it free; the services come in a seeded rotation (per agent), as do `your_slot_waits_for_services`
  and the services of `placement_options`, so their position says nothing.
- `your_targets` lists every legal machine, in a seeded rotation (by the run's seed, `--seed` plus the run's index,
  else the run's name with a mirror variant's name made its pair's, so `sim-placement-load-a-llm-1` and
  `sim-placement-load-b-llm-1` show the same lists: `relay.sim.rotation_key`; per agent and service), and
  `your_targets_order` says it is unordered.
- `placement_options` (only while the agent's machine is pending): for each movable service whose home it is,
  its `size`, `kind` and `depends_on` when set, and the machines that could host it on public facts (every other
  machine whose capacity less its own services' sizes fits it): `machine`, `spare` and `copy_minutes` (its
  `copy_minutes` times the machine's public copy factor; 0 for stateless data), in the same kind of rotation.
  The legal dry run (`your_targets`) still applies when the slot opens.
- `placement_notes`: each agent's latest placement data this agent can see (a note's `forecast`, `offer`,
  `plan`, a propose's `placement`), each as `{id, at, data}`, from every message since the day began, so facts
  sent early survive the recent messages' window (the last 40) until the slots.
- A `propose` with `start` is refused as malformed ("data.start is not taken in this run"): a slot opens when the
  earlier slots pass. An agreed start after a service's peak would beat every plan the placement baselines
  measure (docs/PLACEMENT-DESIGN.md, "Review fixes"); the prompt says so, and its rules and its `wait` name no
  agreed start (guided: "not before its agreed start time (if you gave one)", "when your slot's agreed start
  comes").
- The same invalid answer asks the person once: after the runtime's help for three invalid answers in a row (see
  Agent turns), a later run of three that ends in the same error posts no second help (a guided agent asks again
  after each answer of the person's, as before). The agent holds as after its help, records one `help_withheld`
  action (`args.help`, the help's id; `result.error` says the person was not asked again, and why), and is asked
  again as after a help: on news or after 300 s. A message the channel takes or an act on the machine clears it (a
  wait or `facts` does not), and another error asks again; a new agent process starts clear (one more help at most).
- "Your last actions" shows a `list_updates` result in full only in the first prompt after it ran, and the newest
  one while it is what the next step works from (before the survey, and while the machine is down); otherwise its
  `packages` (and macOS `names`) become one line ("N names, shown only in the turn after list_updates") beside its
  `count`, `reboot_required` and other keys. The turn key takes the records whole, so when the model is asked is
  unchanged. Guided prompts show every listing in full, as before.
- The prompt drops "do its steps in order", "do not ask about services or room yourself" and "do not tell
  others which step to take". It says that where services go is the agents' choice, how machines differ in cost
  (a copy, overload, a dependency down, a colocated service apart) and the aim the analyzer ranks by (the fewest
  user-minutes lost, then a shorter day, then fewer moves) with the shares lost (down 1, a copy 1/4, colocated
  apart 1/5, overload (L - cpu) / L) and the load unit (load_per_100 is cpu units per 100 users), that agents
  share busy times, spare room, load and runtimes in notes before the slots (the shapes below, as JSON with an
  example note of mock values), that a host may announce a plan or plan a service down (when `open_slot` is its
  slot and `your_slot_waits_for_services` lists the service), and that the host decides with `move_service`.
  Round 2 adds: the order of the slots changes the cost (a machine's slot time decides when its services must
  move out or go down, and when its own users and the guests it hosts are hit); no propose before every machine's
  note (step 2 of the rules says so too), a machine with nothing to share posts a short note saying so; agree the
  order from the shared forecasts before claiming; until the approval an agent may object to a claim or move to
  a free slot (`data.move` true); and each propose's and each `move_service`'s `why` names the facts it used
  (whose note, which value). It replaces "Do not assert that slots overlap or avoid a job window, or which
  machines reboot" with "The channel computes for the person which slots overlap a job window and which machines
  reboot; you may weigh job windows and slot times when you choose the order".
- The `held_move` timeout points to `your_slot_waits_for_services` and `your_targets` and says the order is the
  host's to choose, without listing machines or services (a list would be in name order).

No text an options-mode agent reads ranks the machines or names one to take; a test renders every prompt and view
of a scripted day of each placement scenario to check it.

*Placement data* (options mode only; shapes only, checked by the channel and never read by its rules, except that
a propose's placement is kept on its claim for the approval brief). In a guided run these keys are free data, as
before the placement milestone: their shapes are not checked and a propose's placement is not kept or shown.

| Where | Shape |
| --- | --- |
| note `forecast` | `{service: points}` or `{service: {"users": points, "load_per_100": n}}`: users by time; points are `[["HH:MM", n], ...]` (UTC, n 0 or more, 1 to 200 points), read as straight lines; two points at one time are a step |
| note `offer` | an object with any of `room` (free environments, integer), `cpu` (units, above 0), `own_load` (points in cpu units), `cpu_free` (`[["HH:MM", "HH:MM", units], ...]`), `runtimes` (distinct names); no other keys |
| note `plan`, propose `placement` | `{service: machine of the run or "down"}` (1 to 32 services): where each service goes while its home is patched; `down` is a planned down. Not binding |

A note without these keys is free, as before. In options mode the approval brief lists each proposal's placement
(in slot order).

## Agent turns

Each turn the agent reads new messages and the state, builds its prompt and asks the model for one
action. After the model chose `wait`, the agent does not ask the same question again: it skips its turn
until something in the prompt (other than the clock) changes, its slot's agreed start comes, or the wait
runs out (the model's seconds, kept between 300 and 1800). A post the hub rejects as malformed becomes an
action record the model sees next turn. An invalid answer (no JSON, an unknown action, a message the
agent's own checks refuse) is recorded as an `invalid_answer` action record and the model is asked again;
after three in a row the agent sends `help` (in options mode only once for the same error: Services, Options
mode). The retry shows the model its rejected answer and the error.
The prompt shows one complete, literal post. Repairs with only one reading are made rather than refused,
counted, and logged as a `repaired_answer` action record with the original answer: `why` (and
`reasoning`) written inside `args` or `args.message` move to the top level; message fields written beside
`action` go into `args`; a message wrapped as `args.message` (when that is the only key) becomes `args`; a
message type used as the action (`{"action": "agree", ...}`) becomes a `post` of that type when nothing
contradicts it; and an objection's or evidence message's `data.evidence` written as a sentence becomes
`{"text": sentence}`.

The check tool (`drivers.run_check`, the same in a dry run and for real: checks change nothing) runs each of the
target's configured checks; a failing check is tried again up to `[rules] check_retries` times (default 2),
`check_retry_s` seconds apart (default 30), before it counts as failed, so a service that starts a little after
the machine's `back` does not force a rollback. The agent's driver (`RealDriver.check`) retries in rounds: it
runs every check once, then, `check_retry_s` later, only the checks still failing, up to `check_retries` rounds.
One check request takes at most half of `check_within_s` (`CHECK_TIME_SHARE`; 450 s by default): each attempt's
timeout is cut to the time left, no pause starts that would leave less than a second for an attempt, a check
with no time left is "not run", and the evidence's `time_limit` says the retries stopped. So the agent still
has the other half to post its `check_result`. With more than one attempt a check's evidence names every attempt
("HTTP 200 (attempt 2 of 2; earlier: failed: ConnectionRefusedError)"), and the machine counts as reachable if
any attempt got an answer. The simulator's checks are not retried.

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

**Facts the runtime fills.** Where a message states facts a tool measured, the agent runtime writes them from
its own records, not from the model's answer. The model's differing values under those keys move to
`data.reported`, and a body never needs to restate them:

- `survey`: the keys in the types table come from the agent's newest ok `list_updates` (`updates` is its
  count, on macOS with Homebrew; `system_pending` is the softwareupdate labels only; `guests` is at most 20
  names). A survey before any ok `list_updates` is not accepted ("run
  list_updates first"). The model may add other keys; it is told not to write guests or `allow_reboot`.
- `back`: `change` (`applied`, `would_apply`, `apply_failed`, `rolled_back`, `rollback_failed`,
  `rollback_impossible` (macOS has no rollback), `person_step` or `none`; this is the back's own field, distinct
  from relay-priv's transaction state in the status), `open_change` (true while relay-priv's change is still
  open: a failed apply or a rollback that did not work),
  `applied`, `would_apply`, `new`, `held`, `apply_error`, `restored`, `rebooted`, `restarted_by_install`,
  `pending`, `system_pending` (macOS), `reboot_required`, `packages` (count and a sample), `dry_run`, and the
  real times: `down_at` and `down_msg` (the `going_down` the span started with), `down_s` and `back_at` (the
  agent's clock). Every other key the model wrote moves to `data.reported`. The body starts with a line made
  from the records (`[relay records: ...]`, or `[dry run: nothing installed] [relay records: ...]`). When the
  model's numbers contradict the records, or its body states a time range that does not match the real down
  time, the runtime logs a `contradicted_back` record. The report and the console also show the hub's own down
  and back times (`State.down_spans`) beside each `back`.
- `check_result`: `pass` and `evidence` (above), and a body that starts with `[check tool: M passes|FAILS the
  outside check] [measured: ...]`; whatever the checker adds follows as "Checker's note (not measured)".

The prompt shows the agent the machines that depend on its own (`depends_on` read the other way), and says that
depending says nothing about the order.

**The person step on the real day.** On real hardware ms1's update is the person's step: a macOS update needs
a volume owner's password, and with FileVault on, a restart waits at the unlock screen. In real mode
(`--for-real`) the real driver's `apply_updates`, `reboot` and `rollback` on macOS run nothing and answer
`person_step`, whatever `restart_with_apply` says. The agent posts `going_down`, asks the person in a Help to
install at the console, and after their answer runs `list_updates` again and posts `back`. Its `back` gate
needs a `list_updates` made in this slot (after the person's answer, once there is one), and then one of: nothing pending in the
system updates (`system_pending`, softwareupdate's own labels; Homebrew is not the person's step), a restart
since `going_down` (`restarted_since_going_down`, from the boot time), or the person's answer. The back data
then reports what ms1 lists after the step. While ms1 restarts, the hub and the model are down and nothing
tells the person (the console is the hub's); the other agents only print "retrying". The person brings ms1's
parts back in a fixed order (below); the agent rebuilds its state from the hub's log when both are back. The
driver lists again only on the person's answer or a new boot, not on a timer.

**ms1 restart during its person step (runbook).** After the console install and ms1's restart, at ms1:

1. Unlock ms1 (FileVault asks for the password at the unlock screen) and log in.
2. Check that Tailscale is up (`tailscale status` lists ms1 and the other machines); the agents reach the hub
   through it.
3. Start oMLX with the model, as before the restart, and wait until the endpoint in `[model]` answers (for the
   example config, `curl -s http://127.0.0.1:8000/v1/models` lists the model).
4. Start the hub WITHOUT `--new-run`: `relay --config relay.toml serve`. It resumes the latest run (the same
   database) and posts `resumed`: every open deadline moves later by the outage, so nobody is overdue because
   of it (Hub restarts, above). `--new-run` would start an empty run and lose the day.
5. Start ms1's agent in the SAME mode as before the restart: `relay --config relay.toml agent --machine ms1
   --for-real --token-file agent.token` on the real day (leave out `--for-real` only if the run is a dry run).
   The mode lock refuses a switch (exit 2, below), so a forgotten `--for-real` cannot turn the real install
   into a dry "no apply" back.
6. ms1's agent lists its updates again and posts `back`; then expect rack1's outside check of ms1 (`relay
   status` shows ms1 `awaiting_check`, then `done`). If the check fails, ms1 cannot roll back (macOS): its
   agent asks the person, and the report says "rollback not possible".

`restart_with_apply` (ms1 in the example config) matters only where nobody runs the person step: in the
simulation, ms1 installs and restarts in one step, its agent is told not to reboot it, and it posts `back`
once the machine is up again; in a dry run without `--dry-person-step`, its dry apply reports `would_restart`
and no reboot follows. In every mode it keeps the agent from calling `reboot` outside a rollback, and the
approval brief counts a reboot for that machine. `relay agent --dry-person-step` (macOS, dry run only) rehearses
the real-day path in a dry run: apply answers `person_step` with a dry-run note, the agent asks the person and
posts `back` after the answer, and nothing is installed or restarted.

## relay-priv

On the Linux machines every change goes through relay-priv, a root-owned helper that the agent's account may
run through sudo with exactly one argument (`list`, `stage`, `apply`, `rollback`, `reboot`, `status` or
`done`). Before it applies anything it stages a verified copy of every installed version the plan replaces,
so a rollback needs no network. A change stays open until the agent closes it with `done` after its machine
is checked and rebooted; only an open change can be rolled back. The agent closes its change when its machine
is done for the day, and the agent's own `back` gate (not the channel: `rules` checks only the phase) refuses
`back` while relay-priv still reports a reboot as required.
[RELAY-PRIV.md](RELAY-PRIV.md) has the install steps, the sudoers rule and every rule it keeps.

A machine whose check failed rolls back, and when its re-check passes it is done for the day on its old
packages: the state's `rolled_back` names it, the agent's view says `you_rolled_back`, and the updates
wait for the person. There is no second attempt on the same day. A check is retried before it fails (the check
tool, above), so one slow start right after the reboot does not force the rollback.

A rollback that did not work keeps the change open. When relay-priv's `rollback` answers anything but ok
(`rollback_incomplete`, its transaction state then `rollback_failed`), or the machine cannot roll back at all
(macOS: `person_step`), the agent treats the change as open until the person answers a help of this span: its
`back` gate refuses `back` without that answer, the back data says `change: "rollback_failed"` (or
`"rollback_impossible"`) with `open_change: true`, and when the machine is done, a `done` that answers
`nothing_to_close` while relay-priv's transaction is `rollback_failed` does not count as closed: the agent posts
a help instead. The report never shows such a machine as "Pass after rollback" or `old_packages` (Report,
below).

**Services that fail after the change.** The outside checks see only the ports and pages they are given: on the
first real run (2026-12-25) both passed while a unit on rack2 had crashed at the boot. So for a real run on Linux
the driver names the failed systemd units, the system's and the agent account's (`user:` before the name), in
`list_updates` and `status` (`failed_services`), and records them just before the apply
(`failed_services_before`). `back` waits while systemd is still starting services (`starting`, at most the first
five minutes of the boot), and it is refused while a unit is failed that was not failed before the change. The agent
then posts a help; the runtime fills `data.failed_services` and starts the body with the names. The person answers:
keep the updates (the agent posts `back`) or roll back (it posts `rollback` and runs it). Only an answer to a help
that named every such unit counts, and a unit that recovers needs none. Kept failures are in the back's
`failed_services`, its body and a banner in the report. When systemd does not answer, the back says that the
services could not be checked. A service that stopped without failing (such as a container with no restart
policy) is not seen. relay never rolls back for a failed unit on its own: a crashed helper and a dead web server look
the same from here, and the person knows which it is.

**Guests.** relay-priv applies updates whether or not containers or VMs run, but its `reboot` refuses
(`guests_running`) while Incus instances, Podman containers or Docker containers run, unless the person created
`/var/lib/relay-priv/allow-reboot` as root. Only a reboot that finds guests running uses the file up (relay-priv
deletes it then), so a rollback's second reboot needs it again. A file that no such reboot used (no reboot was
needed, the slot was skipped, or the guests were stopped after all) stays and would let the next reboot run with
guests: the real texts end with "Remove it after the day if it was not used: sudo rm -f
/var/lib/relay-priv/allow-reboot.", and the report names each machine in `State.allow_reboot` that is done or
skipped (or the run is over) with no real reboot record whose `running_guests` is not empty: "as root on M,
`sudo rm -f /var/lib/relay-priv/allow-reboot`" in its row, the summary line and a banner. Dry and sim runs and
macOS machines get no such reminder. The agent cannot see that file (the state directory is root's, mode 0700). So the agent's own gate decides
before anything changes.

*What the gate sees.* A machine's status lists its guests: an unprivileged probe of Incus, Podman and Docker,
reused for 60 s counted from the end of the probe. The slow listings (`incus list`, `docker ps`) share a 30 s
budget; one with no time left is not run, and `guests_unknown` says so. The process counts that stand in when a
listing fails or times out (`pgrep` for the lxc monitor, qemu-system, conmon and containerd-shim) are outside
that budget: each always runs, with its own 5 s timeout, so a wedged daemon that used up the budget cannot hide
its containers (the probe takes at most 30 s plus 5 s per count). In real mode the probe is always joined with
the guests in relay-priv's own (root) `list` of this boot, because the probe can see less without saying so (an
account whose `incus list` answers for its own project only). That root list stays when the person answers one
of the machine's helps (the answer drops only the listing of pending updates); only a newer `relay-priv list`
(the agent's `list_updates`) or a new boot replaces it.

*The rule.* Guests block a Linux machine (apt, dnf) when the person has not allowed its reboot and it has updates
to apply, its update count is unknown (the safe side), or a reboot is already required. A machine with guests,
a known 0 updates and no reboot required is not blocked anywhere. One function, `rules.guests_block_reboot`, makes
this call for the approval brief's `reboot_blocked` and for the agent's gate, and the brief says "update count
unknown" for a machine blocked only because its count is unknown. The gate asks the rule twice, about the status
facts (the guests running now, the status count, `reboot_required`, `list_error`) and about the survey facts the
hub keeps (`State.survey_facts`, the facts the brief used), and blocks when EITHER answer blocks. So the gate is
never laxer than the brief the person approved, and guests that only the survey saw still block after they are
stopped. A blocked machine's `going_down` and `apply_updates` are refused, and the refusal tells the agent to
post a help naming the guests.

*Only an allowance lifts a guests block.* Stopping the guests does not lift it. Two things count as the
person's allowance: `relay approve N --allow-reboot m1,m2` (the approval's `allow_reboot`), and, once a version
is approved, `relay answer HELP_ID --allow-reboot` to a help from that machine's agent (`State.allow_reboot`; no
answer text is needed, and the answer then says "reboot allowed"). After the
approval `approve` is no longer possible, so texts shown then give only the `answer` form. An allowance
recorded while the machine's survey was a dry run does not count for a real agent of that machine (with the
mode lock below, this cannot happen inside one run).

*What the person reads.* No text offers "stop them" as a way to lift the block. "After approval" means the
state has an approved version; the agent knows a dry run from its driver, and the brief, `relay status` and the
console from the machine's survey fact `dry_run`. One function, `rules.guests_text`, writes these texts for one
machine; the brief, `relay status`, the agent (its gate refusal, which the agent posts as its help) and the
driver call it, and the console's JavaScript holds a copy with the placeholders M, G, N and HELP_ID that a test
compares with it. G names at most three guests and how many more.

- Real, before approval (the brief, `relay status`, the console): "Reboot blocked by running guests on M (G).
  Allow it at approval: relay approve N --allow-reboot M. Either stop the guests before its slot (then no file
  is needed), or keep them running and, as root on M, run touch /var/lib/relay-priv/allow-reboot before its
  slot. Remove it after the day if it was not used: sudo rm -f /var/lib/relay-priv/allow-reboot." When guests
  block more than one machine, the brief and the console add "One approval allows them all:
  relay approve N --allow-reboot M1,M2."
- Real, after approval (the agent's refusal and help, `relay status`, the console, and the driver's reading of
  relay-priv's own `guests_running`, whose "stop them" detail it keeps only as `priv_detail`): the same, with
  "Allow it with: relay answer HELP_ID --allow-reboot (approve is no longer possible)." in place of the approve
  sentence. `relay status` and the console fill in the id of the machine's open help.
- Real, guests seen only at the survey (the agent's gate and help, the console): when relay-priv's list made
  after the person's last answer (any list when there is none) shows no guest running and the probe counted
  everything, the survey's guests still block (only an allowance lifts a survey block), but they are not called
  running and no file is offered: "Reboot blocked by guests on M seen at the survey (G); the latest list shows
  none running, so no allow-reboot file is needed." and then the allow sentence of that moment.
- The agent's runtime fills a help whose body is about guests (allow-reboot, containers or VMs, guests) while
  its gate blocks: `data.guests` (the guests its gate names: the running ones, then those only the survey saw)
  and `data.guests_stopped` (true for the text above); a model's own differing values go to `data.reported`.
  The console's text for that help names the help's `data.guests` (else the survey's) and uses the
  seen-at-the-survey text when `data.guests_stopped` is true.
- Dry run, at any time: "Reboot blocked by running guests on M (G); dry run: allow it with relay approve N
  --allow-reboot M (before approval) or relay answer HELP_ID --allow-reboot (after approval). Do not stop any
  guest and do not create the allow-reboot file in a dry run." The agent's dry refusal adds "For real,
  relay-priv would refuse the reboot." A dry `reboot` that finds guests running notes, when the person allowed
  the reboot, "dry run: the reboot with guests running (G) was allowed; for real, relay-priv also needs the
  guests stopped or its allow-reboot file." and otherwise the dry text with that same ending (the agent passes
  the allowance and the approved version to the driver's `reboot`). No dry reboot uses the file up, so it would stay into the real day and
  disarm relay-priv's guest guard.

For real, the allowance is the person's statement, not a checked file: they must still either stop the guests
before the slot (then relay-priv needs no file) or create `allow-reboot` on the machine. Guests the probe could
not see (`guests_unknown`: a refused or timed-out `incus list` or `docker ps`, counted from processes instead,
or a listing with no time left) only warn. The probe can miss guests (for example with `/proc` mounted
`hidepid`); then relay-priv refuses the reboot as before and the agent asks for help. libvirt guests are
checked by neither. A change to relay-priv that would let the agent check this itself is described, as
optional, in [RELAY-PRIV.md](RELAY-PRIV.md).

**Starting an agent.** `relay agent` runs in dry run unless given `--for-real`. A dry run never calls relay-priv
or sudo and changes nothing. With `--for-real` on Linux the agent first runs a preflight: `sudo -n relay-priv
status` (read-only), up to three times 10 s apart. It refuses to start, with exit status 4, when relay-priv is
not installed, sudo refuses, the installed file cannot be hashed, or its sha256 differs from `RELAY_PRIV_SHA256`
in `relay/drivers.py`. That constant is sha256 of the same revision's `tools/relay-priv` (a test fails when they
differ), so a deployed copy of `relay/` without `tools/` still compares; the sha256 is the one relay-priv
`status` reports, else the agent hashes `/usr/local/sbin/relay-priv` itself.
An interrupted change or a broken dpkg state only warns, so the agent can still start and roll back. A unit
that runs the agent must not restart on exit 2, 3 or 4 (systemd: `RestartPreventExitStatus=2 3 4`): 2 is a bad
config or arguments and also the mode lock (below), 3 a refused token, 4 a refused `--for-real`. `--preflight-only` runs the preflight and exits without contacting the hub (no
token file needed): in a dry run it reads files only and says whether relay-priv is installed and whether it
has the expected sha256; with `--for-real` it makes the same read-only sudo call. On macOS there is no relay-priv
and the preflight makes no call. In a dry run, a relay-priv error at the survey is information for the
approval; for real, `going_down` and `apply_updates` wait while relay-priv does not answer.

*Host check.* A `[[machine]]` may set `hostname`. When it is set, the `--for-real` preflight (and
`--preflight-only`) compares it with each of this host's names (short names, case-insensitive):
`socket.gethostname()`, and on macOS also `scutil --get LocalHostName` and `scutil --get HostName` (read-only,
5 s timeout each; one not set is skipped). A match with any of them passes; otherwise it refuses with exit 4 and
names every name it compared and where it came from, so a unit copied to the wrong host cannot patch and reboot that host under
another machine's name. A Mac's kernel host name comes from DHCP or reverse DNS (ms1: "Mac.lan", which changes
with the network), so for ms1 set `hostname` to its LocalHostName (`scutil --get LocalHostName`, set by its owner
in System Settings, Sharing), or give ms1 a fixed name with `sudo scutil --set HostName ms1` first. When it is
not set, the preflight prints "hostname not configured for M: cannot check
the agent runs on the right machine".

*Mode lock.* A machine's agent may not change mode inside a run. At its start, after reading the hub's state,
`relay agent` compares its mode (dry unless `--for-real`) with the `dry_run` of its machine's survey in this run
(`State.survey_facts`); when they differ it prints "this run is a DRY|REAL run for M (its survey says so); start
a new run with relay serve --new-run, or start the agent in the same mode" and exits 2. The agent also refuses
a survey of its own whose `dry_run` differs from its earlier survey in the run. So an agent restarted without
`--for-real` in the middle of a real span (ms1 after its restart) cannot turn the real install into a dry
"no apply" back.

## Report

`relay report` (and the hub's `/report`) writes the run's page. Its counts come from the agents' action
records, not from the model's words: a machine is `updated` when an `apply_updates` record applied packages or
found nothing to apply and its check passed; `rehearsed` in a dry run (would apply, nothing to apply, or a dry
person step); `old_packages` after a rollback that worked ("pass after rollback" is not updated); `rollback
failed` when the machine's last real rollback did not work (relay-priv's `rollback_incomplete` or any other
error: its change is still open, and the page's banner says CHANGE STILL OPEN) and `rollback not possible`
when it could not roll back (macOS: the person's install stays), read from the agent's rollback records, else
from the back's `change` (`rollback_failed`, `rollback_impossible`); neither is ever "Pass after rollback"; `not_applied` when it was
skipped; `not_done` while its slot is not finished; `unverified` without an apply record, after a failed apply, or after a real person step that still
lists system updates. When one machine has several apply records, a person step counts over a dry-run result,
over applied, over nothing to apply, over failed. With no apply record at all, the newest back whose data the
agent's runtime filled from its own records (`facts_from: "relay records"`) stands in: its `change`
(`person_step`, `applied`, `would_apply`, `apply_failed`, or a rollback after an apply) and counts give the
machine's apply state, and the page marks it "from the agent's records, in its back message" (an apply record
lost while the hub could not be reached, or ms1's person step asked for without calling `apply_updates`). A
real person step is `updated` only when 0 system updates (`system_pending`, softwareupdate labels without brew)
are pending after it. A failed listing is no evidence: a macOS listing that fails carries the last good
`system_pending` (or none), never 0, and a back made after a failed listing (`list_error`) leaves the person
step `unverified`. The page shows each machine's down and back times by the
hub's clock and the apply's seconds, which the person can turn into `patch_minutes`. A `close_change` record
whose `relay-priv done` was refused (for a reason other than `nothing_to_close`) and never followed by an ok
one is shown on the machine's row and in the banner: the change may still be open. Refusals that came from
a race (the `stale_refusal` records agents log when they acted on an old snapshot) are counted apart from
conflicts.

The run's mode is `real`, `dry` or `sim` (`relay report --mode`; the simulator passes `sim`); without it (the
hub's `/report`), it is inferred from the records: any dry-run apply, reboot, rollback or `back` makes it dry,
and so does a survey with the code-filled `dry_run: true` from a machine with no real change, so a dry run has
its banner from its surveys on. The page says
"dry run" (every change was a dry run), "mixed" (some agents ran for real), "real" or "none" (no change
yet). A dry or mixed run gets a red DRY RUN label and a banner saying nothing was installed, rebooted or rolled
back (on which machines, when mixed), and its tile counts machines rehearsed instead of updated.

## Simulation

`relay sim` runs a patch day on simulated machines with the real channel and agent code, on a simulated
clock. With `--concurrency 1` agents take turns in a fixed order. Above 1 (the default for `--model llm`),
each round gives every agent the same snapshot, asks the models at once and carries out the answers in
the order they arrive (or, with `--seed`, in an order shuffled by the seed once every answer of the round is in, so
call latency does not decide who acts first and a batch can be repeated), so agents act on states that have moved on
the way real agents do. With `--seed S --runs N`, run i (from 0) uses seed S + i; the seed also keys the options
lists (below), so a batch gives every scenario, and both variants of a mirror pair, the same S. The hub and the model run on ms1, so while ms1 installs its updates and reboots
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

A scenario may have a workload (`relay/workload.py`, `WORKLOADS`; none of the scenarios above has one, so
nothing in this paragraph happens in them): synthetic users per service and per machine (piecewise-linear
profiles by UTC time), each machine's cpu, runtimes and copy factor. It lives in Python, never in the config,
the logged config text or the referee, so replays are unaffected. With one, a copy to a machine takes
`copy_minutes` times its copy factor and logs its `source`; a copy to a machine whose runtimes lack the
service's `kind` starts but fails its check, as with `breaks_service` (rollback, then `move_failed`); each
agent's own status (`your_machine_now.planning`) shows its machine's cpu, own load forecast and runtimes and the
users forecast of the services whose home it is (in no message, no `facts` and no other agent's view); and the
result gains `usage_cost`: user-minutes lost, integrated exactly over the day and a 30-minute tail, by service
and by cause (`down`, `dependency_down`, `overload`, `copy`, `split`, and `own` for a machine's own users),
and `key`, a hash of the config text and the workload the day ran under (`relay.workload.workload_key`; the
analyzer prices, replays and checks a run only in the world that key names). Without a workload `usage_cost` is
null.

The placement scenarios (`placement-load-a` and `-b`, `placement-pack`, `placement-peaks`, `placement-runtime-a`
and `-b`, `placement-spare`; see docs/PLACEMENT-DESIGN.md) each have a workload next to their config in
`relay/simrun.py` (an a/b pair shares its config and differs only in private facts), and set
`[rules] service_guidance = "options"`: the agents' view leaves the choice of target and order to them (see
Services, Options mode). The default, `"guided"`, names each step as described above.

`relay practice` runs the same day with a real person: it serves the hub's API, and simulated time stands still while
an approval or an answer is open, so no deadline passes meanwhile. `run_sim(person=...)` is the seam.

## Replay

The log is the only state. The rules' state is rebuilt by applying every logged message of the run in
order; derived messages are in the log, so replay never derives anything. A message and the channel's
reactions to it are written in one transaction, so the log never holds one without the other. A
restarted hub, or an agent after its machine reboots, reaches the same state.

Each run keeps the config it started with. The hub refuses to resume a run whose machines or rules
differ from the config it is given. `relay serve` resumes the latest run unless `--new-run` is given.

## HTTP API

Every request carries `Authorization: Bearer <token>`. The approval app has its own token (`app`): it reads `/state` and
`/messages` as the console does, approves and answers, and nothing else.

| Request | Who | Answer |
| --- | --- | --- |
| `POST /messages` | agent, person | `{"accepted": bool, "message": {...}, "derived": [...]}`; HTTP 400 if malformed |
| `GET /messages?after=ID&wait=S` | any | Messages after ID visible to the caller, waiting up to S seconds (max 30) for one |
| `GET /state` | any | The derived state: phases, leases, version, approval, open slot, survey facts, `allow_reboot`, pinned starts; each open help's `decisions`, when it takes one; for the person, the console and the app `results`, each machine's result as the report words it (`report.RESULTS`); `down_spans` (each machine's down and back times by the hub's clock); and `tool.applied_in_slot`, built from action records, not from the log of messages |
| `GET /facts/<machine>` | any but the app | LabMon facts for the machine, cached |
| `POST /model` | agent | A queued chat completion; agents in a change, and their checkers, go first. One call per agent at a time (429); a call that waits longer than `timeout_s` gets 503 |
| `POST /actions` | agent | Records one of the agent's own actions (list, apply, reboot, rollback, check) and its result |
| `GET /actions` | any but the app | The caller's action records (the person and the console see all) |
| `POST /approve` | person, app | `{"version": N}`, optional `"allow_reboot": [machines]`; posts `approved` (HTTP 400 for a name that is not a machine). `"run"` names the run it is for, which the app must give: HTTP 409 when the hub serves another |
| `POST /answer` | person, app | `{"help": ID, "body": "..."}`, optional `"decision"` and `"allow_reboot": true`; posts `answer`. `"run"` as for `/approve` |
| `GET /events` | console, person | Server-sent events, one per logged message (at most 8 streams) |
| `GET /report` | console, person | The run's report page (static HTML, no scripts) |
| `GET /console` | none | The live console; it reads the token from the URL fragment (`#token=`), which never reaches the server |
| `GET /healthz` | none | `ok` |

The hub closes idle connections after 20 seconds and accepts at most 64 at once.
