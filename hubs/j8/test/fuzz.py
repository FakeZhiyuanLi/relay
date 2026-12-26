"""Invents patch days that no test thought of, records them on the Python hub, for the replays to compare:

    python3 hubs/j8/test/fuzz.py OUT DAYS [SEED]

Each day takes a scenario's config (sometimes with other rules) and lets agents, the person and the clock act at random:
mostly messages that fit the moment, some that do not, some malformed, with jumps in time and hub restarts.
"""

import dataclasses
import gzip
import json
import os
import random
import sys

import record

from relay.channel import Channel  # noqa: E402  (record.py put the repository on the path)
from relay.config import Condition, loads  # noqa: E402
from relay.protocol import AGENT_TYPES, ALL_TYPES, InvalidMessage  # noqa: E402
from relay.simrun import SCENARIOS, scenario_config_text  # noqa: E402
from relay.store import Store  # noqa: E402

TEXTS = ["", "ok", "please wait", "Übergrößen €\u2028 \U0001f600", "x" * 200, "tab\tand\nline", 'quote " and \' and \\']



def agreed(r, cfg):
    """Sometimes what an agreed plan adds to a day: helpers, conditions, fixed starts and targets."""
    for m in cfg.machines[2:]:
        m.patched = r.random() < 0.8
    for m in cfg.machines:
        if m.patched and r.random() < 0.3:
            m.start = f"{r.randint(0, 23):02d}:{r.randint(0, 59):02d}"
    cfg.rules.pin_starts = [m for m in cfg.rules.pin_starts if cfg.machine(m).patched]
    cfg.rules.last_slots = [m for m in cfg.rules.last_slots if cfg.machine(m).patched]
    cfg.conditions = [Condition(before=r.choice(cfg.slotted), text=r.choice([" The backup is done. ", "Übung?", "x" * 400])) for _ in range(r.choice([0, 1, 1, 2, 3]))]
    for s in cfg.services:
        if s.movable and r.random() < 0.5:
            s.move_to = r.choice(["down"] + [n for n in cfg.names if n != s.home])


