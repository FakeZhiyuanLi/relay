"""As fuzz.py, but for days that spend their time after the approval, in the rules for moving services:

    python3 hubs/j8/test/fuzz_services.py OUT DAYS [SEED]
"""

import fuzz

from relay.channel import Channel  # noqa: E402  (record.py put the repository on the path)
from relay.config import Config, Machine, Rules, Service  # noqa: E402
from relay.protocol import InvalidMessage  # noqa: E402
from relay.store import Store  # noqa: E402


class ServiceDay(fuzz.Day):
    def __init__(self, r):
        self.r = r
        names = ["ms1", "rack1", "rack2", "nas", "pi"][:r.choice([3, 4, 5])]
        ms = [Machine(name=n, checked_by=r.choice([x for x in names if x != n]), capacity=r.choice([0, 1, 2, 2, 3, 4]), patch_minutes=r.choice([0, 10]),
                      depends_on=r.sample([x for x in names if x != n], 1) if r.random() < .2 else []) for n in names]
        svc = [Service(name=s, home=r.choice(names), movable=r.random() < .9, size=r.choice([1, 1, 1, 2]), data=r.choice(["stateless", "local"]),
                       copy_minutes=r.choice([0, 3, 9]), kind=r.choice(["", "incus"]), colocate=r.random() < .2) for s in ["web", "db", "wiki", "Übung", "a-1"][:r.randint(1, 5)]]
        for s in svc:
            if len(svc) > 1 and r.random() < .3:
                s.depends_on = [r.choice([x.name for x in svc if x is not s])]
        self.cfg = Config(machines=ms, services=svc, rules=Rules(message_budget=400, service_guidance=r.choice(["guided", "options"]), notes_grace_s=0,
                          one_machine_down=r.random() < .8, checker_must_pass=r.random() < .85, slot_within_s=r.choice([600, 1800]), check_within_s=r.choice([300, 900])))
        if r.random() < .5:
            fuzz.agreed(r, self.cfg)
        self.fit = r.choice([.8, .93, .98])
        self.t = 1_800_000_000.0 + r.randint(0, 86400) + .25
        self.store = Store(":memory:")
        self.ch = Channel(self.cfg, self.store, "fuzz", clock=lambda: self.t, config_text="fuzz")

    def post(self, who, **m):
        try:
            self.ch.post(m, who)
        except InvalidMessage:
            pass
        self.ch.state()

    def start(self):
        r, names = self.r, self.cfg.names
        self.post(names[0], type="note", to=["all"])
        for n in names[1:]:
            self.post(n, type="note", to=["all"])
        for i, n in enumerate(r.sample(self.cfg.slotted, len(self.cfg.slotted))):
            fixed = self.cfg.machine(n).start
            h = int(self.t // 3600 % 24)
            self.post(n, type="propose", to=["all"], data={"slot": i + 1, **({"start": fixed} if fixed else {"start": "%02d:%02d" % ((h + r.randint(0, 2)) % 24, r.randint(0, 59))} if self.cfg.rules.service_guidance == "guided" and r.random() < .5 else {})})
        for n in self.cfg.slotted:
            self.post(n, type="agree", to=["all"], data={"version": self.ch.referee.state.version})
        self.t += 3
        self.ch.tick()
        self.post("person", type="approved", to=["all"], data={"version": self.ch.referee.state.version})

    def service_step(self):
        """Something that fits the moment in the service rules, or a near miss of it."""
        r, ref = self.r, self.ch.referee
        s, names = ref.state, self.cfg.names
        o = []
        slot = ref.open_slot()
        E = lambda: {"evidence": {"reachable": True}} if r.random() < .95 else {}
        if slot is not None:
            h = s.leases[slot]
            for n in ref.held(h):
                v = s.svc[n]
                t = ref.move_targets(n)
                o += [(v["host"], "move_service", {"service": n, "to": r.choice(t if t and r.random() < .9 else names)}, None)] * 4
            if ref.held(h):
                o += [(h, "help", {"reason": "services_held", "services": r.sample(ref.held(h), r.randint(1, len(ref.held(h))))}, None)]
            else:
                o += [(h, "going_down", {}, None)] * 3
        for m, p in s.phase.items():
            if p == "down":
                o += [(m, "back", {}, None)] * 4 + [(m, "rollback", {}, None)]
        for i, c in s.check_requests.items():
            if c["open"]:
                o += [(c["checker"], "check_result", {"machine": c["machine"], "pass": r.random() < .9, "evidence": {"reachable": True}}, i)] * 4
        for i, c in s.service_checks.items():
            if c["open"] or r.random() < .1:
                w = c["checker"] if r.random() < .93 else r.choice(names)
                o += [(w, "check_result", {"machine": c["machine"], "service": c["service"], "pass": r.random() < .65, **E()}, r.choice([i, i, i, None]))] * 4
        for i in ref.open_moves():
            mv = s.moves[i]
            o += [(mv["to"], "service_moved", {"service": mv["service"]}, r.choice([i, None]))] * 3
        for n, v in s.svc.items():
            if v["stray"]:
                o += [(v["host"], "move_back", {"service": n}, None)] * 2
            if v["host"] != v["home"] and not v["move"]:
                o += [(v["home"], "move_back", {"service": n}, None)] * (4 if n in ref.returning() else 1)
                o += [(v["host"], r.choice(["move_service", "move_back"]), {"service": n, "to": v["home"]}, None)]
        for h in s.open_helps.values():
            o += [("person", "answer", {"decision": r.choice(["wait", "wait", "skip", "down", "confirmed", "confirmed"])}, h)] * 2
        if r.random() < .1:
            w = r.choice(names + ([s.leases[slot]] * 4 if slot is not None else []))
            o = [(w, "help", {"reason": "services_held", "services": r.sample([*s.svc, "ghost"], r.choice([1, 1, 2]) if len(s.svc) > 1 else 1)}, None),
                 (s.svc[next(iter(s.svc))]["host"], "move_service", {"service": next(iter(s.svc)), "to": r.choice(names), "from": r.choice(names)}, None)]
        elif r.random() < .06 or not o:
            o = [(r.choice(names), r.choice(["move_service", "move_back", "service_moved"]), {"service": r.choice(list(s.svc)), "to": r.choice(names)}, None)]
        who, k, d, re = r.choice(o)
        self.post(who, type=k, to=["person"] if k == "help" else ["all"], data=d, **({"re": re} if re is not None else {}))

    def run(self, steps):
        r = self.r
        self.start()
        for _ in range(steps):
            x = r.random()
            if x < .8:
                self.service_step()
            elif x < .97:
                nxt = [e.deadline for e in self.ch.referee.state.expectations.values() if not e.closed]
                self.t = max(self.t, min(nxt) + r.choice([-1, 0, 30])) if nxt and r.random() < .5 else self.t + r.choice([1, 5, 60, 400])
                self.ch.tick()
                self.ch.state()
            else:
                super().run(1)


if __name__ == "__main__":
    fuzz.main(ServiceDay)
