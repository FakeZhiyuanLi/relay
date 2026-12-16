"""relay-priv (tools/relay-priv): the root helper, tested with a fake host that scripts every tool's answer.

The real thing runs as root through sudo on the Linux machines; docs/RELAY-PRIV.md has its rules. These tests
cover its logic: planning, staging and verifying the installed versions, apply, rollback, the transaction's
states, and what it refuses. The rehearsal on throwaway containers covers the real package managers.
"""

import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import shutil
import stat
import tarfile
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PRIV = os.path.join(os.path.dirname(HERE), "tools", "relay-priv")


def load():
    loader = importlib.machinery.SourceFileLoader("relay_priv", PRIV)
    spec = importlib.util.spec_from_loader("relay_priv", loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


rp = load()


class FakeHost(rp.Host):
    """Scripted tools: `answers` maps a tuple prefix of argv to a Result, or to a function(argv) -> Result.
    Files outside the state directory live in `files` (path -> bytes), symlinks in `links`."""

    def __init__(self):
        self.tmp = tempfile.mkdtemp()
        sd = os.path.join(self.tmp, "state")
        os.mkdir(sd, 0o700)
        super().__init__(sd)
        self.answers = {}
        self.calls = []
        self.files = {}
        self.links = {}
        self.modes = {}
        self.remote = {}  # url -> bytes
        self.boot = "boot-1"
        self.tools = {"apt-get", "dpkg", "dpkg-query", "dpkg-deb", "apt-mark", "systemctl", "systemd-run", "pgrep"}

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def log(self, text):
        pass

    def run(self, argv, timeout=600, stdout_path="", text=True):
        self.calls.append(list(argv))
        best = None
        for key, ans in self.answers.items():
            if tuple(argv[: len(key)]) == key and (best is None or len(key) > len(best[0])):
                best = (key, ans)
        if best is None:
            return rp.Result(0, "", "")
        ans = best[1]
        res = ans(argv) if callable(ans) else ans
        if stdout_path:
            with open(stdout_path, "wb") as f:
                f.write(res.out if isinstance(res.out, bytes) else res.out.encode())
            return rp.Result(res.rc, "", res.err)
        return res

    def fetch_http_checked(self, url, path, algo, digest):
        raise rp.Fail("no network in tests")

    def fetch(self, url, path, hosts):
        if url not in self.remote:
            raise rp.urllib.error.URLError("404")
        with open(path, "wb") as f:
            f.write(self.remote[url])
        return hashlib.sha256(self.remote[url]).hexdigest()

    def read(self, path):
        if path in self.files:
            return self.files[path]
        with open(path, "rb") as f:
            return f.read()

    def lstat(self, path):
        if path in self.modes:
            return os.stat_result((self.modes[path], 0, 0, 1, 0, 0, 0, 0, 0, 0))
        raise FileNotFoundError(path)

    def readlink(self, path):
        if path in self.links:
            return self.links[path]
        raise FileNotFoundError(path)

    def exists(self, path):
        return path in self.files or os.path.lexists(path)

    def which(self, name):
        return name in self.tools

    def boot_id(self):
        return self.boot

    def uname_r(self):
        return "6.8.0-151-generic"

    def system(self):
        return "Linux"


def tar_bytes(members):
    """members: list of (name, kind, data_or_target, mode)."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for name, kind, data, mode in members:
            ti = tarfile.TarInfo(name)
            ti.mode = mode
            if kind == "file":
                ti.size = len(data)
                t.addfile(ti, io.BytesIO(data))
            elif kind == "sym":
                ti.type = tarfile.SYMTYPE
                ti.linkname = data
                t.addfile(ti)
            elif kind == "dir":
                ti.type = tarfile.DIRTYPE
                t.addfile(ti)
    return buf.getvalue()


def md5(b):
    return hashlib.md5(b).hexdigest()


class DebFixture:
    """An installed package `sudo` 1.0 and a matching deb, as dpkg-deb and dpkg-query would show them."""

    def __init__(self, host, name="sudo", version="1.0", arch="amd64"):
        self.h, self.name, self.version, self.arch = host, name, version, arch
        self.binary = b"\x7fELF sudo binary"
        self.conf = b"root ALL=(ALL) ALL\n"
        self.postinst = b"#!/bin/sh\nexit 0\n"
        self.md5sums = f"{md5(self.binary)}  usr/bin/sudo\n".encode()
        info = os.path.join(host.tmp, "info")
        os.makedirs(info, exist_ok=True)
        self.info = info
        host.files[f"{info}/{name}.md5sums"] = self.md5sums
        host.files[f"{info}/{name}.postinst"] = self.postinst
        host.modes["/usr/bin/sudo"] = stat.S_IFREG | 0o4755
        host.links["/usr/bin/sudoedit"] = "sudo"
        self.data = [("./", "dir", None, 0o755), ("./usr/bin/sudo", "file", self.binary, 0o4755),
                     ("./usr/bin/sudoedit", "sym", "sudo", 0o777), ("./etc/sudoers", "file", self.conf, 0o440)]
        self.ctl = [("./control", "file", b"Package: sudo\n", 0o644), ("./md5sums", "file", self.md5sums, 0o644),
                    ("./postinst", "file", self.postinst, 0o755), ("./conffiles", "file", b"/etc/sudoers\n", 0o644)]
        self.fields = {"Package": name, "Version": version, "Architecture": arch}
        self.install()

    def install(self):
        h, info = self.h, self.info
        h.answers[("dpkg-query", "--control-path")] = lambda argv: rp.Result(
            0 if os.path.join(info, f"{self.name}.{argv[3]}") in h.files else 1,
            os.path.join(info, f"{self.name}.{argv[3]}") + "\n" if os.path.join(info, f"{self.name}.{argv[3]}") in h.files else "")
        h.answers[("dpkg-query", "-W", "-f", "${Conffiles}")] = rp.Result(0, f" /etc/sudoers {md5(self.conf)}\n")
        h.answers[("dpkg-deb", "-f")] = lambda argv: rp.Result(0, self.fields[argv[3]] + "\n")
        h.answers[("dpkg-deb", "--ctrl-tarfile")] = lambda argv: rp.Result(0, tar_bytes(self.ctl))
        h.answers[("dpkg-deb", "--fsys-tarfile")] = lambda argv: rp.Result(0, tar_bytes(self.data))

    def deb(self):
        path = os.path.join(self.h.tmp, "x.deb")
        with open(path, "wb") as f:
            f.write(b"deb")
        return path


class VerifyDeb(unittest.TestCase):
    def setUp(self):
        self.h = FakeHost()
        self.d = DebFixture(self.h)

    def tearDown(self):
        self.h.cleanup()

    def check(self):
        return rp.verify_deb(self.h, self.d.deb(), "sudo", "1.0", "amd64")

    def test_an_identical_deb_passes(self):
        self.assertEqual(self.check(), [])

    def test_a_changed_maintainer_script_fails(self):
        self.d.ctl[2] = ("./postinst", "file", b"#!/bin/sh\ntouch /root/x\n", 0o755)
        self.assertIn("control member postinst differs from the installed one", self.check())

    def test_a_changed_conffile_fails(self):
        self.d.data[3] = ("./etc/sudoers", "file", b"evil ALL=(ALL) NOPASSWD: ALL\n", 0o440)
        self.assertIn("conffile ./etc/sudoers differs from what dpkg recorded", self.check())

    def test_an_unlisted_file_fails(self):
        self.d.data.append(("./etc/cron.d/x", "file", b"* * * * * root sh\n", 0o644))
        self.assertIn("file ./etc/cron.d/x is not in md5sums or conffiles", self.check())

    def test_a_new_setuid_bit_fails(self):
        self.h.modes["/usr/bin/sudo"] = stat.S_IFREG | 0o755
        self.assertIn("file ./usr/bin/sudo has a setuid/setgid bit the installed file lacks", self.check())

    def test_a_moved_symlink_fails(self):
        self.d.data[2] = ("./usr/bin/sudoedit", "sym", "/tmp/evil", 0o777)
        self.assertIn("symlink ./usr/bin/sudoedit points elsewhere than the installed one", self.check())

    def test_a_changed_binary_fails(self):
        self.d.data[1] = ("./usr/bin/sudo", "file", b"other", 0o4755)
        self.assertIn("file ./usr/bin/sudo differs from md5sums", self.check())

    def test_a_missing_file_fails(self):
        del self.d.data[1]
        self.assertIn("1 md5sums entries are not in the deb", self.check())

    def test_wrong_version_fails_before_reading(self):
        self.d.fields["Version"] = "0.9"
        self.assertTrue(self.check()[0].startswith("field Version"))

    def test_a_package_without_md5sums_cannot_be_verified(self):
        del self.h.files[f"{self.d.info}/sudo.md5sums"]
        self.assertEqual(self.check(), ["the installed package has no md5sums: cannot verify"])


SIM = """Inst sudo [1.0] (1.1 Ubuntu:24.04/noble-security [amd64])
Inst libz3-4 (4.13.0-1 Ubuntu:24.04/noble [amd64])
Inst linux-image-6.8.0-160-generic (6.8.0-160.170 Ubuntu:24.04/noble-updates [amd64])
"""


class AptFlow(unittest.TestCase):
    def setUp(self):
        self.h = FakeHost()
        self.d = DebFixture(self.h)
        self.state = rp.State(self.h)
        self.installed = {"sudo": ("amd64", "1.0", "ii ")}
        self.h.answers[("apt-get", "-s")] = lambda argv: rp.Result(0, self.sim)
        self.sim = SIM
        self.h.answers[("dpkg-query", "-W", "-f", "${binary:Package}\t${Architecture}\t${Version}\t${db:Status-Abbrev}\n")] = \
            lambda argv: rp.Result(0, "".join(f"{n}\t{a}\t{v}\t{s}\n" for n, (a, v, s) in self.installed.items() if n in argv))
        self.repo_uri = "'http://archive.ubuntu.com/ubuntu/pool/main/s/sudo/sudo_1.0_amd64.deb' sudo_1.0_amd64.deb 3 SHA512:%s"
        self.deb = b"deb"
        self.h.answers[("apt-get", "download", "--print-uris")] = rp.Result(
            0, self.repo_uri % hashlib.sha512(self.deb).hexdigest() + "\n")
        self.apt = rp.Apt(self.h)
        self.h.fetch_http_checked = self._fetch_http

    def tearDown(self):
        self.h.cleanup()

    def _fetch_http(self, url, path, algo, digest):
        with open(path, "wb") as f:
            f.write(self.deb)
        if hashlib.new(algo.lower(), self.deb).hexdigest() != digest:
            raise rp.Fail("hash_mismatch")
        return hashlib.sha256(self.deb).hexdigest()

    def stage(self):
        txn = rp.new_txn(self.h, "apt")
        self.state.data["txn"] = txn
        self.apt.plan(txn)
        self.apt.stage(txn)
        return txn

    def test_the_plan_comes_from_apts_simulation(self):
        txn = rp.new_txn(self.h, "apt")
        self.apt.plan(txn)
        self.assertEqual(txn["plan"]["upgrade"], {"sudo": {"old": "1.0", "new": "1.1", "arch": "amd64"}})
        self.assertEqual(txn["plan"]["install"]["linux-image-6.8.0-160-generic"]["kernel"], True)
        self.assertEqual(txn["plan"]["install"]["libz3-4"]["kernel"], False)

    def test_staging_takes_the_repo_copy_when_its_hash_and_contents_match(self):
        txn = self.stage()
        self.assertEqual((txn["staged"]["sudo"]["source"], txn["held"]), ("repo-http", []))

    def test_a_repo_copy_with_the_wrong_hash_falls_back_to_launchpad(self):
        self.h.answers[("apt-get", "download", "--print-uris")] = rp.Result(0, self.repo_uri % ("0" * 128) + "\n")
        self.h.remote[rp.LAUNCHPAD + "sudo_1.0_amd64.deb"] = b"deb"
        txn = self.stage()
        self.assertEqual(txn["staged"]["sudo"]["source"], "launchpad")

    def test_a_package_with_no_verified_copy_is_held_and_the_rest_replanned(self):
        self.h.answers[("apt-get", "download", "--print-uris")] = rp.Result(100, "")
        seen = []

        def sim(argv):
            seen.append([c for c in self.h.calls if c[:2] == ["apt-mark", "hold"]])
            return rp.Result(0, SIM if len(seen) == 1 else SIM.split("\n", 1)[1])
        self.h.answers[("apt-get", "-s")] = sim
        txn = self.stage()
        self.assertEqual([x["name"] for x in txn["held"]], ["sudo"])
        self.assertNotIn("sudo", txn["plan"]["upgrade"])
        self.assertIn(["apt-mark", "hold", "sudo"], self.h.calls)
        self.assertIn(["apt-mark", "unhold", "sudo"], self.h.calls)  # the hold lasts only for the re-plan

    def test_apply_refuses_while_the_daily_upgrade_runs(self):
        txn = self.stage()
        self.h.answers[("systemctl", "is-active", "apt-daily-upgrade.service")] = rp.Result(0, "active\n")
        with self.assertRaises(rp.Fail) as e:
            self.apt.apply(txn, self.state)
        self.assertEqual(e.exception.code, "busy")

    def test_apply_stops_the_timers_and_done_starts_them_again(self):
        self.state.data["txn"] = self.stage()
        self.state.set_state("staged")
        self.h.answers[("systemctl", "is-active", "apt-daily.timer")] = rp.Result(0, "active\n")
        self.installed["sudo"] = ("amd64", "1.1", "ii ")
        out = rp.cmd_apply(self.h, self.state)
        self.assertTrue(out["ok"], out)
        self.assertIn(["systemctl", "stop", "apt-daily.timer"], self.h.calls)
        self.assertEqual(self.state.data["stopped_timers"], ["apt-daily.timer"])
        rp.cmd_done(self.h, self.state)
        self.assertIn(["systemctl", "start", "apt-daily.timer"], self.h.calls)
        self.assertEqual(self.state.txn["state"], "done")

    def test_apply_restages_when_the_plan_changed_since(self):
        self.state.data["txn"] = self.stage()
        self.state.set_state("staged")
        first = self.state.txn["id"]
        self.sim = SIM.replace("1.1", "1.2")
        self.installed["sudo"] = ("amd64", "1.2", "ii ")
        out = rp.cmd_apply(self.h, self.state)
        self.assertTrue(out["ok"], out)
        self.assertNotEqual(self.state.txn["id"], first)
        self.assertEqual(self.state.txn["plan"]["upgrade"]["sudo"]["new"], "1.2")

    def test_a_second_apply_is_refused_until_the_first_is_closed(self):
        self.state.data["txn"] = self.stage()
        self.state.set_state("applied")
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_apply(self.h, self.state)
        self.assertEqual(e.exception.code, "transaction_open")

    def test_rollback_installs_only_the_staged_files_offline_and_holds_them(self):
        self.state.data["txn"] = self.stage()
        self.state.set_state("applied")
        out = rp.cmd_rollback(self.h, self.state)
        call = [c for c in self.h.calls if c[:1] == ["apt-get"] and "install" in c][0]
        self.assertIn("Dir::Etc::SourceList=/dev/null", call)
        self.assertIn(self.state.txn["staged"]["sudo"]["file"], call)
        self.assertIn("libz3-4-", call)  # newly installed: removed
        self.assertNotIn("linux-image-6.8.0-160-generic-", call)  # a kernel is never removed
        self.assertEqual(out["kernel_reverted"], False)
        self.assertEqual(self.state.data["relay_holds"], ["sudo"])
        self.assertEqual(self.state.txn["state"], "rolled_back")

    def test_rollback_refuses_a_staged_file_that_changed(self):
        self.state.data["txn"] = self.stage()
        self.state.set_state("applied")
        with open(self.state.txn["staged"]["sudo"]["file"], "ab") as f:
            f.write(b"x")
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_rollback(self.h, self.state)
        self.assertEqual(e.exception.code, "staged_file_changed")

    def test_an_interrupted_apply_can_be_rolled_back(self):
        self.state.data["txn"] = self.stage()
        self.state.set_state("applying")  # killed mid-way
        self.h.answers[("dpkg", "--audit")] = lambda argv: rp.Result(0, "sudo half-installed\n" if not any(
            c[:2] == ["dpkg", "--configure"] for c in self.h.calls) else "")
        self.installed["sudo"] = ("amd64", "1.0", "iHR")  # old version number, broken state
        installs = []

        def dpkg_i(argv):
            installs.append(argv)
            self.installed["sudo"] = ("amd64", "1.0", "ii ")
            return rp.Result(0)
        self.h.answers[("dpkg", "-i")] = dpkg_i
        out = rp.cmd_rollback(self.h, self.state)
        self.assertIn(["dpkg", "--configure", "-a"], self.h.calls)
        self.assertEqual(len(installs), 1)  # the broken package is put back by file
        self.assertTrue(out["ok"], out)

    def test_the_next_apply_lifts_the_last_rollbacks_holds(self):
        self.state.data["relay_holds"] = ["sudo"]
        self.state.data["txn"] = self.stage()
        self.state.set_state("staged")
        self.installed["sudo"] = ("amd64", "1.1", "ii ")
        rp.cmd_apply(self.h, self.state)
        self.assertIn(["apt-mark", "unhold", "sudo"], self.h.calls)
        self.assertEqual(self.state.data["relay_holds"], [])


class Status(unittest.TestCase):
    def setUp(self):
        self.h = FakeHost()
        self.state = rp.State(self.h)

    def tearDown(self):
        self.h.cleanup()

    def test_a_change_needs_a_reboot_until_the_machine_has_booted_since(self):
        txn = rp.new_txn(self.h, "apt")
        txn["change_boot_id"] = "boot-1"
        txn["reboot_required"] = True
        self.state.data["txn"] = txn
        self.state.set_state("applied")
        self.assertTrue(rp.cmd_status(self.h, self.state)["reboot_required"])
        self.h.boot = "boot-2"
        self.assertFalse(rp.cmd_status(self.h, self.state)["reboot_required"])
        self.state.set_state("rolled_back")
        txn["change_boot_id"] = "boot-2"
        self.assertTrue(rp.cmd_status(self.h, self.state)["reboot_required"])

    def test_status_reports_its_own_hash(self):
        with open(PRIV, "rb") as f:
            self.assertEqual(rp.cmd_status(self.h, self.state)["sha256"], hashlib.sha256(f.read()).hexdigest())


TXN = {"version": "1.0", "rpms": [
    {"nevra": "libdnf5-plugin-x-5.4.10.0-1.fc45.x86_64", "action": "Install", "reason": "Weak Dependency"},
    {"nevra": "kernel-core-7.3.9-200.fc45.x86_64", "action": "Install", "reason": "Dependency"},
    {"nevra": "glibc-2.44-3.fc45.x86_64", "action": "Upgrade", "reason": "Dependency"},
    {"nevra": "dbus-common-1:1.16.7-1.fc45.noarch", "action": "Upgrade", "reason": "User"},
    {"nevra": "glibc-2.44-2.fc45.x86_64", "action": "Replaced", "reason": "Dependency", "repo_id": "@System"},
    {"nevra": "dbus-common-1:1.16.6-1.fc45.noarch", "action": "Replaced", "reason": "User", "repo_id": "@System"},
]}
HDR = {"glibc": "a" * 64, "dbus-common": "b" * 64}


class DnfFlow(unittest.TestCase):
    def setUp(self):
        self.h = FakeHost()
        self.h.tools = {"dnf5", "rpm", "rpmkeys", "grubby", "systemd-run", "pgrep"}
        self.state = rp.State(self.h)
        self.dnf = rp.Dnf(self.h)
        self.txn_json = TXN

        def store(argv):
            new = [a for a in argv if a.startswith("--store=")][0][len("--store="):]
            os.makedirs(new, exist_ok=True)
            with open(os.path.join(new, "transaction.json"), "w") as f:
                json.dump(self.txn_json, f)
            return rp.Result(0)
        self.h.answers[("dnf5", "-y", "-q", "upgrade")] = store
        info = {"glibc-2.44-2.fc45.x86_64": f"glibc|(none)|2.44|2.fc45|x86_64|glibc-2.44-2.fc45.src.rpm|{HDR['glibc']}|RSA/SHA256, Tue, Key ID 655a4b02f577861e",
                "dbus-common-1.16.6-1.fc45.noarch": f"dbus-common|1|1.16.6|1.fc45|noarch|dbus-1.16.6-1.fc45.src.rpm|{HDR['dbus-common']}|RSA/SHA256, Tue, Key ID 655a4b02f577861e"}
        self.h.answers[("rpm", "-q", "--qf")] = lambda argv: rp.Result(0, info[rp.strip_epoch(argv[-1])] + "\n") if rp.strip_epoch(argv[-1]) in info else rp.Result(1)
        self.h.answers[("rpm", "-qp", "--nosignature", "--qf")] = lambda argv: rp.Result(0, HDR[os.path.basename(argv[-1]).split("-")[0] if "glibc" in argv[-1] else "dbus-common"])
        self.h.answers[("rpmkeys", "-K")] = rp.Result(0)
        signed = "https://kojipkgs.fedoraproject.org/packages/glibc/2.44/2.fc45/data/signed/f577861e/x86_64/glibc-2.44-2.fc45.x86_64.rpm"
        self.signed = signed
        self.h.remote[signed] = b"rpm glibc"
        self.h.remote["https://kojipkgs.fedoraproject.org/packages/dbus/1.16.6/1.fc45/data/signed/f577861e/noarch/dbus-common-1.16.6-1.fc45.noarch.rpm"] = b"rpm dbus"
        self.rpms = {"glibc-2.44-3.fc45.x86_64", "dbus-common-1.16.7-1.fc45.noarch"}
        self.h.answers[("rpm", "-qa")] = lambda argv: rp.Result(0, "".join(n + "\n" for n in sorted(self.rpms)))

    def tearDown(self):
        self.h.cleanup()

    def stage(self):
        txn = rp.new_txn(self.h, "dnf")
        self.state.data["txn"] = txn
        self.dnf.plan(txn)
        self.dnf.stage(txn)
        return txn

    def test_the_plan_comes_from_the_stored_transaction_and_never_removes_a_kernel(self):
        txn = rp.new_txn(self.h, "dnf")
        self.dnf.plan(txn)
        self.assertEqual(txn["plan"]["upgrade"]["glibc.x86_64"], {"new": "glibc-2.44-3.fc45.x86_64", "old": "glibc-2.44-2.fc45.x86_64"})
        self.assertTrue(txn["plan"]["install"]["kernel-core-7.3.9-200.fc45.x86_64"]["kernel"])
        store = [c for c in self.h.calls if "upgrade" in c][0]
        self.assertIn("--setopt=installonly_limit=0", store)

    def test_koji_is_asked_by_the_source_package_and_the_signing_key(self):
        txn = self.stage()
        self.assertEqual(txn["staged"]["dbus-common-1:1.16.6-1.fc45.noarch"]["source"], "koji-signed")
        self.assertEqual(txn["held"], [])

    def test_a_copy_whose_header_differs_is_not_staged(self):
        self.h.answers[("rpm", "-qp", "--nosignature", "--qf")] = rp.Result(0, "c" * 64)
        with self.assertRaises(rp.Fail) as e:
            self.stage()  # nothing could be staged, and these are distribution packages: nothing to hold back
        self.assertEqual(e.exception.code, "rollback_not_ready")

    def test_rollback_replays_a_reverse_transaction(self):
        self.state.data["txn"] = self.stage()
        self.state.set_state("applied")
        replays = []

        def replay(argv):
            with open(os.path.join(argv[-1], "transaction.json")) as f:
                replays.append(json.load(f))
            self.rpms = {"glibc-2.44-2.fc45.x86_64", "dbus-common-1.16.6-1.fc45.noarch", "kernel-core-7.3.9-200.fc45.x86_64"}
            return rp.Result(0)
        self.h.answers[("dnf5", "-y", "replay")] = replay
        self.h.files["/boot/vmlinuz-6.8.0-151-generic"] = b""
        out = rp.cmd_rollback(self.h, self.state)
        acts = sorted((r["action"], r["nevra"]) for r in replays[0]["rpms"])
        self.assertIn(("Downgrade", "glibc-2.44-2.fc45.x86_64"), acts)
        self.assertIn(("Replaced", "glibc-2.44-3.fc45.x86_64"), acts)
        self.assertIn(("Remove", "libdnf5-plugin-x-5.4.10.0-1.fc45.x86_64"), acts)
        self.assertNotIn("kernel-core-7.3.9-200.fc45.x86_64", [n for _, n in acts])
        self.assertIn(["grubby", "--set-default", "/boot/vmlinuz-6.8.0-151-generic"], self.h.calls)
        self.assertTrue(out["kernel_reverted"])
        self.assertTrue(out["ok"], out)

    def test_needs_restarting_comes_from_dnf5(self):
        self.h.answers[("dnf5", "-C", "-q", "needs-restarting")] = rp.Result(1)
        self.assertTrue(self.dnf.reboot_required())


class Refusals(unittest.TestCase):
    def setUp(self):
        self.h = FakeHost()

    def tearDown(self):
        self.h.cleanup()

    def test_only_one_known_subcommand(self):
        for argv in (["relay-priv"], ["relay-priv", "apply", "x"], ["relay-priv", "appl"], ["relay-priv", "--help"]):
            self.assertEqual(rp.main(argv), 2)

    def test_it_refuses_to_run_outside_isolated_mode(self):
        # The test process is not started with -I, so the check that guards the shebang fires.
        self.assertEqual(rp.main(["relay-priv", "status"]), 1)

    def test_a_second_call_while_one_runs_is_busy(self):
        import fcntl
        fd = os.open(os.path.join(self.h.state_dir, "lock"), os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            out = io.StringIO()
            real = rp.sys.stdout
            rp.sys.stdout = out
            try:
                rc = rp.run(self.h, "done")
            finally:
                rp.sys.stdout = real
            self.assertEqual((rc, json.loads(out.getvalue())["error"]), (1, "busy"))
        finally:
            os.close(fd)

    def test_untrusted_paths_are_named(self):
        d = tempfile.mkdtemp()
        try:
            self.assertIn(os.path.realpath(d), rp.check_trust([d]))  # owned by the test user, not root
        finally:
            os.rmdir(d)

    def test_urls_are_logged_without_credentials_or_queries(self):
        self.assertEqual(rp.redact("get https://u:p@host/a.deb?token=x done"), "get https://host/a.deb done")

    def test_an_interrupted_transaction_is_marked_and_kept(self):
        state = rp.State(self.h)
        state.data["txn"] = rp.new_txn(self.h, "apt")
        state.set_state("applying")
        real = rp.sys.stdout
        rp.sys.stdout = io.StringIO()
        try:
            rp.run(self.h, "status")
            rp.run(self.h, "done")  # locked: notices the interrupted state
        finally:
            rp.sys.stdout = real
        self.assertTrue(rp.State(self.h).txn["interrupted"])


class Shebang(unittest.TestCase):
    def test_the_shebang_is_one_flag_linux_can_pass(self):
        with open(PRIV) as f:
            self.assertEqual(f.readline().strip(), "#!/usr/bin/python3 -I")


if __name__ == "__main__":
    unittest.main()


class Driver(unittest.TestCase):
    """relay/drivers.py's side of relay-priv."""

    def setUp(self):
        import sys
        sys.path.insert(0, os.path.dirname(HERE))
        from relay import drivers
        from relay.simrun import DEFAULT_CONFIG
        from relay.config import loads
        self.drivers = drivers
        self.cfg = loads(DEFAULT_CONFIG)
        self.calls = []
        self.answers = []
        self.real_run = drivers._run
        drivers._run = self.fake_run

    def tearDown(self):
        self.drivers._run = self.real_run

    def fake_run(self, argv, timeout=120.0):
        import subprocess
        self.calls.append(argv)
        rc, out, err = self.answers.pop(0) if self.answers else (0, "{}", "")
        return subprocess.CompletedProcess(argv, rc, out, err)

    def driver(self, manager="apt"):
        d = self.drivers.RealDriver("rack1", self.cfg, dry_run=False)
        d.manager = manager
        return d

    def test_relay_privs_own_error_reaches_the_agent(self):
        self.answers = [(1, json.dumps({"ok": False, "error": "busy", "detail": "another call"}), "W: noise")]
        out = self.driver().reboot()
        self.assertEqual((out["ok"], out["error"]), (False, "busy"))
        self.assertNotIn("noise", json.dumps(out))

    def test_a_sudo_refusal_is_summed_up(self):
        self.answers = [(1, "", "sudo: a password is required\n")]
        self.assertIn("not allowed through sudo", self.driver().reboot()["error"])

    def test_a_timed_out_apply_is_followed_to_its_end(self):
        self.answers = [(124, "", "timed out"), (0, json.dumps({"ok": True, "txn": {"state": "applying"}}), ""),
                        (0, json.dumps({"ok": True, "txn": {"state": "applied"}}), "")]
        real_sleep = self.drivers.time.sleep
        self.drivers.time.sleep = lambda s: None
        try:
            out = self.driver().apply_updates()
        finally:
            self.drivers.time.sleep = real_sleep
        self.assertEqual((out["ok"], out["state"]), (True, "applied"))

    def test_macos_changes_for_real_are_the_persons_step(self):
        d = self.driver("macos")
        for out in (d.apply_updates(), d.reboot(), d.rollback()):
            self.assertEqual((out["ok"], out["person_step"]), (False, True))
        self.assertEqual(self.calls, [])  # relay-priv is never called on macOS

    def test_dnf5_tells_whether_a_reboot_is_needed(self):
        real_which = self.drivers.shutil.which
        self.drivers.shutil.which = lambda n: "/usr/bin/" + n if n == "dnf5" else None
        self.answers = [(100, "glibc.x86_64  2.44-3.fc45  updates\n", ""), (1, "", "")]
        try:
            out = self.drivers.list_updates_native("dnf")
        finally:
            self.drivers.shutil.which = real_which
        self.assertEqual((out["count"], out["reboot_required"]), (1, True))
        self.assertEqual(self.calls[1][:3], ["dnf5", "-C", "-q"])


class AgentClosesItsChange(unittest.TestCase):
    def test_the_agent_calls_done_once_when_its_machine_is_done(self):
        import sys
        sys.path.insert(0, HERE)
        from helpers import Script, channel
        from relay.agent import Agent
        from relay.sim import SimDriver, SimWorld, homelab
        from relay.simrun import DEFAULT_CONFIG, LocalClient, SimClock
        from relay.config import loads
        clock = SimClock()
        cfg = loads(DEFAULT_CONFIG)
        world = SimWorld(homelab(clock), clock, [], [])
        ch = channel(cfg, clock=clock)
        s = Script(ch)
        s.scheduled_and_approved(["rack2", "rack-laptop", "vps1", "rack1", "ms1"])
        drv = SimDriver(world, "rack2")
        closed = []
        drv.done = lambda: closed.append(1) or {"ok": True}
        agent = Agent("rack2", cfg, LocalClient(ch, world, "rack2"), drv, lambda m, c: "", clock=clock)
        agent.prepare()
        self.assertEqual(closed, [])
        s.patch("rack2")
        agent.prepare()
        agent.prepare()
        self.assertEqual(closed, [1])
        self.assertEqual([r["action"] for r in ch.actions("rack2")][-1], "close_change")
