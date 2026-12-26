"""An agreed debate becomes a patch day (relay/carry.py), and the hub keeps the agents to it."""

import unittest

import helpers  # noqa: F401  (sets sys.path)

from relay.carry import carry, dump, utc_of
from relay.config import ConfigError, _loads, loads
from relay.debate import Debate, Refused
from relay.rules import help_decisions
from relay.scripted import ScriptedModel
from relay.simrun import DEFAULT_CONFIG, SERVICE_CONFIGS, AutoPerson, run_sim
from relay.store import Store

NAMES = ("rack1", "vps1", "rack2", "rack-laptop", "ms1")
MACHINES = {m: {"facts": ["x"], "restart_minutes": 2} for m in NAMES}
NOTE = "Keep the old kernel."


def steps(*busy, by_hand=(), when=None, services=None):
    """The plan's steps: `busy` update and restart in this order, `by_hand` update only, the rest wait."""
    when = when or {}
    out = [{"machine": m, "do": "update_restart", "when": when.get(m, f"tonight {22 + i}:00"), "services": (services or {}).get(m, {}), "why": "w"} for i, m in enumerate(busy)]
    out += [{"machine": m, "do": "update", "when": "tonight 23:30", "services": {}, "why": "w"} for m in by_hand]
    return out + [{"machine": m, "do": "wait", "when": "", "services": {}, "why": "w"} for m in NAMES if m not in busy and m not in by_hand]


def debate(plan_steps, safeguards=(), agree=True, machines=None):
    d = Debate.open(Store(":memory:"), "d1", "How?", machines or MACHINES, max_rounds=1)
    for m in NAMES:
        d.say(m, {"say": "s", "facts": ["f"]})
    for m in NAMES:
        d.say(m, {"say": "s", "plan": {"steps": plan_steps, "safeguards": list(safeguards)}, "cites": ["rack1.1"]})
    for m in NAMES:
        d.say(m, {"say": "s", "points": []})
    for i, m in enumerate(NAMES):
        d.say(m, {"say": "s", "vote": "rack1" if agree or i % 2 else "vps1"})
    return d


def day(text, person=None, scenario="clean"):
    store = Store(":memory:")
    res = run_sim(scenario, lambda m: ScriptedModel("clean"), cfg=loads(text), store=store, run="r", person=person)
    return res, store.messages("r")


GUARDS = [{"before": "vps1", "what": "A copy of its data exists elsewhere."}, "Before rack1: its environments are free.", {"before": None, "what": NOTE}]


