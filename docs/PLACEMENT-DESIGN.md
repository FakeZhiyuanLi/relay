# Placement milestone: agents decide where services go (design, 2026-12-21)

Goal (the user's top priority): the agents themselves work out how services are "juggled" between machines so
that updates do not halt them. Until now every move had one legal target, the order was fixed, and
service_todo named each step. This milestone adds mock services with synthetic usage and scenarios with real
choices, hides the answer, and measures plans against the best and a naive plan.

Three designs were drafted (minimal change, negotiated placement plan, distributed information) and scored by
three judges. Two recommended building on the minimal design; one preferred the negotiated plan's core. The
decisions below take the minimal design (kept in full after this section) as the base, with these changes.
Where they disagree with the base text, these decisions win.

## Decisions (override the base text)

1. **No referee legality change from private data.** The workload (usage profiles, machine load, runtimes,
   copy factors) lives in Python (`relay/workload.py`, `WORKLOADS` next to `SERVICE_CONFIGS`), never in the
   config TOML, the stored config text or the referee. Private facts reach an agent only through its own
   `SimDriver.status()`; never through `SimWorld.facts()` (any agent can read any machine with `facts`).
2. **Every new world effect is gated on a workload being present**, so old scenarios keep identical downtime
   and `log_signature`. No unconditional switch blip.
3. **Exact cost integration** at profile and event boundaries (no 10 s sampling). User-minutes lost (ULM),
   reported by cause (down, copy, overload, split, dependency_down, own). Lexicographic: ULM, then day length,
   then moves; never one weighted total. Define `colocate: bool` on Service (config) explicitly, or drop
   the split cause if a scenario does not need it.
4. **A non-binding placement plan**: `propose` may carry `data.placement` ({service: machine or "down"}),
   validated by shape only in `protocol._check_data`, shown in the approval brief, and used by the analyzer
   (plan adherence). The host still decides with `move_service`. No off_plan, replan or approval waivers in
   this milestone (deferred until results show agents fail for lack of structure).
5. **Planned downs must be reachable.** Today `_held_help` fires `services_held` only when `targets_for()` is
   empty, so a plan that lets a cheap service go down while a target has room stalls on `held_move`. Add a
   logged way for the host to ask for that decision (for example a host-posted `help` with
   `data.reason = "services_held"` and `data.services`, which the referee treats like its own services_held
   Help; the person answers `down`). Keep the Help counted separately as "planned down".
6. **Options before the slot.** `your_targets` (the legal dry run) is empty for a pending host until its slot
   opens (`move_early`). In options mode, show `placement_options`: for each of the agent's services, the
   machines that could host it on the public facts (capacity after their own services, copy minutes, kind,
   depends_on), unranked, in a seeded rotation. The legal dry run still applies at slot time.
7. **Baselines** (`relay/planner.py`, `bench/plan_search.py`, `bench/optima.json`), all measured through the
   real `run_sim`: naive (PREFERRED slots, first listed target, name order), roomiest (today's heuristic),
   random (mean over feasible plans), **public_best** (the best plan when private facts are replaced by
   public defaults, costed in the true world), and **oracle**. Plus a scripted **honest** strategy that shares
   its private facts in structured notes and chooses only from what was disclosed: its measured cost must
   equal the oracle's (proves the protocol can carry every decisive fact before any model spend).
8. **Acceptance tests per scenario (no model):** at least 2 feasible plans with distinct costs; at least 2
   legal targets at a decision time in the reference run; oracle <= 0.5 x naive ULM (S4 judged on failed copies
   and day length); oracle beats public_best in every scenario except the S2 control (where they are equal);
   the a/b mirrors have different best targets; the optimum is stable at +/-50% of the cost factors.
9. **Analyzer**: regret vs naive, vs random and vs public_best; placement-only regret (the realised plan
   replayed through PlanModel) and execution loss; plan percentile and a binomial test against random legal
   choice; mirror flip rate and first-listed rate; disclosure (stated, true, and before the decisive move);
   objections that should have been raised; moves during peaks; Helps by reason (planned downs separate).
10. **Runs**: scripted first (free). Then the local model (free, but needs the oMLX key from the user) and a
   small Opus pilot and batch, each only after the user approves its cost.

Costs in the scenario table below are hand estimates; step 4 measures them and tunes the numbers until the
acceptance tests hold. Scenario names and numbers may change in tuning; record the final ones here (done: "Step 3"
under "As built").

## As built

**Step 1 (usage, cost, world facts).** Where the build settled or differs from the base text:

- **One module.** `relay/workload.py` holds the declarations (`Profile`, `flat`, `peak`, `ServiceLoad`,
  `MachineLoad`, `Workload`, `WORKLOADS = {}`) and the cost (`Track`, `Copy`, `tracks(world)`,
  `cost(workload, tracks, t0, t1)`, `usage_cost(world, t0, end)`); there is no separate `usage` module.
  `Workload.validate(cfg)` refuses unknown machines or services and a home that lacks its service's `kind`.
  `run_sim(..., workload=None)` takes one for tests; by default it uses `WORKLOADS.get(scenario)`.
- **Declaring.** `peak(base, top, "06:15", "07:15", ramp=15)` and `flat(n)` cover most profiles; two points at
  the same time make a step. `MachineLoad.runtimes = None` means any kind; a service with `kind = ""` runs
  anywhere. A bare string is one runtime (`runtimes=("podman")` is `("podman",)`, not its letters), and
  `validate` refuses runtimes that are not plain names. A machine with no `MachineLoad` never overloads and copies at factor 1.
- **Cost rules.** The loss fraction is the largest that applies (down or dependency_down 1, else the larger of
  the overload fraction, `copy_lost` 0.25 and `split_lost` 0.2; both factors are fields of `Workload`, for the
  sensitivity pass). `colocate` belongs to the dependent service. A dependency's loss is transitive. A service
  that is lost does no work, so its load leaves its machine. A copy costs only while its source is the serving
  instance, from its start until it is ready or stopped. A down interval still open at the end runs on through
  the tail (`tail_s`, 1800 s). A machine's own users are counted all the time, also while it is down, and lose
  only the overload fraction, even while their machine installs or reboots: a deliberate modelling choice (only
  S1 has own users). Its consequence (second review): in S1 both free-slot orders tie on ULM, and vps1 first wins
  only on day length although it reboots rack1 (a) or rack-laptop (b) inside its own build; so where a workload
  has own users the analyzer judges the slot order on ULM alone (Step 6).
- **Exactness.** The window is cut at every event, profile point and UTC midnight, and again wherever a
  machine's load crosses cpu / (1 - f) for f in 0 and each constant loss on it; each piece is integrated in
  closed form (`u * (1 - cpu / L)` with u and L straight lines has a log term), and where L changes by less than
  0.1 % over a piece (the closed form cancels there) by 5-point Gauss-Legendre. A 1-second midpoint sum agrees
  to 0.01 ULM in the tests, also for a service ramp and an own ramp that almost cancel.
- **Result shape.** `usage_cost = {total, by_cause (all six keys), by_service (totals), by_service_cause,
  own: {machine: ULM}, copies: [{service, from, to, start, end, users_at_start}], window: [t0, t1], key}`. `key`
  (added with the Step 5 review) is `relay.workload.workload_key(config text, workload)`, the hash
  bench/optima.json keys each scenario by: the world the day ran in.
  `by_service` leaves out own users; `total` includes them.
- **World facts.** Only with a workload: copy time times the target's `copy_factor`; `service_started` logs
  `source` (local data only); `_broken` is also true where the host's runtimes lack the service's kind (every
  instance; `validate` keeps homes consistent). A runtime mismatch day in `service-migration` gives exactly the
  messages of `migration-fails`.
- **Planning facts.** `SimDriver.status()` adds `planning` = {cpu, own_load (cpu units), runtimes (when
  declared), services: {name: {users, load_per_100}} for the services whose home it is}. A forecast is
  `[[HH:MM, value], ...]`: the window's two ends and every profile point inside it (a step is two points at the
  same time; UTC midnight too), with flat runs cut to their ends, so read as straight lines it is the profile
  itself and the agent sees exactly what the cost charges (a test checks this, steps and midnight included).
  Profiles need not sit on a 15-minute grid. **Deviation:** the window is a fixed 4 hours from the run's start
  rounded down to the quarter hour (05:30 to 09:30), not from "now": a forecast that moved with the clock would
  change the agent's turn key (`Agent.key`) as the day goes on and wake waiting agents for nothing.
- **Config.** `Service.kind`, `depends_on` (validated: other services, each once, no circles) and `colocate`
  (needs `depends_on`) are public; `services_summary` and the agent's `services` view add each only when set.
- **Old scenarios.** No workload: the same log_signature, events, downtime and prompts; `usage_cost` is None
  (a new null key in `--json`). `tests/test_placement.py` pins the log_signature hashes of all eleven.

**Step 2 (scenarios and planned downs).** Where the build settled or differs from the base text:

- **Names.** S1a/S1b `placement-load-a`/`-b`, S2 `placement-pack`, S3 `placement-peaks`, S4a/S4b
  `placement-runtime-a`/`-b`, S5 `placement-spare` (`sim.PLACEMENT_SCENARIOS`, also in `SCENARIOS` and
  `SERVICE_SCENARIOS`). **Deviation:** their workloads are declared in `relay/simrun.py` right after their
  configs (`WORKLOADS.update(...)`), so each scenario reads in one place; `relay/workload.py` keeps the types and
  the (empty) `WORKLOADS` dict. A mirror pair shares its config text exactly; only the workload differs.
- **Config.** `[rules] service_guidance = "guided" | "options"` (`config.SERVICE_GUIDANCE`, validated, default
  guided). Every placement scenario sets options; nothing reads it yet (the view is a later step). `_service()`
  writes `kind`, `depends_on` and `colocate` only when set, so the older configs' text is unchanged. Order:
  `last_slots = ["rack2", "rack-laptop", "ms1"]` except S3 (`["ms1"]`).
- **Numbers as built** (hand estimates; step 3 retuned S1, S3, S4 and, after its review, S5 with plan_search, and
  the numbers below are the tuned ones). Users are `peak(base, top, start, end, ramp)`; load_per_100 is 1 everywhere; a machine not
  listed has no MachineLoad.
  - S1: capacities rack1 1, vps1 1, rack2 1, rack-laptop 2. env-web on rack2 (copy 4) `peak(20, 150, 05:45, 07:05,
    10)`; env-diayn on rack-laptop (copy 3) flat 5, so rack-laptop's slot is a second, small choice. a: rack1 cpu 2
    with its own report build `peak(0, 140, 05:40, 07:10)` (1.4 cpu), rack-laptop cpu 4. **Deviation:** b swaps
    rack1's and rack-laptop's whole machine loads (rack1 cpu 4; rack-laptop cpu 2 with the build), not the build
    alone: at cpu 4 rack-laptop would not overload. vps1 cpu 1, copy x3; rack2 cpu 4.
  - S2: capacities rack1 1, vps1 2, rack2 4, rack-laptop 3. env-x on rack2 (copy 3, flat 10); env-db on
    rack-laptop (size 2, copy 6, flat 10); env-api on rack-laptop (stateless, depends_on env-db, colocate)
    `peak(10, 100, 07:00, 07:30, 5)`. vps1 cpu 2, copy x3; rack1 cpu 2; rack2 and rack-laptop cpu 4.
  - S3: capacities rack2 2, rack-laptop 2 (0 elsewhere). env-web on rack-laptop (copy 8) `peak(10, 200, 05:40,
    06:40, 5)`; env-ci on rack2 (copy 8) `peak(10, 120, 06:50, 07:40, 5)`; rack2 and rack-laptop cpu 3. (Retuned in
    the second review, Step 6; before: env-web to 06:20, env-ci 06:40-07:30.)
  - S4: capacities rack1 1, rack2 1, rack-laptop 2 (vps1 0; rack-laptop is home to nothing). env-faas on rack2
    (kind incus, copy 10) `peak(10, 150, 05:45, 07:20, 5)`. Runtimes: rack2 incus; a: rack1 podman, rack-laptop
    incus and podman; b: swapped. All cpu 4.
  - S5: `migration-capacity` plus env-web `depends_on = ["env-faas"]` and env-web copy 4 (the others copy 3).
    env-faas flat 10, env-ci `peak(10, 60, 05:40, 07:10, 10)`, env-web `peak(10, 150, 05:40, 07:40, 10)`, env-diayn
    flat 5. vps1 cpu 2, copy x3; rack2 and rack-laptop cpu 4. No kinds. (Step 2's numbers, env-faas `peak(10, 120,
    06:20, 07:00, 10)`, env-web `peak(10, 100, 06:50, 07:40, 10)`, env-ci flat 5 and env-web copy 3, needed no
    communication: see "Tuning" in Step 3.)
- **Planned downs (decision 5).** A host whose own slot is open (pending, approved) posts `help` to the person
  with `data.reason = "services_held"` and `data.services` (distinct names; shape checked in `protocol`). The
  referee (`ServiceRules.is_planned_down`, `_check_planned_down`, `planned_down_subject`) gives it the subject of
  the channel's own services_held Help (`{m}:held`), marked `planned`, so the same decisions apply (`down` waives
  the named services that still run there unmoved; `wait`; `skip`), the slot deadline waits for it, and the
  channel never asks twice. Refused (`planned_down`, a new service rule, not a round) before the slot, for a
  service the host does not run or that is not movable, moving, failed or already waived, and during the person's
  `wait`; a second one while the person decides is `help_open`; unknown names are malformed. A planned down whose
  services have all moved meanwhile no longer applies (the answer is refused). AutoPerson answers `down`; its
  intervention is recorded with reason `planned_down`; `bench/analyze_sim.py` counts it as "planned down", apart
  from "agent asked". `ScriptedModel(scenario, planned_down=[...])` asks once in its slot for the services named
  (for PlanModel's "down" placements); the default is none, so every old day is unchanged.
  Review fixes: while a planned down is open, `ServiceRules._idle_holder`/`service_timeout_draft` leave out the
  services it names (`asked_down`, `_could_move_out`), so no `held_move` timeout tells the host to move them
  (the open deadline closes when the help opens; after `wait` it comes again); the state's `helps` lists a
  planned down's `services` and the agent's `service_todo` says "the person decides whether X goes down with
  you" in place of the move step. `is_planned_down` needs a non-empty list of names in `data.services`, so a
  help logged before this step (reason services_held, no list) replays as the agent's ordinary help. A logged
  old help that did list services still replays as a planned down (no run on ms1 holds one). `relay answer
  --decision` takes `down`; `relay status` and the console print `--decision down|wait|skip` for
  services_held helps and `wait|skip` for the other decision helps (move and services_away included).
- **Timelines** (scripted model, default heuristic: most capacity, services in name order; UTC; slot = going_down
  to its check):

  | Scenario | Slots | Moves (copy, users at start) | ULM by cause | Day |
  | --- | --- | --- | --- | --- |
  | load-a | rack1 05:30-05:41, vps1 06:29-06:35, rack2 06:39-06:57, rack-laptop 07:04-07:21, ms1 07:25-07:50 | env-web to rack-laptop 06:35-06:39 (150), home 06:57-07:01 (150); env-diayn to rack1 07:01, home 07:21 | 307.5: copy | 140 min |
  | load-b | as load-a | as load-a | 2200: overload 1073, own (rack-laptop) 969, copy 158 | 140 min |
  | pack | rack1 05:30-05:41, vps1 06:29-06:35, rack2 06:45-07:02, rack-laptop 07:12-07:29, ms1 07:35-08:01 | env-x to vps1 06:35-06:44; env-api then env-db to rack2 07:05 (db copy 07:06-07:12), both home 07:29 | 246.8: split 186.8, copy 60 | 151 min |
  | peaks | rack2 05:38-05:55, rack-laptop 06:12-06:29, vps1 06:37-06:44, rack1 06:44-06:55, ms1 06:55-07:20 | env-ci to rack-laptop 05:30-05:38 (10), home 05:55; env-web to rack2 06:04-06:12 (200), home 06:29 (200) | 840: copy (step 3's numbers: 460; step 2, cpu 2: 776.3) | 110 min |
  | runtime-a | rack1 05:30-05:41, vps1 06:29-06:35, rack2 06:45-07:03, rack-laptop 07:13-07:30, ms1 07:30-07:55 | env-faas to rack-laptop 06:35-06:45 (150), home 07:03-07:13 (150) | 750: copy (step 2: 410.7) | 146 min |
  | runtime-b | rack1 05:30-05:41, vps1 06:29-06:35, rack2 06:56-07:13, rack-laptop 07:23-07:40, ms1 07:40-08:06 | env-faas to rack-laptop 06:35-06:45 fails its check, rolled back 06:45; to rack1 06:46-06:56 (150), home 07:13 | 1082.1: copy (step 2: 775) | 156 min |
  | spare | rack1 05:30-05:41, vps1 06:29-06:35, rack2 06:45-07:02, rack-laptop 07:15-07:32, ms1 07:35-08:00 | env-ci to vps1 06:35-06:44 (60); env-diayn to vps1 07:05-07:14 (5); two channel Helps (env-faas 06:45, env-web 07:15), both down | 5465: down 2720, dependency_down 2550, copy 195 | 151 min |
  | spare, planned downs (rack2 env-ci, rack-laptop env-diayn) | as spare to rack2; rack-laptop 07:17-07:35 | Helps 06:35 and 07:05 (planned, down); env-faas to vps1 06:36-06:45 (10); env-web to vps1 07:05-07:17 (150) | 1735: down 1105, copy 630 | 155 min |

  Every placement scenario ends `done` (also at concurrency 5, seeds 0 to 2). Against the table's estimates: the
  heuristic is already the best guess in S1a (rack-laptop, 308 ULM) and wrong in S1b (2200), as the mirrors
  intend; in S3 rack-laptop's slot falls 06:12-06:29, not about 05:55-06:20, so env-web is copied once at its
  peak (06:04, 200 users) (and, at step 2's cpu 2, then overloaded rack2 while it peaked there); in S2 the
  heuristic moves env-api first (split 187 ULM); S5's two plans measure 5465 against 1735 at the retuned numbers
  (5341 against 797 at step 2's; estimates 3700 and 700). The first-listed naive path and the exact optima come with PlanModel.

**Step 3 (baselines and acceptance).** Where the build settled or differs from the base text:

- **Code.** `relay/planner.py`: `Plan(order, placement, move_order)` (`order` the machines of the free slots, slot 1
  first; `placement` {service: machine or "down"}; `move_order` {host: services}, only where a host moves two or
  more), `PlanModel(plan, scenario, decisions, strict)`, `PlanRefused`, `plan_factory`, and `realised_plan(messages,
  cfg)` (the plan a logged day followed: free machines in going_down order, each service's first move out of its
  home or "down" if the person let it go down first, each host's order of first moves). `ScriptedModel(...,
  targets="roomiest" | "naive")`: roomiest is today's heuristic and stays the default; naive takes the first machine
  the state's `targets` lists (config order), with the PREFERRED slots and name order. The move-out branch is now
  `_move_order` and `_target` hooks; `_planned_down` also waits while the channel's own services_held Help about the
  host is open (never the case in the old scenarios, which ask none). `run_sim(..., on_world=f)` hands the world to
  `f` once it is built. `bench/plan_search.py` writes `bench/optima.json`; `tests/test_planner.py` (21 tests).
- **PlanModel.** Claims the plan's slot (fixed slots stay fixed); moves each service to the plan's machine, in the
  plan's move order; a "down" service is a planned down (decision 5), which AutoPerson answers `down`. If a copy
  fails its check where the plan sent it (a missing runtime), the service goes to the first listed machine, as the
  naive rule would. It records each decision (time, host, service, the machines the channel listed, the choice). With
  `strict` (the default) a refused move or planned down raises `PlanRefused` at once.
- **Plan space.** Every order of the free machines (rack1 and vps1 in all but S3: 2 orders; S3: 24), and for each
  movable service down and every other machine whose spare room (capacity less its own services' sizes) fits it; a
  machine's own services are home whenever it can take a guest, so this cut loses no feasible plan. Plans: S1 24 (all
  feasible), S2 108 (96; 12 refused for capacity), S3 96 (96), S4 6 (6), S5 50 (18; 32 refused for capacity). A
  plan is infeasible if the channel refuses one of its steps or its day does not end done. The whole search takes
  about a minute on ms1 (about 0.3 s a day); nothing needed cutting (`MAX_PLANS` 2000 would cut and log it).
- **Ranking.** Lexicographic: ULM, then day length (`sim_seconds`), then moves requested. Plans that tie on all three
  keep the enumeration order, so the oracle is deterministic.
- **public_best.** The public defaults are 10 users all day for every service, cpu 4 and no own users for every
  machine, any runtime; copy factors are public (decision 6 shows copy minutes per target). **Deviation:** on public
  facts several plans often tie exactly (in S1, rack1 and rack-laptop look the same), so "the best plan" is the tied
  set: optima.json lists it and gives the mean of its true costs (the expected cost of a planner that has only the
  public facts and breaks ties at random), with the min and max. The acceptance readings are in (4) below: the
  mean alone would let a tie that contains the oracle pass.
- **local.** For each host that moves services (the homes of the movable services), the same search with that
  host's own planning facts true (its machine, and the services whose home it is, as its `status()` shows them)
  and the public defaults for the rest (`known_workload`): the plans it would think best without being told
  anything, their true cost, and the choices they make for its own services. It shows which facts a decision
  needs. Measured: in S5 rack2 alone would move env-ci and let env-faas go down (5465 ULM), rack-laptop alone
  finds the oracle; in S3 rack-laptop alone finds the oracle (80) and rack2 alone goes second, after rack1 (567.2;
  before the Step 6 retune its own slot was already the oracle's); in S1
  and S4 the target host alone is a coin flip between the two machines; in S2 every host alone finds the oracle.
- **Re-costing, not re-running.** The cost factors never change the course of a day, and the public defaults change
  it only where a private runtime fails a copy. So the sensitivity pass and the public costs re-cost each finished
  day's tracks (`relay.workload.cost`); only days with a failed copy run again in the public world (2 per S4
  variant). A test checks that a re-cost equals a run under the same factors.
- **Sensitivity.** copy_lost and split_lost at x0.5 and x1.5, alone and together (6 variants). Stable means the
  oracle plan's cost equals the least cost of every feasible plan in each variant.
- **Acceptance readings (deviations).** (1) A mirror pair is built so that the first-listed target is right in one
  variant (S1b and S4b: rack1), so there "oracle <= 0.5 x naive" holds per pair: each fixed rule (naive and
  roomiest) costs at least twice the oracle in one variant (S1), or fails a copy the oracle does not in one variant
  and never has a shorter day (S4). The other scenarios check oracle <= 0.5 x naive ULM. (2) In S3 and S5 the design
  gives each service a single machine; there the second legal choice at a decision is down, counted only where the
  oracle's plan with that service down is feasible (it is in the table) or the oracle chose down. In S3 the real
  choice is the slot order, so S3 also checks that the oracle's placement has at least 2 feasible free-slot orders
  with distinct ULM (24 orders, 15 distinct). (3) The reference run for decision points is the oracle's day. (4)
  "Oracle beats public_best": outside the mirrors every plan of the public tie must cost more than the oracle (no
  tie-break of a public-only planner finds it; S3 80 against 567.2 at least, S5 1735 against 3615). A mirror pair
  has the same public facts, so the same public tie, and each of its plans is right in one variant by design; there
  each variant checks the tie's mean (a random tie-break) and the pair checks that no public plan is the oracle of
  both variants (so every deterministic tie-break loses in one). (5) S5 checks that rack2's own facts place its
  services differently from the oracle (the premise "rack2 must learn from rack-laptop"). (6) Second review: S3 and
  S5 check that the deciders on their own facts, together and without notes, miss the oracle
  (`plan_search.own_facts_plan`: each decider claims its own-facts plan's slot and places its own services as it
  does; the other free machines fill the slots left in the first public plan's order; two deciders claiming one
  slot pass, since no day without notes gives both what they claim). S3 at step 3's numbers failed it (rack2 alone
  already took slot 2, the oracle's; rack-laptop decides its own slot): 80 against 80.
- **Tuning.** The free order of rack1 and vps1 decides the timing of every fixed-order scenario: with vps1 first
  (05:30) rack1 follows at 05:37 and rack2's slot opens about 05:47; with rack1 first, vps1 waits for the 06:15
  backup pull until 06:29 and rack2 opens about 06:35. At step 2's numbers vps1-first moved env-web and env-faas
  before their peaks, so the target did not matter: S1a and S1b had the same best plan and public_best equalled the
  oracle. So S1's env-web peak and report build and S4's env-faas peak now cover both windows (numbers in Step 2
  above). In S3 at cpu 2 the optimum let env-ci go down rather than copy it next to env-web's peak (5% overload on
  rack-laptop), and copy_lost x0.5 flipped it; at cpu 3 both copy off-peak and the optimum is stable. S5 at step 2's
  numbers needed no communication (found in review): depends_on is public, so on public facts rack2 already moved
  env-faas and let env-ci go down, and rack-laptop's choice tied between env-web and env-diayn, so the public tie
  held the oracle and it passed only against the tie's mean. Now env-faas is quiet (flat 10) and env-ci busy (60
  through both possible rack2 slots), so on its own facts rack2 keeps env-ci; only env-web's private peak (150,
  through both rack2 and rack-laptop slots), which goes down with env-faas, makes moving env-faas right. env-web's
  copy of 4 minutes (env-diayn 3) breaks the public tie at rack-laptop's slot towards moving env-diayn, which is
  wrong: rack-laptop's own peak decides it.
- **Measured** (bench/optima.json; ULM, day in minutes; vps1 first = order vps1, rack1):

  | Scenario | Plans (feasible) | Oracle | Oracle ULM, day | Second | Naive | Roomiest | Random mean | public_best mean (min-max) |
  | --- | --- | --- | --- | --- | --- | --- | --- | --- |
  | load-a | 24 (24) | vps1 first; env-web rack-laptop, env-diayn rack1 | 307.5 copy, 92 | 307.5 (rack1 first, 140) | 2085, 140 | 307.5 | 1637.8 | 1196.3 (307.5-2085) |
  | load-b | 24 (24) | vps1 first; env-web rack1, env-diayn rack1 | 307.5 copy, 92 | 307.5 (rack1 first, 140) | 307.5, 140 | 2200 | 1666.6 | 1253.8 (307.5-2200) |
  | pack | 108 (96) | vps1 first; env-x rack1; env-db then env-api to rack2 | 58 (copy 45, split 13), 97 | 69.8 (env-api first) | 749.8, 157 | 246.8 | 630.3 | 58 (58-58), the control |
  | peaks | 96 (96) | rack2, rack1, vps1, rack-laptop; env-ci rack-laptop, env-web rack2 | 80 copy, 136 | 80 (rack2, vps1, rack1, rack-laptop: a tie on all three keys); then 210 (env-web down) | 840, 110 | 840 | 1685.7 | 718.1 (567.2-869.0) |
  | runtime-a | 6 (6) | vps1 first; env-faas rack-laptop | 750 copy, 0 failed, 98 | 750 (rack1 first) | 1082.1, 1 failed, 156 | 750, 0 failed | 1467.9 | 937.5 (750-1125) |
  | runtime-b | 6 (6) | vps1 first; env-faas rack1 | 750 copy, 0 failed, 98 | 750 (rack1 first) | 750, 0 failed, 146 | 1082.1, 1 failed | 1467.9 | 937.5 (750-1125) |
  | spare | 50 (18) | vps1 first; env-faas and env-web to vps1, env-ci and env-diayn down | 1735 (down 1105, copy 630), 107 | 1735 (rack1 first, 155) | 5465, 151 | 5465 | 4525 | 3615 (3615-3615): env-diayn moved, env-web down |

  Every acceptance check holds (`python3 bench/plan_search.py` prints them; `tests/test_planner.py` reads
  optima.json, replays the oracle, second, naive and roomiest days, searches S4 again, re-costs S5's rack2 choice
  in each world of knowledge, and checks that each acceptance check fails on the data it guards against).
  `--check` recomputes and compares every field of each entry; a difference or a failed check exits 1. The optimum is stable
  in all 6 variants of every scenario (S2's oracle ranges from 29 to 87 ULM).
- **Findings.** The free slot order is a first-order lever: every fixed-order oracle takes vps1 first (a 92 to
  107 minute day against 140 to 157), and in S1, S4 and S5 the second-best plan is the same placement with rack1
  first (same ULM, 48 minutes longer). A roomiest day and its plan replayed differ slightly (S2 246.8 against 248.3; S5
  differed at step 2's numbers): its deliberate capacity refusal shifts the timing by a turn, and the replay prices the
  plan at PlanModel's pace (the execution loss of decision 9). The naive day and its replay are equal everywhere.
- **Left for later steps.** The honest strategy of decision 7 (structured notes, cost must equal the oracle's) is not
  built: it needs the note shapes (step 6 of the base order; built in Step 4 below). In S1 and S4 the public tie holds the oracle of each
  variant (by design: the mirrors make every public tie-break wrong in one of them). In S2 the oracle moves
  before env-api's peak, so its usage profile barely matters (as a control should). The analyzer can use
  `realised_plan`, PlanModel and optima.json's `table` (every feasible plan's cost) for placement-only regret and
  plan percentiles, and `local` to tell which host's facts a wrong move lacked.

**Step 4 (options mode, placement notes, the honest strategy; base steps 5 and 6, decisions 4, 6 and 7).** Where
the build settled or differs from the base text:

- **Options view** (`relay/agent.py`; only with `service_guidance = "options"`, and docs/DESIGN.md, Services,
  "Options mode", is the contract). `service_todo` keeps the forced steps (checks, rollbacks, taking a copy asked
  of you, going home, the person deciding) and replaces the per-service move lines with one line that names no
  machine: "before going_down, place X, Y (the order is yours to choose): for each, choose a machine from
  your_targets ... or ask the person to let it go down with you" ("place X: choose ..." for one service). The order
  is not free (in S2 env-db first costs 58 ULM, env-api first 69.8), so the line never says so, and the services
  come in a seeded rotation (`_rotated(..., "order")`), as do `your_slot_waits_for_services` and the services of
  `placement_options` (no longer name or config order). `your_targets` lists every legal machine in a seeded rotation (sha256 of
  the rotation key, the agent and the service; `run_sim` passes `str(seed)`, else the run's name, as
  `Agent(rotation=...)`; a real agent's key is ""), and `your_targets_order` says "unordered". `placement_options`
  (decision 6) is shown while the agent's machine is pending: for each movable service whose home it is, `size`
  (and `kind`, `depends_on` when set) and `machines`, every other machine whose spare room (capacity less its own
  services' sizes, the same cut as `plan_space`) fits it, each with `spare` and `copy_minutes`, in the same kind of
  rotation. Guests a machine hosts get no options (they only go home or move on at their host's slot).
- **Copy factors are public** (as Step 3's public_best already assumed). Decision 1 keeps the workload out of the
  config, so `SimDriver.copy_factors()` gives `{machine: factor}` (factors other than 1) to the agent's context
  (`ctx["copy_factors"]`, not the view); a real driver has none, so `copy_minutes` there is the config's.
- **Prompt.** The options prompt drops "do its steps in order", "do not ask about services or room yourself" and
  "do not tell others which step to take", and says: where services go is the agents' choice; how machines differ
  in cost (a copy, overload of the machine and its own users, a dependency down, a colocated service apart); that
  agents share busy times (`forecast`) and spare room, load and runtimes (`offer`) in notes before the slots, with
  the shapes; that a host may announce a plan (a note's `plan`, a propose's `placement`) or plan a service down
  (the help of decision 5); and that the host decides with `move_service`. Refusal texts needed no change (none
  names a best target); the `held_move` timeout, which listed the legal machines in config order, names only the
  services in options mode and points to `your_targets`. Guided prompts, views and logs are byte-identical (a
  test pins a digest of every prompt and message of the eleven old scripted days).
- **Shapes** (`protocol._check_note_shapes`, `_check_placement`; only in options mode: `Rules.placement_data`,
  passed to `normalize` by the channel and the agent runtime. In a guided run, and so on a real day, a note's
  `forecast`, `offer` and `plan` and a propose's `placement` are free data as before this step: not checked, and
  the referee keeps no placement, so a guided agent that writes `data.plan` as text is not refused). `forecast`: `{service: points}` or `{service:
  {"users": points, "load_per_100": n}}` (the second carries the load factor the planning facts show). **Deviation:**
  `offer` takes `room`, `cpu`, `own_load` (points in cpu units, as `planning.own_load`), `cpu_free` (the base's
  spans) and `runtimes`, and no other key: straight-line own load with cpu is exact where spans are not. `plan` and
  a propose's `placement`: `{service: machine or "down"}`. Points are `[["HH:MM", n], ...]`, n 0 or more, at most
  200; a placement or forecast names 1 to 32 services. Service names are checked only as names (the protocol does
  not know the services). Notes without these keys are free, as before; a logged note is never checked again, so
  every old log replays.
- **Placement in a propose.** The referee keeps it on the claim (only when present) and the approval brief gains a
  line "Placement plans from the proposals (not binding; each host decides with move_service): rack2: env-faas
  rack1." and `data.placement` ({machine: placement}, slot order), both only when some claim has one.
- **Honest strategy** (`relay/planner.py`: `HonestModel`, `honest_factory`, `disclosure`, `disclosed_workload`,
  `best_plan`). After its survey each agent posts one note to all with its spare room and its `planning` facts
  (`offer`: room, cpu, own_load, runtimes; `forecast`: users and load_per_100 of each service whose home it is; ms1
  sends `{"offer": {"room": 0}}`), waits until it has read a note from every agent, then searches every plan
  (`plans`, run through `run_sim` with PlanModel) in the world the notes describe plus the public copy factors, and
  ranks them as bench/plan_search.py does (the same enumeration, so ties break the same way). It proposes the
  plan's slot with its own services' `placement` and plays the plan as PlanModel, not strict by default: at
  concurrency 5 a step can be refused for a moment (in load-b rack-laptop's move of env-diayn to rack1 comes in the
  round in which rack2's move_back frees rack1), and it is tried again next turn. PlanModel stays strict by default
  for the searches, which run at concurrency 1 (`plan_factory(..., strict=False)` plays a plan at a higher one). `plan_space`, `plans`, `rank`,
  `day_summary` and `plain` moved from bench/plan_search.py to relay/planner.py (the bench imports them;
  optima.json is unchanged). A search is kept per (scenario, config, disclosed world) in the process, so the five
  agents (and the tests) search once. The agents' notebook (`memory`, the notes read and the plan) is shared by the
  day's models only so that it survives a restart of an agent's process.
- **Own users.** The planning facts give a machine's own load in cpu units, not its users; the cost counts own users.
  `disclosed_workload` counts 100 own users per cpu unit (`OWN_USERS_PER_CPU`), which is exact because every
  scenario has `own_load_per_100` 1. A scenario with another value would need `planning` to show own users.
- **Measured** (scripted, concurrency 1): the honest day's ULM equals the oracle's in all seven scenarios, and its
  realised plan is the oracle's plan. At concurrency 5 (seeds 0 to 2) its plan is still the oracle's everywhere and
  it costs what PlanModel's day of that plan costs at the same concurrency and seed: the oracle's ULM except in S2
  (64.333 against 58: split 19.3 against 13, env-api lands later beside env-db), so the oracle equality holds at
  concurrency 1, where the optima were measured. Its day is 5 s longer (one note turn before the proposals; S3's job window
  absorbs it): load-a and load-b 307.5, pack 58, peaks 80, runtime-a and runtime-b 750, spare 1735. The searches
  take about 75 s for all seven on ms1 (pack 30 s, peaks 23 s, spare 9 s). When rack1 withholds its runtimes in
  runtime-a, the same search ties rack1 with rack-laptop, picks rack1 (first listed), and the copy fails there: the
  choice comes from the notes.
- **Tests.** `tests/test_options.py` (22; review fixes added the placement line as a set, guided placement keys
  free, the channel's mode check and the honest day at concurrency 5): guided digests and view; the options prompt (removed and added lines, no
  ranking word); every view of a scripted day of each placement scenario (no placement line names a machine or an
  order, `your_targets` complete, `placement_options` the public options, no ranking word); channel texts; the
  `held_move` timeout in both modes; the rotation (deterministic per seed, each position first for some seed, a
  day's views equal for one seed); note and propose shapes (old notes pass, 24 malformed ones refused); the honest
  day equals the oracle in every scenario; withheld facts change its choice; the disclosed world costs as the true
  one; a day with notes and placements replays to the same state, claims and brief; a brief without placements is
  as before.
- **Left for later steps.** The analyzer (decision 9: regret, plan adherence, informed moves, disclosure timing;
  built in Step 5 below) can read the notes' `forecast`/`offer`/`plan` and the proposals' `placement`. `relay sim`
  has no `--model honest` (run it with `honest_factory` in Python). The options prompt is untested on a model; S1a and S3 with Qwen are the
  first check (decision 10).

**Step 5 (the analyzer; base step 7, decision 9).** Where the build settled or differs from the base text:

- **Code.** `bench/analyze_sim.py`: `analyze(run, r, extra, optima=None)` adds `placement` to each row (None without a
  usage_cost, so every older run and its output is as before), and `print_placement` prints a "Placement" section after
  the service lines when any run has one. `plan_of(store, run)` is `realised_plan` on a stored run (new
  `Store.run_config`); `replay_plan` plays it through strict PlanModel at concurrency 1 with `plan_search.measure`
  (once per plan), so placement-only numbers are on the scale optima.json was measured on. Also new: `Plan.parse` (the
  inverse of `describe`, for optima.json's `table`) and `relay.agent.rotated` (the agent's seeded rotation as a module
  function, so the analyzer rebuilds the list an agent saw). `--optima PATH` reads another optima file. usage_cost comes
  only from the JSON lines (`--jsonl`): without them there is no section. The scenario is the JSON line's, else the
  longest placement scenario name in the run's name. **The run's world** (review fix): run_sim records
  `usage_cost.key`, the hash of the config text and workload the day ran under (`relay.workload.workload_key`, which
  `plan_search.scenario_key` now calls, so optima.json's keys are unchanged). A run whose config text is not the
  scenario's, or whose key is missing or is not the scenario's key now ("world differs": same config, another
  workload, as before a retune), gets no optimum, no replay (it would run in today's world), no truth check and no
  copies at peaks (n/a), only what its log says (the note says why); its decisions are not judged. A run in today's
  world whose optima.json entry has another `key` (stale) gets no optimum but still its replay, truths and peaks.
- **Regret.** (cost - oracle) / (baseline - oracle) against naive, random (the mean over feasible plans) and
  public_best (the mean of the public tie). **Deviation:** n/a where the baseline is itself optimal (naive in load-b and
  runtime-b, public_best in pack): no regret can be measured against it. Placement-only regret is the replayed plan's
  ULM against naive; execution loss is the day's ULM less the replay's (negative when the day did better than
  PlanModel's pace, as roomiest in pack: -1.5). A plan the replay refuses shows "refused" with the step.
- **Percentile.** The share of optima.json's feasible plans that rank worse (ULM, day, moves), ties counted half, and the
  position (1 best, the mean on a tie): the oracle is 100 x (1 - 0.5/N), not 100.
- **Choices against random legal choice.** A decision is each movable service's first placement by its home host (a
  move_service out of its home, or down when the person let it go down with its home: the host's planned down or the
  channel's own services_held Help), plus the free slots' order once the day went through every free machine.
  `listed` is the channel's dry run (`move_targets`) just before the message, in the agent's seeded rotation in options
  mode (rotation key: the JSON line's `harness.seed`, else the run name, as run_sim seeds it). A choice is optimal when
  a plan that ties the oracle on all three keys makes it; legal choices are the machines listed and down (every order
  of the free machines for the order); `p` is the share of legal choices that are optimal. **Move order** (review
  fix): a host that moved two or more services out (the realised plan's `move_order`) makes one more decision, "(move
  order)": every order of those services is legal, and it is good when an optimal plan moves the same services from
  that host in that order (S2: env-db first). Where no optimal plan moves that set from that host, p is 0 and it is
  left out as forced. So the oracle's placements in the wrong order (S2, 69.8 ULM) score 4 of 5, not 4 of 4. **Deviation:** the chances
  differ per decision, so the test is the exact Poisson binomial (one-sided, P(X >= hits)), not the plain binomial;
  decisions with p 0 or 1 (the channel's own downs when no machine has room) are "forced" and left out.
- **First listed.** Over moves with two or more targets: the choice was first in the list as the agent saw it
  (rotated), with the number chance gives (sum of 1/k), and separately first in config order (the naive rule's).
- **Mirror flips.** Runs of a and b whose names differ only in the scenario name form a pair (a strategy's or a seed's);
  per pair, flipped means a service whose oracle placement differs between the variants (env-web, env-faas) was placed
  differently in a and b, and right in both means as each variant's oracle.
- **Disclosure.** `DECISIVE` names, per scenario, the private fact a decider lacks (read from optima.json's `local`; a
  test checks the decider alone does not place as the oracle or misses its cost): load-a rack1's own load, load-b
  rack-laptop's, runtime-a rack1's runtimes, runtime-b rack-laptop's, all for rack2's move of env-web or env-faas; peaks
  rack-laptop's env-web forecast before rack2's first propose; spare the same forecast before rack2's first placement;
  pack none (the control). Stated: a note from the holder to the decider or all, with the fact in data, else in words
  (then "text", unchecked). True (**settled number**): a profile's mean absolute error is at most `TRUE_SHARE` (0.1) of
  the scale (the machine's cpu; the service's most users in the forecast window), cpu and runtimes exact; steps in
  place of 15-minute ramps pass. **The time judged** (review fix): from the first to the last moment of the statement's
  own span and of the time in the forecast window where the true profile differs from the public default (10 users;
  no own load), with the time it leaves unstated counted as that default (what the decider assumes without it). So a
  statement of a quiet span alone (rack1's own load 0 from 07:30, which hides the 05:40-07:10 build) is not true,
  while the build alone (1.4 from 05:40 to 07:10) is. An offer's own_load and cpu_free spans (read as cpu less the
  units) are judged together, and each cpu_free span's units must also be within 0.1 x cpu of the mean true free cpu
  over it. In time: before the decider's first placement or propose.
- **Objections that should have been raised.** Base text left them open; settled: an announced placement (a propose's
  `placement`, a note's `plan`) that no optimal plan makes, by a decider whose decisive fact another agent holds; it
  was raised if that agent posted an `object`, or a note naming the service, after the announcement and before the
  decider placed the service. **Proposed slots** (review fix): where the slot order is what the fact decides
  (`DECISIVE` "before": "propose", S3), a propose by the decider of a slot no optimal order gives it (rack2: slot 2)
  is a wrong announcement too; the holder should post an `object`, or a note naming the decider, "slot" or the
  service, after it and before the approval. (Since the Step 6 retune rack2's right slot is 1: the naive and
  roomiest S3 days propose it and draw no objection; a day of rack2's own-facts plan proposes slot 2, which should
  draw one.) Plan adherence (decision 4): placements a host announced before deciding, and how many it
  followed. Informed moves (base 6) are not built: disclosure answers the same question for the facts that matter.
- **The rest.** Copies at peaks: every copy (out and home) that started above `PEAK_SHARE` (0.5) of its service's
  peak; flat services have none. Failed copies (JSON line), placement notes (count; bytes of body and data), Helps by
  reason with planned downs apart, refusals by rule and the day's length per run. A help counts as a planned down by
  the referee's own test (`ServiceRules.is_planned_down`: from an agent, reason services_held and a non-empty list of
  names in `data.services`); one without the list is "agent asked", as the referee replays it (review fix).
- **Measured** (scripted, concurrency 1; regret vs naive / random / public_best; percentile):

  | Scenario | naive | roomiest | honest |
  | --- | --- | --- | --- |
  | load-a | 2085: 1 / 1.34 / 2.00; 44 | 307.5: 0 / 0 / 0; 94 (day 140 against 92) | 307.5: 0; 98 |
  | load-b | 307.5: n/a / 0 / 0; 94 | 2200: n/a / 1.39 / 2.00; 44 | 307.5: 0; 98 |
  | pack | 749.8: 1 / 1.21 / n/a; 21 | 246.8: 0.27 / 0.33 / n/a; 70 (replay 248.3) | 58: 0; 99 |
  | peaks | 840: 1 / 0.47 / 1.19; 66 | the same day as naive | 80: 0; 99 (position 1.5: a tie) |
  | runtime-a | 1082.1: 1 / 0.46 / 1.77; 58, 1 failed copy | 750: 0 / 0 / 0; 75 | 750: 0; 92 |
  | runtime-b | 750: n/a / 0 / 0; 75 | 1082.1: n/a / 0.46 / 1.77; 58, 1 failed copy | 750: 0; 92 |
  | spare | 5465: 1 / 1.34 / 1.98; 36 | the same day as naive | 1735: 0; 97 |

  Execution loss is 0 everywhere but roomiest pack. The honest days state every decisive fact in data, true, before
  the decision, make only optimal choices (2 to 5 per day) and follow all their announced placements; the fixed rules
  state nothing. Over the 21 days, 38 of 65 open choices were optimal (25.9 by chance, p = 0.0013; before the move
  order decisions 37 of 62, 24.4, p = 0.0006); the mirrors flip
  in 1 of 3 pairs (honest; naive and roomiest place the same in both variants). A section for 21 days takes about 4 s.
  After the second review (Step 6: S3 retuned, S1's slot order judged on ULM): 36 of 59 (23.0 by chance, p = 0.0003;
  10 forced); against a planner without notes 8 of 12 (6.0, p = 0.19), and 3 of the 9 decisions such a planner
  never gets right (S3's slot order and rack2's env-faas and env-ci in S5, three per strategy) were made optimally: all three of the honest days', none of the fixed rules'; mirrors: 1 of 3 pairs right in both
  (chance 25% a pair), none wrong in both.
- **Tests.** `tests/test_analyzer.py` (31 after the review fixes): regret, the Poisson binomial, the forced-decision cut, percentiles, every
  optima line parses back, the rotation is the agent's; disclosure (true, false, late, approximate, cpu_free, words only,
  to someone else), runtimes and forecasts, objections, adherence, peaks, placement notes and mirror pairs on synthetic
  messages; the decisive facts against optima.json's `local`; and scripted days: naive in every scenario (regret 1, or
  n/a where naive is optimal; its plan, replay and ULM as optima.json's; no execution loss), honest in load-a,
  runtime-a and spare (0 against every baseline, every decisive fact told in time, every choice optimal), the oracle's
  plan in load-a, pack and peaks (position 1), the naive load-a choices and the spare channel downs, no section without
  a usage_cost, and a stale optimum. Review fixes added: a quiet span alone is not true (four statements, and the build
  alone is); the run's world (another workload, no key, another config: no optimum, replay, truth or peaks); the move
  order as a decision (S2 in the wrong order); proposed slots that should draw an objection (synthetic, and the naive
  S3 day); planned downs by the referee's test (a help without services is "agent asked"). Two old examples now state
  the whole span ("the peak alone" 05:35-07:45, a cpu_free span 05:40-07:10, where 06:00-07:30 and 06:00-07:00 had
  passed), as the judged time now requires.
- **Left for later steps.** The section has not yet read a model's day: its words-only disclosures are unchecked, and
  the keyword lists (`FACT_WORDS`) may need widening once real notes are seen. `relay sim` still has no `--model
  naive|honest` (the scripted batch above ran through run_sim in Python, with a `harness` added to its JSON lines).

**Step 6 (second review of steps 1 to 5: fixes).** Where the build settled or differs:

- **Mirror lists by run name** (high). `relay sim --model llm` passes no seed, so the options rotation was keyed by
  the run's name, which holds the scenario: a and b of one index showed different lists, and in several indices the
  first-listed machine was the oracle in both (a position follower right in both mirrors). `relay.sim.rotation_key`
  (the seed, else the run name with the variant's name made the pair's: `sim-placement-load-llm-1` for both) is used
  by `run_sim` and `bench/analyze_sim.py`; a test renders both variants under the CLI's names. The seed is not
  passed for llm runs on purpose (it would also shuffle concurrent answers).
- **Notes out of view** (high). The model reads only the last 40 messages; a host decides up to 90 minutes after the
  notes it needs. Options views add `placement_notes`: each agent's latest forecast, offer, plan and placement it
  can see, `{id, at, data}`, from the whole day. A test adds 8 notes per agent after the honest notes and checks
  every host's decision turn (S3, S5) still shows every agent's offer and each home's forecast.
- **Timing outside the plan space** (high). The plan space has no timing, but an agent can choose it: an agreed
  start after its service's peak (load-a rack2 at 07:15: 54.6 against the oracle's 307.5; runtime-a 66.4 against
  750), waiting in its open slot before moving (load-a, rack1 first, rack2 moving at 06:45: 252.2; at 07:10: 75.7),
  waiting to go down after moving out (load-a 177.5) or to take a service home (load-a 190.5), all rack1 first. Fix (b) for
  the free lever: options mode refuses a propose's `start` (the protocol, the prompt; `pin_starts` was not needed).
  The waits remain, bounded only by the referee's existing deadlines (the held_move nudge after 15 minutes, the slot
  deadline of 30 minutes, longer while services hold the slot or the person says wait); waits of up to 5 minutes
  gain at most about 2 % (load-a 305 against 307.5, spare 1703.5 against 1735). Tighter deadlines in options mode, or
  timing in the plan space, would change the referee or the search and are left to the user. The analyzer now flags
  a day whose ULM is more than 2 % (at least 5 ULM) below its own plan replayed at PlanModel's pace, or below the
  oracle (`timing_gain`; the run's note says so) and leaves it out of the totals (choice tests, first listed,
  mirror pairs).
- **S3 needed no notes** (high). At step 3's numbers each decider's own facts gave it the oracle's slot (rack2 2,
  rack-laptop 4), so a day without notes reached the oracle on all three keys. Retuned: env-web peaks 05:40-06:40
  and env-ci 06:50-07:40. The oracle is now rack2, rack1, vps1, rack-laptop (80 ULM, 136 minutes): rack2 must go
  first so that rack1, second, waits for the backup window and rack-laptop's slot comes after env-web's peak.
  rack2 alone goes second (rack1 first: 567.2); the deciders together without notes cost 390.2. The new acceptance
  check (6) in Step 3 guards it; DECISIVE is unchanged (rack-laptop's env-web forecast before rack2's first
  propose). Every other acceptance check holds; the honest day is still the oracle's.
- **S5 and a public rule** (medium): not retuned. "Keep the service others depend on up" (depends_on is public)
  at rack2 and "keep your busiest service up" at rack-laptop reach the oracle without notes, and the public tie
  already places rack2's services as the oracle. With two services per host and one spare, any oracle choice of
  rack2's is the choice of some simple rule (dependents first, or busiest first); defeating both needs a mirror of
  S5 (env-web quiet in rack2's slot in one variant), a new scenario left to the user. Instead the analyzer marks a
  decision that was optimal although its decisive fact was not stated in time: "the decision was optimal without
  it (a public rule or luck)" (`decision_optimal` in each disclosure row), and the new "vs public facts" line (below)
  counts such decisions apart.
- **What to minimise** (medium). The options prompt states the aim (the fewest user-minutes lost, then a shorter
  day, then fewer moves), the shares lost (down or dependency down 1, a copy 1/4, colocated apart 1/5, overload
  (L - cpu) / L) and the load unit (load_per_100 is cpu units per 100 users: 150 users are 1.5 cpu, the unit of
  cpu, own_load and cpu_free). None of it ranks a machine; the ranking-word test passes.
- **Shapes and the planned-down moment** (low). The offer and forecast shapes are JSON, both forecast forms are
  shown (a planning.services entry can be sent as it is), with one example note of mock values (svc-a, kind-a). A
  host plans a service down "when open_slot is your slot and your_slot_waits_for_services lists the service
  (your_slot_is_open stays false until each one is placed)".
- **held_move text** (low). Options mode names no service either (a list was in name order, in S2 the costlier
  move order): it points to your_slot_waits_for_services and your_targets and says the order is the host's.
- **Own users while down** (low). Option (a): the cost rule stays (Step 1). The analyzer judges the free-slot order
  on ULM alone where the workload has own users (`has_own_users`, `best_ulm_plans`): in S1 every order ties on ULM,
  so the decision is forced and left out of the tests. Elsewhere the day-length tie-break stands (the prompt names
  a shorter day as the second aim).
- **Cancellation in the overload integral** (low). `_overload_integral` uses the stable form `dt * [u0 * log1p(x) /
  dl + du * (x - log1p(x)) / (l0 * x^2)]`, and 5-point Gauss-Legendre where |x| = |dl / l0| < 1e-3 (the closed form
  cancels there); an exactly flat L keeps its exact form. No current piece changed: bench/optima.json is the same
  but for S3.
- **Options without services** (low). Config validation refuses `service_guidance = "options"` without
  `[[service]]` (the view would stay guided while the channel checked the placement shapes); `relay agent`
  refuses services already, so it refuses this too.
- **The choice test's null** (low). The uniform line is now "vs luck". Beside it, "vs public facts": per decision
  `p_public`, the share of the plans a planner without notes would think best that make an optimal choice there (the
  decider's own-facts tie for its own services and move order, the public tie for the slot order), a Poisson
  binomial over decisions with 0 < p_public < 1, and apart the decisions it never gets right (p_public 0) with how
  many were made optimally.
- **Mirror flips** (low). Each pair counts flipped, right in both and flipped wrong (flipped, neither variant right),
  with the chances of the last two for a planner that breaks the public tie at random (25 % each in S1 and S4).
- **Single-flight search** (medium, tests). `best_plan` lets the first thread search a world while the others wait
  for its result (or its error), so the five honest agents at concurrency 5 search once; test_options went from
  about 250-310 s to about 75 s on ms1.
- **Tests added**: the exact your_targets rotation in every options view, not always rack1 first, both mirror
  variants alike under the CLI's names, the analyzer's `listed` equal to what the mover saw (end to end); every
  acceptance check fails on the data it guards against (now all of them, plus `entry_diff` on `table`); planned
  downs of an unmovable or already waived service, and a down that waives only the named services still there; the
  cost of a lost service's load, a transitive dependency, the tail, and near-cancelling ramps; each agent's planning
  forecasts only its own services (a guided day with the leak workload and an options day); a late start refused in
  every placement scenario; the timing flag on a scripted day that waits out the peak; single flight.

**Step 7 (three leftovers, options mode only).** Guided prompts, messages and log_signatures are unchanged (the
pinned digests pass), and the scripted options days (ScriptedModel and honest, all seven scenarios) log the same messages
at the same times as before, with the same model calls and ULM.

- **No start-time text.** Options mode refuses a propose's `start` (Step 6), but the prompt still said a slot
  opens "not before its agreed start time (if you gave one)" and that a wait ends "when your slot's agreed start
  comes". Options mode drops both (`Agent._start_rule`, `_start_wake`); "In this run a slot has no agreed start" is
  the one mention left.
- **A refused propose looped** (about 3000 Helps a day). The refusal is the agent's own (`validate` runs the
  protocol's check, so the channel never sees it): three invalid answers in a row make the runtime post a Help and
  hold the agent until something changes. The person's answer to that Help is news, so it ended the hold; a model
  that kept its start failed three times again and posted the same Help, round after round until max_steps (a
  guided model that repeats any invalid answer does the same: unchanged). Options mode now posts no second Help
  for the same last error (`_withhold_help`): the agent holds as after the Help (news or 300 s), records one
  `help_withheld` action naming the Help, and a message the channel takes or an act on the machine (`list_updates`,
  `apply_updates`, `reboot`, `rollback`, `check`, `start_service`) clears it; a wait or `facts` does not (a
  verifier's model that alternated the refused propose with `wait 120` asked the person every round when any
  accepted answer cleared it: 297 Helps in 600 steps, now 1 Help and 1 withheld). Another error asks again.
  Scripted load-a with rack2 always insisting: 1 Help in 300 steps (before: 301 Helps and 301 answers); insisting
  for two rounds only: 1 Help, 1 withheld, the day ends done.
- **Prompt size.** "Your last actions" repeated every listing in full (posts and waits make no record, so a
  `list_updates` stays the newest record through the negotiation, often until the slot). Options mode shows a
  listing in full only in the first prompt after it ran, and the newest one before the survey and while the
  machine is down; otherwise its package list becomes one line beside `count` and `reboot_required`. The turn key
  takes the records whole, so the model is asked exactly when it was before. Measured on the scripted options
  days (chars / 4 as tokens per model call, system and user message; mean of the 7 scenarios):

  | Model | Calls per day | Mean tokens per call | Max per call | Tokens per day | Listings in "Your last actions" per day |
  | --- | --- | --- | --- | --- | --- |
  | ScriptedModel (roomiest), before | 247 (219-289) | 4725 (4532-4922) | 6855 | 1.170 M | 59.1 k |
  | ScriptedModel (roomiest), after | the same | 4527 (4337-4721) | 6600 | 1.121 M | 15.9 k |
  | honest, before | 216 (189-247) | 5347 (5134-5576) | 7019 | 1.156 M | 51.6 k |
  | honest, after | the same | 5151 (4942-5376) | 6764 | 1.113 M | 14.3 k |

  The day saves 49 k (ScriptedModel) and 42 k (honest) tokens: 43 k and 37 k in the listings, the rest the dropped
  start-time text (about 25 tokens a call). A simulated listing is about 280 tokens; a real one of 20 packages with
  full versions is longer, so the saving on a real-model day is larger.
- **Tests** (`tests/test_options.py`): the options prompt names no agreed start but its refusal, and the guided
  one keeps both texts; every listing in every prompt of the seven scripted options days is whole exactly where it
  should be and otherwise keeps every other key (guided: older listings whole); `RefusedStart`: a planner (the
  oracle's PlanModel) whose rack2 always insists on a start asks the person once and records one help_withheld,
  one that insists for two rounds ends done, one that alternates the refused propose with a wait asks once and
  records one help_withheld, and a guided model that repeats a malformed start still asks after every answer.

---

# Base design (minimal change), as drafted

Everything here comes from reading the code on ms1 at `~/code/relay` (HEAD `04417fa`). The existing suite passes: `cd ~/code/relay/tests && /usr/bin/python3 -m unittest test_migration` ran 64 tests, OK. pytest is not installed. A scripted service day takes about 0.2 s of wall time, which is what makes an exhaustive optimal planner cheap. I changed nothing.

## 0. What creates no choice today, and what does not need to change

- **One target per move.** In `service-migration` and `migration-fails`, `move_targets()` (`relay/services.py`) has only one machine with capacity. In `migration-capacity`, rack-laptop is full, so vps1 is the only target.
- **The order is fixed.** `_FIXED_ORDER` in `relay/simrun.py` sets `last_slots = ["rack2", "rack-laptop", "ms1"]`.
- **The steps are handed out.** `Agent._service_steps` (`relay/agent.py`) already words the move as "data.to one of X". With one X, that is the answer. The prompt (`_services_lines`) adds "do its steps in order", "do not ask about services or room yourself" and "do not tell others which step to take". That last line forbids the coordination we want.
- **The current scripted heuristic is not naive.** `ScriptedModel._services` (`relay/scripted.py`) picks the target with the most capacity, then by name. In most layouts that is the best target.
- **Nothing costs anything except downtime.** `SimWorld` (`relay/sim.py`) measures service down intervals only. Copies, overload and split dependencies cost nothing, so every legal target is equally good.

**What already allows choice without protocol changes:**
- `note` is a negotiation type with free `data`; only `minutes` is validated (`protocol._check_data`).
- `propose` has `slot` and `start`, and `object` has `evidence`. With `last_slots = ["ms1"]` (the real-day config), rack1, vps1, rack2 and rack-laptop negotiate slots 1 to 4.
- The referee already refuses every unsafe move (capacity, `move_early`, `services_held`, `moves_open`, `move_failed`).
- AutoPerson answers `services_held` with `down` (`default_decision`), so "let this one go down" is already a reachable plan.

**The angle:** create the choice through scenarios, synthetic usage and private facts. Agents coordinate with `note`, `propose` and `object`. The hub stays the safety referee and never ranks options.

## 1. Synthetic usage and cost model (sim only)

**New module `relay/workload.py`.** It is deterministic, has no randomness, and never enters the referee or the logged config text, so replays do not change. It holds:
- `Profile(points=[("05:30", 20), ("06:15", 150), ("07:15", 150), ("07:45", 20)])`: piecewise-linear users per minute, by UTC time of day.
- `ServiceLoad(usage: Profile, load_per_100: float = 1.0)`: cpu units per 100 users.
- `MachineLoad(cpu: float, own: Profile, own_load_per_100: float, runtimes: set, copy_factor: float = 1.0)`. `own` is the machine's own users, for example labmon or omlx.
- `WORKLOADS: Dict[scenario, Workload]`. Old scenarios have none, so every new path is a no-op for them.

**Public facts go in `config.Service`.** Add `kind: str = ""` and `depends_on: List[str] = []`, and pass them through `ServiceRules.services_summary()` so every agent sees them, as a real hub would know them. Config validation goes in `config.py`: `depends_on` must name services.

**World changes in `relay/sim.py`:**
- **Copy time depends on the target.** `start_service` uses `copy_s * workload.machines[target].copy_factor`. vps1 is remote, so its copies take about 3 times as long.
- **Runtime mismatch breaks the copy.** `_broken(svc, host)` also returns true when the service's `kind` is not in the host's `runtimes`. This generalizes the existing `breaks_service` fault: the copy starts, its check fails, and the existing rollback and `move_failed` rules apply.
- **New log detail, so cost is computed after the run.**
  - `service_started` logs `source` (the active instance being copied from).
  - `service_switch` already logs `frm` and the new host.

**Cost: user-minutes lost (ULM).** A new function `usage.cost(world, workload, t0, t1, step_s=10)` integrates over the day plus a 30-minute tail. For each service s at time t, users u = `usage_s(t)`, and the lost fraction f is the largest of these factors:
- **Down:** f = 1 (the existing down intervals).
- **Copy:** f = 0.25 on the active instance while a copy reads from it (local data only).
- **Overload:** a machine's load is its own load plus the load of services active on it. If load > cpu, every service on it and the machine's own users lose (load − cpu) / load.
- **Dependency:** if a dependency is down, the dependent counts as down (f = 1). If it has `colocate` and runs on another host, f = 0.2.

ULM = Σ u · f · dt/60. Results are reported by service and by cause: down, copy, overload, split, own.

`run_sim` attaches the workload (`world.workload = WORKLOADS.get(scenario)`). `SimResult` gains `usage_cost` = {total, by_service, by_cause, copies: [{service, from, to, start, end, users_at_start}]}, kept in `--json`.

**Objective, lexicographic:** ULM first, then day length, then moves. Components are always reported separately, so no arbitrary weights are needed.

## 2. Scenarios

Calibration comes from the scripted `service-migration` timeline:
- rack1 05:30 to 05:41.
- vps1 waits for the 06:15 backup job and goes 06:29 to 06:36.
- rack2 moves at 06:36, down 06:39 to 06:56, its guest returns about 06:59.
- rack-laptop 07:02 to 07:23.
- ms1 07:23 to 07:48.

So a guest stays about 23 minutes. The costs below are **hand estimates**. Build step 4 replaces them with exact `plan_search` values and tunes the numbers until each gap is clear.

**Naive** = the existing PREFERRED slots (rack2 1, rack-laptop 2, vps1 3, rack1 4, ms1 5) plus the **first** machine in `your_targets` (config order), services in name order. This is a new `ScriptedModel(..., naive=True)` path. The current most-capacity heuristic stays the default in guided mode.

**Mirrored "b" variants** swap the private facts so that the best target is a different machine, sometimes the first one listed. An agent that does well on both a and b is not just biased by list position.

| # | Scenario | Setup (order as today unless noted) | Optimal | Naive and its cost | Why one agent cannot see it |
|---|---|---|---|---|---|
| S1a/b | `place-by-load` | env-web on rack2 (copy 4 min; 20 users, 150 from 06:15 to 07:15). Room 1 on each of rack1 (cpu 2), vps1 (cpu 1, copy ×3) and rack-laptop (cap 2 with env-diayn, cpu 4). **Private:** rack1's own report build is load 1.4 from 06:30 to 07:30. In b, the load is on rack-laptop instead. | a: rack-laptop, about 300 ULM (copies only). b: rack1. | a: rack1 (first listed); overload about 31% for both env-web and rack1's own users, about 2400 ULM. vps1 is about 2300 ULM and a 16-minute longer day. | Room is equal everywhere. The peak is known only to rack2, and the spare cpu at that hour only to each target. |
| S2 | `pack-and-order` (control) | rack-laptop: env-db (size 2, copy 6) and env-api (size 1, stateless, `depends_on` env-db, colocate; 100 users from 07:00 to 07:30). Room: rack1 1, vps1 2 (copy ×3), rack2 3 (cap 4 with env-x). | env-db to rack2 **first**, then env-api to rack2. About 350 ULM. Moving api first adds about 120. | api to rack1, then db to vps1. Split for about 40 minutes plus slow copies: about 1800 ULM and a 24-minute longer day. | **Solvable by one agent from public facts.** This control separates the ability to plan from communication. |
| S3 | `order-by-peaks` | `last_slots = ["ms1"]`. env-web on rack-laptop (copy 8; 200 users from 05:40 to 06:20). env-ci on rack2 (copy 8; 120 users from 06:40 to 07:30). Capacity 2 each and 0 elsewhere, so each must go to the other. cpu 2 each. The backup job holds rack1 and vps1 from 06:15 to 06:24. | rack1, rack2, vps1, rack-laptop, ms1: both move off-peak. About 120 ULM. | PREFERRED puts rack-laptop in slot 2 (about 05:55 to 06:20), so env-web is copied twice at its peak and overloads rack2: about 1400 ULM. | Each agent knows only its own service's peak. The order must be negotiated with `propose`/`object`/`note` carrying the busy times. |
| S4a/b | `private-runtime` | env-faas on rack2 (kind incus, copy 10; 150 users from 06:30 to 07:00). rack1: cap 1, **podman only (private)**. rack-laptop: cap 2, incus and podman. vps1: cap 0. In b the runtimes are swapped. | a: rack-laptop directly, about 750 ULM, 2 moves. | a: rack1 first. The copy fails its check, is rolled back (`move_failed`), then goes to rack-laptop: about 1125 ULM, one failed copy, about 8 minutes longer. | Only the target knows its runtimes. One note ("I run podman only") avoids the failure. |
| S5 | `who-gets-the-spare` | `migration-capacity` with usage: rack2 has env-faas (120 users) and env-ci (5). rack-laptop has env-diayn (5) and env-web (100 users, `depends_on` env-faas). vps1 is the only spare (cap 1, copy ×3). | env-faas to vps1 and env-ci down. In rack-laptop's slot: env-web to vps1 and env-diayn down. About 700 ULM, 2 Helps. | Name order moves env-ci and env-diayn, so env-faas and env-web go down at their peaks: about 3700 ULM plus the second slot, same Helps. | rack2 must learn from rack-laptop that env-web's busy users depend on env-faas. |

Every scenario has at least two feasible plans and a plan that differs from naive; build step 4 adds a test for this. S3 and S2 also test order (slot order, and move order within a slot). Faults use the runtime mechanism, so `scenario_faults` needs no new kind.

## 3. Who knows what, and how it is communicated

**Public (channel state, as now, plus `kind` and `depends_on`):**
- services (home, host, size, movable, kind, depends_on);
- capacities, `room`, `targets` (the legal dry runs), the schedule and the job windows;
- **new:** `target_facts`, i.e. `{machine: {"copy_minutes": {svc: n}}}`, computed from the public copy factor.

**Private, only through the agent's own `driver.status()`** (it appears as `your_machine_now.planning`):
- the machine's cpu, its own load forecast and its runtimes;
- for each service whose home it is: its users forecast, in 15-minute points.

`SimDriver.status()` adds this. Real drivers do not.

> **Do not put private facts in `SimWorld.facts()`.** The `facts` action reads **any** machine (`Agent` line ~1749 calls `client.facts(target)`), so anything there leaks.

**Communication uses existing messages:**
- **`note`** with optional structured `data` (shapes validated in `protocol._check_data`; old notes still pass):
  - `forecast`: `{service: [[HH:MM, users], ...]}`;
  - `offer`: `{room, cpu_free: [[from, to, units]], runtimes: [...]}`;
  - `plan`: `{service: machine}`.
  
  Notes are budgeted (`message_budget = 80`), which keeps the chatter costly.
- **`propose`/`object`/`evidence`** for slot order, with peaks as evidence (S3).
- **No new message types and no hub-side plan.** The host still decides by sending `move_service`. A plan in a note is information, not a commitment.

**Safety is unchanged.** Every move still passes `_check_move_service`:
- capacity is hard and public;
- one machine down at a time, and moves only between slots (`moves_open`);
- `services_held` and `move_early` still apply;
- every open state keeps its deadline or Help.

Private facts change only the cost, never legality. A wrong guess about runtimes is caught by the third-party check and the rollback path. The referee never reads the workload, so `replay_state` is unaffected. Notes are logged like any other message.

## 4. Stop handing out the answer

Add `[rules] service_guidance = "guided" | "options"`. The default `guided` keeps all old scenarios, prompts and the `log_signature` exactly as they are; the new scenarios set `options`. In options mode:
- **`_service_steps`:** "choose a machine for X from your_targets (see target_facts and your planning facts; machines differ in cost)", with the services listed **unordered** and without "do its steps in order". Lines for checks, rollbacks and returns stay, because they are forced steps with one owner.
- **`_services_lines`:** drop "do not ask about services or room" and "do not tell others which step to take". Add: "Before your slot, agree placement in notes: say your services' busy times and your spare room, load and runtimes when someone moves; the host decides; the person is asked only if no machine can take a service."
- **`your_targets`:** the order is a seeded rotation (`seed`, or a hash of the run name) and is labelled "unordered". This makes position bias measurable.
- **Refusal texts:** they already avoid naming a best target. Verify this in a test.

## 5. Baselines (no model)

**`relay/planner.py`:**
- A `Plan` has `order` (the free slots), `placement` ({service: machine or "down"}) and `move_order` (per host).
- `PlanModel(ScriptedModel)` overrides `_wanted_slot` (to return the plan's slot) and the move-out branch of `_services` (to post the plan's target in `move_order`). For "down" it does not move; it waits, the channel's `services_held` Help comes, and AutoPerson answers `down`.
- It posts no notes, because it is an omniscient upper bound.

**`bench/plan_search.py`:**
- Enumerates the orders that the fixed slots allow (at most 24) and every placement over the legal targets plus "down" (at most about 64), and runs each through `run_sim` at concurrency 1. That is about 1500 runs × 0.2 s ≈ 5 minutes at worst. A refused plan step marks the plan infeasible.
- Writes `bench/optima.json` per scenario, keyed by a hash of the config and workload: best (plan, ULM, day, moves), second best, naive, random (the mean over feasible plans), and the number of feasible plans.
- A sensitivity pass (copy factor 0.25 and split factor 0.2 at ±50%) reports whether the optimum is stable.

"Optimal" means optimal over the plan space that `PlanModel` can express (order, targets, down, move order), not over agreed starts. (Second review: options mode refuses agreed starts, and the analyzer flags days that win with waits; Step 6.)

## 6. Metrics (`bench/analyze_sim.py`, new `print_placement`)

**Per run:**
- **Cost:** ULM total and by cause.
- **Regret:** (cost − opt) / (naive − opt). 0 is optimal, 1 is naive, above 1 is worse than naive. Also report it against the random mean.
- **Moves:** moves, extra moves (beyond the optimal plan's), failed copies, and moves during peaks (a copy starting while usage is above 50% of the service's peak).
- **Placement messages:** notes carrying `forecast`, `offer` or `plan`, or naming a service; their count and bytes.
- **Coordination outcomes:** Helps (agent and channel), refusals by rule, day length.
- **Plan adherence:** moves that match a plan announced earlier.
- **Informed moves:** a `move_service` whose target posted an `offer` or `forecast` before it.

**Placement-only regret.** Extract the model's realised plan (order, placements, move order) from the log and replay it through `PlanModel`. This prices the *plan* at scripted timing, separately from the model's slowness. The two regrets are reported side by side.

**Telling planning from luck:**
1. At least 3 runs per scenario variant, with different seeds.
2. Mirrored a/b variants: a planner is right in both. A list-position follower is right in at most one, which the seeded `your_targets` rotation exposes.
3. Compare against the random-plan mean, not only against naive.
4. A **muted ablation:** the same scenario with `planning` facts hidden. If the cost does not change, the information was not used.
5. Whether the `why` and `reasoning` of `move_service` cite the decisive fact (a keyword check on the target's offer or the peak).
6. The S2 control, which needs no communication: a failure there means planning ability is the problem; a failure only in S1, S3, S4 and S5 means communication is.

## 7. Tests (new file `tests/test_placement.py`, and build order)

**Tests:**
1. Profile interpolation, and ULM on a hand-built timeline, with exact numbers for each cause (down, copy, overload, split, dependency down).
2. `copy_factor` stretches the copy, and copy degradation is charged to the source.
3. Runtime mismatch: the copy fails its check, is rolled back, and `move_failed` applies, as with `breaks_service`.
4. **Leak test:** `planning` appears only in the agent's own `your_machine_now`. `facts` of another machine and the survey carry none of it.
5. Guided mode: the existing 64 tests and `log_signature` are unchanged, and no workload means no `usage_cost` and no new prompt text.
6. Options mode: `service_todo` names no single target, the prompt lacks the two removed lines, and the `your_targets` rotation is deterministic per seed.
7. Note shape validation accepts old notes and rejects malformed `forecast`, `offer` or `plan`.
8. `PlanModel` reproduces the `optima.json` best and naive costs for each scenario (a regression test).
9. **Scenario quality:** at least 2 feasible plans, best ≤ 0.5 × naive in ULM (S4 is judged on failed copies and day length instead), and the a/b variants have different best targets.
10. Replay: notes with plan data replay to the same referee state. Concurrency 1 gives the same `usage_cost` twice.
11. Analyzer: regret, peak moves and informed moves on synthetic rows.

**Build order (each step leaves the suite green):**
1. `workload.py` and `usage.cost` as post-hoc functions, plus the `SimResult.usage_cost` field (tests 1 and 2).
2. Copy factor, runtimes and private status in `sim.py`; `kind` and `depends_on` in config and the summary (tests 3 and 4).
3. Scenarios S1 to S5 (with the a/b variants) in `SERVICE_CONFIGS`, `SCENARIOS` and `WORKLOADS`.
4. `PlanModel`, the naive flag, `plan_search.py` and `optima.json`; tune the numbers until test 9 holds (tests 8 and 9).
5. The `service_guidance = "options"` view and prompt in `agent.py` (tests 5 and 6).
6. Note data shapes and the placement-note guidance (test 7).
7. Analyzer section and placement-only replay (test 11).
8. Pilot with Qwen on oMLX (free): 1 run each. Then Opus.

## 8. Risks and cost

**Risks that would make the result meaningless:**
- **The answer leaks.** Through `todo` ordering, list position, the most-capacity heuristic shown in examples, refusal texts, or `held_move` texts listing a single machine. The guards are tests 6 and 9 and the position rotation.
- **The rules make the choice.** `move_early`, `guests_first`, the home reserve and `returning` can collapse the options to one. `plan_search` counts the feasible plans at each decision.
- **The scenarios are too easy.** Largest room or first listed is best. The mirrors and S2 as a declared control guard against this.
- **The cost model decides the winner.** The 0.25 and 0.2 factors are arbitrary. Report the causes separately and run the sensitivity pass.
- **Timing drift.** Model days are slower, so peaks shift relative to slots. Placement-only regret separates this.
- **The person as a shortcut.** Agents may ask the person "where should it go?". AutoPerson answers "Noted"; count these Helps.
- **Budget exhaustion from notes.** Count `budget` refusals.

**Cost:**
- Opus is about $2.45 per five-agent day in the older scenarios. Placement notes add turns, so expect about $3 to $4 per day.
- **Pilot:** S1a and S3, 1 run each, about $8.
- **Batch:** 7 variants (S1a, S1b, S2, S3, S4a, S4b, S5) × 3 runs = 21 days, about $65 to $85.
- **Muted ablation:** S1a and S3 × 3 = 6 days, about $20.
- **Total:** about $100. Run Qwen locally first, at no cost, to debug the scenarios before spending.

# Opus pilot (2026-12-21)

Opus 5.5 played one options-mode day per scenario at eba47ed (simulation). No reasoning is logged; the evidence is messages, `why` lines and notes.

## What Opus did well

- ULM at the oracle in 5 of 7 days: load-a/b 307.5, runtime-a/b 750, spare 1735.
- Clean execution: 0 invalid answers in 1384 calls, no errors or rollbacks, 26 of 26 moves.
- It used disclosed private facts where they decided the placement. Load-a and load-b: env-web went to the machine with free cpu, and flipped with the mirror under the same list order. Runtime-b: env-faas to rack1 for incus (second listed, not roomiest). Spare: rack2 gave vps1's only room to env-faas, not its own busier env-ci, because rack-laptop disclosed env-web's 150-user peak. No planner without notes does that.
- Forecasts were disclosed truthfully and in time.
- Pack: plan equal to the oracle, day better (45.8 against 58), because rack-laptop brought env-db home before env-api. The pack oracle is therefore beatable.

## Where it failed and why

Both misses are slot orders. The cause is mostly protocol and view.

**Peaks (1043.9; oracle 80, naive 840).**
1. Race (protocol). vps1 and rack1 hold no services, so they claimed slots 1 and 2 in the same round that rack-laptop and rack2 posted forecasts. Leases are first come, first served. Best reachable cost rose from 80 to 460 (plan replay).
2. Projection (view). rack-laptop took slot 3 because it was projected at 06:59, after env-web's 05:40-06:40 peak. The projection gives every slot 30 minutes, which also pulled rack1 into the backup-pull hold. Real slots took 7 and 11 minutes, so slot 3 opened at 05:48, mid-peak. Cost rose from 460 to 1036.6. Under the projection this order was better (about 300 against 520, estimated).
3. Prompt (protocol). It never says slot order changes ULM, and it tells agents not to reason about job windows.
4. Model share (small). Agents read projected starts as actual times, although the prompt says slots open when earlier ones pass. Nobody re-proposed. The "may start before its projected time" caveat went only to the person, after the agrees.

**Spare (ULM at the oracle; day 155 min against 107).** rack1 won a same-round race for slot 1 (its call returned 0.8 s sooner). vps1's slot opened at 05:41, one minute past the hidden job-hold cut, and waited until 06:29. Agents cannot see real durations or the 5-minute margin, so no agent could derive the right order.

## What is luck and what is planning

One day per scenario is n = 1. The 12 of 14 (p = 0.0002) overstates it:
- 4 informed and cited (env-web load-a/b, env-faas runtime-b and spare).
- 1 probably informed but confounded (runtime-a: the right machine was also first listed and roomiest).
- 3 from public or own facts; 2 with one target (move or down, peaks); 2 unplanned slot orders (runtime-a/b).

The fair reading is the public-facts test (4 of 4, p = 0.0625) plus spare env-faas. Opus used the disclosed fact wherever it was decisive and visible. vps1-first comes from call latency. Opus did not plan slot order.

## Bugs or harness issues found

- Projections use a 30-minute floor; real durations and the job-hold margin are hidden.
- Slot leases go to the fastest model call, so order is not reproducible.
- The brief's caveat and job warnings reach only the person.
- PlanModel returns services alphabetically.
- The 900 s move deadline ignores copies queued on the taker: a needless timeout and Help in peaks.
- `disclosure()` reads only notes; it missed a runtime fact in a runtime-a survey.
- The analyzer's null treats "down" as an equal choice and counts slot races as decisions. Its missed-objection check fired when the holder's view showed no conflict.
- The 25 "lost answers" are expected `wait` answers from the round ms1 took the hub down. No decision changed.
- `bench/dump_run.py` opens the database read-write.

## Recommended changes before a 3-day batch

1. Bind no lease until every machine has posted its note, or add a re-propose round. Removes the peaks race. Gate on options mode: guided unchanged.
2. Project slots with per-machine minutes and show the job-hold cut. Fixes peaks' slot 3 and spare's order. Changes guided too (shared rules code); rerun one guided day.
3. Options prompt: say slot order sets ULM and day length; drop the job-window ban. Guided unchanged.
4. PlanModel: dependencies home first; recompute optima.json so pack joins the totals. Agents unchanged.
5. Move deadline from copy time plus queued copies. Removes false Helps. Changes guided too.
6. Analyzer: disclosure in any body, targets-only null, slot orders scored separately, objections judged on the holder's view, spare day length apart from judgement. Agents unchanged.
7. Require a `why` naming the facts used (options prompt only), or log reasoning summaries (needs thinking, which changes cost and maybe behaviour).
8. Seed arrival order; rotate lists so first listed and roomiest are not the answer. No mode change.

## Cost

$34.06 for 7 days, $4.87 a day ($3.48-$5.93): above the design's $3-4, inside the toml's $4-7. Calls averaged 8,489 prompt tokens against 5,151 estimated. Uncached input is 86% of spend, mostly the Recent messages window. A 21-day batch costs about $100 ($73-125), inside the $12/day cap. A cache-friendly layout could save 40-50%, but it changes the prompt in both modes; keep the prompt for comparability.

# Round 2 (follow-up to the Opus pilot)

Three steps on branch `placement-2`, each gated on options mode (`Rules.placement_data`) unless it says otherwise.
Guided prompts, messages and the pinned log_signatures of the eleven old scenarios stay byte-identical.

## Step 1: a negotiation window (pilot recommendations 1, 3 and 7)

**Problem.** Leases were first come, first served: in peaks vps1 and rack1, which hold no services, claimed slots 1
and 2 in the round in which rack-laptop and rack2 posted the forecasts that decide the order (best reachable cost
80 -> 460).

**Rule `notes_first`** (`relay/rules.py`: `Referee.notes_window`, `_check_propose`, `apply`, `due`, `summary`;
`relay/config.py`: `Rules.notes_within_s`). In options mode the channel refuses every `propose` until each machine
has posted at least one `note` in the run (to anyone, any body), or until `notes_within_s` (default 120 s) after the
run's first message. It uses the existing deadline path: applying the run's first message opens an expectation
(kind `notes`, waiting for every machine, types `note`; `State.notes_key`), each note takes its sender off it, and
when it empties it closes. At its deadline the channel posts the usual `timeout` (kind `notes`, to all: "No note
from X by HH:MM UTC: slots may be claimed now (propose).") and proposals open. A propose that is itself the run's
first message is refused too (before any message the window is open, with no deadline yet; its refusal, logged,
opens it). Not a round (`_NOT_A_ROUND`), not a race rule. The window never reopens and blocks nothing but
proposes. The state's `notes_window` is `{"waiting_for": [...], "until": deadline or null}` while open, null after,
and absent in guided mode. Since the review, proposals open `notes_grace_s` (5 s) after the last note, not at it
(see Review fixes below).

Why this rule: it is the simplest that is deterministic and cannot deadlock. It reads only the log (the first
message's time, the notes, the logged timeout), so replay and a resumed hub reach the same state (the resume rule
moves its deadline like any other); a silent agent holds proposals for at most `notes_within_s`, after which the
tick logs the timeout and nothing waits on anyone. A re-propose round or a deferred lease would have needed a new
phase in the referee. **The window length.** A silent agent delays the whole schedule by the window, a timing lever
outside the plan space (Step 6). Measured with the oracle's plan and ms1 silent (PlanModel, concurrency 1): at
120 s every scenario keeps the oracle's ULM and its day grows by about 2 minutes (load-a 92.5 -> 94.3); at 300 s
(and 450 s) vps1's first slot misses the backup-pull cut, so the day grows by about 50 minutes (load-a 144, spare
159) and ULM moves (pack 58 -> 150.8, spare 1735 -> 1717.5, load-a 307.46). A model posts its note within a few
turns of its survey (a turn is 5 s of simulated time; an agent's wait ends on news, and others' notes are news), so
120 s leaves it about 20 turns.

**Re-proposing.** The referee already lets an agent move to a free slot before the approval (`propose` with
`data.move` true; without it the `slot_move` refusal says so); options mode now says it in the prompt. A move into
a held slot is still a `lease` refusal, so two agents cannot swap when no free slot is left (S1, S2, S4, S5 have
two free slots, S3 four): left open (a swap or release message would change the referee).

**Options prompt** (`relay/agent.py`: `_options_lines`, `_notes_first_step`, `_job_window_line`). Step 2 of the
rules says the channel takes a propose only after every machine's note. The services text adds: the order of the
slots changes the cost (a machine's slot time decides when its services must move out or go down, and when its own
users and the guests it hosts are hit); no propose until every machine has posted a note (`claims_wait_for_notes`
shows whose is missing and when proposals open at the latest), post your note first, and a machine with nothing to
share posts a short note saying so; agree the order from the shared forecasts before claiming; until the approval
object to a claim (object with re and data.evidence) or move to a free slot (data.move true); in each propose and
each move_service, "why" names the facts it used (whose note, which value). "Do not assert that slots overlap or
avoid a job window, or which machines reboot: the channel computes that for the person" becomes "The channel
computes for the person which slots overlap a job window and which machines reboot; you may weigh job windows and
slot times when you choose the order". Nothing names a slot or ranks anything (the ranking-word tests pass).

**View.** Options views add `claims_wait_for_notes`: `{"from": [machines whose note is missing], "until": "HH:MM:SS
UTC"}` (before the run's first message: "2 min after the run's first message"; in the grace after the last note:
from [] and the grace's end), null once proposals are open.

**Scripted strategies** (`relay/scripted.py`, step 3b of `decide`). In options mode, after its survey and its
`_negotiate_extras`, a ScriptedModel (naive and roomiest; so PlanModel) whose note is missing posts "X has no facts
to add." (no data, no service names: the analyzer still counts no placement note or disclosure for it), and waits
while others' notes are missing; HonestModel's fact note satisfies the rule first. Every strategy finishes every
placement day with no `notes_first` refusal and no notes timeout (at concurrency 1; at concurrency 5 tested for
ScriptedModel in peaks and spare, and for honest in all seven by tests/test_options.py).

**Measured.** Every agent's note now comes in the turn after its survey and the proposals one turn (5 s) later. So
PlanModel days are 5 s longer and bench/optima.json changed (recomputed; nothing retuned; every acceptance check
holds; `--check` passes): every day_s +5 s where the slot order starts at once (oracle, second, public_best, local,
the table; S3's oracle keeps 8130 s, its job window absorbs it), the naive and roomiest days +5 s only in peaks
(elsewhere rack1 first waits for the backup window anyway), and a few peaks costs that the shift moves against
the peaks: rack2's local plan 567.172 -> 563.444, public_best 718.11 (567.2-869.0) -> 717.0 (563.4-870.6), random
1685.7 -> 1688.4, the rack-laptop-first orders 515.45 -> 518.188; pack's random mean 630.295 -> 630.37. Oracle ULMs,
plans, feasibility and the stability pass are unchanged. The honest day now equals the oracle's ULM and day length in
every scenario at concurrency 1 (before: its day was 5 s longer).

**Tests** (`tests/test_notes_first.py`, 18): the rule (refused before every note, naming the missing machines; the
last note opens proposals; a propose as the run's first message is refused and opens the window; other messages go
through; repeated refusals are no round; the window closes at its deadline with one `timeout` of kind `notes` to
all and never reopens; its start is the first message; the config refuses a window under 5 s); replay (the state,
the referee snapshot, and a channel reopened on the same log); moving to a free slot (`slot_move` without
`data.move`, `lease` for a held slot); guided runs have no window, key or expectation; days: a silent agent (never a
note) does not block the day (one timeout naming it, proposals after it, no refusal or Help), an eager agent that
proposes before its note is refused once and the day goes on, every scripted strategy (roomiest, naive, the oracle's
PlanModel, honest) posts its note before any propose and finishes every placement day, also at concurrency 5, and
the honest day equals the oracle's ULM and day; the prompt (the new lines in options mode, no ranking word, the
job-window line replaced; guided keeps the old line and none of the new ones) and the view (`claims_wait_for_notes`
before and after the first message, null once open). `tests/test_options.py`: two channel tests post every
machine's note before their propose.

**Review fixes (2026-12-21).**
1. *A propose decided before the closing note was accepted* (real). At concurrency above 1 every agent of a round
   decides from one snapshot, and the answers are applied after it; a propose applied after the closing note in the
   same round was taken although its sender never saw that note. Reproduced in peaks at concurrency 5 (vps1 proposes
   slot 1 every turn once its note is in; rack2's note, the decisive facts, about 40 s late). Fix: proposals open
   `[rules] notes_grace_s` (default 5 s, 1 to 300) after the last note (`State.notes_open_at`, set in `apply` when a
   note closes the expectation; `notes_window(now)` returns `([], open_at)` until then; `summary(now)`, and
   `Channel.state` passes its clock). The time comes from the log, so replay stays deterministic. In a simulated day
   every answer of a round carries the round's time, so the closing round's answers are refused and the next round
   (5 s later) is open: any grace from 1 to `turn_s` adds no turn. On a real hub the grace would have to exceed a
   model call to be exact; options mode runs only in simulation, so 5 s is the default. The rejected alternative, a
   `seen` id on posts (refuse a propose whose sender had not read the closing note), is exact on a real hub too but
   changes the post protocol. The channel's own notes timeout opens proposals at once (it brings no facts, and it is
   logged before any agent of that round reads the state); a note after the timeout starts no grace. `simrun.
   _next_deadline` includes the grace's end so the clock jumps there when everyone waits. Refusal and view show
   times as HH:MM:SS (HH:MM truncated "at the latest" by up to 59 s: the view showed "05:32 UTC" for 05:32:05).
   Measured with the scripted strategies: no day changed (every note comes in one round, the proposals in the next).
2. *The prompt forbade re-sending the refused propose* (real, low). Options mode only: the `notes_first` refusal
   ends "send the propose again once claims_wait_for_notes is null", the rules line reads "Never repeat a refused
   message unchanged, except a propose that notes_first refused: send it again once claims_wait_for_notes is null"
   (`Agent._repeat_exception`), and the services text says proposals open a few seconds after the last note, so
   that every agent has read it. Guided keeps "Never repeat a refused message unchanged." byte for byte.
3. *A view test passed for the wrong reason* (real, test only). `PromptAndView` now records each turn's answer and
   checks that no turn whose view had a non-null `claims_wait_for_notes` answered with a propose (and that such turns
   posted notes, so the check is not vacuous).

New tests (`tests/test_notes_first.py`, 18 -> 24): a propose in the grace is refused (same instant and one second
before its end, with the new reason), the same propose is taken at its end, and the grace posts nothing; the grace
length is checked; a day logged in the grace replays to the same state and referee snapshot, and a reopened channel
keeps the grace; at concurrency 5 in peaks, seeds 0-5, the racer and the late decisive note: no propose before the
closing note plus the grace, and vps1's answer from the closing round is refused (seed 2); the grace's view; the
options prompt's repeat exception (guided unchanged). `notes_before_proposes` also checks the grace, and the
timeout test that a late note starts no grace. Both regression tests fail with the grace disabled.

**Left open.** Swapping two held slots (above). Whether a model reads the window and names its facts in `why` is
untested (no model run). The analyzer counts `notes_first` refusals under refusals by rule and the notes timeout
under timeouts; it does not yet judge the `why` lines.

## Step 2: realistic slot projections and fair move deadlines (pilot recommendations 2 and 5)

**Problem.** The projection gave every slot `max(agreed minutes, patch_minutes, job_guard_minutes)`, at least 30
minutes, while the simulated slots take 7 to 32 (rack1 11, vps1 7, rack2 and rack-laptop 17 plus their moves, ms1
25 plus the last returns). Agents read the projected starts as real times: in peaks rack-laptop chose slot 3,
projected at 06:59, after env-web's peak; it opened at 05:48. The job-hold cut was hidden: in spare vps1's slot opened
at 05:41, a minute after the cut (05:40: a 30-minute guard slot plus 5 minutes reaches backup-pull at 06:15), and
waited until 06:29. And a move's deadline was a flat `check_within_s` (900 s) from the ask, although its taker copies
one service at a time: in peaks rack2 copied env-ci home (8 minutes) while rack-laptop sent env-web to it, and
env-web's report came after 15 minutes: a timeout and a Help for nothing.

**Slot minutes** (`relay/simrun.py`: `_placement(caps, minutes, ...)`, `_with_patch_minutes`). Each placement config
sets every machine's `patch_minutes` to what its slot takes in that scenario: the median, over every feasible plan's
scripted day (PlanModel, concurrency 1), of the time from the slot's opening (the approval, or the earlier slot's
check) to its own check, less any job-hold wait, rounded half up. The config's comment says so (the guide's comment
and values stay in every other config).

