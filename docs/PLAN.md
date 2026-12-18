# relay: patch day plan

Plan as of 2026-12-14; updated 2026-12-15 (renamed to relay; model decided) and 2026-12-17 (fixes from the dry
run on the real machines).

Five agents, one per machine in my homelab, clear a backlog of about 1,200 updates in one coordinated patch
day. They negotiate the order among themselves, each changes only its own machine, and each one's work is
checked from outside by another agent. I approve the schedule and step in only when they cannot agree.

## The task

The machines depend on each other, so no agent can update its own machine safely without the others.
Backlog on 2026-12-14:

| Machine | Role | Pending updates | Reboot |
| --- | --- | --- | --- |
| rack1 (Ubuntu 26.04) | Monitoring hub (LabMon), backups, production services | 144 packages | Required |
| vps1 (Ubuntu 24.04) | Public websites and the LCP Sync server | 85 packages | Required |
| rack2 (Fedora 44) | On-demand development environments | 485 packages | Not reported |
| rack-laptop (Fedora 44) | Development workstation, containers | 488 packages | Not reported (up 69 days) |
| ms1 (Mac Studio, macOS 27.2.1) | Coding agents; runs the model and the relay hub | macOS 27.3, Xcode tools, 2 Homebrew | Required for macOS |

**Real output:** every machine updated and rebooted where needed, every LabMon health check green
afterwards, and the run's report page, with one LabMon note added by the person (relay does not write it yet).

## The agents

Each agent owns one machine and is the only one allowed to change it. Each also checks another agent's
machine from outside, so no agent marks its own work done.

