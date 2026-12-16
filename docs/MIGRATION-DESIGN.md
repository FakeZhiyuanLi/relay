# Service migration: design (revised after its critique; the build and its review changed the details in docs/DESIGN.md, which is the contract)

## World semantics (sim.py)
- A service has instances: host -> state (copying until t, ready, broken), and an `active` host (where its
  traffic goes). It is up iff its active instance is ready and its host is up and not installing.
- `start_service(m, svc)` (driver action of m's agent): a new instance on m, copying from the active one
  (local data: `copy_s`; stateless: 0). The old instance keeps serving (warm standby, no downtime). m's agent
  is blocked while copying (`copying_until`, separate from installing: checks and m's own services are
  unaffected). Idempotent: an instance already on m -> ok, `running: true`. Refused: m down, capacity.
- Traffic switch: the simulation switches the active instance when the channel confirms a host (a passing
  service check), as a load balancer would after the outside check; instances the channel no longer allows
  (not the host, not an open move's target, not a stray) are stopped. Failover: when the active host starts
  installing or reboots, the active instance moves to another ready instance if there is one.
- Fault `breaks_service` keyed on (service, host): an instance of that service on that host is broken.
- Every up/down change is logged at its exact boundary time, with a cause (host_installing, host_rebooting,
  host_down, broken, no_instance).
- facts() and status() list the movable services a machine runs.

## Channel state
Per service: home, host (confirmed), size, movable, move (open: id, kind push|back, from, to, moved_id,
request_id, deadline), stray (a host where an unconfirmed copy may run), failed_on (hosts where its check
failed today). Usage(m) = sizes of services with host m, plus open moves to m, plus strays on m.
held(m) = movable services with host m, an open move to or from m, or a stray on m.

## Messages
| Type | Sent by | data | Lifecycle? |
| --- | --- | --- | --- |
| `move_service` | owner of the service's host | service, to, (from: optional, filled) | no (budgeted) |
| `move_back` | owner of the service's home: takes it home, or rolls back a failed copy | service | yes |
| `service_moved` | owner of the open move's target, after start_service | service, (on: filled) | yes |
Service checks: `check_request` kind `service` with data.service, sent to checker_now(to, avoid {from owner,
to owner}); `check_result` with data.service and data.machine (the host). Their own branch everywhere
(requests keyed by machine and service; no phase, attempts or failed_checks change).

## Rules (all refusals named; new ones not rounds; state-reading ones are race rules)
- `services_held`: going_down while held(m) is non-empty, except services the person let go down (`down`).
- `moves_open`: going_down while any move or service check of the run is open (serializes moves with every
  slot, including the hub's).
- `capacity`: a move whose target would exceed its capacity by Usage.
- `not_host`: move_service by a non-host owner; move_back by a non-home owner; service_moved by a non-target.
- `move_target`: target down, awaiting_check, failed, skipped, the open-slot holder, the same as the host
  (except a rollback), not movable; move_back while the home is not done (or pending outside its open slot).
- `move_open`: a second move of a service with one open.
- `move_failed`: a move of a service to a host where its check failed today.
- `guests_first`: move_service from a machine that holds a guest whose home is done and up.
- `no_move_pending`: service_moved or a service check_result with no matching open move.
- not_checker / stale_check as today, keyed on (machine, service).

## Flows
- Push: move_service -> target start_service -> service_moved -> check by a third agent -> pass: host =
  target, switch traffic. Fail: stray = target, failed_on += target, move closed; the home owner posts
  move_back (rollback: clears the stray; the service never stopped serving).
- Return: when a machine is done with services away, the channel expects move_back within check_within_s;
  move_back -> home start_service -> service_moved -> check -> host = home.
- Timeouts: an open move (no service_moved) or a service check past check_within_s: re-ask the check (up to
  MAX_REASKS, another checker); otherwise a Help (reason `move`, wait/skip: skip cancels the move, the copy
  becomes stray and is stopped). A return not started in time: Help `services_away` (wait/skip).
- No room: when the open-slot holder is held and a held service has no machine with room (and no move is
  open), a Help `services_held` (decisions down/wait/skip; down lets those services go down with the machine
  for its slot; wait re-asks later; skip skips the slot). While it is open the slot deadline is suspended.
- End of a run: every phase done or skipped, no open move or stray, and every movable service at home (or let
  go down); else outcome partial.

## Scenarios (fixed order: last_slots = rack2, rack-laptop, ms1)
| Scenario | Setup | Expected |
| --- | --- | --- |
| service-migration | rack2: env-faas (local, 3 min); rack-laptop: env-diayn (local, 3 min); capacity 2 each | 2 pushes, 2 returns, downtime 0 |
| migration-capacity | rack2: env-faas, env-ci; rack-laptop: env-diayn, env-web (all local, 1 each); capacity 2 each; vps1 capacity 1 (spare) | rack2 tries rack-laptop first (capacity), moves env-ci to vps1 (services in name order); env-faas has no room: Help, down; rack-laptop: env-diayn to vps1, env-web: Help, down. Downtime only env-faas and env-web, planned |
| migration-fails | as service-migration + env-faas breaks on rack-laptop | the check fails, move_back (rollback), retry refused (move_failed), Help, down; env-faas planned downtime only |

## Measures
SimResult.services (kept in --json): per service downtime by cause, intervals, moves, final host, away at
end. analyze_sim: downtime per service and cause (planned = after a `down` decision), moves requested /
moved / failed / back, refusals by the new rules, Helps by reason, a `moving` part of the day.