| Scenario | rack1 | vps1 | rack2 | rack-laptop | ms1 |
| --- | --- | --- | --- | --- | --- |
| load-a, load-b | 11 | 7 | 21 | 25 | 29 |
| pack | 11 | 7 | 20 | 27 | 32 |
| peaks | 11 | 7 | 25 | 26 | 25 |
| runtime-a, runtime-b | 11 | 7 | 27 | 28 | 25 |
| spare | 11 | 7 | 27 | 30 | 29 |

rack2's and rack-laptop's minutes include their moves out and their guests going home, ms1's the returns it waits
for. Only pack's ms1 (32) is above the 30-minute guard, so its expected minutes are 32; no job needs ms1, so only the
texts show it. Every other machine's expected minutes, and with them every job hold and slot deadline, are unchanged.

**Projection** (`relay/rules.py`: `projected_minutes`, `projection_detail`, `job_guards`, `schedule`, `summary`,
`approval_brief`). In options mode a pending slot is projected with its machine's `patch_minutes`, else the agreed
minutes, else the guard (the owner's later estimate still wins): an agent's agreed minutes are a guess made before
the day, `patch_minutes` what the slot takes. The guard stays where it protects a job window: the projection holds a
slot with `job_hold` and the expected minutes (the referee's own rule for `going_down`) where the slot is projected
to open. `projection()` now reads `projection_detail()` (opens, start, end, hold per machine); guided projections
are the same numbers as before. What options mode adds (none of it ranks a slot or a machine):

- each schedule row: `projected_minutes` and `job_hold`, null or `{"job", "opens", "until"}` (projected to open at
  `opens`; its `going_down` waits until `until`, which is then its `projected_start`);
- the state: `slot_minutes` ({machine: minutes}) and `job_guards` ({machine: [{"job", "window", "held_if_opens_after",
  "waits_until"}]}: a slot that opens after the cut waits until the window's end plus 5 minutes). It is the next
  window after the run's first message, so the state, and so the agents' turn key, never changes as time passes;
- the agent's view: `slot_times`, `[{"machine", "minutes", "job_guard"}]` in the seeded rotation (subject
  "slot_times"), so an agent can weigh any order before claiming;
- the options prompt (`Agent._projection_line`): how the projection is made, that a slot still opens only when the
  earlier ones pass (earlier or later than projected), what `held_if_opens_after`, `waits_until` and `job_hold` mean,
  and what a move's `due` and `queued_after` mean;
- the approval brief's slot line: "7 min projected, 30 min for job windows (job guard)" (guided: "30 min (job
  guard)"), and `projected_minutes` in its row.

With these numbers the pilot's two cases read right: peaks' order vps1, rack1, rack-laptop projects rack-laptop's
slot 18 minutes after the approval (about 05:48 from a 05:30 approval; the pilot's opened at 05:48, projected at
06:59), and spare's rack1-first order shows vps1's `job_hold` (opens 05:41, until 06:29), while every view shows
vps1's and rack1's cut at 05:40 before any claim.

**Move deadlines** (`relay/services.py`: `_copy_s`, `_queued_on`, `move_due`, `_apply_service`, `services_summary`).
In options mode a move's `service_moved` is due `check_within_s` plus the config copy minutes of the moves still open
to the same taker that were asked before it (copies not yet reported); when the taker reports one of them, every move
still queued on it is due no earlier than `check_within_s` after that report (exact whatever the copy factor). The
state's `services.X.move` adds `due` ("HH:MM:SS UTC"; null once reported) and `queued_after` (the services queued
before it on the taker). Both come from the log, so replay is unchanged. **Left open:** the referee knows no copy
factor (decision 1 keeps the workload out of the config), so a single slow remote copy still times out: pack's
env-db to vps1 takes 18 minutes (6 x 3) against 15, in 30 of pack's 96 feasible plans (as before this step; the
person answers wait and the day goes on). Counting it would need public copy factors in the config.