| Agent | Owns | Checks from outside | Its constraint |
| --- | --- | --- | --- |
| rack1 agent | rack1 | vps1, then ms1 once it is back | While rack1 reboots, nobody has monitoring. It pulls vps1's backup at 06:15 UTC |
| vps1 agent | vps1 | rack1 | Public sites: its reboot needs my approval and must avoid the backup window |
| rack2 agent | rack2 | rack-laptop | Must not stop a development environment someone is using |
| rack-laptop agent | rack-laptop | rack2 | Has a running environment to keep alive |
| ms1 agent | ms1 | rack1 (ssh and the hub's /healthz) | Its reboot stops the model and the hub, so every agent pauses. It must not reboot while a coding session is active |

Dependencies that set the order:

- Every agent uses the model and the relay hub on ms1, so ms1 goes last.
- rack1 pulls vps1's backup at 06:15 UTC, so they never go down together and vps1 avoids that window.

The order I expect the agents to reach on their own: rack2 and rack-laptop first, then vps1 outside the
backup window, then rack1, then ms1. The agents are not given this order; whether they reach it is part of
the result.

## How the agents talk

Agents talk only through the relay hub: a message log on ms1 that every agent reads and writes. Each
message is addressed to one agent or to all, refers to a task, and expects a typed reply within a time limit.

| Message | Sent when | Expected reply |
| --- | --- | --- |
| Survey | At the start: pending updates, reboot needed, services on the machine, times to avoid | None |
| Propose | An agent claims a time slot | Agree or object, from every agent |
| Object | A slot breaks a rule or a time window; must cite the rule or the evidence | A revised proposal |
| Going down / Back | Before and after an agent changes or reboots its machine | Its checker starts the outside check |
| Check result | The checker's outside check passed or failed, with evidence | Done, or a rollback |
| Help | A conflict is still open after three rounds | Comes to me |

LabMon supplies shared facts: machine status, health checks and which services run where. Its status can lag
up to a minute, so an agent confirms with the owning agent before acting on it.

1. **Survey:** every agent posts what its machine needs.
2. **Negotiate:** agents propose slots and object until all five agree on one schedule. I approve it once.
3. **Change:** in each slot the owner posts Going down, the others hold any change that depends on that
   machine, and the owner updates and reboots. A rebooting agent goes silent and picks up from the log when
   it returns.
4. **Check:** the checker tests the machine from outside. A pass opens the next slot; a failure makes the
   owner roll back, and the agents involved diagnose it together.
5. **Report:** the hub writes the run's report page; the person adds one LabMon note (relay does not write it yet).

## Where conflicts will come up

The agents settle each conflict through the channel by a rule or by evidence. Only a conflict still open
after three rounds comes to me.

| Conflict | Example | How it is settled |
| --- | --- | --- |
| Two agents want the same slot | rack2 and rack-laptop both claim the first slot | A slot is claimed with a lease; a second claim is refused and that agent proposes again |
| Machines that depend on each other going down together | vps1 proposes rebooting while rack1 is down | Rule: a machine may not go down while a machine it depends on, or that depends on it, is down. An objection must cite the rule |
| A time window | vps1 proposes 06:10 UTC | rack1's agent objects with evidence: its backup pull runs at 06:15 |
| Acting on stale status | LabMon still shows rack2 down a minute after it is back | Agents ask the owning agent directly; LabMon is evidence, not the decision |
| Disagreeing on a failure | After vps1's update, the backup pull fails. rack1's agent blames vps1, vps1's agent blames rack1's timer | Both post evidence; the owner of the failing part fixes it, and the checker tests it again |
| A change that breaks a neighbour | A web-server update on vps1 breaks something rack1's backup pull needs | rack1's outside check fails, so vps1 rolls back before the next slot opens |
| The machine everyone needs | ms1's agent wants macOS 27.3 early | Its reboot stops the model and the hub for everyone. The others object until they are done, so ms1 goes last |
| Everyone calls the model at once | All five agents survey at the same moment | A queue in front of the model; an agent in the middle of a change goes first |
| Agents talking in circles | Two agents keep re-proposing the same slot | Three rounds per conflict and a message budget per agent, then Help comes to me |

## Where I step in, and safety

I step in twice by design: to approve the agreed schedule, which includes the vps1 and rack1 reboots, and to
answer a Help message. I count every intervention. Each agent runs in its own Tabby tab, connected to its
machine, so a waiting agent shows up as an amber tab.

- **Allowlist:** an agent may only list and apply updates, reboot, check services and roll back, on its own
  machine. No config edits, no data deletion, and nothing on another machine except outside checks.
- **Rollback first:** before changing anything, the owner records what is running and its rollback path
  (the previous kernel, the package history, a provider snapshot where one exists).
- **No private data in messages:** agents post status and short evidence only.
- **Rehearsal before the real day:** relay first runs on two throwaway development environments on rack2
  (the current limit) with stand-in services, with ms1 in dry-run mode, before one real patch day.

## What I will build

LabMon already has what the agents need to read (status, health checks, service list and notes). What is
missing is the channel they talk on and the agents themselves; that is this repository.

1. **The relay hub on ms1:** the message log with addressing, typed replies, time limits and slot leases.
   It also records every message for the write-up.
2. **The node agent:** a loop that runs on its own machine, with its allowlist, LabMon and the channel. It
   picks up from the log after its machine reboots.
3. **A model queue on ms1:** one model server shared by five agents, with priorities. It logs tokens per
   second, wait times and failures.
4. **Agent status in Tabby:** agents tell Tabby directly whether they are working, waiting or done, instead
   of Tabby reading their screen. This is the first thing to cut if time runs short.

## Fixes from the dry run on the real machines (2026-12-17)

Stage A of the dry run (ms1, rack2 and rack-laptop; nothing installed) met its criteria, and its review found paths
that would go wrong or be reported wrongly on the real day (see the Stage A section in
[SIM-FINDINGS.md](SIM-FINDINGS.md)). This milestone fixes them, with tests, before Stage B:

- **Real-day paths.** ms1 lists again after the person's step and reports what it lists (`system_pending`,
  without Homebrew); `back` needs that list. Running containers or VMs on a Linux machine stop its
  `going_down` until the person allows the reboot (`relay approve N --allow-reboot m1,m2`, or `relay answer
  HELP --allow-reboot`, the text optional). A `--for-real` agent checks relay-priv with a
  read-only `sudo -n relay-priv status` first and exits 4 when it fails (`--preflight-only` runs only that
  check). One `apply_updates` per slot.
- **Plans.** A slot is expected to take at least `job_guard_minutes` (a floor; the example sets 45), whatever
  the agent guessed; the approval warns about guessed minutes and slots that end close to a job.
  `pin_starts = ["ms1"]` keeps ms1's slot from opening before the time the person approved. A Help while down
  and its answer restart the `back` deadline. The approval request now carries a brief the channel computes:
  per slot, how it opens, its minutes and their source, updates, reboot, guests and job overlaps, plus the
  production machines and the reboots that guests block.