class PatchDay(unittest.TestCase):
    def test_the_day_follows_the_plan_and_waits_for_what_the_person_confirms(self):
        d = debate(steps("rack1", "vps1"), GUARDS)
        text, told = carry(d, DEFAULT_CONFIG, utc_offset=16)  # 22:00 and 23:00 there are 06:00 and 07:00 UTC
        self.assertIn(f"- {NOTE}", told)
        cfg = loads(text)
        self.assertEqual((cfg.slotted, cfg.rules.last_slots, [cfg.machine(m).start for m in cfg.slotted]), (["rack1", "vps1"], ["rack1", "vps1"], ["06:00", "07:00"]))
        self.assertIn("1. rack1: update and restart, tonight 22:00. w", cfg.rules.agreed_plan)
        self.assertIn(NOTE, cfg.rules.agreed_plan)
        res, log = day(text)
        self.assertEqual(res.outcome, "done", res.stop_reason)
        self.assertEqual([m["from"] for m in log if m["type"] == "going_down"], ["rack1", "vps1"])
        at = {m["from"]: m["at"][11:16] for m in log if m["type"] == "going_down"}
        self.assertGreaterEqual(at["rack1"], "05:59")
        self.assertGreaterEqual(at["vps1"], "06:59")
        asked = [m for m in log if m["type"] == "help" and m["data"].get("reason") == "condition"]
        self.assertEqual([(m["data"]["machine"], m["body"].split(": ")[1].split(".")[0]) for m in asked],
                         [("vps1", "A copy of its data exists elsewhere"), ("rack1", "its environments are free")])
        approved = next(m for m in log if m["type"] == "approved")
        self.assertEqual(asked[0]["ts"], approved["ts"])  # asked at once, not when the slot opens
        brief = next(m for m in log if m["type"] == "approve_request")["body"]
        self.assertIn("Before vps1 starts you will be asked to confirm: A copy of its data", brief)
        self.assertFalse([m for m in log if m["type"] in ("survey", "propose", "going_down") and m["from"] in ("rack2", "rack-laptop", "ms1")])

    def test_a_machine_does_not_start_until_its_condition_is_confirmed(self):
        text, _ = carry(debate(steps("rack1", "vps1"), GUARDS), DEFAULT_CONFIG, utc_offset=16)
        late = 9 * 3600  # hours after midnight at which the person answers about vps1

        class Slow(AutoPerson):
            def act(self):
                held = [m for m in self.channel.read("person", after=self.last_id, wait=0.0, limit=100000)
                        if m["type"] == "help" and m["data"].get("reason") == "condition" and m["data"]["machine"] == "vps1"]
                out = super().act() if not held or self.channel.clock() % 86400 >= late else False
                self.wake_at = None
                if held and self.channel.clock() % 86400 < late:
                    self.wake_at = self.channel.clock() - self.channel.clock() % 86400 + late
                    for m in self.channel.read("person", after=self.last_id, wait=0.0, limit=100000):  # everything but vps1's question
                        if m["type"] == "help" and m["id"] in self.channel.state()["help_open"] and m not in held:
                            self.channel.post({"type": "answer", "to": ["all"], "re": m["id"], "body": "ok",
                                               "data": {"decision": "confirmed" if m["data"]["reason"] == "condition" else "wait"}}, "person")
                            out = True
                return out
        res, log = day(text, Slow)
        self.assertEqual(res.outcome, "done", res.stop_reason)
        down = {m["from"]: m for m in log if m["type"] == "going_down"}
        self.assertLess(down["rack1"]["ts"] % 86400, late)
        self.assertGreaterEqual(down["vps1"]["ts"] % 86400, late)

    def test_a_condition_that_is_not_met_leaves_the_machine_out_and_the_day_goes_on(self):
        text, _ = carry(debate(steps("rack1", "vps1", "rack2", when={"rack2": "tonight 23:30"}), GUARDS + [{"before": "vps1", "what": "The owner is awake."}]), DEFAULT_CONFIG, utc_offset=16)

        class No(AutoPerson):
            def act(self):
                acted = False
                for m in self.channel.read("person", after=self.last_id, wait=0.0, limit=100000):
                    if m["type"] == "help" and m["data"].get("machine") == "vps1" and m["id"] in self.channel.state()["help_open"]:
                        out = self.channel.post({"type": "answer", "to": ["all"], "re": m["id"], "body": "no copy", "data": {"decision": "skip"}}, "person")
                        assert out["accepted"], out
                        acted = True
                return super().act() or acted
        res, log = day(text, No)
        self.assertEqual([m["from"] for m in log if m["type"] == "going_down"], ["rack1", "rack2"])
        self.assertEqual(len([m for m in log if m["type"] == "answer" and m["data"].get("decision") == "skip"]), 1)  # the other question about vps1 closed itself

    def test_the_hub_refuses_an_agent_that_drifts_from_the_plan(self):
        text, _ = carry(debate(steps("rack1", "vps1"), GUARDS), DEFAULT_CONFIG, utc_offset=16)
        ch = helpers.Channel(loads(text), Store(":memory:"), "r", clock=lambda: 1.8e9)

        def post(who, kind, **data):
            return ch.post({"type": kind, "to": ["all"], "body": "b", "data": data}, who)

        def rule(r):
            return r["message"]["data"]["rule"]
        self.assertEqual(rule(post("vps1", "propose", slot=1, start="07:00")), "fixed_slot")
        self.assertEqual(rule(post("vps1", "propose", slot=2, start="03:00")), "fixed_start")
        self.assertEqual(rule(post("vps1", "propose", slot=2)), "fixed_start")
        self.assertTrue(post("vps1", "propose", slot=2, start="07:00")["accepted"])
        self.assertTrue(post("rack1", "propose", slot=1, start="06:00")["accepted"])
        v = ch.state()["version"]
        for m in ("rack1", "vps1"):
            post(m, "agree", version=v)
        self.assertTrue(ch.post({"type": "approved", "to": ["all"], "body": "", "data": {"version": v}}, "person")["accepted"])
        self.assertEqual(rule(post("rack1", "going_down")), "condition")
        ask = next(h for h in ch.state()["helps"] if h["machine"] == "rack1")
        self.assertEqual(help_decisions(ask["reason"]), ("confirmed", "skip"))
        self.assertFalse(ch.post({"type": "answer", "to": ["all"], "re": ask["id"], "body": "x", "data": {"decision": "wait"}}, "person")["accepted"])
        self.assertTrue(ch.post({"type": "answer", "to": ["all"], "re": ask["id"], "body": "x", "data": {"decision": "confirmed"}}, "person")["accepted"])
        self.assertTrue(post("rack1", "going_down")["accepted"])  # it is 08:00 UTC, after its start

    def test_a_service_goes_where_the_plan_sends_it(self):
        base = SERVICE_CONFIGS["service-migration"]
        svc = {s["name"]: s["home"] for s in _loads(base)["service"]}
        machines = {m: {"facts": ["x"], "services": [{"name": s, "can_go": ["rack2", "rack-laptop"]} for s, h in svc.items() if h == m]} for m in NAMES}
        for fate, to in (("to:rack-laptop", "rack-laptop"), ("down", None)):
            d = debate(steps("rack2", services={"rack2": {"env-faas": fate}}), machines=machines)
            text, _ = carry(d, base, utc_offset=16)
            self.assertEqual({s.name: s.move_to for s in loads(text).services}["env-faas"], to or "down")
            res, log = day(text, scenario="service-migration")
            self.assertEqual(res.outcome, "done", res.stop_reason)
            self.assertEqual([m["data"]["to"] for m in log if m["type"] == "move_service" and m["from"] == "rack2"], [to] if to else [])
            self.assertTrue(all(m["at"][11:16] >= "05:59" for m in log if m["type"] in ("move_service", "going_down")))  # 22:00 there

    def test_services_do_not_leave_before_the_agreed_start(self):
        base = SERVICE_CONFIGS["service-migration"]
        svc = {s["name"]: s["home"] for s in _loads(base)["service"]}
        machines = {m: {"facts": ["x"], "services": [{"name": s, "can_go": ["rack-laptop"]} for s, h in svc.items() if h == m and h == "rack2"]} for m in NAMES}
        text, _ = carry(debate(steps("rack2", services={"rack2": {"env-faas": "to:rack-laptop"}}), machines=machines), base, utc_offset=16)
        clock = [1.8e9 - 1.8e9 % 86400 + 4 * 3600]  # 04:00 UTC; the plan starts at 06:00
        ch = helpers.Channel(loads(text), Store(":memory:"), "r", clock=lambda: clock[0])

        def post(who, kind, **data):
            return ch.post({"type": kind, "to": ["all"], "body": "b", "data": data}, who)
        post("rack2", "propose", slot=1, start="06:00")
        v = ch.state()["version"]
        post("rack2", "agree", version=v)
        ch.post({"type": "approved", "to": ["all"], "body": "", "data": {"version": v}}, "person")
        self.assertEqual(ch.state()["targets"]["env-faas"], ["rack-laptop"])  # known in advance, so nobody is asked for a way out
        early = post("rack2", "move_service", service="env-faas", to="rack-laptop")
        self.assertEqual(early["message"]["data"]["rule"], "move_early")
        clock[0] += 2 * 3600
        self.assertTrue(post("rack2", "move_service", service="env-faas", to="rack-laptop")["accepted"])


