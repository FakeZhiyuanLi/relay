"""Services that fail after a machine's change (first real run, 2026-12-25: the outside checks passed while a unit on
rack2 had crashed at boot). The agent compares the failed services with those from before its change and asks the
person before it posts back."""

import subprocess
import unittest
from unittest import mock

from test_agent_facts import Base, FakeDriver, answer, post

from relay import drivers, report
from relay.agent import _trim
from relay.config import loads
from helpers import FIVE

OK = {"up": True, "pending": 0, "reboot_required": False, "changed": True}


class BackGate(Base):
    def setUp(self):
        super().setUp()
        self.approve()

    def updated(self, before, now, **apply):
        """rack2 in its slot: applied and rebooted, with these services failed before and now."""
        drv = FakeDriver(status={**OK, "reboot_required": True, "failed_services": before},
                         lst={"count": 4, "reboot_required": False, "failed_services": before},
                         apply={"ok": True, "applied": 4, "reboot_required": True, "failed_services_before": before, **apply},
                         manager="dnf", dry_run=False)
        a = self.agent("rack2", drv)
        self.turn(a, answer("list_updates"))
        self.turn(a, post("going_down", "start"))
        self.turn(a, answer("apply_updates"))
        self.turn(a, answer("reboot"))
        a = self.agent("rack2", drv)  # the reboot ended the process: the new one knows what the hub logged
        drv.st = {**OK, "failed_services": now}
        return a, drv

    def test_a_service_that_was_failed_before_does_not_hold_back_the_machine(self):
        a, _ = self.updated(["old.service"], ["old.service"])
        self.assertTrue(self.turn(a, post("back", "up"))["accepted"])
        self.assertNotIn("failed_services", self.messages("back", "rack2")[-1]["data"])

    def test_a_newly_failed_service_waits_for_the_person_who_keeps_the_updates(self):
        a, _ = self.updated(["old.service"], ["incus-startup.service", "old.service"])
        self.refused(a, post("back", "all good"), "incus-startup.service")
        self.assertEqual(self.messages("back", "rack2"), [])
        self.assertTrue(self.turn(a, post("help", "What now?", {"failed_services": ["none"]}, to=["person"]))["accepted"])
        h = self.messages("help", "rack2")[-1]
        self.assertEqual(h["data"]["failed_services"], ["incus-startup.service"])
        self.assertIn("incus-startup.service", h["body"])
        self.refused(a, post("back", "all good"), "incus-startup.service")  # asked is not answered
        self.s.ok("person", "answer", re=h["id"], body="keep the updates")
        self.assertTrue(self.turn(a, post("back", "up"))["accepted"])
        back = self.messages("back", "rack2")[-1]
        self.assertEqual(back["data"]["failed_services"], ["incus-startup.service"])
        self.assertIn("kept by the person: incus-startup.service", back["body"])
        d = report.collect(self.cfg, self.ch.store, "test")
        self.assertEqual(d["failed_services"], {"rack2": ["incus-startup.service"]})
        self.assertIn("SERVICES FAILED SINCE THE UPDATE", report.render(self.cfg, self.ch.store, "test"))
        self.assertIn("services failed since the update on rack2", report.summary_line(d))

    def test_an_answer_to_a_help_about_something_else_does_not_count(self):
        a, drv = self.updated([], [])
        self.turn(a, post("help", "The disk is slow.", to=["person"]))
        self.s.ok("person", "answer", re=self.messages("help", "rack2")[-1]["id"], body="go on")
        drv.st["failed_services"] = ["nginx.service"]
        self.refused(a, post("back", "up"), "nginx.service")

    def test_another_service_that_fails_after_the_answer_is_asked_about_too(self):
        a, drv = self.updated([], ["a.service"])
        self.turn(a, post("help", "?", to=["person"]))
        self.s.ok("person", "answer", re=self.messages("help", "rack2")[-1]["id"], body="keep")
        drv.st["failed_services"] = ["a.service", "b.service"]
        self.refused(a, post("back", "up"), "b.service")

    def test_a_service_that_recovers_needs_no_answer(self):
        a, drv = self.updated([], ["slow.service"])
        self.refused(a, post("back", "up"), "slow.service")
        drv.st["failed_services"] = []
        self.assertTrue(self.turn(a, post("back", "up"))["accepted"])

    def test_the_person_can_choose_a_rollback(self):
        a, drv = self.updated([], ["nginx.service"])
        self.turn(a, post("help", "?", to=["person"]))
        self.s.ok("person", "answer", re=self.messages("help", "rack2")[-1]["id"], body="roll back")
        self.assertTrue(self.turn(a, post("rollback", "as the person asked"))["accepted"])
        self.turn(a, answer("list_updates"))  # a list made now names nginx: it is not the state from before
        self.assertTrue(self.turn(a, answer("rollback"))["result"]["ok"])
        self.refused(a, post("back", "up"), "nginx.service")  # still failed on the old packages: said again
        drv.st["failed_services"] = []
        self.assertTrue(self.turn(a, post("back", "up"))["accepted"])
        self.assertEqual(self.messages("back", "rack2")[-1]["data"]["change"], "rolled_back")

    def test_back_waits_until_the_boot_is_over(self):
        a, drv = self.updated([], [])
        drv.st["starting"] = True
        self.refused(a, post("back", "up"), "still starting")
        del drv.st["starting"]
        self.assertTrue(self.turn(a, post("back", "up"))["accepted"])

    def test_services_that_could_not_be_checked_are_said_so(self):
        a, drv = self.updated([], [])
        drv.st = {**OK, "failed_services_unknown": True}
        self.assertTrue(self.turn(a, post("back", "up"))["accepted"])
        self.assertIn("its services could not be checked", self.messages("back", "rack2")[-1]["body"])

    def test_packages_left_out_are_named_in_the_back(self):
        a, _ = self.updated([], [], held=[{"name": "warp-terminal", "reason": "its signature"}])
        self.turn(a, post("back", "up"))
        back = self.messages("back", "rack2")[-1]
        self.assertEqual((back["data"]["held"], back["data"]["held_packages"][0]["name"]), (1, "warp-terminal"))
        self.assertIn("left out: warp-terminal", back["body"])