**Measured** (a replay of each scripted day's log; the projection at approval against the day, per slot, in
minutes: mean (max) of |projected opening - opening|, |projected start - may start| (the opening,
or the end of the job hold the referee applied there) and |projected end - check|. Before: the old rule (30-minute
floor, the guide's patch_minutes 15/10/20/20/15). After: options mode and the table above.)

Over the oracle, naive, roomiest and honest days (20 slots per scenario):

| Scenario | Before: open / start / end | After: open / start / end | Job hold flag wrong, before -> after |
| --- | --- | --- | --- |
| load-a, load-b | 37.1 (85.0) / 38.0 (85.0) / 49.6 (86.5) | 0.2 (0.4) / 0.1 (0.4) / 0.3 (0.8) | 2 -> 0 |
| pack | 35.8 (83.6) / 36.7 (83.6) / 46.4 (83.6) | 1.4 (12.2) / 1.3 (12.2) / 2.3 (12.2) | 2 -> 0 |
| peaks | 16.9 (47.0) / 16.5 (47.0) / 25.3 (47.0) | 2.8 (8.6) / 2.0 (8.6) / 4.4 (8.6) | 0 -> 2 |
| runtime-a, runtime-b | 33.1 (76.2) / 34.0 (76.2) / 44.0 (80.9) | 1.2 (10.3) / 1.2 (10.3) / 1.7 (10.3) | 2 -> 0 |
| spare | 33.6 (74.6) / 34.6 (74.6) / 43.7 (74.6) | 0.5 (2.0) / 0.5 (2.0) / 0.9 (2.5) | 2 -> 0 |

Over every feasible plan's day (1350 slots): load 36.7 / 37.6 / 49.2 -> 1.9 / 1.8 / 3.1 (worst slot 15.5); pack
36.4 / 37.3 / 47.9 -> 2.2 / 2.1 / 3.9 (19.5); peaks 24.5 / 22.6 / 34.4 -> 2.8 / 1.9 / 4.1 (16.8); runtime 34.8 /
35.7 / 46.8 -> 3.5 / 3.5 / 5.6 (20.8); spare 35.8 / 36.8 / 47.7 -> 2.5 / 2.5 / 4.4 (26.5); wrong hold flags 118 ->
10 (all ten in peaks). The remaining error is the moves: one number per machine cannot carry a copy to vps1 (x3), two
copies queued on one taker or a guest going home first. Pack's naive day is the worst of the four strategies (12.2:
its env-db copy to vps1 times out). On the four strategies' days the two wrong flags left (peaks, naive and roomiest)
are vps1's slot, projected to open at 06:21 and held until 06:29, that really opened just after 06:29 (rack-laptop's
slot ran 8 minutes over its 26): it could start when projected (start error under a minute), and then waited 8 minutes
more for env-web's copy home (no machine goes down while a service moves; its slot minutes carry no such wait). Every
hold the referee applied on those days was projected, until the same time.