class Refusals(unittest.TestCase):
    def test_what_relay_cannot_carry_out_it_says(self):
        _, told = carry(debate(steps("rack1", by_hand=["rack-laptop"])), DEFAULT_CONFIG, utc_offset=16)
        self.assertTrue(any("rack-laptop: NOT carried out" in t for t in told))
        for why, plan in (("12 hours", steps("rack1", when={"rack1": "Saturday 10:00"})), ("before the machine", steps("rack1", "vps1", when={"vps1": "tonight 21:00"})),
                          ("nothing to carry out", steps())):
            with self.assertRaisesRegex(ValueError, why):
                carry(debate(plan), DEFAULT_CONFIG, utc_offset=16)
        moves = {**MACHINES, "rack1": {"facts": ["x"], "services": [{"name": "portal", "can_go": ["rack2"]}]}}
        with self.assertRaisesRegex(ValueError, "cannot move it"):
            carry(debate(steps("rack1", services={"rack1": {"portal": "to:rack2"}}), machines=moves), DEFAULT_CONFIG, utc_offset=16)

    def test_a_date_beside_today_is_today(self):
        d = debate(steps("rack1", when={"rack1": "today, Friday 25 December, 22:00 PST"}))
        self.assertEqual(loads(carry(d, DEFAULT_CONFIG, utc_offset=-8)[0]).machine("rack1").start, "06:00")

    def test_without_agreement_the_person_chooses(self):
        d = debate(steps("rack1"), agree=False)
        self.assertFalse(d.outcome["agreed"])
        with self.assertRaisesRegex(ValueError, "choose one with --plan"):
            carry(d, DEFAULT_CONFIG, utc_offset=16)
        self.assertEqual(loads(carry(d, DEFAULT_CONFIG, "vps1", 16)[0]).slotted, ["rack1"])

    def test_a_plan_needs_clock_times_and_conditions_on_machines_that_are_updated(self):
        with self.assertRaisesRegex(Refused, "clock time"):
            debate(steps("rack1", when={"rack1": "soon"}))
        with self.assertRaisesRegex(Refused, "machine that is updated"):
            debate(steps("rack1"), [{"before": "ms1", "what": "x"}])
        self.assertEqual((utc_of("tonight 17:30 PST", -8), utc_of("22:45", -8)), ("01:30", "06:45"))
        with self.assertRaises(ConfigError):
            loads(DEFAULT_CONFIG + '\n[[condition]]\nbefore = "nobody"\ntext = "x"\n')
        self.assertEqual(_loads(dump(_loads(DEFAULT_CONFIG))), _loads(DEFAULT_CONFIG))


if __name__ == "__main__":
    unittest.main()
