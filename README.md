# relay

Local AI agents, one per machine, patch a homelab together on one "patch day". They negotiate a schedule
on a shared channel. Each agent changes only its own machine, another agent checks each machine from
outside before the next slot opens, and a failed check means a rollback. A person approves the schedule
once and answers Help messages, in a terminal or in relay's [approval app](apps/README.md).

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
| [Approval app](apps/README.md) | The person's Mac | Shows the plan and the open questions, and sends the person's approval and answers to the hub, each after a second click. Built with 0x00 Community's [acdev](https://github.com/0x00-Community/acdev). Tried on practice days only so far |
| [Hub on j8](hubs/j8/README.md) | The hub machine | The message board and the agents' debate in JavaScript, run by 0x00 Community's [j8](https://github.com/0x00-Community/j8): `relay debate serve --j8`. Used for real debates; patch days on it are practice days only, a real one uses the Python hub |

[LabMon](https://github.com/FakeZhiyuanLi/LabMon) is not changed. relay reads it through its `labmon`
command. One LabMon note per run is planned; until relay writes it, the person adds it.

## Principles

- **The channel is the referee.** Leases, one machine down at a time, deadlines, budgets and round limits
  are enforced in code, never left to a model's goodwill.
- **Agents talk only through the channel**, so the log is the whole story.
- **Each agent acts only on its own machine**, through an allowlist.
- **One action per model turn**, as JSON checked against a schema.
- **No dependencies:** Python 3.9+ standard library, SQLite and plain HTTP. The one exception is optional:
  with `[model] provider = "anthropic"` the hub (and `relay sim`) call Claude through the `anthropic`
  package, from a Python 3.10+ venv; the agents stay standard-library only.
- **The same code runs for real and in simulation:** actions go through a driver.

## Running it

```sh
python3 -m unittest discover -s tests -v          # 640+ tests, no model needed
python3 -m relay sim --scenario rsync-break        # a simulated patch day, scripted model
python3 -m relay --config relay.toml sim --scenario clean --model llm   # the same with the model
python3 -m relay sim --scenario stubborn --report reports/   # also write the run's report page
python3 -m relay practice                          # a simulated day that waits for your approval and answers
python3 -m relay --config relay.toml serve      # the hub; the console is at /console#token=<console token>
```

With Claude as the model (see the commented `[model]` section in `relay.example.toml`):

```sh
/opt/homebrew/bin/python3.11 -m venv .venv && .venv/bin/pip install anthropic   # once, on the hub machine
ant auth login --no-browser                                                     # once: your Console sign-in
.venv/bin/python -m relay --config relay-claude.toml sim --scenario clean --model llm --runs 3
.venv/bin/python -m relay --config relay-claude.toml serve
```

Scenarios: `clean`, `backup-window`, `rsync-break`, `slot-clash`, `stale-status`, `crash-mid-reboot`,
`stubborn`, `lost-machine`, and three where services move to another machine during their home's slot so they
stay up: `service-migration`, `migration-capacity`, `migration-fails` (simulation only; see Services in
[docs/DESIGN.md](docs/DESIGN.md)).

On the machines, each agent runs in dry run unless told otherwise, and the person uses the same CLI:

```sh
python3 -m relay --config relay.toml agent --machine rack2 --token-file agent.token   # dry run: changes nothing
python3 -m relay --config relay.toml agent --machine rack2 --preflight-only           # dry: is relay-priv installed, with the expected sha256? (no sudo)
python3 -m relay --config relay.toml agent --machine rack2 --for-real --preflight-only   # read-only sudo -n relay-priv status
python3 -m relay --config relay.toml agent --machine ms1 --token-file agent.token --dry-person-step   # rehearse ms1's person step
python3 -m relay --config relay.toml approve 3 --allow-reboot rack1,rack-laptop   # approve; these may reboot with containers running
python3 -m relay --config relay.toml answer 42 --allow-reboot                     # the same, answering that agent's help (text optional: "reboot allowed")
python3 -m relay --config relay.toml report --mode dry --out report.html          # real | dry | sim; a dry run gets a DRY RUN banner
```

`relay agent` exits 2 for a bad config or arguments (for example `--dry-person-step` with `--for-real`, or on
a machine that is not macOS), and also when its mode differs from its machine's survey in this run (the mode
lock: start it in the same mode, or start a new run with `relay serve --new-run`); 3 when the hub refuses its
token; and 4 when `--for-real` is refused because relay-priv did not pass the preflight or, with `hostname` set
in the machine's `[[machine]]`, none of this host's short names matches it (on macOS also its LocalHostName and HostName; for ms1 use
`scutil --get LocalHostName`) (unset, the preflight warns "hostname not
configured"). A service unit should not restart on these (`RestartPreventExitStatus=2 3 4`). The preflight
compares the installed relay-priv with `RELAY_PRIV_SHA256` in `relay/drivers.py` (the sha256 of this revision's
`tools/relay-priv`), so a copy of `relay/` alone still checks.

Containers or VMs on a Linux machine block its slot when it has updates to apply, its update count is unknown, or
it already needs a reboot; a known 0 updates and no reboot pending does not block it. Only the person's
allowance lifts the block, and stopping the guests does not: `relay approve N --allow-reboot rack2` at the
approval, or `relay answer HELP_ID --allow-reboot` to the agent's help after it. For real, relay-priv then also
needs, before the slot, either the guests stopped (then no file is needed) or, as root on that machine, `sudo
touch /var/lib/relay-priv/allow-reboot` for each such reboot ([docs/RELAY-PRIV.md](docs/RELAY-PRIV.md)). Only
a reboot that finds guests running uses the file up, so after the day remove a file that was not used (no
reboot was needed, the slot was skipped, or the guests were stopped after all): as root on that machine,
`sudo rm -f /var/lib/relay-priv/allow-reboot`. The report names each allowed machine that finished without such
a reboot. In a
dry run the allowance is enough: do not stop any guest and do not create the allow-reboot file in a dry run (no
dry reboot uses it up, so it would stay into the real day).

An outside check that fails is tried again (`[rules] check_retries`, default 2, `check_retry_s` apart, default
30 s) before it counts as failed and the machine rolls back. The checks run in rounds (every check once, then
only the failing ones), and one check request takes at most half of `check_within_s` (default 900 s), so the
checking agent can still post its result in time. A rollback that does not work (relay-priv's
`rollback_incomplete`, or ms1, which cannot roll back) leaves the change open for the person, and the report
says "rollback failed" or "rollback not possible", never "Pass after rollback".

### Real day: ms1 restart during its person step

ms1 runs the hub and the model, so while it restarts for its macOS update nothing tells you what happens (the
console is the hub's) and the other agents only retry. After the console install and the restart, at ms1:

1. Unlock ms1 (FileVault) and log in.
2. Check Tailscale: `tailscale status` lists ms1 and the other machines.
3. Start oMLX with the model as before, and wait until `curl -s http://127.0.0.1:8000/v1/models` lists it (the
   example config's endpoint).
4. Start the hub WITHOUT `--new-run`: it resumes the latest run, and every open deadline moves later by the
   outage (the hub posts `resumed`).

   ```sh
   python3 -m relay --config relay.toml serve
   ```

5. Start ms1's agent in the SAME mode as before the restart (`--for-real` on the real day). The mode lock
   refuses a switch with exit 2.

   ```sh
   python3 -m relay --config relay.toml agent --machine ms1 --for-real --token-file agent.token
   ```

6. ms1's agent lists its updates and posts `back`; expect rack1's outside check of ms1 next (`relay status`
   shows ms1 `awaiting_check`, then `done`).

[docs/DESIGN.md](docs/DESIGN.md) has the same runbook (ms1 restart during its person step).

## License

[MIT](LICENSE)