class Records(unittest.TestCase):
    def test_a_long_result_keeps_what_the_gate_compares(self):
        out = _trim({"ok": True, "packages": [{"name": "x" * 50}] * 80, "failed_services_before": ["a.service"]})
        self.assertEqual((out["failed_services_before"], out["truncated"], "packages" in out), (["a.service"], True, False))


class Driver(unittest.TestCase):
    def real(self):
        with mock.patch.object(drivers, "detect_manager", return_value="dnf"):
            return drivers.RealDriver("rack2", loads(FIVE), dry_run=False)

    def systemctl(self, system="", user="", rc=0, state="running"):
        def run(argv, timeout=120.0):
            if argv[:1] != ["systemctl"]:
                return subprocess.CompletedProcess(argv, 1, "", "")
            if "is-system-running" in argv:
                return subprocess.CompletedProcess(argv, 0 if state == "running" else 1, state + "\n", "")
            return subprocess.CompletedProcess(argv, rc, user if "--user" in argv else system, "")
        return mock.patch.object(drivers, "_run", run)

    def test_system_and_user_services_are_named_apart(self):
        with self.systemctl("incus-startup.service loaded failed failed Incus\n", "x.service loaded failed failed X\n"):
            self.assertEqual(drivers.failed_services(), ["incus-startup.service", "user:x.service"])

    def test_no_answer_is_unknown_not_none_failed(self):
        with self.systemctl(rc=1):
            self.assertIsNone(drivers.failed_services())

    def test_the_apply_records_what_was_failed_before_it(self):
        d = self.real()
        order = []
        with mock.patch.object(drivers, "failed_services", side_effect=lambda: order.append("asked") or ["a.service"]), \
                mock.patch.object(d, "_change", side_effect=lambda sub: order.append(sub) or {"ok": True, "applied": 1}):
            self.assertEqual(d.apply_updates()["failed_services_before"], ["a.service"])
        self.assertEqual(order, ["asked", "apply"])

    def test_a_real_status_carries_the_failed_services_and_a_dry_one_does_not(self):
        d = self.real()
        with mock.patch.object(drivers, "failed_services", return_value=None), \
                mock.patch.object(drivers, "still_starting", return_value=True), \
                mock.patch.object(drivers, "probe_guests", return_value={"guests": [], "guests_unknown": []}):
            res = d._status_extras({})
            self.assertTrue(res["failed_services_unknown"] and res["starting"])
            d.dry_run = True
            self.assertFalse({"failed_services", "failed_services_unknown", "starting"} & set(d._status_extras({})))

    def test_a_boot_is_waited_for_only_so_long(self):
        with self.systemctl(state="starting"), mock.patch.object(drivers.time, "time", return_value=1000.0):
            with mock.patch.object(drivers, "boot_time", return_value=960.0):
                self.assertTrue(drivers.still_starting())
            with mock.patch.object(drivers, "boot_time", return_value=1000.0 - drivers.STARTING_MAX_S - 1):
                self.assertFalse(drivers.still_starting())


if __name__ == "__main__":
    unittest.main()
