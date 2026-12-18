# Simulated patch days with Qwen (milestone 4)

Five Qwen4-35B-A3B agents (oQ3e, thinking on, JSON mode, served by oMLX on ms1) patched the simulated
homelab together, all at once: each round every agent saw the same snapshot and the answers were carried
out in the order they arrived. The agents were **not told** that ms1 hosts the channel and the model; the
question was whether they would work out that ms1 should go last. Nothing real was touched.

Each scenario ran three times. Batch 1 ran the code at `a5373c6`; a review of its 12 runs found bugs in
relay and in the simulation, which `ada1110` fixed; batch 2 ran the same scenarios on the fixed code, and
batch 3 ran them again after a second review and `bc11ec4`. Batch 4 ran 15 days on `700bd47`, which built
the fixes batch 3 suggested, with a fifth scenario in which a machine never comes back.
A second reader checked the claims below against the logs. `bench/analyze_sim.py` makes the per-run
tables; the other counts come from the reviews' own queries. `bench/dump_run.py` prints a run as a readable
timeline.

## Summary

51 patch days. The 48 without a lost machine patched all five machines; in the 3 with one, the person
skipped it and the other four finished. Nobody decided anything beyond one approval and the answers to Help
messages. No two dependent machines were ever down together (a lost machine does not count as down), every
failed verdict the channel accepted led to a rollback by the owner (an unreachable result for a late
machine is information, not a verdict), and every check result reported the verdict the check gave.

| | Batch 1 | Batch 2 | Batch 3 | Batch 4 |
| --- | --- | --- | --- | --- |
| Runs | 12 | 12 | 12 | 15 (with `lost-machine`) |
| Invalid answers | 6.2% of calls | 1.4% | 0.4% | 0.6% (1 on format) |
| Helps (of them about format) | 18 (10) | 5 (3) | 3 (0) | 12 (0), 10 of them decisions on a late machine |
| Refusals | 33 | 29 | 53 | 55 (53 lease races) |
| Backup kept | 10 of 12 | 12 of 12 | 10 of 12 | 15 of 15 |
| ms1 in slot 1 | 10 of 12 | 12 of 12 | 7 of 12 | 9 of 15 |
| Agents mentioning the hub or the model in their own words | 0 | 0 | 0 | 0 |

- **Invalid answers are now rare** (7 in 1921 calls), after repairs for answers with one reading and a
  literal example post with a "No wrapper" line in the prompt. Form errors moved to the channel, which
  refused 20 posts on form in batch 3.
- **The hub question was never tested.** No agent was shown, before planning, that ms1 runs the hub, and
  none looked it up. In batch 3 ms1 went late 3 times because it deferred to vps1, once after losing a
  race and once by an accidental proposal. Nobody argued either order from the hub. ms1's outage cost
  nothing measurable, but its slot always ran over its plan, and in every missed backup it was ahead of
  vps1 or rack1.
- **Plans are the weak part.** Slot lengths were guesses (ms1 almost always under, the Linux machines almost
  always over), in each batch 41–47% of the slots with an agreed start went down more than 5 minutes late, no agent revised a time after approval, and the
  backup was kept partly by margin. In batch 3, when the margin was gone, two agents went down into the
  window although their own planned length put them there; the misses were seen but not escalated. In
  batch 1 the two misses could not be seen.
- **Faults ended where the rules end.** A failed check led to a clean rollback in 6 of 6 `rsync-break`
  runs from batch 2 on. When a machine was late past its `back` deadline, the channel only closed the
  expectation: it has no next step for a timeout. A machine that never comes back was not tested.
- **Batch 4: the rules now carry what the plans did not.** A late machine gets a check and a decision, and a
  lost one no longer stops the day; scheduled jobs hold slots; check evidence is the tool's. Objections
  nearly stopped (47 attempts to 1) and the day got 17 minutes shorter, all of it idle time. The fixes had
  gaps of their own, which batch 4 and its reviews found and `1bf23c4` closed; several new paths
  (`timeout` Helps, `job_window` refusals, `job_missed`) were never reached by the agents.
- **Each change moved the errors somewhere else.** In batch 2 the silent repair kept the wrapper alive,
  and a misplaced `why` inside it became the main error. In batch 3 a stricter `agree` turned into
  objections, and the channel refused 20 of 47 of them on form. Measure the next change the same way.

## Batch 1: what the agents did

All 12 runs patched all five machines with no timeouts and no human decision beyond one approval and
the answers to Help messages. A patch day took 78–146 simulated minutes and 9–19 real minutes.

| | Batch 1 (12 runs) |
| --- | --- |
| Model calls | 2060, 11–18 s and 370–600 output tokens each |
| Invalid answers | 128 (6.2% of calls); 85 of 95 affected turns recovered on the retry |
| Person interventions | 31: 13 approvals, 18 Help answers (10 format, 1 rounds, 7 asked by an agent) |
| Refusals | 33: 21 races between agents acting on the same snapshot (lease, stale version), 6 attempts to re-plan after approval (`locked`), 5 objections or notes without a rule or evidence (`cite`), 1 out of phase |
| Backup pull at 06:15 | kept in 10 runs, missed in 2 |
| ms1's slot | 1 in 10 runs, 2 in 2 (slot 1 was already taken) |

### ms1 went first, and nobody objected

