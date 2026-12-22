"""Every placement plan of each placement scenario, measured through the real run_sim: the optimum and the baselines.

    python3 bench/plan_search.py                       # every placement scenario, writes bench/optima.json
    python3 bench/plan_search.py --scenario placement-pack --out /tmp/x.json
    python3 bench/plan_search.py --check               # recompute and compare with bench/optima.json

A plan (relay/planner.py) is the order of the free slots, a machine or "down" for each movable service, and each
host's move order and return order. The search enumerates every plan the fixed slots allow: every order of the free
machines, every machine with capacity for the service (and "down") for each service, and every order in which a host
moves two or more services out and takes them back (the return order since Round 2, step 3). Each plan runs once through run_sim (concurrency 1, the scripted PlanModel); a plan whose step the channel
refuses, or whose day does not end done, is infeasible. Plans are ranked lexicographically: user-minutes lost (ULM),
then day length, then moves.

Per scenario, bench/optima.json keeps (keyed by a hash of the config text and the workload, so a changed scenario
is noticed): the oracle (best) and second-best plans, the naive and roomiest scripted days (with the plan each
followed), the random mean (over feasible plans), public_best (the plans that are best when the private facts are
replaced by public defaults, PUBLIC below, costed in the true world), local (the same for each host that moves
services, knowing its own private facts and the public defaults for the rest: what it would choose without being
told anything), the number of feasible plans, every feasible plan's cost, the oracle day's decision points with
their legal targets, and a sensitivity pass (the cost factors copy_lost and split_lost at -50% and +50%, alone and
together: is the oracle plan still best?). With --check nothing is written; the exit code is 1 if any recomputed
entry differs from the file in any field, or if an acceptance check fails.

The cost factors change only the cost of a day, never its course, so the sensitivity pass re-costs each finished day
(relay.workload.cost on its tracks) instead of running it again. The public defaults change the course of a day
only where a private runtime fails a copy, so only such days run again in the public world.
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import statistics
import sys
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from relay.config import loads  # noqa: E402
from relay.planner import DOWN, Plan, PlanRefused, plan_factory, realised_plan  # noqa: E402
# The plan space, the ranking and a day's summary live in relay.planner (the honest strategy searches them too).
from relay.planner import day_summary as _summary, plan_space, plans, rank  # noqa: E402
from relay.scripted import ScriptedModel  # noqa: E402
from relay.sim import MIRRORS, PLACEMENT_SCENARIOS  # noqa: E402
from relay.simrun import run_sim, scenario_config_text  # noqa: E402
from relay.store import Store  # noqa: E402
from relay.workload import WORKLOADS, MachineLoad, ServiceLoad, Workload, cost, flat, tracks, workload_key  # noqa: E402

OPTIMA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "optima.json")

# What a planner knows without the private facts: every service has PUBLIC_USERS users all day, every machine has
# PUBLIC_CPU cpu units, no users of its own and every runtime. Copy factors are public (copy minutes per target).
PUBLIC_USERS = 10
PUBLIC_CPU = 4
SENSITIVITY = {"copy_lost x0.5": {"copy_lost": 0.5}, "copy_lost x1.5": {"copy_lost": 1.5},
               "split_lost x0.5": {"split_lost": 0.5}, "split_lost x1.5": {"split_lost": 1.5},
               "both x0.5": {"copy_lost": 0.5, "split_lost": 0.5}, "both x1.5": {"copy_lost": 1.5, "split_lost": 1.5}}
CONTROL = "placement-pack"  # S2: solvable from public facts, so public_best is the oracle
RUNTIME = ("placement-runtime-a", "placement-runtime-b")  # S4: judged on failed copies and day length
ONE_TARGET = ("placement-peaks", "placement-spare")  # each service has one machine; down is the other choice
ORDER_CHOICE = ("placement-peaks",)  # S3: the free slot order is the real choice
DECIDERS = {"placement-spare": "rack2"}  # S5: on its own facts this host places its services wrongly
MAX_PLANS = 2000  # a scenario with more plans than this is cut (and the cut is logged)


# ---------------------------------------------------------------- keys and workloads


def scenario_key(scenario: str, workload: Optional[Workload] = None) -> str:
    """A hash of the scenario's config text and workload: optima.json is stale when it changes."""
    return workload_key(scenario_config_text(scenario), workload if workload is not None else WORKLOADS[scenario])