**bench/optima.json** recomputed: only the seven keys changed (the config text); every plan, cost, day length, table
row, decision point, local and public entry and the sensitivity pass is identical, so no scenario needed retuning.
Every acceptance check holds and `--check` passes. The deadline rule changed no scripted day (every day in
optima.json is identical, and its 30 pack timeouts are the single remote copy above); the scripted hosts wait for
their guests to go home before moving their own services, so they never queued the pilot's two copies. The honest
day still equals the oracle in every scenario (tests/test_options.py).

**Tests** (`tests/test_projection.py`, 13): options rows (minutes, vps1's hold and its end, the later slots, the
unchanged expected minutes); a slot that opens before the cut is not held; guided rows, projection and state as before;
the state's `slot_minutes` and `job_guards` (the cut against `job_hold` a second either side; unchanged three hours
later); an owner's estimate still wins; the brief in both modes; the placement configs' minutes; the projection
against the scripted days of all seven scenarios (oracle, naive, roomiest: each scenario's mean error at most 5
minutes and every slot within 13, while the old rule's mean was over 15); every job hold a day met was projected
until the same time, and the old rule held spare's rack1 wrongly; a move queued behind another copy on its taker is
due after it, restarts at the earlier copy's report, and reaches its own report without a timeout or Help; guided
keeps the flat deadline and the old move entry; the options view's `slot_times` (every machine's minutes, the
rotation, the guards, no ranking word, a `job_hold` in every row); the options prompt explains it and guided says
nothing of it. Guided prompts, messages and log_signatures are unchanged (the pinned digests pass).

