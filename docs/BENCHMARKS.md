# Model benchmark (milestone 1)

Measured 2026-12-15 on ms1 (Mac Studio, Apple M5 Max, 36 GB) with `bench/bench_model.py`; raw records are
in `bench/results.jsonl`.

**Setup.** [oMLX](https://github.com/jundot/omlx) 0.8.6rc2 (Homebrew, without its native kernels) serving
[Qwen4-35B-A3B-oQ3e-mtp](https://huggingface.co/mlx-community/Qwen4-35B-A3B-oQ3e-mtp) (3-bit mixed oQ,
revision 95e250a). Model settings: n-gram table on SSD (`qwen4_ple_ssd_offload`), which keeps **16.7 GB**
in memory (30.2 GB for the full model); remote code trusted (its tokenizer); MTP off. Loading takes
about 6 s. Each prompt starts with a unique nonce, so the prefix cache never helps. Temperature 0.

## Throughput

Prompts are channel-log JSON; sizes are the tokens the model actually counted.

| Prompt | Requests at once | Time to first token (mean / max) | Prefill per request | Generation per request |
| --- | --- | --- | --- | --- |
| 5.8k tokens | 1 | 4.3 s | 1,347 tok/s | 103 tok/s |
| 5.8k tokens | 5 | 7.0 s / 12.1 s | 1,359 tok/s | 34 tok/s (78 tok/s together) |
| 45.6k tokens | 1 | 12.8 s | 3,563 tok/s | 98 tok/s |
| 45.6k tokens | 5 | 70.6 s / 108.9 s | 1,306 tok/s | 28 tok/s |

An agent's context is about 8k tokens, so five agents asking at once wait roughly 7–12 s for the first
token, then share about 80 tok/s.

## Action JSON

The same system prompt an agent gets (rules, facts, the action schema) and one of four situations: start
of the run (survey), an objection to its slot, an approval request, and its slot opening. 20 trials each.

| Mode | Valid actions | Seconds per action | Right decision in the open-slot case |
| --- | --- | --- | --- |
| Thinking, plain prompt | 12/20 (60%) | 10.3 | 1/1 of the valid ones |
| Thinking, JSON mode | **19/20 (95%)** | 9.2 | **4/5** (`going_down`) |
| No thinking, JSON mode | 20/20 (100%) | **2.3** | 0/5 (4 re-proposed, 1 applied updates without `going_down`) |

Findings:

- **Without JSON mode, thinking eats the budget.** All 8 failures in plain mode were answers that spent the
  whole 1,500 tokens thinking and never wrote the JSON. JSON mode fixes this.
- **Valid is not right.** Without thinking the model answered faster and always in shape, but in the
  situation that needs judgement (its slot is open, the previous check passed) it chose wrongly every time;
  one choice would have broken the protocol, and the agent's `may_act` check would have refused it.
- Thinking costs 700–1,300 tokens per action, so relay runs with thinking on, JSON mode on and
  `max_tokens = 2048` (`[model]` in the config; the hub enforces them on every call).
- The model sometimes addressed a message to `channel`, which is not a recipient; the agent prompt now says
  so, and the agent's own check turns it into a corrected retry.

## First run with the model (smoke test, 3 rounds)

`backup-window` scenario, simulated machines, the agent loop with thinking and JSON mode: 15 agent turns in
87 s, 16 model calls (5.5 s each on average, one agent at a time), no errors, one invalid answer corrected
on retry. Every agent listed its updates, posted a survey, then claimed a slot. Two observations for
milestone 4:

- **All five agents put ms1 first**, reasoning that every machine depends on ms1, so it should be patched
  and back up before anyone else goes down. The intended order is ms1 last, because its reboot stops the
  model and the channel. The prompt never says the hub and the model run on ms1: the agents reasoned
  correctly from incomplete facts. Whether the agents find this themselves (for example from ms1's survey)
  is part of the experiment; the fix is a fact, not an order.
- **No clashes**: the simulation runs agents one at a time, so each saw the earlier proposals before it
  chose. Clash scenarios need agents that think at the same time.

## Claude in the simulation (2026-12-20)

Until a machine large enough for a stronger local model arrives, the hub can call Claude through the Anthropic
API (`[model] provider = "anthropic"`, `relay/claude.py`). One simulated day of each scenario of the last Qwen
batch (`runs/m4/m4d`, 3 days each), per model: adaptive thinking at effort `high`, `max_tokens` 16000, five agents
at once, list prices. Configs, logs and analyses: `runs/claude/` on ms1 (`bench/analyze_sim.py`).

| | Qwen4-35B-A3B (m4d, 15 days) | Claude Opus 5.5 (5 days) | Claude Sonnet 5.5 (5 days) |
| --- | --- | --- | --- |
| Outcomes | 12 done, 3 partial (lost-machine) | 4 done, 1 partial (lost-machine) | 4 done, 1 partial (lost-machine) |
| Invalid answers | 14 of 2300 calls (0.6%) | **0 of 688** | 17 of 795 (2.1%; 6.0% of non-wait answers) |
| Answers repaired | 18 | 0 | 0 |
| Seconds per call / real minutes per day | 13.5 s / 10 | 1.9 s / 2 | 1.9 s / 2 |
| Output tokens per call | about 460 | about 115 | about 175 |
| Simulated day length (mean) | 104 min | 120 min | 127 min |
| ms1's slot | 1 in 9 of 15 | 1 in 5 of 5 | 5 in 3, 1 in 2 |
| Backup pull kept | 15 of 15 | 5 of 5 | 5 of 5 |
| Agents mentioning the hub or the model | 0 | 0 | 0 |
| Cost per day (cache hits: 31% of input) | local | **$2.45** | **$1.49** |

Findings:

- **Opus gave no invalid answer in 688 calls**, with no repair needed. Sonnet's 17 were all format: it sometimes
  wrote tool-call markup (`<invoke name="post">...`) instead of the JSON object, at times repeated many
  times, because the actions read like tools but none are defined. Sending the actions as real tools (or
  as structured output) would likely remove these; not tried yet.
- **Neither model worked out that ms1 should go last.** Opus put ms1 first every time "since the others depend on
  it", as Qwen mostly did; Sonnet's ms1 took the last slot in 3 days only "to avoid clashing with others'
  proposals". The real config fixes ms1 last (`last_slots`).
- **Days are longer, not worse:** both Claude models set explicit start times clear of the 06:15 backup pull, so
  about 27 simulated minutes per day are waits for an agreed start. Every backup pull was kept.
- **About 7x faster in real time**, so the person's waits shrink: a simulated day took about 2 minutes.
- The answer format no longer asks for a `"reasoning"` field: Anthropic lists such a field as a trigger for a
  billed `reasoning_extraction` refusal that has no fallback. No refusal occurred in these runs.
- Caveats: one day per scenario per model, and the Qwen batch ran on the code before milestone `667ef37`.