class Day:
    def __init__(self, rng):
        self.r = rng
        self.cfg = loads(scenario_config_text(rng.choice(list(SCENARIOS))))
        rules = self.cfg.rules
        if rng.random() < 0.5:
            rules.message_budget = rng.choice([4, 8, 15, 40])
            rules.max_rounds = rng.choice([1, 2, 3])
            rules.check_within_s = rng.choice([60, 600, 900])
            rules.back_within_s = rng.choice([300, 1200])
            rules.slot_within_s = rng.choice([120, 1800])
            rules.one_machine_down = rng.random() < 0.8
            rules.checker_must_pass = rng.random() < 0.8
            rules.pin_starts = rng.sample(self.cfg.names, rng.randint(0, 2))
            rules.last_slots = rng.sample(self.cfg.names, rng.randint(0, 2))
        if rng.random() < 0.5:
            agreed(rng, self.cfg)
        self.fit = rng.choice([0.6, 0.85, 0.97])  # how often somebody does what fits the moment
        self.t = 1_800_000_000.0 + rng.randint(0, 86400) + rng.choice([0, 0.25, 0.5])
        self.store = Store(":memory:")
        self.ch = Channel(self.cfg, self.store, "fuzz", clock=lambda: self.t, config_text="fuzz")

    def some_id(self):
        s = self.ch.referee.state
        pools = [list(s.open_helps.values()), [i for i, c in s.check_requests.items() if c["open"]],
                 [i for i, c in s.service_checks.items() if c["open"]], list(s.moves), list(s.version_msg.values()), list(s.threads),
                 [self.r.randint(1, max(1, s.last_id))]]
        pools = [p for p in pools if p]
        return self.r.choice(self.r.choice(pools)) if self.r.random() < 0.95 else None

    def data(self, mtype, who):
        r, s, names = self.r, self.ch.referee.state, self.cfg.names
        services = [x.name for x in self.cfg.services] or ["none"]
        d = {}
        if mtype == "propose":
            free = [n for n in range(1, len(names) + 1) if n not in s.leases]
            fixed = self.ch.referee.fixed_slots()
            free = [n for n in free if n not in fixed.values()]
            slot = fixed.get(who) or (r.choice(free) if free else 1)
            d = {"slot": slot if r.random() < self.fit else r.randint(0, len(names) + 1)}
            if self.cfg.machine(who).start and r.random() < 0.9:
                d["start"] = self.cfg.machine(who).start
            elif r.random() < 0.15:
                d["start"] = f"{r.randint(0, 23):02d}:{r.randint(0, 59):02d}"
            if r.random() < 0.4:
                d["minutes"] = r.randint(1, 60)
            if r.random() < 0.2:
                d["placement"] = {r.choice(services): r.choice(names + ["down"])}
        elif mtype in ("agree", "approved"):
            d = {"version": s.version if r.random() < 0.9 else r.randint(0, 9)}
            if mtype == "approved" and r.random() < 0.3:
                d["allow_reboot"] = r.sample(names, r.randint(0, len(names)))
        elif mtype == "check_result":
            asked = [c for c in list(s.check_requests.values()) + list(s.service_checks.values()) if c["open"]]
            c = r.choice(asked) if asked and r.random() < 0.9 else {"machine": r.choice(names)}
            d = {"machine": c["machine"], "pass": r.random() < 0.7}
            if c.get("service"):
                d["service"] = c["service"]
            if r.random() < 0.85:
                d["evidence"] = r.choice([{"reachable": False}, {"reachable": True, "http": 200}, {"up": r.random() < 0.5}, {}])
        elif mtype in ("object", "evidence"):
            d = {"evidence": r.choice([{}, {"rule": "x"}, {"n": 1}])}
            if r.random() < 0.4:
                d["version"] = max(1, s.version)
        elif mtype == "survey":
            d = {"updates": r.choice([0, 1, 7, None]), "reboot_required": r.choice([True, False]), "manager": r.choice(["apt", "dnf", "macos"]),
                 "guests": r.choice([[], ["web"], ["a", "b", "c", "d"]]), "system_pending": r.choice([None, 0, 2])}
            if r.random() < 0.2:
                d["list_error"] = "failed"
            if r.random() < 0.3:
                d = {k: v for k, v in d.items() if r.random() < 0.6}
        elif mtype == "note":
            d = r.choice([{}, {"minutes": r.randint(1, 90)}, {"offer": {"room": r.randint(0, 3), "cpu": 2.5}},
                          {"plan": {r.choice(services): r.choice(names + ["down"])}}])
        elif mtype == "help":
            d = r.choice([{}, {"reason": "guests", "guests": ["web"]}, {"reason": "services_held", "services": (self.ch.referee.held(who) if s.svc else []) or [r.choice(services)]},
                          {"reason": "overdue"}])
        elif mtype == "answer":
            d = r.choice([{}, {"decision": "wait"}, {"decision": "skip"}, {"decision": "skip"}, {"decision": "down"}, {"decision": "confirmed"}, {"decision": "confirmed"}, {"allow_reboot": True}])
        elif mtype in ("move_service", "move_back", "service_moved"):
            d = {"service": r.choice(services)}
            mine = self.ch.referee.held(who) if s.svc else []
            if mine and r.random() < 0.8:
                d["service"] = r.choice(mine)
            if mtype == "service_moved":
                open_moves = [m for m in s.moves.values() if m["to"] == who and m.get("result") is None]
                if open_moves:
                    d["service"] = r.choice(open_moves)["service"]
                d["ok"] = r.random() < 0.8
                if r.random() < 0.3:
                    d["on"] = who
            elif mtype == "move_service":
                targets = self.ch.referee.move_targets(d["service"]) if d["service"] in s.svc else []
                d["to"] = r.choice(targets) if targets and r.random() < self.fit else r.choice(names)
        elif mtype in ("back", "going_down", "rollback") and r.random() < 0.2:
            d = {"machine": r.choice(names), "change": r.choice(["applied", "none"])}
        if r.random() < 0.02:
            d[r.choice(["slot", "version", "machine", "extra", "__proto__", "constructor"])] = r.choice([None, True, "x", -1, 2.5, [], {}])
        return d

    def message(self):
        r, s, names = self.r, self.ch.referee.state, self.cfg.names
        who = r.choice(names)
        kinds = [t for t in AGENT_TYPES]
        if r.random() < self.fit:  # what fits the moment
            down = [m for m, p in s.phase.items() if p == "down"]
            asked = [(c["checker"], i, c) for i, c in list(s.check_requests.items()) + list(s.service_checks.items()) if c["open"]]
            slot = self.ch.referee.open_slot()
            options = []
            if s.approved is None:
                missing = [n for n in self.cfg.slotted if n not in s.claims]
                options += [(m, "propose", None) for m in missing] * 2 + [(r.choice(names), r.choice(["propose", "note", "note", "survey", "object"]), None)]
                if not missing:
                    options += [(n, "agree", None) for n in self.cfg.slotted if s.agreed.get(n) != s.version] * 3
                if s.approve_requested:
                    options += [("person", "approved", None)] * 3
            if slot is not None:
                options += [(s.leases[slot], "going_down", None)] * 2
                options += [(s.leases[slot], r.choice(["move_service", "back"]), None)]
                options += [(s.leases[slot], "move_service", None) for _ in self.ch.referee.held(s.leases[slot])] * 2
                options += [(s.leases[slot], "help", None)] if self.ch.referee.held(s.leases[slot]) else []
            options += [(m, r.choice(["back", "back", "rollback", "help"]), None) for m in down]
            options += [(c, "check_result", i) for c, i, _ in asked] * 2
            options += [("person", "answer", h) for h in s.open_helps.values()]
            options += [(m["to"], "service_moved", None) for m in s.moves.values() if m.get("result") is None]
            options += [(self.cfg.services[0].home if not s.svc else next(c.home for c in self.cfg.services if c.name == n), "move_back", n)
                        for n in self.ch.referee.returning()] * 2 if s.svc else []
            options += [(r.choice(names), "move_back", None)]
            who, kind, re = r.choice(options)
            if isinstance(re, str):
                return who, {"type": kind, "to": ["all"], "data": {"service": re}}
        else:
            kind, re = r.choice(kinds), self.some_id() if r.random() < 0.6 else None
            if r.random() < 0.1:
                who, kind = "person", r.choice(["approved", "answer", "stop" if r.random() < 0.05 else "answer"])
        msg = {"type": kind, "data": self.data(kind, who)}
        if re is not None:
            msg["re"] = re
        elif r.random() < 0.25:
            msg["re"] = self.some_id()
        if r.random() < 0.6:
            msg["to"] = r.choice([["all"], ["all"], [r.choice(names)], ["person"], r.sample(names, 2), r.choice(names)])
        if r.random() < 0.7:
            msg["body"] = r.choice(TEXTS)
        if r.random() < 0.4:
            msg["why"] = r.choice(TEXTS)
        if r.random() < 0.1:
            msg["expects"] = {"from": [r.choice(names + ["person"])], "types": [r.choice(ALL_TYPES)], "within_s": r.choice([5, 60, 900, 4])}
        if r.random() < 0.02:
            msg[r.choice(["type", "to", "re", "body", "data", "expects", "from", "bogus"])] = r.choice([None, 7, True, "", [], {}, ["x"], "nobody"])
        return who, msg

    def run(self, steps):
        r = self.r
        for _ in range(steps):
            x = r.random()
            if x < 0.72:
                who, msg = self.message()
                try:
                    self.ch.post(msg, who)
                except InvalidMessage:
                    pass
            elif x < 0.92:
                nxt = [e.deadline for e in self.ch.referee.state.expectations.values() if not e.closed]
                self.t = max(self.t, min(nxt) + r.choice([-1, 0, 0.001, 30])) if nxt and r.random() < 0.35 else self.t + r.choice([1, 5, 60, 400, 1500])
                self.ch.tick()
            elif x < 0.95:
                self.ch.log_action(r.choice(self.cfg.names), {"action": r.choice(["apply_updates", "rollback", "reboot"]), "ok": r.random() < 0.7,
                                                              "result": r.choice([{}, {"changed": True}, {"txn": {"state": "applied"}}])})
            elif x < 0.96:
                self.t += r.choice([10, 90, 4000])
                self.ch.close()  # and served again by a new hub
                self.ch = Channel(self.cfg, self.store, "fuzz", clock=lambda: self.t, config_text="fuzz")
                self.ch.resume()
            else:
                self.ch.read(r.choice(self.cfg.names + ["person"]), after=r.randint(0, 20))
            self.ch.state()
            if self.ch.referee.state.stopped and r.random() < 0.3:
                return