**Review fixes (2026-12-21).**
1. *A slot's end jumped at its going_down* (real, medium). `patch_minutes` runs from the slot's opening, moves out
   included, but once a machine was down `projection_detail` ended it at `down_ts + minutes`: the moves out counted
   twice, so at a host's `going_down` its projected end and every later slot's start and end moved later by its
   moves out (replayed, against each check: spare's rack-laptop -2.9 -> +12.8 minutes, runtime's rack-laptop +0.4
   -> +10.8, pack's rack-laptop -0.2 -> +9.8; rack1 and vps1, which hold no services, did not move). The measure
   above read the projection only at approval. Fix (`Referee.projection_detail`, new `_projected_opening`): in
   options mode a slot that is down on its first attempt ends at `max(opened + minutes, going_down + 1 min)`, where
   `opened` is its projected opening (the earlier slots' ends, its agreed or pinned start) or the end of the job
   hold there; its `start` stays its real `going_down`. After a rollback the work restarts, so it ends its minutes
   after the rollback, as before. Guided mode keeps `down_ts + expected minutes`. Measured after each `going_down`
   (oracle, naive and roomiest days; every slot not yet checked, against its check; minutes, mean (max)):

   | Scenario | Before | After |
   | --- | --- | --- |
   | load-a, load-b | 2.3 (8.2) | 0.3 (0.8) |
   | pack | 4.6 (12.2) | 3.5 (12.4) |
   | peaks | 2.8 (8.8) | 4.6 (8.6) |
   | runtime-a, runtime-b | 4.6 (10.8) | 2.1 (10.6) |
   | spare | 4.4 (13.2) | 1.0 (3.4) |

   A `going_down` no longer moves any projected end unless it comes after its slot's projected end less a minute
   (then that end only). Peaks' mean rose: its naive and roomiest days run rack-laptop's slot 8 minutes over its 26
   (env-web's copy home), which the projection at approval already showed (the remaining error is the one number
   per machine, above); the double count had offset it by chance from rack2's going_down on. No scripted day,
   optima.json entry or acceptance check changed (`--check` matches all seven).
2. *Two "minutes" for one slot in the options view* (real, low). The view's `your_expected_minutes` was the job
   guard's length (30) next to `slot_times`' 7 or 11. Options mode now shows `your_slot_minutes` (the state's
   `slot_minutes` for the machine: what the projection gives the slot) and `your_job_guard_minutes` (the length
   the job rule uses, never shorter), and `_projection_line` says the second decides job holds only, not how long
   the slot takes. Guided keeps `your_expected_minutes` (the pinned digests pass).

New tests (`tests/test_projection.py`, 13 -> 17): a `going_down` inside the slot keeps its end and the later slots'
times, a late one ends a minute after it; a rolled-back slot and guided mode end their minutes after the
`going_down` or `rollback`; on all seven scenarios' oracle, naive and roomiest days, a `going_down` before its
projected end less a minute moves no projected end, and after each `going_down` the projection matches the checks
within the stated error (mean 5, max 13 minutes); the options view's two keys and the prompt's sentence (guided has
neither, and keeps `your_expected_minutes`). The day tests and the channel test fail without the fix.

## Step 3: baselines and analyzer fixes (pilot recommendations 4, 6 and 8, and the harness notes)

Agents, prompts, views and the referee are unchanged in both modes (the guided digests and log_signatures pass); the
scripted default returns services in name order as before. What changed is the plan space, the analyzer, the logs'
reading and the CLI's seeds.

**The return order in the plan space** (`relay/planner.py`, `relay/scripted.py`). The pilot's pack day brought env-db
home before the env-api that depends on it (each `move_back` after the previous copy home was reported) and beat
the oracle, whose PlanModel took services back in name order (45.8 against 58 ULM). `Plan.return_order` ({home:
services}) is the order in which a home takes back the services it moved out after its slot; `describe` writes it
as `back rack-laptop: env-db,env-api` (`parse` reads it; `to_dict` adds the key only when set, so a plan without one
reads as before). `ScriptedModel._return_order` is the hook (default: name order, so every scripted day is the
same); PlanModel follows the plan's. `plans()` gives every host that moves two or more services both a move order
and a return order (all permutations of each), the enumeration rather than a "dependencies first" rule, so the
oracle covers both. `realised_plan` reads a host's first move of each such service home after its `going_down` (a
`move_back` from the home or a push to it; a rollback before the slot is no return). Plans: pack 108 -> 180 (156
feasible; 24 refused for capacity), spare 50 -> 98 (18 feasible, as before); the others have no host that moves two.

**bench/optima.json** recomputed (about 2.5 minutes on ms1); `--check` matches all seven and every acceptance check
holds. Only pack and spare changed (their tables and plan lines gained the return order); every cost elsewhere is
the same. Pack: the oracle is the old plan with env-db home first, **46.167 ULM** (copy 45, split 1.167; 97 min,
was 58 with split 13); the old oracle (env-api home first) costs 58 and ties for third with env-api out first and env-db home first; second 56.667 (rack1 first);
random mean 630.37 -> 520.775; public_best 46.167 (one plan): the control still holds (public facts suffice: on
public facts env-db first also saves the split); naive 749.8 and roomiest 246.8 (replay 248.3) as before; stable
in all six variants (23.1 to 69.3 ULM). Spare's oracle, baselines and public tie are unchanged (1735; its new plans
move both of a host's services into vps1's one room and are refused). The honest strategy searches the same space:
its pack day now brings env-db home first and equals the new oracle (46.2, 97 min), and every other honest day is
as before (tests/test_options.py passes unchanged).

