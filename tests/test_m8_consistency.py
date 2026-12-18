"""The last two consistency gaps of the m8 review: `relay status` and the runtime's own help name the same guests
(and the same stopped/running wording) as the agent's gate and help."""
import unittest

import helpers  # noqa: F401  (puts the repo on sys.path)
import test_agent_facts as taf
import test_m8_low as t8
from relay import cli, rules
from relay.channel import replay_state


class StatusFollowsTheHelp(t8.GuestsStopped):
    def test_status_says_seen_at_the_survey_after_the_guests_stopped(self):
        self.stop_and_relist()
        self.refused(self.a, taf.post("going_down", "start"), "seen at the survey")
        v = self.ch.state()["approved"]
        self.turn(self.a, taf.post("help", rules.guests_text("rack2", ["incus:web1"], v, approved=True, stopped=True),
                                   to=["person"]))
        st = self.ch.state()
        helps = [h for h in st.get("helps") or [] if h.get("machine") == "rack2"]
        self.assertTrue(helps and helps[-1].get("guests_stopped") is True, st.get("helps"))
        line = cli.reboot_blocked_line(st)
        self.assertIn("seen at the survey", line)
        self.assertNotIn("touch /var/lib/relay-priv/allow-reboot before", line)
        self.assertNotIn("running guests on rack2", line)


class RuntimeHelpCarriesTheGuests(taf.Base):
    def test_invalid_answers_help_names_the_live_guests(self):
        drv = taf.FakeDriver(status={"up": True, "pending": 3, "reboot_required": False, "changed": False,
                                     "guests": ["incus:db"]},
                             lst={"count": 3, "manager": "dnf", "guests": []}, manager="dnf")
        self.s.ok("rack2", "survey", data={"manager": "dnf", "updates": 3, "guests": [], "dry_run": False})
        a = self.agent("rack2", drv)
        self.approve()
        self.turn(a, *[taf.post("going_down", "start")] * 3)
        h = self.messages("help", "rack2")[-1]
        self.assertIn("invalid answers", h["body"])
        self.assertEqual((h.get("data") or {}).get("guests"), ["incus:db"])
        st = self.ch.state()
        entry = [x for x in st.get("helps") or [] if x.get("id") == h["id"]]
        self.assertEqual(entry and entry[0].get("guests"), ["incus:db"])
        self.assertIn("(incus:db)", cli.guests_text(st, "rack2"))


class ReplayKeepsHelpGuests(taf.Base):
    def test_replay_gives_the_same_helps(self):
        drv = taf.FakeDriver(status={"up": True, "pending": 3, "reboot_required": False, "changed": False,
                                     "guests": ["incus:db"]},
                             lst={"count": 3, "manager": "dnf", "guests": []}, manager="dnf")
        self.s.ok("rack2", "survey", data={"manager": "dnf", "updates": 3, "guests": [], "dry_run": False})
        a = self.agent("rack2", drv)
        self.approve()
        self.turn(a, *[taf.post("going_down", "start")] * 3)
        live = self.ch.state().get("helps")
        replayed = replay_state(self.ch.cfg, self.ch.store.messages(self.ch.run)).get("helps")
        self.assertTrue(any(x.get("guests") for x in replayed or []), replayed)
        self.assertEqual(live, replayed)


if __name__ == "__main__":
    unittest.main()