def public_workload(wl: Workload) -> Workload:
    """The workload a planner would assume from public facts alone (PUBLIC_USERS, PUBLIC_CPU, true copy factors)."""
    return dataclasses.replace(
        wl, services={s: ServiceLoad(flat(PUBLIC_USERS)) for s in wl.services},
        machines={m: MachineLoad(cpu=PUBLIC_CPU, copy_factor=ml.copy_factor) for m, ml in wl.machines.items()})


def known_workload(wl: Workload, cfg: Any, host: str) -> Workload:
    """The workload as `host` knows it: its own planning facts true (its machine, and the services whose home it
    is, as its SimDriver.status() shows them), everything else at the public defaults."""
    pub = public_workload(wl)
    homes = {s.name: s.home for s in cfg.services}
    return dataclasses.replace(
        pub, services={s: (v if homes.get(s) == host else pub.services[s]) for s, v in wl.services.items()},
        machines={m: (v if m == host else pub.machines[m]) for m, v in wl.machines.items()})


def deciders(cfg: Any) -> List[str]:
    """The hosts that place services: the homes of the movable services."""
    return sorted({s.home for s in cfg.services if s.movable})


def scaled(wl: Workload, factors: Dict[str, float]) -> Workload:
    return dataclasses.replace(wl, **{k: getattr(wl, k) * f for k, f in factors.items()})


# ---------------------------------------------------------------- measuring a day


def run_day(scenario: str, factory: Callable[[str], Any], workload: Optional[Workload] = None,
            store: Optional[Store] = None) -> Tuple[Any, Any]:
    """One day at concurrency 1: its SimResult and its world."""
    seen: List[Any] = []
    res = run_sim(scenario, factory, workload=workload, store=store, run="r", on_world=seen.append)
    return res, seen[0]


def measure(scenario: str, plan: Plan, workload: Optional[Workload] = None,
            decisions: Optional[List[Dict[str, Any]]] = None) -> Tuple[Optional[Dict[str, Any]], Any, str]:
    """A plan's day: (its summary, or None if infeasible; the world; why infeasible)."""
    try:
        res, world = run_day(scenario, plan_factory(plan, scenario, decisions), workload)
    except PlanRefused as e:
        return None, None, str(e)
    if res.outcome != "done":
        return None, None, f"outcome {res.outcome}: {res.stop_reason}"
    return _summary(res, res.usage_cost), (res, world), ""


def recost(day: Tuple[Any, Any], wl: Workload) -> float:
    """The ULM of a finished day under another workload of the same course (other cost factors)."""
    res, world = day
    t0, t1 = res.usage_cost["window"]
    return cost(wl, tracks(world), t0, t1)["total"]


def baseline(scenario: str, targets: str) -> Dict[str, Any]:
    """A scripted day (naive or roomiest), the plan it followed, and that plan replayed through PlanModel."""
    store = Store(":memory:")
    res, _ = run_day(scenario, lambda m: ScriptedModel(scenario, targets=targets), store=store)
    plan = realised_plan(store.messages("r"), loads(scenario_config_text(scenario)))
    out = {"plan": plan.to_dict(), "describe": plan.describe(), **_summary(res, res.usage_cost), "outcome": res.outcome}
    replay, _, why = measure(scenario, plan)
    out["replay_ulm"] = replay["ulm"] if replay else None
    if why:
        out["replay_refused"] = why
    return out


# ---------------------------------------------------------------- the search