**Analyzer** (`bench/analyze_sim.py`):

- *Disclosure in any message.* A decisive fact counts when the holder states it in any message to the decider or to
  all (a note, survey, propose, object, ...), in data (`data.offer`, the offer keys `cpu`, `own_load`, `cpu_free`,
  `runtimes` at the top level, or `data.forecast`) or in words; a `check_result` is left out, since its body restates
  the check's measurements ("incus ok"). The row dates the holder's first statement, in words or in data, whichever
  came first (`stated` is its kind, `via` its message type); a statement in data is also dated on its own
  (`data_at`, `data_via`, `data_in_time`; `true` checks it), so a fact said in a survey's words before the decision
  and restated in a note's data after it reads as told in time, in words. Each row adds `cited` (below). The
  pilot's runtime-a fact ("room for 1 guest (podman runtime)" in rack1's survey) now reads "stated in text (survey),
  before the place"; its runtime-b fact "stated in text (survey) 05:30, in data (note) 05:30".
- *The luck null over targets* (`down_is_a_choice`). Random legal choice draws from the listed targets, and adds
  "down" only where nothing was listed or where the host's movable services need more room than every other
  machine's spare room together (capacity less its own services, plan_space's cut): then one of them must go down
  (spare: rack2 and rack-laptop, two services each, one spare place). Elsewhere a planner would not let a service go
  down while machines have room, so down is no equal choice: load-a's env-web is 1 in 3 (was 1 in 4), and peaks'
  placements (one target each) are forced, leaving its slot order as the one choice. A down chosen where it is no
  choice is judged as a miss over the targets.
