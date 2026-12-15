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
