# relay: patch day plan

Plan as of 2026-12-14; updated 2026-12-15 (renamed to relay; model decided).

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