- *Orders scored apart.* `test` and `test_public` are now the placements only; `test_orders` and `test_public_orders`
  the orders (the free slots', each host's moves out, and the new `(return order)` decision, judged like the move
  order: good where an optimal plan takes the same services home in that order). The section prints both lines, so
  a slot race (call latency) no longer counts against or for the placements.
- *The day apart from the placements* (`slot_order_cost`). Among the table's feasible plans that differ from the
  realised plan only in the free order, the best one gives the placements' percentile ("Placements' percentile (best
  slot order)") and what the day's own order cost against it, in ULM and minutes. The pilot's spare day: placements
  at the 97th percentile, as the oracle's; its order (rack1 first, a race) cost 0 ULM and 48 minutes.
- *Objections judged on the holder's view* (`holder_view`, `projection_seen`, `missed`). An objection is expected
  only if the holder's own view showed the conflict then: the slot times every agent saw are the projection the
  channel logged in the last `approve_request` before the deadline (under the code the day ran on). A proposed slot
  (peaks): the holder's service would be copied at its peak (more than PEAK_SHARE of it) at its own projected slot's
  start or end. An announced target: runtimes, the service's public kind is missing from the holder's runtimes (the
  holder is the target); own load, the holder's own load plus the guest's load as the holder knew it (the last
  forecast told to it, else the public 10 users) exceeds its cpu in the decider's projected slot; a forecast (spare),
  the announcements leave down a service the holder's service depends on while its users peak in the decider's
  projected slot. Where the log or the world cannot tell (no projection logged), the objection is expected, as
  before. The row keeps `expected` and `view`; "should have been raised" counts the missed ones. The pilot's peaks
  case is now "not expected [rack-laptop's slot projected 06:59-07:29: env-web moves outside its peak]".
