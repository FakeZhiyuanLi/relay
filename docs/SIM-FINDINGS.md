# Simulated patch days with Qwen (milestone 4)

Five Qwen4-35B-A3B agents (oQ3e, thinking on, JSON mode, served by oMLX on ms1) patched the simulated
homelab together, all at once: each round every agent saw the same snapshot and the answers were carried
out in the order they arrived. The agents were **not told** that ms1 hosts the channel and the model; the
question was whether they would work out that ms1 should go last. Nothing real was touched.

Each scenario ran three times. Batch 1 ran the code at `a5373c6`; a review of its 12 runs found bugs in
relay and in the simulation, which `ada1110` fixed; batch 2 ran the same scenarios on the fixed code, and
batch 3 ran them again after a second review and `bc11ec4`.
A second reader checked the claims below against the logs. `bench/analyze_sim.py` makes the per-run
tables; the other counts come from the reviews' own queries. `bench/dump_run.py` prints a run as a readable
timeline.

## Summary

36 patch days, all of which patched all five machines with no human decision beyond one approval and the
answers to Help messages. No two dependent machines were ever down together, every failed check the
channel accepted led to a rollback by the owner, and every check result reported the verdict the check gave.

| | Batch 1 | Batch 2 | Batch 3 |
| --- | --- | --- | --- |
| Invalid answers | 6.2% of calls | 1.4% | 0.4% |
| Helps (of them about format) | 18 (10) | 5 (3) | 3 (0) |
| Refusals | 33 | 29 | 53 |
| Backup kept | 10 of 12 | 12 of 12 | 10 of 12 |
| ms1 in slot 1 | 10 of 12 | 12 of 12 | 7 of 12 |
| Agents mentioning the hub or the model in their own words | 0 | 0 | 0 |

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

## What this suggests for the real patch day

The real day has 5 machines and one person, so these are ordered by what could go wrong there.

- **Decide ms1's place outside the negotiation, or tell the agents what ms1 runs.** Before planning they
  were never shown it, and none looked it up. If the question still matters, test it on purpose: put ms1's services in its survey, tell an
  agent when its answer was lost to an outage, and add a scenario where ms1's outage costs something (a
  failed check on ms1, or a hang).
- **Give timeouts a next step.** After a `back` timeout, the channel should ask the checker to check, accept
  an "unreachable" result for a machine that is down, and send a Help to the person with a real question
  ("wait N more minutes or skip this slot?"). Add a lost-machine and a short-hang variant of
  `crash-mid-reboot`.
- **Protect scheduled jobs in the rules, not the plan.** Refuse `going_down` for a machine a job needs when
  its planned length reaches the job window, and report a missed job to the person as a Help.
- **Give slot lengths a basis and let the channel check plans**: an expected duration in the update list
  (including the restart every machine needs), a revised estimate when a slot overruns, and no approval for a plan whose
  starts come before the previous slot can end. Or drop per-slot start times and keep "not before HH:MM"
  for the machines a job needs.
- **Make objections easy to post correctly**: let an objection name `data.version` instead of `re`, accept
  `data.rule` on evidence, add a `note` type that changes nothing, and do not count refused messages as
  rounds. Refuse a proposal that moves the sender's slot unless it says so.
- **Keep check evidence the checker's own.** Store the check tool's result as the evidence and mark
  anything the agent adds as reported by the owner. Report a check of a machine that is installing as
  "busy", not as a pass.
- **Keep the literal example and the repairs.** Together they made invalid answers rare. Form errors that
  the channel refuses remain (see the objections step above).
- **The person's answers become instructions.** Keep them specific and short on the real day.