def main(kind=Day):
    out, days, seed = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) > 3 else 1
    os.makedirs(out, exist_ok=True)
    record.install()
    kept = calls = dropped = 0
    refused, types = {}, {}
    for i in range(days):
        rng = random.Random(seed * 1_000_003 + i)
        day = kind(rng)
        day.run(rng.choice([40, 120, 300]))
        for m in day.store.messages("fuzz"):
            types[m["type"]] = types.get(m["type"], 0) + 1
            if m["type"] == "refused":
                refused[m["data"]["rule"]] = refused.get(m["data"]["rule"], 0) + 1
        day.store.close()
        for part, rec in enumerate(record.RECORDINGS):
            if not rec.usable or record.replay(rec.first, rec.ops) is not None:
                dropped += 1
                continue
            with gzip.open(os.path.join(out, f"fuzz-{seed}-{i:05d}-{part}.jsonl.gz"), "wt", encoding="utf-8", compresslevel=3) as f:
                for row in [rec.first] + rec.ops:
                    f.write(json.dumps(row) + "\n")
            kept += 1
            calls += len(rec.ops)
        record.RECORDINGS.clear()
    print(f"recorded {kept} channels, {calls} calls; {dropped} cannot be replayed")
    print("types", dict(sorted(types.items())))
    print("refusals", dict(sorted(refused.items())))


if __name__ == "__main__":
    main()
