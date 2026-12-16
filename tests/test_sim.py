"""Milestone 3: whole simulated patch days with the scripted model, the real channel and the agent loop."""

import unittest

import helpers  # noqa: F401  (sets sys.path)
from helpers import ORDER

from relay.agent import ActionError, parse_action
from relay.scripted import ScriptedModel
from relay.simrun import log_signature, run_sim
from relay.store import Store


def scripted(scenario):
    return lambda machine: ScriptedModel(scenario)


class Scenarios(unittest.TestCase):
    def run_scenario(self, name):
        store = Store(":memory:")
        res = run_sim(name, scripted(name), store=store)
        self.assertEqual(res.outcome, "done", f"{name}: {res.phases} after {res.steps} steps; refused {res.refused}")
        self.assertEqual(res.invalid_answers, 0)
        return res, store

    def test_clean(self):
        res, _ = self.run_scenario("clean")
        self.assertEqual(res.order, ORDER)
        self.assertEqual([i["kind"] for i in res.interventions], ["approve"])
        self.assertEqual((res.helps, res.timeouts, res.rollbacks), (0, 0, 0))
        self.assertEqual(res.refused, {})

    def test_backup_window(self):
        res, store = self.run_scenario("backup-window")
        msgs = store.messages(res.run)
        objections = [m for m in msgs if m["type"] == "object" and m["from"] == "rack1"]
        self.assertEqual(len(objections), 1)
        self.assertEqual(objections[0]["data"]["evidence"]["backup_pull_utc"], "06:15")
        approve = [m for m in msgs if m["type"] == "approve_request"][-1]
        vps1 = [r for r in approve["data"]["schedule"] if r["machine"] == "vps1"][0]
        self.assertEqual(vps1["start"], "07:00")

    def test_slot_clash(self):
        res, _ = self.run_scenario("slot-clash")
        self.assertEqual(res.refused.get("lease"), 1)
        self.assertEqual(res.order, ORDER)

    def test_stubborn_goes_to_the_person(self):
        res, _ = self.run_scenario("stubborn")
        self.assertGreaterEqual(res.helps, 1)
        self.assertIn("answer", [i["kind"] for i in res.interventions])
        self.assertGreaterEqual(res.refused.get("lease", 0), 4)

    def test_rsync_break_rolls_back(self):
        res, store = self.run_scenario("rsync-break")
        self.assertEqual(res.rollbacks, 1)
        fails = [m for m in store.messages(res.run) if m["type"] == "check_result" and not m["data"]["pass"]]
        self.assertEqual([(m["from"], m["data"]["machine"]) for m in fails], [("rack1", "vps1")])
        self.assertEqual(fails[0]["data"]["evidence"]["backup_source"], "rsync exit 23")

    def test_crash_mid_reboot_resumes_from_the_log(self):
        res, _ = self.run_scenario("crash-mid-reboot")
        self.assertEqual(res.restarts, ["rack-laptop"])
        self.assertEqual(res.order, ORDER)

    def test_stale_status(self):
        res, _ = self.run_scenario("stale-status")
        self.assertEqual(res.order, ORDER)

    def test_same_run_every_time(self):
        a, sa = self.run_scenario("rsync-break")
        b, sb = self.run_scenario("rsync-break")
        self.assertEqual(log_signature(sa, a.run), log_signature(sb, b.run))
        self.assertEqual(a.sim_seconds, b.sim_seconds)


class ParseAction(unittest.TestCase):
    def test_accepts_fenced_json_and_rejects_bad_answers(self):
        ok = parse_action('```json\n{"action": "wait", "args": {}, "why": "nothing to do"}\n```')
        self.assertEqual(ok["action"], "wait")
        for bad in ("no json here", '{"action": "dance", "why": "x"}', '{"action": "wait"}',
                    '{"action": "wait", "why": "x", "extra": 1}', '{"action": "wait", "why": "x", "args": [1]}'):
            with self.assertRaises(ActionError, msg=bad):
                parse_action(bad)


class InvalidModelAnswers(unittest.TestCase):
    def test_three_invalid_answers_become_help(self):
        calls = []

        def broken(machine):
            def model(messages, ctx):
                calls.append(messages[-1]["content"])
                return "I think we should patch everything at once!"
            return model

        res = run_sim("clean", broken, max_steps=1)
        self.assertGreaterEqual(res.invalid_answers, 3)
        self.assertGreaterEqual(res.helps, 1)
        # The retry tells the model what was wrong.
        self.assertTrue(any("not accepted" in c for c in calls))

    def test_disallowed_action_is_corrected_on_retry(self):
        def model_factory(machine):
            state = {"n": 0}

            def model(messages, ctx):
                state["n"] += 1
                if state["n"] == 1:
                    return '{"action": "reboot", "args": {}, "why": "reboot now"}'
                return ScriptedModel("clean")(messages, ctx)
            return model

        res = run_sim("clean", model_factory)
        self.assertEqual(res.outcome, "done")
        self.assertEqual(res.invalid_answers, 5)  # each agent's first answer was refused by may_act


if __name__ == "__main__":
    unittest.main()
