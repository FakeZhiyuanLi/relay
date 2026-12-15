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
| `propose` | agent | `slot` (1..number of machines), optional `start` (`HH:MM` UTC), `minutes` | Claims a slot; moves the sender's earlier claim |
| `object` | agent | `rule` (text) or `evidence` (non-empty object) | Needs `re` |
| `agree` | agent | `version` | Accepts schedule version N |
| `evidence` | agent | `evidence` (non-empty object) | Needs `re` |
| `going_down`, `back`, `rollback` | agent | optional `machine` (must be the sender) | |
| `check_result` | agent | `machine`, `pass` (bool), `evidence` (non-empty object) | Only from that machine's checker |
| `help` | agent | free | To the person, when the agent is stuck (one open at a time) |
| `check_request` | channel | `machine`, `attempt` | Sent to the checker after `back` |
| `refused` | channel | `rule`, `reason`, `attempt` | Sent to the sender |
| `timeout` | channel | `for`, `kind`, `missing`, `types` | Sent to all |
| `approve_request` | channel | `version`, `schedule` | Sent to the person |
| `help` | channel | `reason` (`rounds`, `budget`, `failed_checks`) and its subject | Sent to the person and the agents concerned |
| `approved` | person | `version` | |
| `answer` | person | free | Needs `re` to an open `help` message |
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
```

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
| `checker_first` | `going_down` while an earlier slot's machine is not `done` |
| `too_early` | `going_down` more than a minute before the slot's agreed start (`data.start`, "HH:MM" UTC). The start is the occurrence nearest the approval, 12 hours either way. Not a round |
| `one_machine_down` | `going_down`, or `rollback` from a machine that is up, while a machine it depends on, or that depends on it, is down |
| `owner_only` | `going_down`, `back` or `rollback` naming another machine |
| `bad_phase` | `going_down` when not `pending`, `back` when not down, `rollback` when `pending` |
| `not_checker` | `check_result` from an agent that is not the machine's checker |
| `no_check_pending` | `check_result` for a machine that is not `awaiting_check` |
| `no_evidence` | `check_result` without evidence (when `checker_must_pass` is on) |
| `cite` | `object` without a rule or evidence, or `object`/`evidence`/`answer` without `re` |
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

**Round limit.** A thread is a message and all replies to it, through `re`. Each `object` or `refused`
in a thread is one round. A refusal of a message without `re` joins the thread of the sender's last
refusal by the same rule, so repeating a refused message also counts. When a thread passes `max_rounds`
(default 3), the channel sends `help`; the thread's parties are refused until the person answers that
`help`, which resets the count. A `propose` for a slot whose clash is waiting for the person is refused
the same way, with or without `re`.

**Other Help.** The channel also sends `help` when an agent uses up its budget (an answer gives it another
`message_budget`), and when a machine fails its check `max_rounds` times (an answer resets the count).
An agent may send `help` itself, for example after three invalid model answers in a row.

**Deadlines.** A message with `expects` must be answered (with `re` to it) by each listed sender with one
of the listed types within `within_s` seconds; otherwise the channel sends `timeout` to all. The channel
adds expectations of its own, matched by sender and type without `re`: `going_down` from the holder of a
slot that opens (`slot_within_s`, counted from the agreed start when that is later), `back` or `rollback` after `going_down` and `back` after `rollback`
(`back_within_s`), `check_result` after `check_request` (`check_within_s`), and `rollback` after a failed
check (`back_within_s`). An `approve_request` expects `approved` within `approve_within_s`. An expectation
that can no longer be met closes: a rollback cancels the pending check, and a new proposal cancels an
approval request for the old version.

**Time.** The referee's state comes only from logged messages, so a replay at any time reaches the same
state. Only `too_early` looks at the clock, when a message arrives. The state summary gives `approved_at`
and `starts_at` (each agreed start as a time) so agents know when their slot opens.

**Actions.** An agent may run `apply_updates` and `reboot` only while its machine is `down` in its own
approved slot, and `rollback` only after posting `rollback`. `relay.rules.may_act` is the check; agents
call it before acting.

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
is checked (one that falls in the outage fires when the hub is back); between the end of the install and the restart only ms1's own agent is asked, to restart it. An
answer that arrives during the outage, or after a limit was reached, is lost. The agents are not told that
ms1 hosts the hub; `facts` on ms1 shows its services, as LabMon would. A model call that fails costs that agent its turn; ten in a row for one agent end
the run. Applying updates blocks the agent for the machine's apply time, and rack1 pulls vps1's backup
daily at 06:15 UTC for 9 minutes: the job is missed if either machine is down in that window (a machine counts as down while it reboots, not while it installs, and the job ignores the rsync fault). Only rack1's
status shows the job, with today's result (`not run yet`, `running`, `ok` or `missed (why)`), and an outside
check of rack1 reports the same result. An outside check reports every probe it ran, passing or not (for
vps1, the backup pull), and what LabMon shows for the target (`labmon_status`): evidence, not the decision. A refusal counts as stale when its rule reads the channel's
state (a lease, a version, a phase) and the channel had logged other messages between the agent's snapshot
and its post.

Faults: `rsync-break` fails vps1's outside check (backup pull, `rsync exit 23`) after it applies updates;
`stale-status` makes LabMon show rack2 offline for 90 s after it boots; `crash-mid-reboot` hangs
rack-laptop's boot for 30 extra minutes (past the `back` deadline) and restarts its agent, which rebuilds
what it knows from the hub's log.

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