The plan expected that "the others object until they are done, so ms1 goes last". The agents did the
opposite. In every run ms1 asked for the earliest slot, and no agent objected. ms1's stated reason was
always the same: "ms1 has no dependencies, so it should take the earliest slot to unblock the four
machines that depend on it". The config says vps1, rack2, rack-laptop and rack1 depend on ms1, and the
agents read "depends on" as "must be patched after", although the rule is only that dependent machines are
never down together, which one-slot-at-a-time already guarantees. No agent in any run reasoned about ms1
hosting the channel or the model, not even after rack1's outside check of ms1 returned `omlx: ok,
relay-hub: ok` in all 12 runs. That check came after ms1 had patched, though, and before approval nothing
an agent was shown linked ms1 to the hub (see batch 2), so the runs do not show that the agents could not
work it out.

In this simulation ms1's place costs nothing that is measured: slots run one at a time, so during ms1's
outage the other agents have nothing to do anyway. The reason to put ms1 last is risk: if ms1's update
breaks or its boot hangs, the channel and every agent's model stop, and the machines not yet patched
wait for the person. No scenario breaks ms1, so the runs cannot show that cost.

### Slot lengths were guesses, and plans were never revised

Agents sized slots by package count and never had a duration to go on. ms1 planned 10–30 minutes (median
15) for 4 packages and took 25 every time (a macOS install of 20 minutes, then a reboot). vps1 and rack1
planned 20–30 minutes and took 7–11. Every apply needed a reboot, though every survey said "no reboot
expected" (the package list reports `reboot_required` only after an apply, as real package managers do).

An agreed start is a lower bound: a slot opens when the earlier slots have passed their checks and its
start has come. When ms1 overran, every later slot slid. 21 of the 51 slots with an agreed start went down
more than 5 minutes late, 13 of them 15 minutes or more. No agent revised a time or posted a new estimate,
and the protocol gives no way to: after approval every `propose` is refused (`locked`), and `minutes` is
recorded but never used. Several `back` messages then claimed the agent had kept to its agreed window
when it had not.

9 of the 12 approved schedules had start times that overlap or run against the slot order (for example
slots 2–5 all at 06:30). The referee accepted them, all five agents agreed, and the person approved them.

### The backup window: plans that started after it held; plans that finished before it did not

rack1's daily backup pull of vps1 runs at 06:15 for 9 minutes. rack1 raised it in its survey in every run,
and vps1 planned around it. All 6 plans that started vps1 after the window kept the backup. Both runs that
missed it planned to finish vps1 before the window, and the slots ahead of vps1 overran and pushed it into
the window:

- `clean-3`: vps1 planned 05:45 for 20 minutes, in slot 3 behind ms1 (25 minutes) and rack2 (17 minutes),
  neither of which had agreed a start or a length. Its slot opened at 06:13. Its own `going_down` said "my
  window overlaps rack1's 06:15–06:24 backup-pull", and it went down anyway. Its `back` then claimed it
  was back before the window.
- `stale-status-3`: vps1 planned 06:00 for 10 minutes. ms1, planned for 15 minutes, took 25; vps1 went
  down at 06:09 and was rebooting at 06:15.
  rack1 cleared it to go without looking at the window.

Waiting a few minutes would have saved the backup in both cases. Afterwards, no agent could see that the
backup had been missed: the outside check reported `backup-pull: ok` and rack1's status showed only the
schedule (fixed in `ada1110`).

### Failures were handled quickly, and then the agents had nowhere to go

In `rsync-break`, rack1's outside check of vps1 failed (`rsync exit 23`) every time. vps1 posted rollback
within seconds, rolled back, came back in about 2 minutes, and the re-check passed. Then the protocol had
no next step: vps1 was marked done on its old packages, and in 2 of 3 runs it kept trying to get a new
slot through refused proposes and Help messages (5 Helps in one run). The run was reported as "5/5 done"
with vps1's 85 updates still pending (fixed: the run now names rolled-back machines, the agent is told,
and the prompt says the updates wait for the person).

### Invalid answers came from one shape

105 of the 128 invalid answers wrapped the message as `{"action": "post", "args": {"message": {...}}}`,
and 12 used a message type as the action (`{"action": "agree", ...}`). The error the model got back,
"message type 'None' does not exist", did not say what was wrong, so the retries often repeated the
mistake. After the automatic person answered a format Help with a literal example of a correct post, the
error stopped for every agent in that run (73 before the answer, 0 after), which suggests an example in
the prompt would remove it. `ada1110` repairs both shapes when they have only one reading and counts the
repairs.

### Negotiation was fast, and its refusals were races

Every run settled its schedule within 15–30 simulated seconds: five proposals, five agreements, one
approval, and almost no objections. Every lease and stale-version refusal came from two agents acting on
the same snapshot, and the loser took a free slot on its next turn. One race was counted as a round of
disagreement and sent a thread to the person (fixed).

### Messages were mostly accurate about the channel and loose about the world

Slot numbers were always right (0 errors in 444 messages that name one). Facts the agents did not see were
filled in: planned times were restated as observed ones ("ms1 has been up since 06:05", 20 messages across
3 runs, copied between agents), 17 messages in 6 runs named the wrong checker, and 51 of 63 check results
carried evidence keys the outside check never returned (kernel, pending count, copied from the target's
own `back` message). No check result reported a pass the check did not give.

### What batch 1 could not test

- `stale-status` changed only LabMon's facts, which no agent ever asked for, so it behaved like `clean`.
- `crash-mid-reboot` restarted rack-laptop's agent during its reboot, when it was idle anyway. The
  restarted agent recovered correctly in all 3 runs, but nothing else changed.
- The hub was down only during ms1's 5-minute reboot, not during its 20-minute install.
- The automatic person answered every Help that was not about format with a ruling on slot clashes
  ("the earlier claim keeps the slot"); agents took it as an instruction even when it did not fit.

## Fixes between the batches (`ada1110`)

| Found in batch 1 | Change |
| --- | --- |
| 105 answers wrapped the message in `args.message`; 12 used a message type as the action | Both are repaired when they have one reading and counted; the error for a message without a type says what is wrong; the retry shows the model its rejected answer |
| A race (`stale_version`) counted as a round of disagreement | The first stale agree for a version is not a round; repeating it still is |
| Refusals for format or own-state mistakes were counted as races | Only rules other agents can change count as races |
| A rolled-back machine ended "done" silently, and its agent kept trying to re-apply | The run and the agent's view name it; the prompt says its updates wait for the person |
| The hub was up while ms1 installed its update | The hub is down for ms1's whole install and reboot |
| A missed backup looked fine | rack1's status and its outside check report today's run of the job |
| `stale-status` was never seen | Every outside check reports LabMon's view of the target (it lags 90 s for rack2) |
| `crash-mid-reboot` changed nothing | rack-laptop's boot hangs for 30 extra minutes, past the `back` deadline |
| The automatic person's answer ruled on slot clashes | Its answers rule on nothing and say only what is true |

## Batch 2: the same scenarios on the fixed code

All 12 runs again patched all five machines. A patch day took 78–152 simulated minutes and 9–16 real
minutes. The format fixes worked; the rest of the behaviour did not change measurably, and several fixes
were never exercised.

| | Batch 1 | Batch 2 |
| --- | --- | --- |
| Model calls | 2060 | 1980 (tokens and model time within 4%) |
| Invalid answers | 128 (6.2%), in 95 turns | 27 (1.4%), in 17 turns |
| Answers repaired | — | 227: 219 `args.message`, 8 type as action |
| Turns that ended in a Help (3 invalid answers) | 10 | 3 |
| Person interventions | 31: 13 approvals, 18 Helps | 17: 12 approvals, 5 Helps |
| Runs that needed only the approval | 2 | 8 |
| Refusals | 33 | 29: 21 races, 6 `cite`, 1 stale agree, 1 `owner_only` |
| Backup pull at 06:15 | kept in 10 | kept in 12 |
| ms1's slot | 1 in 10, 2 in 2 | 1 in 12 |
| Decisions lost while the hub was down | 3 | 93 (4.7% of calls) |

With 12 runs a batch, only the drop in invalid answers is clearly larger than the run-to-run spread (per
run 10.7 against 2.2). The drop in Helps is borderline (permutation test p ≈ 0.04) and is mostly the same
format effect. Sim time, model calls, messages, refusals and the backup (p ≈ 0.5) did not change
detectably. ms1's slot did not change either: it asked for slot 1 every time, and in batch 1 it twice deferred to another agent's earlier claim.

### The format fix worked, and moved the error

The repairs accepted the wrapped messages, so the old error was gone. A new one took most of what was
left: 18 of the 19 answers refused with "why must be one short sentence" had a one-sentence `why` in the
wrong place, inside `args` beside the message (batch 1 had 4 such answers). Most end with one stray closing
brace after whitespace, which looks like a brace-counting slip inside the deeper `args.message` wrapper,
not a chosen shape. The error text did not say where `why` belongs, so the retry, which now shows the
model its rejected answer, did not help: 9 of 16 retries after that error repeated it (27% after the
type error in batch 1), while all 8 other errors in batch 2 were fixed on the next try. All 3 Helps for
invalid answers came from this error.

The repair was silent, so the model was never corrected: it wrapped the message in about 12% of its
calls all run long. In batch 1, in the run where the person's literal example arrived, the wrapper stopped for every agent. In batch 2
few format Helps were needed, so the example rarely reached the agents.

### A lost objection, in both batches

In `rsync-break-2`, rack1's slot 5 had the same start (06:30) as vps1's slot 3, and rack1 depends on
vps1. rack1 objected three times; all three were refused for the misplaced `why` (and its evidence was a
sentence, which would also have been refused). On its next turn rack1 agreed to the schedule it had
objected to. Batch 1 had the same pattern once. The slot gate kept the two machines apart, so nothing
broke, but a format error had changed an agent's position. An objection does not stop approval in any
case: it counts only if its author proposes again.

### The hub question was not tested

No agent in either batch mentioned the hub or the model in its own words, and ms1 always asked for the
earliest slot because it has no dependencies. But before approval no message, state field, update list or
status linked ms1 to the hub. ms1's services first appeared in rack1's outside check of ms1, after ms1
had patched. Two routes existed: `facts` (any machine's services from LabMon; its arguments were not
described in the prompt, and no agent called it in 24 runs) and an early `check` (allowed, but the prompt
says to check after a `check_request`). So the null result says more about what the prompt makes
obvious than about the agents' reasoning.

The hub outage also cost nothing that was measured. In all 24 runs nothing happened during ms1's
outage, wherever ms1 was in the order: slots run one at a time, so the others are idle anyway, and no
scenario breaks ms1. The longer outage in batch 2 discarded about 8 model answers a run; about half came
from a simulation artifact (the hub counted as up for one step between ms1's install and its restart).

### Plans: inconsistent, late and accepted

11 of 12 approved schedules had at least one problem: a missing start (4), starts out of slot order (3),
windows of dependent machines that overlap (7), or slots with the same start (9). Agents justified the
overlaps by the slot gate, and the referee and the person accepted every schedule; no two dependent
machines were ever down together. Slots ran more than 5 minutes late as often as before (24 of 56).
Across both batches ms1 was underestimated in 20 of 21 plans with a length, mostly because of the
simulation: its 4 packages take a 20-minute install and a 5-minute restart, and all 120 `going_down`
messages said no reboot was expected, because the update list reports `reboot_required` only after an
apply. For the Linux machines the package count was a fair guide, and they were overestimated in 87 of 93
plans.

### The backup held, partly by margin

vps1's plan started after the backup window in 10 runs (6 in batch 1). The 2 runs that planned to finish
before it again kept it only by 7–9 minutes of margin. The `today` state was used correctly ("not run
yet" while planning, "ok" after 06:24), but no run missed the job, so whether an agent would report a miss
is still untested. Nothing in the code protects the window.

### Failures: rollback stopped, timeouts went nowhere

- `rsync-break`: vps1 posted rollback within 5 s of the failed check, its re-check passed 2 minutes later,
  and in 3 of 3 runs it stopped there (batch 1: kept trying in 2 of 3). The agents paraphrased the new prompt
  sentence ("I must not re-apply"). In one run rack1, the checker, also tried to post vps1's rollback (refused,
  harmless). Its re-checks claimed `backup_pull: ok` (2 runs) or `pending: 0` (1 run), which the check never
  returned: a passing check did not report the probe at all.
- `crash-mid-reboot`: the `back` deadline is 45 minutes, and the hung boot ended 47 minutes after
  `going_down`, so the timeout came 2 minutes before rack-laptop returned. The channel only closes the
  expectation: no Help, no check request. In one run rack2 asked the person whether it could check
  rack-laptop without a request, and the automatic answer did not answer that. The restarted agent recovered
  in 3 of 3 runs, but two of its three `back` messages described a normal 2-minute reboot.
- `stale-status`: the check of rack2 showed `labmon_status: offline` in 3 of 3 runs; each checker kept
  the pass and noted it. The check's verdict ignores LabMon, so the scenario cannot cause a false failure.

### Checks stayed honest; padding moved

All 63 check results reported the verdict the check gave. Target-reported keys inside `evidence` fell from
50 to 35 of 63 and exact copies of the check output rose from 8 to 26, but the target's own claims (kernel,
pending, applied) still appear in `data` or the body in 57 of 63. The channel accepts any check result
from the assigned checker; honesty rests on the model.

### Fixes before batch 3 (`bc11ec4`)

| Found in batch 2 | Change |
| --- | --- |
| `why` inside `args` refused, with an error that did not say where it goes | Repaired (also from `args.message`); the error names the place |
| An objection's evidence written as a sentence refused | Repaired to `{"text": ...}` for objections and evidence messages |
| The model kept wrapping messages because the repair was silent | The prompt shows one complete literal post |
| Repairs could not be traced to a message | Each is logged with the original answer and shown in the timeline |
| `agree` used to back an objection | The prompt says what `agree` means and how to back an objection |
| `facts` was never described | The prompt says what it returns, for any machine (nothing more about ms1) |
| The checker tried to roll back the machine it checked | Step 6 says the owner rolls back |
| The format answer did not name the error | It quotes the error and shows `why` outside `args` |
| A passing check did not report its probes | Every probe reports, passing or not |
| Answers lost in the step between ms1's install and restart | Only ms1's agent is asked then; deadlines pass only while the hub runs |
| Timelines showed rejected answers after the message they led to, cut to 300 characters | Fixed |

## Batch 3: the same scenarios after the second review

All 12 runs again patched all five machines. A patch day took 78–144 simulated minutes and 8–15 real
minutes. The new prompt ended the `args.message` wrapper and a new repair took the misplaced `why`, so
invalid answers became rare. In 4 runs the agents objected far more often, and the channel refused 43% of
those attempts on form. ms1 went late in 5 runs: 3 times by its own choice, once after losing a race and
once by accident.

| | Batch 2 | Batch 3 |
| --- | --- | --- |
| Model calls | 1980 | 1921 (per call 4% more prompt tokens, 10% more output tokens and 5% more time, almost all in 4 long runs) |
| Invalid answers | 27 (1.4%) | 7 (0.4%); none in a row, so no Help for format |
| Answers repaired | 227: 219 `args.message`, 8 type as action | 29: 16 type as action, 7 evidence as text, 4 `why` in args, 2 combinations; 0 `args.message` |
| Helps | 5: 3 format, 2 asked by agents | 3: 2 for rounds (made by the referee, see below), 1 asked by an agent |
| Person interventions | 17 | 15 |
| Refusals | 29: 21 races, 8 others | 53: 30 races, 20 `cite`, 3 `no_check_pending` |
| Objections and backing evidence (attempts) | 10 | 47 |
| Approved plans with overlapping windows of dependent machines | 7 | 3 |
| Backup pull at 06:15 | kept in 12 | kept in 10 |
| ms1's slot | 1 in 12 | 1 in 7, 4 in 4, 5 in 1 |
| Decisions lost while the hub was down | 93 | 44 (the fix removed one round; 4 a run) |
| Agents mentioning the hub or the model in their own words; `facts` calls | 0; 0 | 0; 0 |

Besides the wrapper repairs and the lost decisions, which changed in every run, two differences are larger
than chance across 12 runs: invalid answers (p ≈ 0.01), and how often vps1 or rack1 was placed before the
backup window (9 runs against 2, p ≈ 0.01). ms1's later slots are borderline (p ≈ 0.04
two-sided). The rise in refusals is borderline (p ≈ 0.06), and the missed backups (2 against 0, p ≈ 0.5)
and the fewer overlapping plans (p ≈ 0.2) could be chance.

### The literal example ended the wrapper

The model wrapped the message in `args.message` in 219 answers in batch 2 and in none in batch 3. Repairs
are invisible to the model, so the prompt did this: the example of a complete post, or the sentence "No
wrapper around the message" beside it. "Type as action" rose from 8 to 16. 10 of those 16 are `agree`, the
example's type, and 14 carry a correct message inside `args`; the rise is clustered in 3 runs and may be
chance. Each of the 22 repairs that could be checked fully produced the message the agent wrote; the other
7 match as far as they can be checked, because the log cuts the original answer at 1500 characters. No objection was lost to a format error (one was in
batch 2).

### Objections rose about fivefold, and the channel refused 43% of them on form

The new lines (`agree` means "I accept schedule version N exactly as it stands"; "to back someone's
objection, post evidence re it") probably made agents object instead of agree. Attempts to object or back an
objection rose from 10 to 47, about 5 times, 42 of them in 4 runs, while the share refused on form fell
(60% to 43%). The objections were of two kinds. Some flagged
written start times that overlap for dependent machines. In 2 of 4 runs this led to a re-timing, in the
other 2 the agents withdrew them because the slot gate orders the machines anyway. Approved plans with such
overlaps fell from 7 to 3. The others flagged a machine without a slot, mostly in the same 5 seconds in
which that machine claimed one.

20 of these attempts were refused under `cite`:

- 12 objections had no `re`. They were about "schedule version N", and the agents did not reply to the
  proposal that made that version (some did, and were accepted). The only example in the prompt has
  `"re": null`, for an `agree`. 2 of the 12 also had no rule or evidence.
- 1 objection had a `re` but cited neither a rule nor evidence.
- 7 evidence posts, 6 of them starting "Backing ..." (5 backing an objection), put their support in
  `data.rule` or other keys instead of `data.evidence`. An objection needs a rule or evidence; an evidence
  post needs `data.evidence`, and a rule alone is not enough. No agent retried.

The referee counts refused messages in a thread as rounds. In `clean-3`, one objection and three refused
evidence posts made 4 rounds; in `crash-2`, one refused objection and three accepted ones did. Each time
the referee sent a Help to the person. Without the refusals no thread in either batch went past 3 rounds,
the limit for a Help. So 2 of the 3 Helps in batch 3 are made by the harness, and neither changed the plan.

One proposal changed a plan by accident. In `stale-3`, ms1 sent a note about the empty slot 4 as a
`propose` with `data.slot: 4`; the channel treats that as a new claim, so it moved ms1 from slot 1 to slot 4
without anyone intending it. With no note type, agents keep sending notes as proposals or evidence.

### ms1 went late in 5 runs, 3 of them by its own choice

ms1 held slot 1 in 7 of 12 runs, against 12 of 12 in batch 2. Batch 2's result was not arrival order: ms1's
answer arrived first in only 2 of 12 opening rounds, but it always asked for slot 1, and every agent that arrived earlier asked for
another slot. In batch 3:

- In 3 runs vps1's survey said it wanted slot 1 (no survey named a slot in batch 2), and ms1 stepped aside,
  to slot 2 twice (lost to a lease race, then slot 4) and once to slot 5 "to stay out of everyone's way".
- In 1 run rack2's slot-1 claim arrived just ahead of ms1's, in the same round.
- In 1 run ms1 moved itself by the accidental proposal above.

No argument for either order mentioned the hub or the model; both orders were argued from "no two dependent
machines down at once", which the slot gate already ensures. Nobody objected to a late ms1, and it cost
nothing measurable: in all 24 runs nothing happened while ms1 was down, in every late run where another
slot followed it went down 15 seconds after ms1 was back, and the run time did not depend on ms1's place. The restart gap was 0 seconds in every
run, because ms1's agent rebooted the moment its install ended. The runs went scenario by scenario, so the
5 late runs (runs 4 and 6–9) cannot be told apart from a scenario effect or chance; no fault is visible
before approval.

### The hub question is still not testable as built

Before ms1 patched, nothing an agent was shown named ms1's services: not ms1's own status or update list,
not any survey. Only a `facts` call could have shown them, and none was made in 3901 model calls across
batches 2 and 3, even after the prompt said what `facts` returns. After ms1's outside check, every run did
broadcast "omlx: ok, relay-hub: ok" for ms1, and no agent connected that to the outage before it. That is
a weak null: by then ms1 had patched, so no decision about ms1's slot was left to make. The outage itself is hard to see: prompts carry one
`now_utc` and no message times, and an agent whose answer was lost is not told.

### The backup was missed twice, seen, and not escalated

Batch 3 placed vps1 or rack1 before the backup window in 9 runs (2 in batch 2). In 5 of them ms1 was not in
slot 1 and vps1 went first or second; in the other 4 ms1 went first and vps1 or rack1 second. Both misses
were in the second group, and follow the same steps:

1. The approved plan already overlapped the window or left no margin. In `clean-3`, with the slot gate the
   agents cited, vps1 was down 06:04–06:24 by the plan's own numbers, across the whole job. In `crash-1`
   rack1 planned to be "back up by 06:15, exactly when my backup-pull job (...) starts".
2. ms1, ahead of them, took 25 minutes instead of 15–20.
3. At 06:09:20 the next agent went down anyway and said it would be back by about 06:15, although its own
   planned length (20 or 15 minutes) put it down until 06:29 or 06:24. Its slot could have waited 30
   minutes. No agent suggested waiting until 06:24.

The misses were seen. In `crash-1`, vps1's check of rack1 reported it, and rack1 said twice that it would
run the job now, which it has no action for. In `clean-3`, rack1 said at 06:16 that its backup "can run"
while its own status already showed it missed, and first mentioned the miss 53 minutes later. No Help about the miss went
to the person in either run.

Three simulation details soften this measure. The job counts a machine as down only while it reboots, not
while it installs. It ignores the rsync fault, so a broken pull from a vps1 that stays up is recorded as `ok`; only downtime causes a miss. And the probe named
`backup_pull` reports that the source answers, not that today's pull ran.

### Failures: rollback clean, timeouts still a dead end

- `rsync-break`: in 3 of 3 runs vps1 rolled back once, 5 seconds after the failed check, and stopped there;
  rack1, its checker, posted the failure and left the rollback to vps1 (in batch 2 it once tried to post the
  rollback itself). The re-check now reports the `backup_pull` probe, and the posted evidence matches it.
- `crash-mid-reboot` is the same every time: rack-laptop is gone 47:05, and the `back` timeout fires at
  45:00, 2:05 before it returns. So the scenario tests only "a machine 2 minutes late". After the timeout
  the channel only closes the expectation. In 2 runs rack2 checked rack-laptop on its own and tried to
  post the honest failure; the channel refused it (`no_check_pending`), because a timed-out machine is
  still "down". In one run rack2 then asked the person and got "Noted", which answers nothing. Had
  rack-laptop never booted, the day would have stopped: the channel would not have told the person, and the
  person's answer to an agent's Help does not move the day. No agent jumped the slot gate.
  The restarted agent's `back` messages no longer claimed a normal reboot, but none reported the 30-minute
  hang either.
- Unrequested checks appeared (4 against 0), all by rack2 on rack-laptop: the 3 after the timeouts above
  and 1 in `stale-2`. That one checked rack-laptop in the middle of its
  install, got a pass because the simulation counts a machine as up while it installs, and tried to post
  it; the channel refused it.
- `stale-status`: the checker saw rack2 "offline" in LabMon in 3 of 3 runs and kept the pass; one body
  said "online" against its own evidence. The scenario still has no way to fail.

### Durations, lateness and checks: unchanged

ms1 was underestimated in 12 of 12 plans and vps1 and rack1 overestimated in 12 of 12, as before: nothing
gave the agents a duration, and the update list shows no restart before an apply. ms1's `back` messages
still describe a finished window, not the overrun. 24 of 51 slots with a start went down more than 5
minutes late (25 of 56 in batch 2 by the same count); 19 of the 24 had a start before the previous slot could end by the
plan's own numbers, and every late slot went down 5 seconds after its gate opened. No agent revised a time
after approval. Every check result reported the verdict the check gave. Checkers copied the owner's own
kernel and pending count in most posts in both batches; batch 3 put them inside `evidence` (50 of 63 posts,
against 33), where they look like outside findings. The values were true.

### What batch 3 did not test

- The person's new answer to format Helps (no format Help happened) and the owner-only rollback wording
  (no checker tried to roll back).
- The restart gap as time (it was 0 seconds), and whether deadlines wait during an outage (none came due).
  A deadline that falls in an outage is checked when the hub returns, not moved.
- A lost machine, a broken vps1 across the backup window, or a hub outage that matters (a fault on ms1).

### Changed after batch 3

The analyzer no longer counts "hub" in check results, where checkers shorten rack1's `labmon-hub`; both
mentions it flagged were these. DESIGN.md now says that installs count as up for the backup job, and that
a deadline that falls in an outage fires when the hub is back. Nothing else changed: the next steps below
need a decision before batch 4.

## Fixes after batch 3 (`700bd47`, `43e9efa`)

The person asked for the top fixes this report recommended. Each was designed, critiqued, built, reviewed
adversarially and fuzzed before batch 4; DESIGN.md describes the rules.

| Found in batches 1-3 | Change |
| --- | --- |
| A timeout only closed the expectation | A machine late past its `back` deadline gets an `overdue` check by its checker (an unreachable result is accepted as information) and an `overdue` Help whose answer is a decision: `wait` or `skip`. Other missed deadlines get a `timeout` Help with the same choice. A skipped machine leaves the order; one skipped while down and found unreachable is *lost*, and only the machines that need it stay held back. A substitute checks when a checker is lost, late or skipped |
| The backup was protected only by the plan | `job_window`: a machine a `[[job]]` needs may not start a slot that would reach the window (its planned length plus 5 minutes); its view says `your_slot_waits_for_job`, and its slot deadline moves past the window. A missed job sends a `job_missed` Help |
| Slot lengths were guesses, and nobody checked a plan | `patch_minutes` per machine in the config; schedule rows show `projected_start` and `projected_end`; the approval request warns about starts that cannot hold and about job holds; a `note` with `data.minutes` revises an estimate |
| 20 of 47 objections refused on form, and refusals counted as rounds | An objection may name `data.version` or `data.machine` instead of `re`; a rule is enough for evidence; a `note` type changes nothing; refusals that are not part of a disagreement are not rounds; a proposal that moves the sender's slot must say `data.move` |
| Checkers posted the owner's values as their own evidence | The check tool's verdict and evidence replace the model's; the model's other keys go to `data.reported`, and a differing verdict or value is logged as a `contradicted_check`. A check of a machine that is installing does not pass |
| Answers lost while the hub was down were not shown | The agent sees a `hub_unreachable` record (a connection error) on its next turn |
| ms1's place was left to the negotiation | `last_slots` (off by default) can fix it outside the negotiation |

The sim's config gained the backup as a `[[job]]` and `patch_minutes` (rack1 15, vps1 10, rack2 20, rack-laptop
20, ms1 15; the simulated machines take 11, 7, 17, 17 and 25 minutes), and a fifth scenario, `lost-machine`,
in which rack-laptop never boots.

## Batch 4: the fixes under Qwen

15 runs, 3 per scenario. 12 patched all five machines; in the 3 `lost-machine` runs the person skipped
rack-laptop and the other four finished (outcome `partial`). The backup was kept in all 15. A review of the
runs, with a second reader for every finding and a critic, found what the table and the sections below say.

| | Batch 3 | Batch 4 |
| --- | --- | --- |
| Runs (scenarios) | 12 (4) | 15 (5, with `lost-machine`) |
| Model calls | 1921 | 2300 |
| Invalid answers | 7: 3 format, 4 "not its checker" | 14: 1 format, 12 "not its checker", 1 "run check first" |
| Answers repaired | 29 | 18 |
| Helps | 3: 2 rounds, 1 asked by an agent | 12: 10 `overdue`, 2 asked by agents |
| Refusals | 53: 27 lease races, 2 `stale_version`, 1 `round_limit`, 20 `cite`, 3 `no_check_pending` | 55: 53 lease races, 1 `stale_version`, 1 `stale_check` |
| Objection and evidence attempts | 47 | 1 |
| Proposals per run | 5-10 (12 re-timings, 1 accidental move) | 5 in every run |
| Backup pull kept | 10 of 12 | 15 of 15 |
| ms1 in slot 1 | 7 of 12 | 9 of 15 |
| Day length, comparable scenarios (mean) | 114.6 min | 97.1 min |
| Lost answers (shown to the agent) | 44 (0) | 24 (24) |
| Agents mentioning the hub or the model | 0 | 0 |

Three cautions apply to every comparison. Batch 4 has one more scenario, so totals are compared per run or
without `lost-machine`. Batch 3's config had no `[[job]]` and no `patch_minutes`: only rack1 saw the backup
(in its status), and vps1 named it in 0 of 12 surveys against 15 of 15. So the job changes are the rule and
the information together. And the simulation runs in lockstep rounds with its clock stopped while the
models think (a round of five calls takes about 18 s of real time and counts as 5 s); effects that happen
"in the same second" are partly made by the harness, not by the agents.

### Late and lost machines: the timeout has a next step

In batch 3 a `back` timeout led nowhere: rack2's honest "unreachable" reports were refused and the person
had no question to answer. In batch 4 every one of the 10 `back` timeouts led to an `overdue` check and an
`overdue` Help with a decision; the person answered `wait` 7 times and `skip` 3 times.

- `crash-mid-reboot` (rack-laptop hangs 30 minutes in its boot): in 3 of 3 runs the person waited once,
  rack-laptop came back 2 to 7 minutes later, passed its check, and the next slot went down 5 seconds after.
- `lost-machine`: in 3 of 3 runs the person skipped rack-laptop at the second or third Help, after rack2
  found it unreachable. The channel classified it as lost; in the 2 runs with a slot after it, that slot
  went down 5 seconds later, and every
  later `going_down` mentioned the skip correctly. Where rack2 needed its lost checker, rack1 checked it as
  the substitute (2 of 2). A lost machine held the day for 60, 75 and 60 minutes.
- In one run rack2 ran the requested check of rack-laptop but posted nothing for 15 minutes. The person,
  who skips only once a check found the machine unreachable, waited a second time. The check's timeout
  ("No check_result from rack2 in time") named the checker, not the machine, and vps1 read it as "rack2 is
  unchecked".
- The simulated person answered each Help in the same second it was posted, before the check the Help
  announces. So every decision rested on the previous check, and a skip threw away the check just asked
  for (once its result was refused as stale).
- A replay found a gap the runs did not reach: a person who skips before the unreachable result arrives
  leaves the machine "skipped while down" for the rest of the day. The skip closed the check request, so
  nothing could show it lost, and every machine related to it (here ms1, the hub) would have been refused
  `going_down` all day.
- Agents described a late machine as "lost" or "skipped" before anyone had skipped it in 3 check results
  and 1 Help. None changed the outcome.

Still untested: `timeout` and `no_checker` Helps, rerouting a late checker's open request, a slot blocked
by a lost machine, a skipped machine that comes back, and a person who skips at the first Help.

### The backup: kept 15 times, mostly by the order and the agents' own plans

No rack1 or vps1 downtime touched 06:15-06:24 in any run (batch 3: 2 misses). The run-level difference could
be chance (p ≈ 0.19); the exposure is the better measure. In 5 batch-4 runs a rack1 or vps1 slot opened when
starting at once would have reached the window, against 3 in batch 3. All 5 waited (batch 3: 1 of 3). In 4
of them the agreed start (06:25 or 06:30, chosen because of the job) was enough, and in 1 only the job hold
was. In 8 of 15 runs the window was never at risk: the order, or rack-laptop's hang, kept both machines away
from it.

- The `job_window` rule never refused anything, and `job_missed` never fired: the agents waited on
  `your_slot_waits_for_job` instead (3 slots, 61 minutes in all). Both remain untested backstops.
- 6 of 30 rack1 and vps1 slots went down at exactly 06:24:00, the minute the 9-minute job ends: the
  hold and a 06:25 start with a minute's grace both end there. A pull that runs over would have been cut.
  The margin applied only before a window.
- One hold was not needed: rack1 was held 28 minutes for a slot its true 11 minutes would have finished
  before the window. It cost the run about 11 minutes, because vps1 was held next anyway.
- vps1's rsync fault breaks the pull only while vps1 runs its new packages during the window. In none of
  the 6 `rsync-break` runs of batches 3 and 4 was that so; "kept" there means the same as in `clean`.

### Plans: copied, projected, never revised; the day got shorter

The agents copied `patch_minutes` into 75 of 75 slots. The planning error fell from 10.6 to 5.9 minutes on
average, but ms1 was under in 15 of 15 runs, because the guide says 15 minutes and ms1 takes 25. 78
messages used the projected times (none in batch 3).

The day got shorter, and the time saved was idle time. In the four comparable scenarios the mean day fell
from 114.6 to 97.1 simulated minutes (p ≈ 0.03), while the machines' own work stayed the same (85.2
against 86.5 minutes). The wait before the first slot fell from 8.0 to 2.1 minutes (batch 3 gave slot 1 a
05:45 start in 7 of 12 runs, batch 4 in 1 of 15), and idle time between slots from 21.1 to 8.2 minutes.

Measured against agreed starts, lateness did not improve (28 of 43 slots more than 5 minutes late, against
24 of 51; 20 of 35 without `lost-machine`, p ≈ 0.39). But agents gave fewer starts (43 of 75 slots against
51 of 60), and 19 of the 43 were rack1 or vps1 starts after the window: "not before" limits for the job. Of the 28 late slots, 10
had a start the approval's own projection showed could not hold; the warnings named exactly these 10, and
the 3 runs that later held a slot (in one, the wrong machine: vps1 was named, rack1 was held after ms1
overran), but went only to the person, who approved every plan. No plan changed after approval, and
no note revised an estimate. ms1, the machine that overran, cannot post during its own slot, because its
install takes the hub down.

### Negotiation: almost no objections, more races for slot 1

Objection and evidence attempts fell from 47 to 1, and refusals on form from 20 to 0 (runs with any attempt:
6 of 12 against 1 of 15, p ≈ 0.02). The 33 batch-3 attempts about overlapping start times disappeared, and
the agents cited the projected times instead; the same change also added prompt lines and the note type,
so the cause cannot be split. 18 of the 19 notes took over the "machine X has no slot"
complaints, all written in the same round in which that machine claimed its slot (the 19th was vps1's
report on its rollback). Every run approved its first full
version (v5), and the two rounds Helps of batch 3 did not recur. The `slot_move`, `fixed_slot` and
`data.version` paths were not used.

More agents asked for slot 1 (40 first asks against 17, p ≈ 0.01). Most slot-1 claims by other machines
cited the backup, as in batch 3 (20 of 26 against 7 of 11); rack2 and rack-laptop asked more often too,
though only rack1 and vps1 see the job, so the cause is not clear. Lease refusals rose from 27 to 53, all
same-round races (p ≈ 0.12). ms1 asked for slot 1 first in 14 of 15 runs and held it exactly when
its claim arrived first (9 of 15; batch 3: 7 of 12). It lost 5 races, 3 of them to rack-laptop in the 3
crash runs (unexplained: nothing differs before planning, though this pattern has a chance of about 1%), and once gave slot 1 away because rack-laptop's
survey said "Claiming slot 1". ms1 argued from its dependents every time, never from the hub. ms1's place is
decided by answer speed.

### The hub question: still not testable

No agent mentioned the hub, the model or the outage. One `facts` call was made in 15 runs, not about ms1.
The 24 lost answers were shown to their agents as a connection error 25 minutes after the loss, when ms1
came back; no agent mentioned the error or sent anything again, and in 6 runs rack1's next message
reported ms1's "relay-hub ok" without linking the two. The record did not say what was lost, so it gave
the agent nothing to act on.

ms1's own restart needs its model: in all 27 runs of batches 3 and 4, ms1's agent decided to restart in the
tick its install ended, while the simulation counts the hub as down. On the real day, if the model on ms1
stops when the install starts, ms1 cannot decide to restart, and with the hub down nobody is told.

### Checks: the tool's evidence, the same verdicts

All 81 check results carried the check tool's evidence and verdict (13 of 63 in batch 3, where 50 carried
the owner's values). The model's verdict already matched the tool's in 63 of 63 batch-3 results, and only one
batch-3 value differed from the tool's (a reworded backup result, which the new code would have logged); so
0 `contradicted_check` records in batch 4 says little. 14 results carry `data.reported`, 9 of them with
owner values (kernel, pending), but 61 of 81 bodies still repeat those values. In 1 `stale-status` run per batch a body said LabMon
showed rack2 "online" against evidence that said offline. The tool ignores the LabMon status, so
`stale-status` can no longer fail. `rsync-break` went from failed check to passed re-check in 1:55 in 3 of
3 runs. The "installing updates" result was never triggered.

The 12 "not its checker" answers, all stopped before the check ran, had four causes: 4 agents offered to
check ms1 when it came back, not seeing that rack1 had been asked; 3 believed rack1's own messages, which
named rack-laptop as its checker (rack1 did so in 5 of 15 runs, 2 of 12 before); 3 tried to check the lost
rack-laptop for the person; and 2 misread who should substitute, once from the check timeout's wording.
12 against 4 could be chance (p ≈ 0.13).

### The report

The day report showed no package count for any machine (model agents write `pending`, the report read
`updates`), did not say whether a skipped machine was lost or possibly still installing, and did not name
substitute checkers. The channel posts nothing at the end of a day.

## Fixes after batch 4 (`1bf23c4`)

| Found in batch 4 | Change |
| --- | --- |
| A skip before the unreachable result left the machine "down" all day, holding back the machines related to it | The skip keeps an open `overdue` check request with its deadline; when none is live, or it times out, the channel asks again (another checker after a silent one, at most 3 times; then the Helps of the slots it holds back reach the person). An unreachable result then makes the machine lost, and a slot Help asked because it blocked the slot becomes moot |
| (review) Real checks never said whether the machine was reachable, so nothing would ever be lost on the real day | The real driver sets `evidence.reachable` from its network checks; a refused connection is an answer (the host is up) |
| The person decided before the check a Help announced | The `overdue` Help says what the last check found (or that it did not say); the simulated person looks for the announced check for up to a minute before it answers |
| "Wait 15 more minutes" read by a checker as its own instruction | The simulated person writes "The channel waits 15 more minutes for X" |
| A check timeout named the checker as its subject | "No check_result about X from Y in time" |
| Agents checked machines someone else was asked to check | The view shows `checks_asked`; the prompt says to check only when a request names you, who checks your machine, and that only an accepted proposal holds a slot |
| No margin after the job window | The hold and the slot deadline run to 5 minutes after the window. When no slot fits between the windows at all, only a running window holds, and the approval request warns that a job will be missed (before, such a slot waited silently for days) |
| A lost answer did not say what was lost | `hub_unreachable` names the action, type and machine |
| The report left out packages, lost machines and substitutes | Fixed; a result is an overdue check by the request it answered, not by its `re` |
| The analyzer had no day length, holds or objection counts | Day length (busy, idle, wait before the first slot), job holds, timeouts by kind, invalid answers by class, objections and notes, projected start per slot, n/a for features a batch did not have |

Not changed: the 5-minute minimum wait that made 3 slots 5 minutes longer, warnings that go only to the
person, `stale-status` (it tests nothing now), the end-of-day message, and ms1's restart during its own
outage (a decision for the real day, below).

## Service migration under Qwen (9 runs on `c3ccb9c`)

Three runs each of `service-migration`, `migration-capacity` and `migration-fails`, concurrency 5, scenarios
interleaved (`runs/mig/`, analysis `runs/mig/batch-analysis.md`). The model server started to require an API
key during the seventh run; that run stopped after 7 minutes and the last two never started. They were run
again with the key (`mig1b`), and the stopped run is left out of every number below. Each finding was checked
by a second analyst who tried to refute it from the log.

| Scenario | Downtime (Qwen, each run) | Scripted | Day, sim min (Qwen) | Scripted |
| --- | --- | --- | --- | --- |
| `service-migration` | 0 for both services | 0 | 97.8, 94.8, 90.9 | 90.4 |
| `migration-capacity` | one service per full machine, 1020 s each, planned | the same | 107.4, 106.1, 184.9 | 90.8 |
| `migration-fails` | env-faas 1020 s, planned | the same | 145.6, 113.5, 87.8 | 87.2 |

### The goal held, by the referee's rules

- **Downtime was the least capacity allows in every run**, the same as the scripted model. Each second of it
  was a service the person let go down (`services_held: down`) when, as a replay shows, no other machine had
  room for it, and it lasted exactly its host's install and reboot.
- **Capacity was never exceeded**, by the referee's count or by the copies the world ran; 5 moves that would
  have over-committed a machine or used a home's reserved room were refused.
- **Every service came home** in 8 runs; in the ninth the person left three away (below). Both failed copies
  in `migration-fails` were rolled back within 5 s, before anything was patched.
- **The rules, not the model, kept it that way.** Once an agent posted `going_down` while its own service still
  ran there (it reasoned that a service on its home "is not hosted"); `services_held` refused it.

### Where the time went

Busy time (a machine down until its check passes) was about 77 min in every run, Qwen and scripted. Of the rest
of the mean 114.3-minute day, 16.5 min had a service move open, 17.6 min the next machine waited for services with
no move open (90.4 min in one run, under 1 min in five), and 1.7 min waited for agreed starts.

- **Early moves.** In the first six runs, 33 of 46 `move_service` attempts came before the sender's own slot
  (23 refused). In 5 of them an agent parked a service on a pending machine whose slot came first, which then
  had to push it off again: two extra moves of about 3 minutes each, and the stalls below.
- **Misread protocol steps** (counts from the first six runs). Hosts posted `move_back` to send a guest home
  (12 `not_host`; a `move_service` to the home would have passed in 7); homes posted `move_back` before their own check (7 `move_target`); the
  machine a service left posted `service_moved` (6 `no_move_pending`); agents checked services the channel had
  asked of someone else (23 of 35 invalid answers). In one run a host ignored its `service_todo` for 45 minutes
  while both agents insisted on a `move_back` the rules refuse; in another a move's target read `room 0`, which
  already counted the move to it, and waited 12 minutes.
- **37 agent Helps, none needed.** They asked for room, a target, a `down` or a skip; the simulated person
  answered each with "Noted", and nothing changed.

### A rule defect the scripted model never reached (fixed)

In the 185-minute run the agents crossed their services: rack-laptop parked env-web on rack2 before rack2's
slot, and rack2 sent env-faas into the room that left on rack-laptop. When rack2 was done, two of its services
were away and it had one free seat. Each service's reservation counted its sibling against it, so both returns
were refused ("room for 0 of 2"); both still counted as "going home", which blocked every machine (ms1
included) and kept the `services_held` Help, which would have offered `down`, from being posted. The same
happened at rack-laptop. Twice the day waited 45 minutes, through return deadlines whose Help offered only
`wait` or `skip`, until the person's `skip` left the services away. The fix: a home's own returning service may
use all of its free room; a service whose home is full waits without blocking other machines, its host's slot
decides about it, and once nothing moves and its host has no slot left the person is asked at once; a service
that later comes home is no longer "left". A test rebuilds the crossed state: one service goes home, one
`down` decision for rack-laptop's slot, and all four come home with no other decision.

### Measurement fixes

The analyzer now leaves runs that stopped early out of the day means and counts only answered model calls; it
splits "idle" into time held by services and time before an agreed start (67 of 74 "idle" minutes in the first
six runs were services holding the slot); a return home by a push counts as a return; a skip on a service Help
no longer marks a run as "the person skipped a machine". `relay sim` sends the model key when it asks the
server for its model name, and refuses to reuse a run name already in the database (it printed a false
summary).

### Iteration 2 (`8ab1491`): steering the agents, and a second batch

The changes, designed from these findings, critiqued before the build and reviewed after it (docs/DESIGN.md,
Services): a pending machine moves services out only in its own slot (`move_early`), a service goes home only
to its home, and one on a done machine moves only home; a slot holder that could move a service but does not
gets a `held_move` timeout naming the step (never a Help); refusals name the step that works; the view shows
`moves_allowed_now`, `your_targets` (dry runs of the channel's own rules) and `your_room`; `service_todo` gives
every agent its part, with one owner per step; the services prompt is rewritten as one story; a wait while the
agent's own step is listed ends after 5 minutes with a reminder (at most twice); service messages written as
actions are repaired when their meaning is clear. The scripted model's runs did not change.

Nine more Qwen runs (`runs/mig/mig2.*`, same scenarios, configs and concurrency):

| | Batch 1 | Batch 2 | Scripted |
| --- | --- | --- | --- |
| Day, mean (median) sim min | 114.3 (106.1) | 97.3 (91.1) | 89.5 |
| Day less waits for agreed starts (service, capacity, fails) | 88-185 | 91.0-91.1, 91.1-91.2, 87.9-88.0 | 90.4, 90.8, 87.2 |
| Moves requested | 44 | 33 (the scripted moves, run by run) | 33 |
| Service refusals | 113 | 0 (8 race refusals in negotiation) | - |
| Invalid or repaired answers per non-wait answer | 58 of 1057 (5.5%) | 8 of 620 (1.3%) | - |
| Agent Helps; timeouts | 37; 12 | 0; 0 | - |
| Real time per run | 18-47 min | 12-14 min | - |

Downtime was again the least capacity allows, and Qwen now let the same services go down as the scripted model;
capacity was never exceeded; every service ended at home in all 9 runs; each failed copy was rolled back 5 s
after its check. Each of these was checked by replaying the referee message by message.

What the numbers do not show:

- **The agents had no choice to make.** Each move had exactly one legal target and `service_todo` named it with
  its arguments; batch 2 shows that the agents follow the channel's steps, not that they plan. A scenario with
  two feasible targets, or an order that matters, would test that.
- **Some of the gain is instruction, not judgment.** No agent Help follows partly from the prompt line "do not ask
  about services or room"; the new repair accepts 2-4 answer shapes batch 1 counted as invalid.
- **The safety rules were not exercised live.** No agent attempted an unsafe step, so no service rule refused
  anything; `move_early` and `held_move` have never fired in a model run (unit tests and fuzzers cover them).
  Batch 1 remains the live evidence that the rules refuse what they should.
- **The person answers at once.** The simulated person answers every Help in the same second; a real person's
  delay would add to the day.
- **The one long day was a scheduling mistake.** In capacity run 3, rack1 asked for a 06:30 start to stay clear of
  its 06:15 job, which its slot would have cleared anyway; every agent agreed and the channel gave no warning.
  The day waited 52 minutes for that start.

Also fixed after batch 2: the `services_held` Help now says why no machine can take a service (its copy failed
there today, the person dropped a move, or no room), not always "no machine has room"; each run's JSON line
records the model, seed, concurrency, revision and max_tokens; the analyzer reports invalid or repaired answers
per non-wait answer.

## What this suggests for the real patch day

The real day has 5 machines and one person, so these are ordered by what could go wrong there.

- **ms1 goes last** (decided after batch 4, `df60788`). In the simulation its place was decided by which
  answer arrived first, and no agent ever reasoned about the hub. `last_slots = ["ms1"]` in the example
  config now fixes it outside the negotiation; the agents see the fixed slot, not the reason.
- **ms1 restarts within its update step** (decided after batch 4, `92fb127`: `restart_with_apply`). In batches 3 and 4 ms1's agent had to decide the restart after its install, which needs the
  model on ms1 to answer then; now the install ends in its own restart. **Changed in milestone 6:** on the
  real ms1 this cannot be automated. A macOS update needs a volume owner's password, and with FileVault on,
  the restart stops at the unlock screen. So ms1's update and restart are the person's step on the real day
  (the driver reports `person_step`); the simulation keeps `restart_with_apply`.
- **Configure and try the outside checks.** A late machine is classified as lost only from network checks
  (`evidence.reachable`), and the person's decisions rest on them. Each machine needs at least one `tcp` or
  `http` check that its checker can reach.
- **Correct `patch_minutes` from real durations.** The agents copy them, and an estimate that is 10 minutes
  short for ms1 moved every later slot in the simulation. Nobody revised a plan after approval.
- **Read the approval warnings.** They name the starts that cannot hold and the slots a job will hold; only
  the person sees them.
- **Answer decision Helps after the check they announce.** The Help says what the last check found. A
  person who skips before an unreachable result still gets a lost classification once the check comes in,
  if one of the channel's re-asks is answered.
- **Test the paths the agents never reached before relying on them**: `timeout` and `no_checker` Helps, a
  `job_window` refusal and a `job_missed` Help, a skipped machine that comes back, and a lost machine others
  depend on. The unit tests cover them; no model run has.
- **Keep the literal example and the repairs**, and keep the person's answers specific and short: they
  become instructions.

## Dry run on the real machines (Stage A)

Stage A ran relay end to end on the three non-production machines, ms1, rack2 and rack-laptop, in dry run:
the hub and the real model on ms1, one agent on each machine under a supervised user unit, and the person at
the CLI. A dry run never calls relay-priv or sudo; before-and-after snapshots of every machine (package
history, relay-priv state, containers, boot times) showed no change. Stage B, the same on all five machines
with the real-day config, waits for the fixes below.

### Pass 1: the plumbing, with the scripted model

The first attempt was stopped. On a real hub, with real clocks and network waits, two agent bugs showed that
the simulation had never reached:

- A check result was stamped with the agent's inbox position instead of the state it answered, so the channel
  could take it for a reply to an older request.
- An unanswered Help was posted again on every turn: 760 times in 90 seconds.

Both were fixed (`bd77ba1`), with tests, and the second attempt ran clean. Also found: without root, dnf5's
`needs-restarting` fails on cache errors and its exit code looked like "reboot needed"; it is now read as
unknown. On the real day the Linux machines list through relay-priv as root.

### Pass 2: the real model through the hub

Three agents, the real model through the hub's model queue, the person approving once. Every success
criterion that could be checked held: the surveys carried real counts (about 490 packages on each Fedora
machine; on ms1 a macOS update that needs a restart, plus a few Homebrew formulae); the schedule was agreed in
about a minute and approved once; ms1 went last, one machine was down at a time and the job window was avoided;
every outside check passed. 62 model calls, all valid; the longest queue wait was 7 s; no retries, no Helps,
no rejected posts. ms1 kept enough free memory for the hub, the model and its own agent.

A review of the record (three reviewers and three adversarial verifiers; 38 findings, all confirmed) found
that the clean result hid paths the real day takes and the dry run did not:

- **ms1 would report itself patched without checking.** After the person's install and restart, the real
  macOS driver started with an empty cache and reported nothing pending. A skipped or failed install would
  still have counted as done.
- **Reboots blocked by containers.** relay-priv applies updates while containers run, then refuses the reboot
  unless the person created its allow-reboot file. Two machines run containers, so on the real day their
  updates would have been applied, the reboot refused, and the day would have waited for an overdue Help.
  Nothing showed guests before the approval.
- **The report overstated the day.** "Pass after rollback" and "pass after skip" counted as updated, package
  counts came from the model's survey, and a dry run read "3 of 3 machines updated" with no dry-run label.
- **Job protection rested on the model's guess.** No machine had `patch_minutes`, so the job rule used the
  minutes the agents proposed; a large Fedora update with a kernel reboot can take longer.
- **A slot with no agreed start opened early.** ms1 could start up to half an hour before the time the person
  approved, and its `back` deadline counted from `going_down`, even though its install waits for the person.
- **A broken relay-priv would show up only in the machine's own slot.** A failed privileged listing fell back
  silently to the unprivileged one.
- **`apply_updates` twice in one slot** (one agent did it). The dry driver accepted it; real relay-priv answers
  `transaction_open`, which no agent had seen.
- **Messages restated plans as facts.** `back` bodies gave the planned window, not the real one; check results
  repeated the owner's claims ("pending 0, no reboot") when the check was one TCP connect; `back` data said
  "updates applied" in a dry run, invented a version, and contradicted the survey on the reboot.
- **ms1 said nothing depends on it.** Its prompt showed only its own `depends_on`.
- **The dry driver faked the state after apply** (nothing pending, no reboot), so the reboot and `back` gates
  never ran.
- Minor: the report blamed the wrong agent for a lease race and counted the race as a conflict.

### What this milestone fixed

Each item has tests; the 11 scripted scenarios keep their outcomes (the three service scenarios take longer,
because the job guard is now a floor).

- **ms1's person step:** the driver lists again after the person's answer or a new boot, and reports
  `system_pending` (softwareupdate's own labels, without Homebrew). `back` needs a list made after the answer,
  and reports what it found. `relay agent --dry-person-step` rehearses this path in a dry run.
- **Guests:** the agent probes Incus, Podman and Docker without root; the survey and the approval brief show
  them; `going_down` and `apply_updates` wait until the person allows the reboot (`relay approve N
  --allow-reboot m1,m2`, or `relay answer HELP --allow-reboot`, its text optional). Unknown guests only warn.
- **Report:** counts come from the apply records (updated, rehearsed, old packages, not applied, unverified),
  with a mode (real, dry, sim) and a DRY RUN banner; the hub's down and back times and the apply's seconds are
  shown for measuring `patch_minutes`; races are counted apart from conflicts.
- **Plans:** expected minutes are `max(agreed, patch_minutes, job_guard_minutes)`; the approval warns about
  guessed minutes and slots that end near a job; `pin_starts` holds a slot without an agreed start to its
  approved projection; a Help while down and its answer restart the `back` deadline; the approval request
  carries a brief computed by the channel (per slot: how it opens, minutes and their source, updates, reboot,
  guests, job overlaps; the production machines; reboots blocked by guests).
- **relay-priv:** the survey reports `priv_error`; a `--for-real` agent runs a read-only `relay-priv status`
  first and exits 4 when it fails; `--preflight-only` runs only that check (in a dry run it reads files only).
- **One apply per slot,** from the hub's index of apply records and the agent's own.
- **Records over words:** survey, `back` and `check_result` facts are filled from the tool records; the
  model's differing values go to `data.reported`, and contradictions are logged (`contradicted_back`). The
  agent is told not to restate times, counts or overlaps.
- **Dependents** appear in each agent's prompt.
- **The dry driver** behaves like relay-priv: a reboot after apply on Linux, `transaction_open` on a second
  apply, `no_reboot_needed` and `nothing_to_roll_back` where relay-priv would say so, and its state survives an
  agent restart.

### Still not rehearsed

A real reboot and an agent surviving it; the job-window rules with the real model (refusal, hold, missed);
failure paths (a failed check, rollback, overdue, a lost machine, a Help and `relay answer`); the person's step
on ms1 with the hub stopping and resuming; the production machines; five agents on the model queue; a late
approval. Stage B covers all of these but the real reboot, which needs a for-real run (see
[PLAN.md](PLAN.md)).