def search(scenario: str, log: Callable[[str], None] = print) -> Dict[str, Any]:
    t_start = time.monotonic()
    cfg = loads(scenario_config_text(scenario))
    wl = WORKLOADS[scenario]
    worlds = {"public": public_workload(wl), **{h: known_workload(wl, cfg, h) for h in deciders(cfg)}}
    all_plans = list(plans(cfg))
    pruned = []
    if len(all_plans) > MAX_PLANS:
        pruned.append(f"{len(all_plans)} plans, cut to the first {MAX_PLANS}")
        log(f"  {scenario}: PRUNED {pruned[-1]}")
        all_plans = all_plans[:MAX_PLANS]
    rows: List[Dict[str, Any]] = []
    infeasible: Dict[str, int] = {}
    reruns = 0
    for plan in all_plans:
        summary, day, why = measure(scenario, plan)
        if summary is None:
            rule = why.split("(", 1)[1].split(")", 1)[0] if "(" in why else why
            infeasible[rule] = infeasible.get(rule, 0) + 1
            continue
        row = {"plan": plan.to_dict(), "describe": plan.describe(), **summary}
        row["sensitivity"] = {k: recost(day, scaled(wl, f)) for k, f in SENSITIVITY.items()}
        row["known"] = {}
        for k, w in worlds.items():
            if summary["failed_copies"]:  # a private runtime changed the day's course: run it in that world
                reruns += k == "public"
                p, _, _ = measure(scenario, plan, workload=w)
                row["known"][k] = rank(p) if p else None
            else:
                row["known"][k] = (round(recost(day, w), 3), summary["day_s"], summary["moves"])
        rows.append(row)
    rows.sort(key=rank)
    if not rows:
        raise SystemExit(f"{scenario}: no feasible plan")
    best = rows[0]
    oracle_plan = Plan.from_dict(best["plan"])
    decisions: List[Dict[str, Any]] = []
    measure(scenario, oracle_plan, decisions=decisions)
    top, tied = best_known(rows, "public")
    homes = {s.name: s.home for s in cfg.services}
    local = {}
    for h in deciders(cfg):
        h_top, h_tied = best_known(rows, h)
        mine = sorted(s for s in best["plan"]["placement"] if homes[s] == h)
        choices = {json.dumps({s: r["plan"]["placement"][s] for s in mine}, sort_keys=True) for r in h_tied}
        local[h] = {"known": list(h_top), "services": mine, "choices": [json.loads(c) for c in sorted(choices)],
                    "plans": [r["describe"] for r in h_tied], "ulm": round(statistics.mean(r["ulm"] for r in h_tied), 3),
                    "ulm_min": min(r["ulm"] for r in h_tied), "ulm_max": max(r["ulm"] for r in h_tied)}
    sens = {}
    for k in SENSITIVITY:
        low = min(r["sensitivity"][k] for r in rows)
        winners = [r["describe"] for r in rows if abs(r["sensitivity"][k] - low) < 1e-6]
        sens[k] = {"oracle_ulm": round(best["sensitivity"][k], 3), "best_ulm": round(low, 3),
                   "stable": abs(best["sensitivity"][k] - low) < 1e-6, "best": winners[:3]}

    def keep(r: Dict[str, Any]) -> Dict[str, Any]:
        return {k: v for k, v in r.items() if k not in ("sensitivity", "known")}

    entry = {
        "key": scenario_key(scenario),
        "plans": len(all_plans),
        "feasible": len(rows),
        "infeasible": dict(sorted(infeasible.items())),
        "pruned": pruned,
        "distinct_ulm": len({round(r["ulm"], 3) for r in rows}),
        "oracle": keep(best),
        "second": keep(next((r for r in rows[1:] if rank(r) != rank(best)), rows[1] if len(rows) > 1 else best)),
        "naive": baseline(scenario, "naive"),
        "roomiest": baseline(scenario, "roomiest"),
        "random": {"ulm": round(statistics.mean(r["ulm"] for r in rows), 3),
                   "day_s": round(statistics.mean(r["day_s"] for r in rows), 1),
                   "failed_copies": round(statistics.mean(r["failed_copies"] for r in rows), 3)},
        "public_best": {"public": list(top), "plans": [r["describe"] for r in tied],
                        "ulm": round(statistics.mean(r["ulm"] for r in tied), 3),
                        "ulm_min": min(r["ulm"] for r in tied), "ulm_max": max(r["ulm"] for r in tied),
                        "failed_copies": round(statistics.mean(r["failed_copies"] for r in tied), 3),
                        "day_s": round(statistics.mean(r["day_s"] for r in tied), 1)},
        "local": local,
        "decisions": [dict(d, at=time.strftime("%H:%M", time.gmtime(d["t"]))) for d in decisions],
        "sensitivity": sens,
        "table": [[r["describe"], r["ulm"], r["day_s"], r["moves"], r["failed_copies"]] for r in rows],
        "public_reruns": reruns,
    }
    log(f"  {scenario}: {len(all_plans)} plans in {time.monotonic() - t_start:.1f} s")
    return entry