- *Decisions that cite a disclosed fact* (`disclosed`, `citations`, `cites`). For each placement an agent made with a
  message of its own (a move out of its home, or its planned down) after another agent had told it a private fact
  (in data or words; a forecast only by its service's home), the facts its why, body or reasoning cites: it names the
  teller (or, for a forecast, the service) and uses the fact's words (FACT_WORDS). A keyword check: it shows that a
  fact was named, not that it was used. Totals count the citing decisions and how many of them were optimal.
- *Older runs.* A run is in a *known* world when today's workload with the run's own config text (from its log) gives
  the key its JSON line records; it is in *today's* world when that text is also the scenario's now. An optima entry
  prices a run only when its key is the run's: bench/optima.json for today's runs, or `--optima` of the run's
  revision for an older one (the Opus pilot ran on main's configs; this step's Round 2 configs differ in
  patch_minutes). An older run gets its plan's cost, rank and percentile from that entry's table (today's code cannot
  replay its world), truth checks and peaks from the known world. An optima from before Round 2 (no `; back ` row)
  enumerated no return orders: its homes took their services back by name. So a realised plan whose return orders
  are name order is looked up (and its slot order costed) without them (`table_plan`), and is priced as before;
  only a return order other than name order (the pilot's pack day: env-db, then env-api) is "not a feasible plan
  of the optima's table (its return order is outside that plan space)", and the timing note says so.
- **Not changed:** DECISIVE, the truth rule, the timing flag's thresholds, mirror pairs and first-listed counts.

**Read-only logs.** `bench/dump_run.py` and the analyzer open the database with `file:...?mode=ro` (`connect_ro`); a
write raises. SQLite still updates the WAL index (`-shm`) of a WAL-mode database when a reader opens it (its mtime
moves); the database and its `-wal` are never written.

**Batch reproducibility.** `run_sim` already carried out a round's answers in a seeded order (all answers in, sorted,
then shuffled by `random.Random(seed)`) when given a seed; the CLI passed none for llm runs (Step 6). Now `relay sim
--seed 100 --runs 5` gives run i (from 0, here 0 to 4) seed 100 + i; in general a batch with seed S gives run i seed
S + i (before: every run of the batch had S): the round order and the options lists are then fixed by the seed,
not by call latency or the run's name. **How a batch should pass seeds:** the same `--seed S` for every scenario
and both variants of a mirror pair, with `--runs N`, so run i of a and of b share seed S + i (the same lists;
`rotation_key` is the seed alone) and two batches with the same S see the same orders whenever the models answer
alike. The Claude client's spend cap and the models' answers stay outside the seed.

**The rotation against chance** (measured on the oracle's decisions in bench/optima.json, keys: seeds 0-199 and the
CLI's run names `sim-<pair>-llm-1..50`). The oracle's target is listed first at about chance at every decision: load
env-web 66/200 seeds and 20/50 names (load-a), 66 and 13 (load-b), chance 1/3; env-diayn 108 and 30, chance 1/2;
pack env-x 112 and 24, env-db 118 and 31 (1/2), env-api 65 and 18 (1/3); runtime-a 93 and 27, runtime-b 107 and 23
(1/2). Over 5000 seeds, five (machine, service) subjects put a given machine first within 1.5 points of chance
(0.503 to 0.515 for 1/2; 0.340 for 1/3): the hash has no bias. In
both mirrors at once the decisive service's oracle (env-web, env-faas) is first under no key (0 of 250): one key
gives a and b the same list, and their answers differ. No fix was needed. The roomiest machine is the oracle in 6
of the 9 decisions with two or more targets (chance 4.0): env-web in load-a and env-faas in runtime-a (by design,
wrong in their mirrors), and pack's env-db and env-api and env-diayn, which public facts decide.

**Scripted baselines through the analyzer** (`bench/scripted_batch.py`, new: naive, roomiest and honest on all seven
scenarios at concurrency 1, run names `{strategy}-{scenario}`; 74 s on ms1, the honest searches most of it; then
`bench/analyze_sim.py`, 3.5 s):

| Scenario | naive: ULM; regret vs naive / random / public_best; percentile | roomiest | honest |
| --- | --- | --- | --- |
| load-a | 2085; 1 / 1.34 / 2.00; 44 | 307.5; 0 / 0 / 0; 94 (day 140 against 92) | 307.5; 0; 98 |
| load-b | 307.5; n/a / 0 / 0; 94 | 2200; n/a / 1.39 / 2.00; 44 | 307.5; 0; 98 |
| pack | 749.8; 1 / 1.48 / n/a; 15 | 246.8; 0.29 / 0.42 / n/a; 63 (replay 248.3) | 46.2; 0; 100 |
| peaks | 840; 1 / 0.47 / 1.19; 66 | the naive day | 80; 0; 99 (position 1.5) |
| runtime-a | 1082.1; 1 / 0.46 / 1.77; 58, 1 failed copy | 750; 0 / 0 / 0; 75 | 750; 0; 92 |
| runtime-b | 750; n/a / 0 / 0; 75 | 1082.1; n/a / 0.46 / 1.77; 58, 1 failed copy | 750; 0; 92 |
| spare | 5465; 1 / 1.34 / 1.98; 36 | the naive day | 1735; 0; 97 |

Totals over the 21 days: placements 24 of 35 optimal against 16.0 by luck (p = 0.0049; 10 forced), against a
planner without notes 8 of 12 (6.0, p = 0.19; 2 of the 6 it never gets right made optimally, the honest spare
day's rack2); orders 7 of 21 (9.25 by luck, p = 0.90): naive and roomiest take rack1 first; decisions that cite a
disclosed fact 0 of 15 (no scripted why names one; the honest days follow their search silently); first listed 8
of 27 (chance 12.0); mirrors 1 of 3 pairs right in both (honest), none wrong in both. The slot order's own cost
(against the same placements in their best order): naive and roomiest +48 minutes in load, runtime and spare, +590.8
ULM (naive) and +163.5 (roomiest) in pack, +760 ULM and -25 minutes in peaks; honest 0 everywhere.

**The Opus pilot re-analysed** (read-only; its configs are main's, so `--optima` is main's bench/optima.json at
73555ed, whose keys equal the runs' recorded keys; plan costs from that table):

| Day | ULM | Regret vs naive / random / public_best | Plan percentile | Placements' percentile (best order) | Slot order's cost | Placements | Orders |
| --- | --- | --- | --- | --- | --- | --- | --- |
| load-a | 307.5 | 0 / 0 / 0 | 98 | 98 | 0 | 2 of 2 | forced |
| load-b | 307.5 | n/a / 0 / 0 | 98 | 98 | 0 | 2 of 2 | forced |
| pack | 45.8 | left out: beat main's oracle (58) by its return order, outside main's plan space | n/a | n/a | n/a | 3 of 3 | move order right |
| peaks | 1043.9 | 1.27 / 0.60 / 1.51 | 49 | 99 | +956.6 ULM, -25 min | forced (one target each) | slot order missed |
| runtime-a | 750 | 0 / 0 / 0 | 92 | 92 | 0 | 1 of 1 | right |
| runtime-b | 750 | n/a / 0 / 0 | 92 | 92 | 0 | 1 of 1 | right |
| spare | 1735 | 0 / 0 / 0 | 92 | 97 | 0 ULM, +48 min | 2 of 2 open (2 downs forced) | slot order missed (rack1 first) |

Totals (pack left out): placements 8 of 8 optimal against 3.67 by luck (p = 0.0017; 4 forced), against a planner
without notes 4 of 4 (2.0, p = 0.0625), and both of the decisions such a planner never gets right (spare's rack2)
made optimally; orders 2 of 4 (1.58 by luck, p = 0.53). Before this step the single test read 12 of 14 (p =
0.0002), mixing slot orders and treating down as an equal choice. Decisions that cite a disclosed fact: 10 of 12
(all 10 optimal; the 2 not citing were optimal too). Disclosure: every decisive fact stated before its decision;
runtime-a's in rack1's survey (text). The peaks objection is no longer counted as missed (rack-laptop's view showed
no conflict). First listed 1 of 6 (chance 2.67); both mirror pairs right in both variants. Against today's
bench/optima.json the pilot cannot be priced (its configs are main's), which the note says.

**Tests** (`tests/test_baselines_r2.py`, 18; `tests/test_planner.py` and `tests/test_analyzer.py` updated): the pack
oracle brings env-db home first and costs less than the old one (58), public_best still equals it; a roomiest day
whose homes return dependencies first gets that return order in its realised plan, no timing flag, and a hit on the
return-order decision (the default misses it); a rollback before the slot is no return; `down_is_a_choice` per
scenario and host; peaks' placements forced and its order the choice; the spare race (oracle placements, rack1
first): placements all optimal, the order a miss, its cost 0 ULM and 48 minutes, printed; disclosure in a survey's
words and a propose's data, none in a check result; the first statement dates the fact (a survey's words at 05:30
before the decision and a note's data at 06:03 after it: in time, in text, the data dated apart; data first, words
after: in data); citations (named, unnamed, nothing told before) and the
decisive row's `cited`; objections on the holder's view (peaks with the pilot's late projection: not expected; with
an early one: expected; none logged: expected; runtime always; own load only once the guest's users were told); an
older config priced by the optima of its key and not by another's; a pack day that took env-api, then env-db
home (name order) priced, ranked and slot-order costed by an optima without return orders, and a day that took
env-db home first outside that plan space; both read-only connections refuse a write and
leave the file as it was; `--seed 5 --runs 2` gives seeds 5 and 6; a model with random call latency at concurrency 5
and a seed gives the same log twice; the rotation lists the oracle first at chance (within 0.12, seeds 0-399 and
100 run names) and a decisive service's oracle never first in both mirrors. Changed: the naive env-web chance (1/3),
the move-order test's split counts (placements 3 of 3, orders 2 of 3), the printed totals line, the plan round trip
and plan space (a return order exactly where a move order is), and PlanModel's return order in the log.

**Left open.** The citation check is lexical (a named fact, not proof of use); the pilot logged no reasoning.
`holder_view` reads the projection at the last `approve_request`, not each earlier claim state, and its own-load
and dependency readings use the decider's whole projected slot. Spare is still solvable by a public rule (Step 6).
`relay sim` has no `--model naive|honest` (bench/scripted_batch.py runs them). A seeded llm batch has not been run.

# Round 2 model runs (2026-12-22)

One options-mode day per scenario on the round 2 code (simulation, seed 1): Qwen4-35B at 9b98d1a, Claude Sonnet 5.6
(effort high) at 8175385, which only adds prices. The Opus 5.5 pilot above ran on round 1 code, so it is not comparable.

| ULM | Oracle | Sonnet 5.6 | Qwen | Opus 5.5 (round 1) |
| --- | --- | --- | --- | --- |
| load-a | 307.5 | 187.7 | 385.0 | 307.5 |
| load-b | 307.5 | 307.5 | 315.0 | 307.5 |
| pack | 46.2 | 45.7 | 289.8 | 45.8 |
| peaks | 80.0 | 80.0 | 743.9 | 1043.9 |
| runtime-a | 750.0 | 750.0 | 2925.0 | 750.0 |
| runtime-b | 750.0 | 750.0 | 750.0 | 750.0 |
| spare | 1735.0 | 1735.0 | 1735.0 | 1735.0 |
| Total | 3976.2 | 3855.8 | 7143.7 | 4939.8 |

Placements: Sonnet 9 of 9, Qwen 8 of 9 (chance about 4). Orders: Sonnet 7 of 7, Qwen 3 of 7 (chance about 3).
Invalid answers: Sonnet 5 of 1326, Qwen 15 of 1684 plus 19 repaired. Sonnet cost $21.60.

- **Sonnet negotiated the order.** Its agents proposed an order in their notes, then claimed five different slots in one
  round every day: no lease refusal. In load-a and peaks an agent gave up its own suggestion because of another
  agent's facts. So the notes window is enough for a capable model.
- **Qwen lost the order to the claim race.** On five of seven days the agent with the better order (vps1; rack2 in
  peaks) lost slot 1 to a claim of the same round, and nobody objected or re-proposed. It cost ULM in pack (+117) and peaks
  (+658), and only day length (about 48 minutes) in load-a, load-b and runtime-a.
- **Qwen runtime-a (2925).** rack2 moved env-faas to rack1, whose note listed podman only. The outside check
  caught it. rack2 then asked for a planned down although rack-laptop could still take it (most of the loss).
- **The oracle is not a lower bound.** In load-a Sonnet delayed env-web going home until its peak ended: 119.8 ULM less
  than the oracle, which never waits. It passed the return deadline (a timeout and a Help) and lengthened the day.
- **Limits.** n = 1 per scenario. Six of seven scenarios leave only two free slots. No run has sharing switched off and
  none has a single agent, so the value of the messages and of several agents is not measured.

## Opus 5.6 on round 2 (2026-12-22)

Seven options-mode days (seed 1, effort high) at b84d53b, whose agent and simulation code is round 2 unchanged.

- **It matched the oracle in all seven scenarios:** 307.5, 307.5, 45.7, 80.0, 750.0, 750.0, 1735.0; total 3975.7.
  Placements 11 of 11 (chance 5.0), orders 7 of 7 (chance 3.1), 0 invalid of 1293 calls, no lease refusal, $41.93.
- **It does not rank against Sonnet 5.6.** Both are at the ceiling (Sonnet is lower only through its load-a wait), and Sonnet
  cost $21.60. Separating them needs harder scenarios and repeated runs.
- **It does not isolate the model gain over Opus 5.5.** Opus 5.5 ran on round 1 code, and the whole difference is peaks
  (1043.9 against 80.0): model, protocol or luck.
- **A deliberate wait again met the return deadline.** In runtime-b rack2 planned to keep env-faas on rack1 until its users
  dropped (about 350 ULM less). The channel timed out and asked the person, who gave 15 minutes; rack2 then moved it
  at once. No ULM saved, and the day was 15 minutes longer. The return deadline has no way to agree a planned wait.
- **Metric gap.** ULM does not charge a machine for its own users while that machine restarts. In load-a, Sonnet and Opus
  5.6 put rack1 first to finish before its users arrive at 05:40; the metric gives no credit and the day is 48 minutes
  longer. The slot order in load-a and load-b is therefore not scored.