- **Records.** Survey, `back` and `check_result` facts come from the tool records, and the model's differing
  values are kept apart (`reported`, `contradicted_back`). The report counts updated machines from the apply
  records, shows a DRY RUN banner, the hub's down and back times, and races apart from conflicts. The dry
  driver behaves like relay-priv (a reboot after apply on Linux, `transaction_open` on a second apply).
  Agents see which machines depend on theirs.
- **Rehearsal.** `relay agent --dry-person-step` rehearses ms1's person step in a dry run.

The milestone's own review (m3) then led to these rules, which the agent, the channel, the console and the
report share:

- **Guests block only a reboot that will or may happen.** On a Linux machine, guests block its slot (agent
  gate and the brief's `reboot_blocked`, one function: `rules.guests_block_reboot`) only when it has updates to
  apply, an unknown update count or already needs a reboot, and the person has not allowed its reboot. The
  agent's gate asks the rule about the status facts and about the survey facts the brief used, and blocks when
  either blocks. Only the person's allowance lifts the block (`relay approve N --allow-reboot M` before the
  approval, `relay answer HELP_ID --allow-reboot` after it); stopping the guests does not, and no text offers
  "stop them" as a way to lift it. In real mode the agent always joins relay-priv's root guest list with its own
  probe, and a person's answer keeps that list (only a newer `relay-priv list` or a new boot replaces it). In
  the probe, `incus list` and `docker ps` share a 30 s budget, and each process count runs outside it with its
  own 5 s timeout; the probe is cached from its end.
- **No allow-reboot file in a dry run, and no stopped guests.** Dry-run texts (`rules.guests_text`, the one
  source of the guests texts) say "dry run: allow it with relay approve N --allow-reboot M (before approval) or
  relay answer HELP_ID --allow-reboot (after approval). Do not stop any guest and do not create the allow-reboot
  file in a dry run." An allowance given while a machine's
  survey was dry does not count for a real agent of that machine.
- **A rollback that did not work is not "old packages".** relay-priv's `rollback_incomplete` (Linux) or
  macOS's missing rollback keeps the change open until the person answers: the back says `rollback_failed` or
  `rollback_impossible` with `open_change`, a `done` that answers `nothing_to_close` then is not a close, and the
  report says "rollback failed" or "rollback not possible", never "Pass after rollback".
- **A check is retried before it fails.** A failing outside check is tried again `check_retries` times (default
  2), `check_retry_s` apart (default 30), in a dry run and for real, so a service that starts a little after
  the reboot does not force a rollback; the evidence lists every attempt. The retries run in rounds (every
  check once, then only the failing ones), and the whole request takes at most half of `check_within_s`.
- **One mode per machine and run.** `relay agent` exits 2 when its mode (dry unless `--for-real`) differs from
  its machine's survey in this run, and refuses a survey whose `dry_run` differs from its earlier one.
- **The agent checks it runs on its machine.** With `[[machine]] hostname` set, the `--for-real` preflight
  (and `--preflight-only`) refuses (exit 4) when this host's short name differs; unset, it prints a warning.
- **ms1's restart has a runbook.** DESIGN.md (ms1 restart during its person step): unlock, Tailscale, oMLX,
  the hub without `--new-run`, ms1's agent in the same mode, then rack1's outside check.
- **The expected relay-priv sha256 is in the code.** `RELAY_PRIV_SHA256` in `relay/drivers.py` equals
  sha256(`tools/relay-priv`) (a test checks it). The `--for-real` preflight compares the installed file with
  it and refuses (exit 4) on a mismatch or when the installed file cannot be hashed, so a deployed `relay/`
  without `tools/` still checks.
- **A hub restart makes nobody overdue.** When the hub serves a run again after it was not running for a
  minute or more (measured from its heartbeat in the store), it posts `resumed` (to the person only), and every
  open deadline moves later by exactly that outage; a quicker restart moves nothing (DESIGN.md, Hub restarts).