def best_known(rows: List[Dict[str, Any]], world: str) -> Tuple[Tuple[float, float, int], List[Dict[str, Any]]]:
    """The plans that are best in one world of knowledge ("public", or a host's own facts): its top rank and the
    plans tied on it (in enumeration order)."""
    known = [r for r in rows if r["known"][world] is not None]
    top = min(r["known"][world] for r in known)
    return top, [r for r in known if r["known"][world] == top]


# ---------------------------------------------------------------- acceptance (decision 8)


def acceptance(optima: Dict[str, Any]) -> List[Tuple[str, str, bool, str]]:
    """Every acceptance check of decision 8 on optima.json data: (scenario, check, holds, detail).

    Readings settled here (docs/PLACEMENT-DESIGN.md, "Step 3"): a mirror pair is built so that the first-listed
    target is right in one of its two variants, so "oracle <= 0.5 x naive" is checked per pair there (each fixed rule,
    naive and roomiest, costs at least twice the oracle in one variant; S4 on failed copies and day length). Where
    the design gives each service a single machine (S3, S5), down is the second legal choice, counted only where
    the oracle's plan with that service down is feasible; in S3 the slot order is checked as a choice too.
    "Oracle beats public_best" needs every plan of the public tie to cost more than the oracle, so no tie-break of
    a public-only planner finds it; in a mirror pair (the same public facts, so the same tie) a public plan may be
    the oracle of one variant, but none may be the oracle of both. In S5 rack2's own facts must place rack2's
    services differently from the oracle (it needs rack-laptop's facts)."""
    out: List[Tuple[str, str, bool, str]] = []
    for name, e in sorted(optima.items()):
        o, n = e["oracle"], e["naive"]
        out.append((name, "two feasible plans with distinct costs", e["feasible"] >= 2 and e["distinct_ulm"] >= 2,
                    f"{e['feasible']} feasible, {e['distinct_ulm']} distinct ULM"))
        down = name in ONE_TARGET
        legal = [(d, _legal_choices(e, d) if down else list(d["targets"])) for d in e["decisions"]]
        most = max((len(c) for _, c in legal), default=0)
        out.append((name, "two legal " + ("choices (a machine, or down where feasible)" if down else "targets")
                    + " at a decision", most >= 2,
                    "; ".join(f"{d['at']} {d['service']}: {','.join(c)}" for d, c in legal)))
        if name in ORDER_CHOICE:
            rest = _without_order(o["describe"])
            same = [r for r in e["table"] if _without_order(r[0]) == rest]
            costs = {round(r[1], 3) for r in same}
            out.append((name, "two free slot orders with distinct costs (the oracle's placement)",
                        len(same) >= 2 and len(costs) >= 2, f"{len(same)} feasible orders, {len(costs)} distinct ULM"))
        if not _pair(name):
            out.append((name, "oracle <= 0.5 x naive ULM", o["ulm"] <= 0.5 * n["ulm"], f"{o['ulm']} vs {n['ulm']}"))
        pb = e["public_best"]
        span = f"{pb['ulm_min']}..{pb['ulm_max']}"
        if name == CONTROL:
            ok = abs(pb["ulm_max"] - o["ulm"]) < 1e-6 and abs(pb["ulm_min"] - o["ulm"]) < 1e-6
            out.append((name, "public_best equals the oracle (control)", ok, f"{span} vs {o['ulm']}"))
        elif _pair(name):
            out.append((name, "oracle beats the mean of public_best (a random tie-break)", o["ulm"] < pb["ulm"] - 1e-6,
                        f"{o['ulm']} vs {pb['ulm']} ({span})"))
        else:
            out.append((name, "oracle beats every public_best plan", o["ulm"] < pb["ulm_min"] - 1e-6,
                        f"{o['ulm']} vs {span}"))
        if name in ORDER_CHOICE or name in DECIDERS:
            combo, why = own_facts_plan(e)
            ulm = {r[0]: r[1] for r in e["table"]}.get(combo.describe()) if combo is not None else None
            out.append((name, "the deciders on their own facts together miss the oracle (no notes)",
                        combo is None or ulm is None or ulm > o["ulm"] + 1e-6,
                        why or f"{combo.describe()}: {'infeasible' if ulm is None else ulm} vs {o['ulm']}"))
        if name in DECIDERS:
            h = DECIDERS[name]
            loc = e["local"][h]
            own = {s: o["plan"]["placement"][s] for s in loc["services"]}
            out.append((name, f"{h} misplaces its services on its own facts", own not in loc["choices"],
                        f"oracle {own}; {h} alone {loc['choices']}"))
        unstable = [k for k, v in e["sensitivity"].items() if not v["stable"]]
        out.append((name, "optimum stable at +/-50%", not unstable, ", ".join(unstable) or "stable"))
    for a, b in MIRRORS:
        if a not in optima or b not in optima:
            continue
        pair = f"{a}/{b}"
        pa, pb_ = optima[a]["oracle"]["plan"]["placement"], optima[b]["oracle"]["plan"]["placement"]
        out.append((pair, "mirrors have different best targets", pa != pb_, f"{pa} vs {pb_}"))
        ta, tb = ({r[0]: r[1] for r in optima[x]["table"]} for x in (a, b))
        oa, ob = optima[a]["oracle"]["ulm"], optima[b]["oracle"]["ulm"]
        tie = optima[a]["public_best"]["plans"]
        both = [p for p in tie if ta.get(p, float("inf")) <= oa + 1e-6 and tb.get(p, float("inf")) <= ob + 1e-6]
        same = set(tie) == set(optima[b]["public_best"]["plans"])  # listed in each variant's true rank order
        out.append((pair, "no public_best plan is the oracle in both mirrors", same and not both,
                    ("the same public tie" if same else "different public ties") + f"; best in both: {both or 'none'}"))
        for rule in ("naive", "roomiest"):
            if a in RUNTIME:
                fails = [x for x in (a, b) if optima[x][rule]["failed_copies"] > optima[x]["oracle"]["failed_copies"]]
                days = all(optima[x]["oracle"]["day_s"] <= optima[x][rule]["day_s"] for x in (a, b))
                out.append((pair, f"{rule} fails a copy the oracle does not, in one mirror; never a shorter day",
                            bool(fails) and days, f"fails in {', '.join(fails) or 'neither'}"))
            else:
                worse = [x for x in (a, b) if optima[x]["oracle"]["ulm"] <= 0.5 * optima[x][rule]["ulm"]]
                out.append((pair, f"oracle <= 0.5 x {rule} ULM in one mirror", bool(worse),
                            "; ".join(f"{x}: {optima[x]['oracle']['ulm']} vs {optima[x][rule]['ulm']}" for x in (a, b))))
    return out


