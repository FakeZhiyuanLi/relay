# labmon-crew

A crew of local AI agents that keeps a homelab up to date together. Each machine gets one agent. The agents
negotiate a maintenance schedule among themselves, each changes only its own machine, each one's work is
checked from outside by another agent, and a failed check means a rollback. A person approves the schedule
and steps in only when the agents cannot agree.

labmon-crew runs on top of [LabMon](https://github.com/FakeZhiyuanLi/LabMon). LabMon supplies the shared
facts (machine status, health checks, which services run where) and keeps the patch reports. The crew adds
what LabMon does not have: a channel the agents talk on, and the agents themselves. Approvals happen in
[Tabby on Dopame OS](https://github.com/FakeZhiyuanLi/tabby-acde): an agent stages a command in a Tabby
tab, and nothing runs until the person presses Enter.

**Status: design.** Nothing runs yet. The plan is in [docs/PLAN.md](docs/PLAN.md).

## Parts

| Part | Runs on | What it does |
| --- | --- | --- |
| Crew channel | The model host | An addressed, typed message log with replies, time limits and slot leases. It records every message for the write-up. |
| Node agent | Each machine | A loop with a local model, an allowlist of actions on its own machine, LabMon and the channel. It resumes from the log after its machine reboots. |
| Model queue | The model host | One local model server shared by every agent, with priorities. It logs tokens per second, wait times and failures. |
| Tabby status (optional) | Tabby | Agents tell Tabby directly whether they are working, waiting or done. |

## Model

The agents use a local Qwen model: Qwen3.6-35B-A3B (4-bit, about 21 GB) on a 36 GB Mac, and Qwen4-35B-A3B
(4-bit, about 31 GB) on a machine with room for it. No machine data is sent to a hosted model.

## Safety

- An agent changes only its own machine, and only through its allowlist: list and apply updates, reboot,
  check services, roll back.
- Before a change, the owner records what is running and how to roll it back.
- Reboots of production machines wait for the person's approval.
- Messages carry status and short evidence, never private files or credentials.