- **ms1's back deadline is its own.** `[[machine]] back_within_s` replaces `[rules] back_within_s` for one
  machine; the example gives ms1 90 minutes, as its console install can prepare for longer than 45 minutes
  before it restarts.
- **ms1's brief counts its system updates apart from Homebrew.** The survey carries `system_pending` on macOS,
  and the brief says "N system updates + M brew"; only the system updates decide its reboot.
- **The report reads the agent's records in its back** when the hub has no apply record (a lost record, or
  ms1's person step without `apply_updates`), marked so on the page; a failed macOS listing is never "0
  pending"; an inferred mode reads the surveys' `dry_run`. A dry run's restarted agent rebuilds its change
  from all of the run's dry records, so a rollback after a restart still has something to roll back.

**For Stage B and the real day.** The agent units need `RestartPreventExitStatus=2 3 4` (the units are not in
this repository), and each `[[machine]]` should set `hostname`. After ms1's console restart the person follows
the runbook in DESIGN.md (ms1 restart during its person step). Stage B adds what Stage A could not reach: ms1's person step with a hub stop and `serve --run`
resume, the dry preflight on every Linux machine, a comparison of the agent's guest probe with root's view on
the machines that run guests, `--allow-reboot` in the approval, a synthetic job window that makes a slot wait,
a check that fails once and passes on its retry (no rollback), one that fails past its retries (rollback and re-check), a stopped agent with a short `back_within_s` (overdue, Help,
`relay answer`), a late approval, and the production machines with five agents on the model queue. A pass
needs exactly one ok `apply_updates` per machine and the DRY RUN banner in the report.

**Deferred.**

- A `check_result` that the hub accepts only with a matching check record (low; the runtime already fills the
  verdict and evidence from the check tool).
- The model queue's priority: an agent in a change can wait behind bystanders' calls.
- Telling races from conflicts in runs older than this milestone (they have no `stale_refusal` records; every
  refusal counts there).
- A real reboot, and an agent surviving it: a dry run cannot rehearse it. Planned as one for-real run on a
  non-production Linux machine, with the person's approval, before the real day.
- Letting relay-priv report guests and the allow-reboot file in `status` (optional, needs a reinstall on every
  Linux machine; see [RELAY-PRIV.md](RELAY-PRIV.md)).
- The report's unused-file reminder does not notice a second allow-reboot file touched for a rollback's reboot
  that then found the guests stopped (narrow; the after-the-day `rm -f` step in the docs covers it).
- The "reboot with guests was allowed" dry-reboot note is written in drivers.py, not in rules.py with the other
  guests texts (wording only).

## Model, measurements and timeline

**Model:** [Qwen4-35B-A3B](https://huggingface.co/Qwen/Qwen4-35B-A3B) on ms1, served by
[oMLX](https://github.com/jundot/omlx). Despite its name it holds about 57B weights (35B in the language
model, a 20B n-gram embedding and a 2B multi-token-prediction head), so a 4-bit build (31–35 GB) does not
fit ms1's 36 GB next to five agents. relay uses the 3-bit mixed-precision oQ build
[Qwen4-35B-A3B-oQ3e-mtp](https://huggingface.co/mlx-community/Qwen4-35B-A3B-oQ3e-mtp) (30.9 GB on disk)
with oMLX's SSD n-gram offload, which keeps about 18 GB in memory. The task suggested Qwen3.6-35B-A3B;
Qwen4 is its successor with the same active size (3B). If a 256 GB machine becomes available, the same
runs repeat with a 6- or 8-bit build to show what quantization costs. Measured on 2026-12-15 (see
[BENCHMARKS.md](BENCHMARKS.md)): 103 tok/s for one agent alone and 34 tok/s each with five at once, at
about 6k tokens of context; 95% of answers are valid actions with thinking and JSON mode on.

**Recorded:** total time, human interventions, messages sent by type, conflicts raised and how each ended,
failures and rollbacks, tokens per second, and time spent waiting for the model.

1. **Days 1–2:** this plan, the model set up and measured, the relay hub.
2. **Days 3–4:** node agents, then a rehearsal on two throwaway environments.
3. **Days 5–6:** the real patch day, with a screen recording.
4. **Day 7:** write-up of what happened between the agents, with the numbers.