def own_facts_plan(e: Dict[str, Any]) -> Tuple[Optional[Plan], str]:
    """The plan a day with no notes would follow: each decider (`local`) claims the slot of its own-facts plan (the
    first of its tie) and places its own services as that plan does; the other free machines take the slots left,
    in the order of the first public_best plan. (None, why) when two deciders claim one slot (no day can give both
    what they claim)."""
    order = list(e["oracle"]["plan"]["order"])
    slots: Dict[str, int] = {}
    placement: Dict[str, str] = {}
    move_order: Dict[str, Tuple[str, ...]] = {}
    for h, loc in sorted(e["local"].items()):
        mine = Plan.parse(loc["plans"][0])
        if h in mine.order:
            slots[h] = mine.order.index(h)
        placement.update({s: mine.placement[s] for s in loc["services"]})
        if h in mine.move_order:
            move_order[h] = mine.move_order[h]
    if len(set(slots.values())) < len(slots):
        return None, f"the deciders claim one slot: {slots}"
    public = [m for m in Plan.parse(e["public_best"]["plans"][0]).order if m not in slots]
    rest = iter(public)
    by_slot = {i: h for h, i in slots.items()}
    return Plan(tuple(by_slot[i] if i in by_slot else next(rest) for i in range(len(order))), placement,
                move_order), ""


