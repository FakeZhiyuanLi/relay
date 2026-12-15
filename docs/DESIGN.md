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
| `check_request` | channel | `machine`, `attempt` | Sent to the checker after `back` |
| `refused` | channel | `rule`, `reason`, `attempt` | Sent to the sender |
| `timeout` | channel | `for`, `missing`, `types` | Sent to all |
| `approve_request` | channel | `version`, `schedule` | Sent to the person |
| `help` | channel | `thread`, `rounds`, `parties` | Sent to the person and the parties |
| `approved` | person | `version` | |
| `answer` | person | free | Needs `re` to a `help` message |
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
| `stale_version` | An `agree` or `approved` for a version that is not current (or, for `approved`, not the one requested) |
| `not_approved` | `going_down` before the schedule is approved |
| `checker_first` | `going_down` while an earlier slot's machine is not `done` |
| `one_machine_down` | `going_down`, or `rollback` from a machine that is up, while a machine it depends on, or that depends on it, is down |
| `owner_only` | `going_down`, `back` or `rollback` naming another machine |
| `bad_phase` | `going_down` when not `pending`, `back` when not down, `rollback` when `pending` |
| `not_checker` | `check_result` from an agent that is not the machine's checker |
| `no_check_pending` | `check_result` for a machine that is not `awaiting_check` |
| `no_evidence` | `check_result` without evidence (when `checker_must_pass` is on) |
| `cite` | `object` without a rule or evidence, or `object`/`evidence`/`answer` without `re` |
| `round_limit` | An agent message in a thread that has been escalated to Help and not yet answered |
| `budget` | An agent message beyond its message budget for the run. The budget counts accepted messages and refused attempts (but not refusals for the budget itself or after `stop`) |
| `stopped` | Any agent message after `stop` |
| `sender` | A type the sender may not send (agents cannot send channel or person types) |

**Round limit.** A thread is a message and all replies to it, through `re`. Each `object` or `refused`
in a thread is one round. When a thread passes `max_rounds` (default 3), the channel sends `help`; the
thread's agents are refused until the person answers that `help`, which resets the count. A `propose`
for a slot whose clash is waiting for the person is refused the same way, with or without `re`.

**Deadlines.** A message with `expects` must be answered (with `re` to it) by each listed sender with one
of the listed types within `within_s` seconds; otherwise the channel sends `timeout` to all. The channel
adds three expectations of its own, matched by sender and type without `re`: `back` or `rollback` after
`going_down` (`back_within_s`), `check_result` after `check_request` (`check_within_s`), and `rollback`
after a failed check (`back_within_s`). An `approve_request` expects `approved` within `approve_within_s`.

**Actions.** An agent may run `apply_updates` and `reboot` only while its machine is `down` in its own
approved slot, and `rollback` only after posting `rollback`. `relay.rules.may_act` is the check; agents
call it before acting.

## Replay

The log is the only state. The rules' state is rebuilt by applying every logged message of the run in
order; derived messages are in the log, so replay never derives anything. A restarted hub, or an agent
after its machine reboots, reaches the same state.

## HTTP API

Every request carries `Authorization: Bearer <token>`.

| Request | Who | Answer |
| --- | --- | --- |
| `POST /messages` | agent, person | `{"accepted": bool, "message": {...}, "derived": [...]}`; HTTP 400 if malformed |
| `GET /messages?after=ID&wait=S` | any | Messages after ID visible to the caller, waiting up to S seconds (max 30) for one |
| `GET /state` | any | The derived state: phases, leases, version, approval, open slot |
| `GET /facts/<machine>` | any | LabMon facts for the machine, cached |
| `POST /model` | agent | A queued chat completion; agents in a change go first |
| `POST /approve` | person | `{"version": N}`; posts `approved` |
| `GET /events` | console, person | Server-sent events, one per logged message |
| `GET /healthz` | none | `ok` |
