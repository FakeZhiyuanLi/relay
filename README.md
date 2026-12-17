# relay

Local AI agents, one per machine, patch a homelab together on one "patch day". They negotiate a schedule
on a shared channel. Each agent changes only its own machine, another agent checks each machine from
outside before the next slot opens, and a failed check means a rollback. A person approves the schedule
once (in [Tabby on Dopame OS](https://github.com/FakeZhiyuanLi/tabby-acde)) and answers Help messages.

relay is an experiment. Its main output is the record of how the agents interact, so every message,
model call and decision is stored, and every run ends with a report page.

**Status:** milestones 2 (hub, channel and rules), 3 (agents on simulated machines with a scripted
model), 4 (Qwen agents on simulated patch days: 51 runs in four batches, see
[docs/SIM-FINDINGS.md](docs/SIM-FINDINGS.md)) 5 (live console and report page) and 6 (relay-priv: real updates applied, checked and rolled back on two
throwaway containers, see [docs/RELAY-PRIV.md](docs/RELAY-PRIV.md)) are done, and milestone 1 is measured: Qwen4-35B-A3B in 16.7 GB
on ms1, about 100 tok/s alone and 34 tok/s each with five agents, 95% valid actions in JSON mode
([docs/BENCHMARKS.md](docs/BENCHMARKS.md)). See [docs/PLAN.md](docs/PLAN.md) for the patch-day plan and [docs/DESIGN.md](docs/DESIGN.md)
for the protocol and the rules.

## Parts

| Part | Runs on | What it does |
| --- | --- | --- |
| relay hub (`relay serve`) | ms1 | The channel's HTTP API and rules, the SQLite log, the model queue, the console page, the report generator, and the only reader of LabMon |
| Model server | ms1 | [oMLX](https://github.com/jundot/omlx) serving Qwen4-35B-A3B (oQ3e) behind an OpenAI-compatible endpoint. Only the hub calls it |
| relay agent (`relay agent --machine NAME`) | Each machine | The agent loop: one schema-checked action per model turn, through an allowlist |
| relay-priv | Each Linux machine, owned by root | The only way an agent gets root: `list`, `stage`, `apply`, `rollback`, `reboot`, `status`, `done`, each allowed by one exact sudoers line. It stages verified copies of the installed versions before it changes anything ([docs/RELAY-PRIV.md](docs/RELAY-PRIV.md)). On ms1 (macOS) the person installs the updates and restarts |
| relay bridge | The person's Mac | Stages approvals in Tabby; nothing runs until the person presses Enter |

[LabMon](https://github.com/FakeZhiyuanLi/LabMon) is not changed. relay reads it through its `labmon`
command. One LabMon note per run is planned; until relay writes it, the person adds it.

## Principles

- **The channel is the referee.** Leases, one machine down at a time, deadlines, budgets and round limits
  are enforced in code, never left to a model's goodwill.
- **Agents talk only through the channel**, so the log is the whole story.
- **Each agent acts only on its own machine**, through an allowlist.
- **One action per model turn**, as JSON checked against a schema.
- **No dependencies:** Python 3.9+ standard library, SQLite and plain HTTP.
- **The same code runs for real and in simulation:** actions go through a driver.

## Running it

```sh
python3 -m unittest discover -s tests -v          # 330+ tests, no model needed
python3 -m relay sim --scenario rsync-break        # a simulated patch day, scripted model
python3 -m relay --config relay.toml sim --scenario clean --model llm   # the same with the model
python3 -m relay sim --scenario stubborn --report reports/   # also write the run's report page
python3 -m relay --config relay.toml serve      # the hub; the console is at /console#token=<console token>
```

Scenarios: `clean`, `backup-window`, `rsync-break`, `slot-clash`, `stale-status`, `crash-mid-reboot`,
`stubborn`, `lost-machine`, and three where services move to another machine during their home's slot so they
stay up: `service-migration`, `migration-capacity`, `migration-fails` (simulation only; see Services in
[docs/DESIGN.md](docs/DESIGN.md)).

## License

[MIT](LICENSE)