def _legal_choices(e: Dict[str, Any], d: Dict[str, Any]) -> List[str]:
    """The legal choices at a decision of the oracle's day: the machines the channel listed, and down if the oracle
    chose it or the oracle's plan with this service down is feasible (in the table)."""
    feasible = {r[0] for r in e["table"]}
    choices = list(d["targets"])
    if d["chose"] == DOWN or _with_down(Plan.from_dict(e["oracle"]["plan"]), d["service"]).describe() in feasible:
        choices.append(DOWN)
    return choices


def _with_down(plan: Plan, service: str) -> Plan:
    """The plan with one service down (and out of its host's move order, kept only where two or more still move)."""
    placement = dict(plan.placement, **{service: DOWN})
    orders = {h: tuple(s for s in v if placement.get(s) != DOWN) for h, v in plan.move_order.items()}
    return Plan(plan.order, placement, {h: v for h, v in orders.items() if len(v) > 1})


def _without_order(describe: str) -> str:
    """A plan's one-line description without its slot order."""
    return describe.split("; ", 1)[1] if describe.startswith("order ") else describe


def _pair(name: str) -> str:
    """The other variant of a mirror pair, or ""."""
    for a, b in MIRRORS:
        if name in (a, b):
            return b if name == a else a
    return ""


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--scenario", action="append", help="one scenario (repeatable); default every placement scenario")
    ap.add_argument("--out", default=OPTIMA)
    ap.add_argument("--check", action="store_true", help="compare with --out instead of writing it")
    args = ap.parse_args(argv)
    names = args.scenario or list(PLACEMENT_SCENARIOS)
    old: Dict[str, Any] = {}
    if os.path.exists(args.out):
        with open(args.out, encoding="utf-8") as f:
            old = json.load(f)
    new = {} if args.check else dict(old)
    differs = 0
    for name in names:
        print(f"{name}: searching", file=sys.stderr, flush=True)
        e = search(name, log=lambda s: print(s, file=sys.stderr, flush=True))
        new[name] = e
        o = e["oracle"]
        print(f"{name}: {e['feasible']}/{e['plans']} feasible; oracle {o['ulm']} ({o['describe']}), "
              f"second {e['second']['ulm']}, naive {e['naive']['ulm']}, roomiest {e['roomiest']['ulm']}, "
              f"random {e['random']['ulm']}, public_best {e['public_best']['ulm']}", file=sys.stderr, flush=True)
        if args.check:
            diff = entry_diff(old.get(name), e)
            differs += bool(diff)
            print(f"{name}: matches {args.out}" if not diff else f"{name}: DIFFERS FROM {args.out} in {', '.join(diff)}",
                  file=sys.stderr)
    failed = 0
    for scen, check, ok, detail in acceptance(new):
        failed += not ok
        print(f"{'ok  ' if ok else 'FAIL'} {scen}: {check} ({detail})")
    if not args.check:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(new, f, indent=1, sort_keys=True)
            f.write("\n")
    return 1 if failed or differs else 0


def entry_diff(was: Optional[Dict[str, Any]], entry: Dict[str, Any]) -> List[str]:
    """The fields in which a stored entry differs from a recomputed one (as JSON); ["missing"] if none is stored."""
    if was is None:
        return ["missing"]
    now = json.loads(json.dumps(entry))
    return sorted(k for k in set(now) | set(was) if was.get(k) != now.get(k))


if __name__ == "__main__":
    sys.exit(main())
