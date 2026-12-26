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
    Files outside the state directory live in `files` (path -> bytes), symlinks in `links`, modes in `modes`."""

    def __init__(self):
        self.tmp = tempfile.mkdtemp()
        sd = os.path.join(self.tmp, "state")
        os.mkdir(sd, 0o700)
        super().__init__(sd)
        self.answers = {}
        self.calls = []
        self.files = {}
        self.links = {}
        self.modes = {}  # path -> (st_mode, uid, gid)
        self.dirlinks = {}  # a symlink path -> the (st_mode, uid, gid) of the root directory it leads to
        self.remote = {}  # url -> bytes
        self.boot = "boot-1"
        self.kernel_list = ["6.8.0-151-generic"]
        self.interrupted = False
        self.repos = {"updates": True, "fedora": True}
        self.tools = {"apt-get", "apt-mark", "dpkg", "dpkg-query", "dpkg-deb", "systemctl", "systemd-run", "pgrep"}

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def log(self, text):
        pass

    def run(self, argv, timeout=600, stdout_path=""):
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
            mode, uid, gid = self.modes[path]
            return os.stat_result((mode, 0, 0, 1, uid, gid, 0, 0, 0, 0))
        raise FileNotFoundError(path)

    def readlink(self, path):
        if path in self.links:
            return self.links[path]
        raise FileNotFoundError(path)

    def dir_link(self, path):
        if path in self.dirlinks:
            mode, uid, gid = self.dirlinks[path]
            return os.stat_result((mode, 0, 0, 1, uid, gid, 0, 0, 0, 0))
        return None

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

    def kernels(self):
        return self.kernel_list

    def dpkg_interrupted(self):
        return self.interrupted

    def repo_configs(self):
        return self.repos


def tar_bytes(members):
    """members: list of (name, kind, data_or_target, mode[, uid]); kinds file, sym, dir, link."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w", format=tarfile.GNU_FORMAT) as t:
        for item in members:
            name, kind, data, mode = item[:4]
            ti = tarfile.TarInfo(name)
            ti.mode = mode
            ti.uid = ti.gid = item[4] if len(item) > 4 else 0
            ti.uname = ti.gname = "root" if ti.uid == 0 else "user"
            if kind == "file":
                ti.size = len(data)
                t.addfile(ti, io.BytesIO(data))
            else:
                ti.type = {"sym": tarfile.SYMTYPE, "dir": tarfile.DIRTYPE, "link": tarfile.LNKTYPE}[kind]
                if kind in ("sym", "link"):
                    ti.linkname = data
                t.addfile(ti)
    return buf.getvalue()


def md5(b):
    return hashlib.md5(b).hexdigest()


REG, DIR = stat.S_IFREG, stat.S_IFDIR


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
        for d in ("/", "/usr", "/usr/bin", "/etc"):
            host.modes[d] = (DIR | 0o755, 0, 0)
        host.modes["/usr/bin/sudo"] = (REG | 0o4755, 0, 0)
        host.modes["/etc/sudoers"] = (REG | 0o440, 0, 0)
        host.links["/usr/bin/sudoedit"] = "sudo"
        self.data = [("./", "dir", None, 0o755), ("./usr/", "dir", None, 0o755), ("./usr/bin/", "dir", None, 0o755),
                     ("./usr/bin/sudo", "file", self.binary, 0o4755), ("./usr/bin/sudoedit", "sym", "sudo", 0o777),
                     ("./etc/", "dir", None, 0o755), ("./etc/sudoers", "file", self.conf, 0o440)]
        self.fields = {"Package": name, "Version": version, "Architecture": arch, "Depends": "libc6"}
        self.ctl = [("./control", "file", b"", 0o644), ("./md5sums", "file", self.md5sums, 0o644),
                    ("./postinst", "file", self.postinst, 0o755), ("./conffiles", "file", b"/etc/sudoers\n", 0o644)]
        self.installed_members = ["postinst", "md5sums"]
        self.install()

    def stanza(self, fields):
        return "".join(f"{k}: {v}\n" for k, v in fields.items())

    def install(self):
        h, info = self.h, self.info

        def control_path(argv):
            p = os.path.join(info, f"{self.name}.{argv[3]}")
            return rp.Result(0, p + "\n") if p in h.files else rp.Result(1)
        h.answers[("dpkg-query", "--control-path")] = control_path
        h.answers[("dpkg-query", "--control-list")] = lambda argv: rp.Result(0, "".join(m + "\n" for m in self.installed_members))
        h.answers[("dpkg-query", "-W", "-f", "${Conffiles}")] = rp.Result(0, f" /etc/sudoers {md5(self.conf)}\n")
        installed = dict(self.fields)
        h.answers[("dpkg-query", "-s")] = lambda argv: rp.Result(0, self.stanza({**installed, "Status": "install ok installed"}))
        h.answers[("dpkg-deb", "-f")] = lambda argv: rp.Result(0, self.stanza(self.fields))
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

    def test_a_maintainer_script_that_is_a_symlink_fails(self):
        self.d.ctl[2] = ("./postinst", "sym", "/tmp/evil.sh", 0o777)
        problems = self.check()
        self.assertIn("control member ./postinst is not a regular file", problems)
        self.assertIn("control members missing from the deb: postinst", problems)

    def test_a_dropped_maintainer_script_fails(self):
        del self.d.ctl[2]
        self.assertIn("control members missing from the deb: postinst", self.check())

    def test_a_dropped_conffiles_list_fails(self):
        del self.d.ctl[3]
        self.assertIn("the conffiles list is missing", self.check())

    def test_a_changed_control_field_fails(self):
        self.d.fields["Pre-Depends"] = "evil"
        self.assertIn("control field Pre-Depends differs from the installed one", self.check())

    def test_a_changed_conffile_fails(self):
        self.d.data[6] = ("./etc/sudoers", "file", b"evil ALL=(ALL) NOPASSWD: ALL\n", 0o440)
        self.assertIn("conffile ./etc/sudoers differs from what dpkg recorded", self.check())

    def test_an_unlisted_file_fails(self):
        self.d.data.append(("./etc/cron.d/x", "file", b"* * * * * root sh\n", 0o644))
        self.assertIn("file ./etc/cron.d/x is not in md5sums or conffiles", self.check())

    def test_a_new_setuid_bit_fails(self):
        self.h.modes["/usr/bin/sudo"] = (REG | 0o755, 0, 0)
        self.assertTrue(any(p.startswith("member ./usr/bin/sudo has mode bits") for p in self.check()))

    def test_a_world_writable_file_fails(self):
        self.d.data[6] = ("./etc/sudoers", "file", self.d.conf, 0o666)
        self.assertIn("member ./etc/sudoers has mode bits 0o22 the installed path lacks", self.check())

    def test_a_file_owned_by_another_user_fails(self):
        self.d.data[3] = ("./usr/bin/sudo", "file", self.d.binary, 0o4755, 1000)
        self.assertIn("member ./usr/bin/sudo is owned by 1000:1000, not as installed", self.check())

    def test_a_new_world_writable_directory_fails(self):
        self.d.data.append(("./etc/x.d/", "dir", None, 0o777))
        problems = self.check()
        self.assertIn("directory ./etc/x.d is not installed", problems)
        self.assertTrue(any(p.startswith("member ./etc/x.d has mode bits") for p in problems))

    def test_an_unlisted_hard_link_fails(self):
        self.d.data.append(("./etc/cron.d/evil", "link", "./usr/bin/sudo", 0o644))
        self.assertIn("hard link ./etc/cron.d/evil is not a listed copy of an earlier listed file", self.check())

    def test_a_listed_hard_link_passes_and_counts(self):
        self.d.md5sums += f"{md5(self.d.binary)}  usr/bin/sudo2\n".encode()
        self.h.files[f"{self.d.info}/sudo.md5sums"] = self.d.md5sums
        self.d.ctl[1] = ("./md5sums", "file", self.d.md5sums, 0o644)
        self.h.modes["/usr/bin/sudo2"] = (REG | 0o4755, 0, 0)
        self.d.data.append(("./usr/bin/sudo2", "link", "./usr/bin/sudo", 0o4755))
        self.assertEqual(self.check(), [])

    def test_a_setuid_hard_link_fails(self):
        self.h.modes["/usr/bin/sudo"] = (REG | 0o755, 0, 0)
        self.d.data[3] = ("./usr/bin/sudo", "file", self.d.binary, 0o755)
        self.d.md5sums += f"{md5(self.d.binary)}  usr/bin/sudo2\n".encode()
        self.h.files[f"{self.d.info}/sudo.md5sums"] = self.d.md5sums
        self.d.ctl[1] = ("./md5sums", "file", self.d.md5sums, 0o644)
        self.h.modes["/usr/bin/sudo2"] = (REG | 0o755, 0, 0)
        self.d.data.append(("./usr/bin/sudo2", "link", "./usr/bin/sudo", 0o4755))
        self.assertIn("member ./usr/bin/sudo2 has mode bits 0o4000 the installed path lacks", self.check())

    def test_a_directory_installed_through_a_root_symlink_passes(self):
        # merged /usr: the deb ships ./lib/, the machine has /lib -> usr/lib
        self.d.data.append(("./lib/", "dir", None, 0o755))
        self.h.modes["/lib"] = (stat.S_IFLNK | 0o777, 0, 0)
        self.h.dirlinks["/lib"] = (DIR | 0o755, 0, 0)
        self.assertEqual(self.check(), [])

    def test_a_directory_where_a_symlink_leads_elsewhere_fails(self):
        self.d.data.append(("./lib/", "dir", None, 0o755))
        self.h.modes["/lib"] = (stat.S_IFLNK | 0o777, 1000, 1000)  # not root's: dir_link gives nothing
        self.assertIn("directory ./lib is not installed", self.check())

    def test_archive_overrides_may_differ(self):
        self.d.fields["Priority"] = "important"  # dpkg recorded "optional" from a local .deb after a rollback
        self.d.fields["Section"] = "admin"
        self.assertEqual(self.check(), [])

    def test_a_moved_symlink_fails(self):
        self.d.data[4] = ("./usr/bin/sudoedit", "sym", "/tmp/evil", 0o777)
        self.assertIn("symlink ./usr/bin/sudoedit points elsewhere than the installed one", self.check())

    def test_a_changed_binary_fails(self):
        self.d.data[3] = ("./usr/bin/sudo", "file", b"other", 0o4755)
        self.assertIn("file ./usr/bin/sudo differs from md5sums", self.check())

    def test_a_missing_file_fails(self):
        del self.d.data[3]
        self.assertIn("1 md5sums entries are not in the deb", self.check())

    def test_wrong_version_fails_before_reading(self):
        self.d.fields["Version"] = "0.9"
        self.assertTrue(self.check()[0].startswith("field Version"))

    def test_a_package_without_md5sums_cannot_be_verified(self):
        del self.h.files[f"{self.d.info}/sudo.md5sums"]
        self.assertIn("the installed package has no md5sums: cannot verify", self.check())


SIM = """Inst sudo [1.0] (1.1 Ubuntu:24.04/noble-security [amd64])
Inst libz3-4 (4.13.0-1 Ubuntu:24.04/noble [amd64])
Inst linux-image-6.8.0-160-generic (6.8.0-160.170 Ubuntu:24.04/noble-updates [amd64])
"""


class AptFlow(unittest.TestCase):
    """An apt machine whose packages change when apt-get runs."""

    def setUp(self):
        self.h = FakeHost()
        self.d = DebFixture(self.h)
        self.state = rp.State(self.h)
        self.installed = {"sudo": ("amd64", "1.0", "ii "), "base": ("amd64", "1", "ii ")}
        self.new = "1.1"
        self.sim = SIM
        self.h.answers[("apt-get", "-s")] = lambda argv: rp.Result(0, self.sim)
        self.h.answers[("dpkg-query", "-W", "-f", "${binary:Package}\t${Architecture}\t${Version}\t${db:Status-Abbrev}\n")] = \
            lambda argv: rp.Result(0, "".join(f"{n}\t{a}\t{v}\t{s}\n" for n, (a, v, s) in self.installed.items()
                                              if len(argv) == 4 or n in argv))
        self.h.answers[("apt-get", "download", "--print-uris")] = rp.Result(
            0, "'file:/srv/repo/sudo_1.0_amd64.deb' sudo_1.0_amd64.deb 3 SHA512:%s\n" % hashlib.sha512(b"deb").hexdigest())
        self.h.copy_regular = self._copy
        self.h.answers[("apt-get", "-y")] = self._apt_get
        self.upgrades = 0

    def _copy(self, src, path):
        with open(path, "wb") as f:
            f.write(b"deb")
        return hashlib.sha256(b"deb").hexdigest()

    def _apt_get(self, argv):
        if argv[-1] == "upgrade":
            self.upgrades += 1
            self.installed["sudo"] = ("amd64", self.new, "ii ")
            self.installed["libz3-4"] = ("amd64", "4.13.0-1", "ii ")
            self.installed["linux-image-6.8.0-160-generic"] = ("amd64", "6.8.0-160.170", "ii ")
        elif "install" in argv:
            if any(a.endswith(".deb") for a in argv):
                self.installed["sudo"] = ("amd64", "1.0", "ii ")
            if "libz3-4-" in argv:
                self.installed.pop("libz3-4", None)
        return rp.Result(0)

    def tearDown(self):
        self.h.cleanup()

    def staged(self):
        out = rp.cmd_stage(self.h, self.state)
        self.assertTrue(out["ok"], out)
        return self.state.txn

    def applied(self):
        out = rp.cmd_apply(self.h, self.state)
        self.assertTrue(out["ok"], out)
        return out

    def test_the_plan_comes_from_apts_simulation(self):
        txn = self.staged()
        self.assertEqual(txn["plan"]["upgrade"], {"sudo": {"old": "1.0", "new": "1.1", "arch": "amd64"}})
        self.assertEqual(txn["plan"]["install"]["linux-image-6.8.0-160-generic"]["kernel"], True)
        self.assertEqual(txn["plan"]["install"]["libz3-4"]["kernel"], False)

    def test_staging_copies_a_local_repo_file_checked_against_the_index_hash(self):
        txn = self.staged()
        self.assertEqual((txn["staged"]["sudo"]["source"], txn["held"]), ("repo-file", []))

    def test_a_repo_copy_with_the_wrong_hash_falls_back_to_launchpad(self):
        self.h.answers[("apt-get", "download", "--print-uris")] = rp.Result(
            0, "'file:/srv/repo/sudo_1.0_amd64.deb' sudo_1.0_amd64.deb 3 SHA512:%s\n" % ("0" * 128))
        self.h.remote[rp.LAUNCHPAD + "sudo_1.0_amd64.deb"] = b"deb"
        self.assertEqual(self.staged()["staged"]["sudo"]["source"], "launchpad")

    def test_a_package_with_no_verified_copy_is_held_and_the_rest_replanned(self):
        self.h.answers[("apt-get", "download", "--print-uris")] = rp.Result(100, "")
        sims = iter([SIM, SIM.split("\n", 1)[1]])
        self.h.answers[("apt-get", "-s")] = lambda argv: rp.Result(0, next(sims, SIM.split("\n", 1)[1]))
        txn = self.staged()
        self.assertEqual([x["name"] for x in txn["held"]], ["sudo"])
        self.assertNotIn("sudo", txn["plan"]["upgrade"])
        self.assertIn(["apt-mark", "hold", "sudo"], self.h.calls)
        self.assertIn(["apt-mark", "unhold", "sudo"], self.h.calls)  # the hold lasts only for the re-plan
        self.assertEqual(self.state.data["temp_holds"], [])

    def test_when_nothing_can_be_staged_nothing_is_applied(self):
        self.h.answers[("apt-get", "download", "--print-uris")] = rp.Result(100, "")
        self.sim = "Inst sudo [1.0] (1.1 Ubuntu:24.04/noble-security [amd64])\n"
        sims = iter([self.sim, ""])
        self.h.answers[("apt-get", "-s")] = lambda argv: rp.Result(0, next(sims, ""))
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_apply(self.h, self.state)
        self.assertEqual(e.exception.code, "rollback_not_ready")
        self.assertEqual(self.upgrades, 0)

    def test_an_unreachable_mirror_is_not_success(self):
        self.h.answers[("apt-get", "-q")] = rp.Result(0, "", "W: Failed to fetch http://archive.ubuntu.com/x  Could not resolve\n")
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_apply(self.h, self.state)
        self.assertEqual(e.exception.code, "index_refresh_failed")

    def test_a_preflight_refusal_leaves_the_plan_staged(self):
        self.h.answers[("systemctl", "is-active", "apt-daily-upgrade.service")] = rp.Result(0, "active\n")
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_apply(self.h, self.state)
        self.assertEqual(e.exception.code, "busy")
        self.assertEqual(self.state.txn["state"], "staged")
        st = rp.cmd_status(self.h, self.state)
        self.assertEqual((st["changed"], st["reboot_required"]), (False, False))

    def test_apply_stops_the_timers_and_closing_starts_them_again(self):
        self.h.answers[("systemctl", "is-active", "apt-daily.timer")] = rp.Result(0, "active\n")
        out = self.applied()
        self.assertTrue(out["reboot_required"])
        self.assertIn(["systemctl", "stop", "apt-daily.timer"], self.h.calls)
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_done(self.h, self.state)  # not before the reboot
        self.assertEqual(e.exception.code, "reboot_pending")
        self.h.boot = "boot-2"
        rp.cmd_done(self.h, self.state)
        self.assertIn(["systemctl", "start", "apt-daily.timer"], self.h.calls)
        self.assertEqual(self.state.txn["state"], "done")

    def test_a_change_outside_the_plan_is_reported(self):
        def apt_get(argv):
            self._apt_get(argv)
            self.installed["base"] = ("amd64", "2", "ii ")  # an upgrade nobody staged
            return rp.Result(0)
        self.h.answers[("apt-get", "-y")] = apt_get
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_apply(self.h, self.state)
        self.assertEqual((e.exception.code, e.exception.detail["not_as_planned"]), ("apply_failed", {"base": "2"}))
        self.assertEqual(self.state.txn["state"], "applied")  # changed: it can be rolled back

    def test_a_package_manager_that_changed_nothing_leaves_nothing_open(self):
        self.h.answers[("apt-get", "-y")] = rp.Result(100)
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_apply(self.h, self.state)
        self.assertEqual((e.exception.code, e.exception.detail["changed"]), ("apply_failed", False))
        self.assertEqual(self.state.txn["state"], "staged")
        self.assertFalse(rp.cmd_status(self.h, self.state)["changed"])

    def test_apply_restages_when_the_plan_changed_since(self):
        self.staged()
        first = self.state.txn["id"]
        self.sim = SIM.replace("1.1", "1.2")
        self.new = "1.2"
        self.applied()
        self.assertNotEqual(self.state.txn["id"], first)
        self.assertEqual(self.state.txn["plan"]["upgrade"]["sudo"]["new"], "1.2")

    def test_a_second_apply_is_refused_while_the_first_is_open_and_says_what_to_do(self):
        self.applied()
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_apply(self.h, self.state)
        self.assertEqual(e.exception.code, "transaction_open")
        self.assertIn("reboot if required and post back", e.exception.detail["detail"])
        self.assertNotIn("roll", e.exception.detail["detail"])

    def test_rollback_installs_only_the_staged_files_offline_and_holds_them(self):
        self.applied()
        out = rp.cmd_rollback(self.h, self.state)
        call = [c for c in self.h.calls if c[:1] == ["apt-get"] and "install" in c][0]
        self.assertIn("Dir::Etc::SourceList=/dev/null", call)
        self.assertIn(self.state.txn["staged"]["sudo"]["file"], call)
        self.assertIn("libz3-4-", call)  # newly installed: removed
        self.assertNotIn("linux-image-6.8.0-160-generic-", call)  # a kernel is never removed
        self.assertEqual((out["ok"], out["kernel_reverted"], out["partial"]), (True, False, ["kernel"]))
        self.assertEqual(self.state.data["relay_holds"], ["sudo"])
        self.assertEqual(self.state.txn["state"], "rolled_back")

    def test_rollback_refuses_a_staged_file_that_changed(self):
        self.applied()
        with open(self.state.txn["staged"]["sudo"]["file"], "ab") as f:
            f.write(b"x")
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_rollback(self.h, self.state)
        self.assertEqual(e.exception.code, "staged_file_changed")

    def test_an_interrupted_apply_is_rolled_back_by_file_and_reported_ok(self):
        self.applied()
        self.state.set_state("applying")  # killed mid-way
        self.h.interrupted = True
        self.installed["sudo"] = ("amd64", "1.0", "iHR")  # old version number, broken state
        self.h.answers[("apt-get", "-y")] = rp.Result(100)  # apt refuses while dpkg is broken

        def dpkg(argv):
            if argv[1] == "--configure":
                self.h.interrupted = False
            if argv[1] == "-i":
                self.installed["sudo"] = ("amd64", "1.0", "ii ")
                self.installed.pop("libz3-4", None)
            return rp.Result(0)
        self.h.answers[("dpkg",)] = dpkg
        out = rp.cmd_rollback(self.h, self.state)
        self.assertIn(["dpkg", "--configure", "-a"], self.h.calls)
        self.assertTrue(out["ok"], out)  # judged by the final state, not by the first apt call

    def test_a_closed_or_rolled_back_transaction_cannot_be_rolled_back(self):
        self.applied()
        rp.cmd_rollback(self.h, self.state)
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_rollback(self.h, self.state)
        self.assertEqual(e.exception.code, "nothing_to_roll_back")

    def rolled_back_and_closed(self):
        self.applied()
        rp.cmd_rollback(self.h, self.state)
        self.h.boot = "boot-2"
        rp.cmd_done(self.h, self.state)

    def test_on_the_same_day_the_rolled_back_updates_stay_held(self):
        self.rolled_back_and_closed()
        self.sim = ""  # apt hides the held package
        self.assertNotIn("holds_lifted", rp.cmd_list(self.h, self.state))
        rp.cmd_apply(self.h, self.state)
        self.assertNotIn(["apt-mark", "unhold", "sudo"], self.h.calls)
        self.assertEqual(self.state.data["relay_holds"], ["sudo"])

    def test_the_next_patch_days_list_offers_the_held_updates_again(self):
        self.rolled_back_and_closed()
        self.state.data["relay_holds_at"] -= rp.HOLD_S + 1
        self.state.save()
        out = rp.cmd_list(self.h, self.state)
        self.assertEqual((out["holds_lifted"], out["relay_holds"]), (["sudo"], []))
        unhold = self.h.calls.index(["apt-mark", "unhold", "sudo"])
        first_sim = max(i for i, c in enumerate(self.h.calls) if c[:2] == ["apt-get", "-s"])
        self.assertLess(unhold, first_sim)

    def test_a_new_patch_day_lifts_the_last_rollbacks_holds_before_planning(self):
        self.rolled_back_and_closed()
        self.state.data["relay_holds_at"] -= rp.HOLD_S + 1
        self.state.save()
        calls_before = len(self.h.calls)
        self.applied()
        later = self.h.calls[calls_before:]
        unhold = later.index(["apt-mark", "unhold", "sudo"])
        first_sim = next(i for i, c in enumerate(later) if c[:2] == ["apt-get", "-s"])
        self.assertLess(unhold, first_sim)
        self.assertEqual(self.state.data["relay_holds"], [])

    def test_a_leftover_temporary_hold_is_lifted_by_the_next_call(self):
        self.state.data["temp_holds"] = ["sudo"]
        self.state.save()
        rp.sys.stdout, real = io.StringIO(), rp.sys.stdout
        try:
            rp.run(self.h, "done")
        finally:
            rp.sys.stdout = real
        self.assertIn(["apt-mark", "unhold", "sudo"], self.h.calls)
        self.assertEqual(rp.State(self.h).data["temp_holds"], [])


class MultiArch(unittest.TestCase):
    def test_a_multi_arch_package_is_compared_under_its_plain_name(self):
        h = FakeHost()
        try:
            h.answers[("dpkg-query", "-W")] = rp.Result(0, "libbpf1:amd64\tamd64\t1:1.3.0-2ubuntu0.1\tii \nsudo\tamd64\t1.1\tii \n")
            after = rp.Apt(h).snapshot()
            self.assertEqual(sorted(after), ["libbpf1", "sudo"])
            plan = {"upgrade": {"libbpf1": {"old": "1:1.3.0-2build2", "new": "1:1.3.0-2ubuntu0.1", "arch": "amd64"},
                                "sudo": {"old": "1.0", "new": "1.1", "arch": "amd64"}}, "install": {}, "remove": {}}
            before = {"libbpf1": ("1:1.3.0-2build2", "ii"), "sudo": ("1.0", "ii")}
            self.assertEqual(rp.Apt(h).outside_plan({"plan": plan}, before, after), {})
        finally:
            h.cleanup()


class Status(unittest.TestCase):
    def setUp(self):
        self.h = FakeHost()
        self.state = rp.State(self.h)

    def tearDown(self):
        self.h.cleanup()

    def txn(self, state):
        txn = rp.new_txn(self.h, "apt")
        txn["change_boot_id"] = "boot-1"
        txn["reboot_required"] = True
        txn["outcome"] = "ok"
        self.state.data["txn"] = txn
        self.state.set_state(state)
        return txn

    def test_a_change_needs_a_reboot_until_the_machine_has_booted_since(self):
        self.txn("applied")
        self.assertTrue(rp.cmd_status(self.h, self.state)["reboot_required"])
        self.h.boot = "boot-2"
        self.assertFalse(rp.cmd_status(self.h, self.state)["reboot_required"])

    def test_after_apply_nothing_is_pending_in_this_slot(self):
        self.state.data["last_list"] = {"count": 5, "at": 1, "boot_id": "boot-1"}
        txn = self.txn("applied")
        txn["held"] = [{"name": "gh", "reason": "x"}]
        st = rp.cmd_status(self.h, self.state)
        self.assertEqual((st["pending"], st["held"], st["changed"]), (0, ["gh"], True))

    def test_the_next_days_list_counts_after_a_closed_transaction(self):
        self.txn("done")
        self.state.data["last_list"] = {"count": 3, "at": self.state.txn["state_at"] + 10, "boot_id": "boot-2"}
        self.h.boot = "boot-2"
        st = rp.cmd_status(self.h, self.state)
        self.assertEqual((st["pending"], st["changed"]), (3, False))

    def test_an_interrupted_change_is_reported(self):
        self.txn("applying")
        self.assertTrue(rp.cmd_status(self.h, self.state)["interrupted"])

    def test_status_reports_its_own_hash(self):
        with open(PRIV, "rb") as f:
            self.assertEqual(rp.cmd_status(self.h, self.state)["sha256"], hashlib.sha256(f.read()).hexdigest())


class Reboot(unittest.TestCase):
    def setUp(self):
        self.h = FakeHost()
        self.state = rp.State(self.h)

    def tearDown(self):
        self.h.cleanup()

    def changed(self):
        txn = rp.new_txn(self.h, "apt")
        txn["change_boot_id"] = "boot-1"
        self.state.data["txn"] = txn
        self.state.set_state("applied")

    def test_a_reboot_needs_a_reason(self):
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_reboot(self.h, self.state)
        self.assertEqual(e.exception.code, "no_reboot_needed")

    def test_after_a_change_it_reboots_once_then_cools_down(self):
        self.changed()
        self.assertTrue(rp.cmd_reboot(self.h, self.state)["ok"])
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_reboot(self.h, self.state)
        self.assertEqual(e.exception.code, "already_rebooting")

    def test_running_guests_need_the_persons_approval(self):
        self.changed()
        self.h.tools.add("incus")
        self.h.answers[("incus", "list")] = rp.Result(0, "proj-a,RUNNING\nproj-b,STOPPED\n")
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_reboot(self.h, self.state)
        self.assertEqual((e.exception.code, e.exception.detail["guests"]), ("guests_running", ["incus:proj-a"]))
        open(os.path.join(self.h.state_dir, "allow-reboot"), "w").close()
        self.assertTrue(rp.cmd_reboot(self.h, self.state)["ok"])
        self.assertFalse(os.path.exists(os.path.join(self.h.state_dir, "allow-reboot")))  # one reboot per approval


TXN = {"version": "1.0", "rpms": [
    {"nevra": "libdnf5-plugin-x-5.4.10.0-1.fc45.x86_64", "action": "Install", "reason": "Weak Dependency",
     "repo_id": "@stored_transaction(updates)", "package_path": "./packages/libdnf5-plugin-x-5.4.10.0-1.fc45.x86_64.rpm"},
    {"nevra": "kernel-core-7.3.9-200.fc45.x86_64", "action": "Install", "reason": "Dependency",
     "repo_id": "@stored_transaction(updates)", "package_path": "./packages/kernel-core-7.3.9-200.fc45.x86_64.rpm"},
    {"nevra": "glibc-2.44-3.fc45.x86_64", "action": "Upgrade", "reason": "Dependency",
     "repo_id": "@stored_transaction(updates)", "package_path": "./packages/glibc-2.44-3.fc45.x86_64.rpm"},
    {"nevra": "dbus-common-1:1.16.7-1.fc45.noarch", "action": "Upgrade", "reason": "User",
     "repo_id": "@stored_transaction(updates)", "package_path": "./packages/dbus-common-1.16.7-1.fc45.noarch.rpm"},
    {"nevra": "glibc-2.44-2.fc45.x86_64", "action": "Replaced", "reason": "Dependency", "repo_id": "@System"},
    {"nevra": "dbus-common-1:1.16.6-1.fc45.noarch", "action": "Replaced", "reason": "User", "repo_id": "@System"},
]}
HDR = {"glibc": "a" * 64, "dbus-common": "b" * 64}
OLD = {"glibc-2.44-2.fc45.x86_64", "dbus-common-1.16.6-1.fc45.noarch", "bash-5.3-1.fc45.x86_64"}
NEW = {"glibc-2.44-3.fc45.x86_64", "dbus-common-1.16.7-1.fc45.noarch", "bash-5.3-1.fc45.x86_64",
       "libdnf5-plugin-x-5.4.10.0-1.fc45.x86_64", "kernel-core-7.3.9-200.fc45.x86_64"}


class DnfFlow(unittest.TestCase):
    def setUp(self):
        self.h = FakeHost()
        self.h.tools = {"dnf5", "rpm", "rpmkeys", "grubby", "systemd-run", "pgrep"}
        self.state = rp.State(self.h)
        self.txn_json = TXN
        self.rpms = set(OLD)

        def store(argv):
            new = [a for a in argv if a.startswith("--store=")][0][len("--store="):]
            os.makedirs(os.path.join(new, "packages"), exist_ok=True)
            for r in self.txn_json["rpms"]:
                if r.get("package_path"):
                    with open(os.path.join(new, r["package_path"]), "wb") as f:
                        f.write(b"new rpm")
            with open(os.path.join(new, "transaction.json"), "w") as f:
                json.dump(self.txn_json, f)
            return rp.Result(0)
        self.h.answers[("dnf5", "-y", "-q", "upgrade")] = store
        info = {"glibc-2.44-2.fc45.x86_64": f"glibc|(none)|2.44|2.fc45|x86_64|glibc-2.44-2.fc45.src.rpm|{HDR['glibc']}|RSA/SHA256, Tue, Key ID 655a4b02f577861e",
                "dbus-common-1.16.6-1.fc45.noarch": f"dbus-common|1|1.16.6|1.fc45|noarch|dbus-1.16.6-1.fc45.src.rpm|{HDR['dbus-common']}|RSA/SHA256, Tue, Key ID 655a4b02f577861e"}
        self.h.answers[("rpm", "-q", "--qf")] = lambda argv: rp.Result(0, info[argv[-1]] + "\n") if argv[-1] in info else rp.Result(1)
        self.h.answers[("rpm", "-qp", "--nosignature", "--qf")] = lambda argv: rp.Result(0, HDR["glibc" if "glibc" in argv[-1] else "dbus-common"])
        self.h.answers[("rpmkeys", "-K")] = rp.Result(0)
        self.h.remote["https://kojipkgs.fedoraproject.org/packages/glibc/2.44/2.fc45/data/signed/f577861e/x86_64/glibc-2.44-2.fc45.x86_64.rpm"] = b"rpm glibc"
        self.h.remote["https://kojipkgs.fedoraproject.org/packages/dbus/1.16.6/1.fc45/data/signed/f577861e/noarch/dbus-common-1.16.6-1.fc45.noarch.rpm"] = b"rpm dbus"
        self.h.answers[("rpm", "-qa")] = lambda argv: rp.Result(0, "".join(f"{n}\th\n" for n in sorted(self.rpms)))
        self.replays = []

        def replay(argv):
            self.replays.append(argv)
            if argv[-1].endswith("/new"):
                self.rpms = set(NEW)
            else:
                with open(os.path.join(argv[-1], "transaction.json")) as f:
                    self.reverse = json.load(f)
                self.rpms = set(OLD) | {"kernel-core-7.3.9-200.fc45.x86_64"}
            return rp.Result(0)
        self.h.answers[("dnf5", "-y", "replay")] = replay

    def tearDown(self):
        self.h.cleanup()

    def applied(self):
        out = rp.cmd_apply(self.h, self.state)
        self.assertTrue(out["ok"], out)
        return out

    def test_the_plan_comes_from_the_stored_transaction_and_never_removes_a_kernel(self):
        rp.cmd_stage(self.h, self.state)
        txn = self.state.txn
        self.assertEqual(txn["plan"]["upgrade"]["glibc.x86_64"], {"new": "glibc-2.44-3.fc45.x86_64", "old": "glibc-2.44-2.fc45.x86_64"})
        self.assertTrue(txn["plan"]["install"]["kernel-core-7.3.9-200.fc45.x86_64"]["kernel"])
        store = [c for c in self.h.calls if "upgrade" in c][0]
        self.assertIn("--setopt=installonly_limit=0", store)

    def test_koji_is_asked_by_the_source_package_and_the_signing_key(self):
        rp.cmd_stage(self.h, self.state)
        self.assertEqual(self.state.txn["staged"]["dbus-common-1:1.16.6-1.fc45.noarch"]["source"], "koji-signed")

    def test_a_copy_whose_header_differs_is_not_staged(self):
        self.h.answers[("rpm", "-qp", "--nosignature", "--qf")] = rp.Result(0, "c" * 64)
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_stage(self.h, self.state)
        self.assertEqual(e.exception.code, "rollback_not_ready")

    def test_new_packages_from_a_signed_repo_must_be_signed(self):
        self.h.answers[("rpmkeys", "-K")] = lambda argv: rp.Result(1 if "--nosignature" not in argv else 0)
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_stage(self.h, self.state)
        self.assertEqual(e.exception.code, "unsigned_or_corrupt")
        self.h.repos = {"updates": False}  # a repo that asks for no signature: digests only
        self.assertTrue(rp.cmd_stage(self.h, self.state)["ok"])

    def bad_signature(self, *names, honours_excludes=True):
        """These packages fail rpmkeys -K; dnf5 leaves out what --exclude names, as the real one does."""
        self.h.answers[("rpmkeys", "-K")] = lambda argv: rp.Result(
            1 if "/new/" in argv[-1] and any(os.path.basename(argv[-1]).startswith(n + "-") for n in names) else 0)
        store = self.h.answers[("dnf5", "-y", "-q", "upgrade")]

        def planned(argv):
            out = {a[len("--exclude="):] for a in argv if a.startswith("--exclude=")} if honours_excludes else set()
            self.txn_json = {**TXN, "rpms": [r for r in TXN["rpms"] if rp.nevra_name(r["nevra"]) not in out]}
            return store(argv)
        self.h.answers[("dnf5", "-y", "-q", "upgrade")] = planned

    def test_one_package_with_a_bad_signature_is_left_out_and_the_rest_is_applied(self):
        self.bad_signature("dbus-common")
        out = rp.cmd_stage(self.h, self.state)
        self.assertEqual(out["held"], [{"name": "dbus-common", "reason": rp.UNSIGNED}])
        txn = self.state.txn
        self.assertEqual(sorted(txn["plan"]["upgrade"]), ["glibc.x86_64"])
        self.assertFalse([n for n in txn["new_files"] if "dbus" in n])  # never among the files the replay installs
        self.rpms = set(OLD)
        real = self.h.answers[("dnf5", "-y", "replay")]

        def replay(argv):
            out = real(argv)
            self.rpms = (set(NEW) - {"dbus-common-1.16.7-1.fc45.noarch"}) | {"dbus-common-1.16.6-1.fc45.noarch"}
            return out
        self.h.answers[("dnf5", "-y", "replay")] = replay
        self.assertEqual(self.applied()["held"], out["held"])
        self.assertIn("--exclude=dbus-common", self.replays[0])

    def test_a_package_left_out_for_its_signature_stays_out_when_another_has_no_old_copy(self):
        self.bad_signature("libdnf5-plugin-x")
        for url in [u for u in self.h.remote if "dbus" in u]:
            del self.h.remote[url]
        out = rp.cmd_stage(self.h, self.state)
        self.assertEqual(sorted(x["name"] for x in out["held"]), ["dbus-common", "libdnf5-plugin-x"])
        self.assertEqual(self.state.txn["excludes"], ["dbus-common", "libdnf5-plugin-x"])
        self.assertEqual(sorted(self.state.txn["plan"]["upgrade"]), ["glibc.x86_64"])

    def nothing_to_do_when_empty(self):
        """As dnf5 does: with nothing to upgrade it exits 0, says so, and stores no transaction."""
        store = self.h.answers[("dnf5", "-y", "-q", "upgrade")]

        def planned(argv):
            out = store(argv)
            if self.txn_json["rpms"]:
                return out
            rp.shutil.rmtree([a for a in argv if a.startswith("--store=")][0][len("--store="):])
            return rp.Result(0, "Nothing to do.\n")
        self.h.answers[("dnf5", "-y", "-q", "upgrade")] = planned

    def test_an_up_to_date_machine_has_nothing_to_apply(self):
        self.txn_json = {"version": "1.0", "rpms": []}
        self.nothing_to_do_when_empty()
        out = self.applied()
        self.assertEqual((out["applied"], out["nothing_to_apply"], out["held"]), (0, True, []))
        self.assertEqual(self.replays, [])

    def test_when_every_pending_update_is_left_out_it_says_which_and_why(self):
        # rack-laptop, 2026-12-25: warp-terminal (signature) and tailscale (no old copy) were all that was pending.
        self.txn_json = {**TXN, "rpms": [r for r in TXN["rpms"] if rp.nevra_name(r["nevra"]) in ("glibc", "dbus-common")]}
        base = self.txn_json["rpms"]
        self.h.answers[("rpmkeys", "-K")] = lambda argv: rp.Result(1 if "/new/packages/dbus-common" in argv[-1] else 0)
        for url in [u for u in self.h.remote if "glibc" in u]:
            del self.h.remote[url]
        store = self.h.answers[("dnf5", "-y", "-q", "upgrade")]

        def planned(argv):
            left = {a[len("--exclude="):] for a in argv if a.startswith("--exclude=")}
            self.txn_json = {**TXN, "rpms": [r for r in base if rp.nevra_name(r["nevra"]) not in left]}
            return store(argv)
        self.h.answers[("dnf5", "-y", "-q", "upgrade")] = planned
        self.nothing_to_do_when_empty()
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_apply(self.h, self.state)
        self.assertEqual(e.exception.code, "rollback_not_ready")
        self.assertEqual({x["name"]: x["reason"] for x in e.exception.detail["held"]},
                         {"dbus-common": rp.UNSIGNED, "glibc": "no verified copy of the installed version"})
        self.assertEqual(self.replays, [])

    def test_no_stored_transaction_without_dnf5_saying_why_is_a_failure(self):
        self.h.answers[("dnf5", "-y", "-q", "upgrade")] = rp.Result(0, "")
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_stage(self.h, self.state)
        self.assertEqual(e.exception.code, "plan_failed")

    def test_a_package_that_stays_in_the_plan_although_left_out_refuses_the_change(self):
        self.bad_signature("dbus-common", honours_excludes=False)
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_stage(self.h, self.state)
        self.assertEqual(e.exception.code, "unsigned_or_corrupt")

    def test_more_than_a_few_bad_signatures_refuse_the_whole_change(self):
        extra = [{"nevra": f"app{i}-2-1.fc45.x86_64", "action": "Install", "reason": "User",
                  "repo_id": "@stored_transaction(updates)", "package_path": f"./packages/app{i}-2-1.fc45.x86_64.rpm"}
                 for i in range(rp.MAX_UNSIGNED + 1)]
        self.txn_json = {**TXN, "rpms": TXN["rpms"] + extra}
        self.h.answers[("rpmkeys", "-K")] = lambda argv: rp.Result(1 if "/app" in argv[-1] else 0)
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_stage(self.h, self.state)
        self.assertEqual(e.exception.code, "unsigned_or_corrupt")
        self.assertEqual(self.replays, [])

    def test_an_epoch_package_applies_without_a_false_failure_and_the_replay_keeps_the_options(self):
        self.applied()
        self.assertIn("--setopt=installonly_limit=0", self.replays[0])
        self.assertEqual(self.state.txn["outcome"], "ok")

    def test_rollback_replays_a_reverse_transaction_built_from_what_is_installed(self):
        self.applied()
        self.h.files["/boot/vmlinuz-6.8.0-151-generic"] = b""
        out = rp.cmd_rollback(self.h, self.state)
        acts = sorted((r["action"], r["nevra"]) for r in self.reverse["rpms"])
        self.assertIn(("Downgrade", "glibc-2.44-2.fc45.x86_64"), acts)
        self.assertIn(("Replaced", "glibc-2.44-3.fc45.x86_64"), acts)
        self.assertIn(("Remove", "libdnf5-plugin-x-5.4.10.0-1.fc45.x86_64"), acts)
        self.assertNotIn("kernel-core-7.3.9-200.fc45.x86_64", [n for _, n in acts])
        self.assertIn(["grubby", "--set-default", "/boot/vmlinuz-6.8.0-151-generic"], self.h.calls)
        self.assertTrue(out["ok"], out)

    def test_duplicates_left_by_an_interrupted_apply_are_cleared_first(self):
        self.applied()
        self.state.set_state("applying")
        self.rpms = set(OLD) | {"glibc-2.44-3.fc45.x86_64", "dbus-common-1.16.7-1.fc45.noarch"}

        def rpm_e(argv):
            for n in argv[5:]:
                self.rpms.discard(n)
            return rp.Result(0)
        self.h.answers[("rpm", "-e")] = rpm_e
        out = rp.cmd_rollback(self.h, self.state)
        erase = [c for c in self.h.calls if c[:2] == ["rpm", "-e"]][0]
        self.assertEqual(sorted(erase[5:]), ["dbus-common-1.16.7-1.fc45.noarch", "glibc-2.44-3.fc45.x86_64"])
        self.assertTrue(any(c[:3] == ["dnf5", "-y", "reinstall"] for c in self.h.calls))
        self.assertTrue(out["ok"], out)

    def test_a_replay_that_changed_nothing_leaves_nothing_stuck(self):
        self.h.answers[("dnf5", "-y", "replay")] = rp.Result(1)
        with self.assertRaises(rp.Fail) as e:
            rp.cmd_apply(self.h, self.state)
        self.assertEqual(e.exception.detail["changed"], False)
        self.assertEqual(self.state.txn["state"], "staged")

    def test_needs_restarting_comes_from_dnf5(self):
        self.h.answers[("dnf5", "-C", "-q", "needs-restarting")] = rp.Result(1)
        self.assertTrue(rp.Dnf(self.h).reboot_required())


class Refusals(unittest.TestCase):
    def setUp(self):
        self.h = FakeHost()

    def tearDown(self):
        self.h.cleanup()

    def test_only_one_known_subcommand(self):
        real = rp.sys.stdout
        rp.sys.stdout = io.StringIO()
        try:
            for argv in (["relay-priv"], ["relay-priv", "apply", "x"], ["relay-priv", "appl"], ["relay-priv", "--help"]):
                self.assertEqual(rp.main(argv), 2)
        finally:
            rp.sys.stdout = real

    def test_it_refuses_to_run_outside_isolated_mode(self):
        real = rp.sys.stdout
        rp.sys.stdout = io.StringIO()
        try:
            self.assertEqual(rp.main(["relay-priv", "status"]), 1)  # the test process is not started with -I
        finally:
            rp.sys.stdout = real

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
            self.assertTrue(rp.cmd_status(self.h, rp.State(self.h))["running"])
        finally:
            os.close(fd)

    def test_untrusted_paths_are_named_also_through_symlinks_and_missing_entries(self):
        d = tempfile.mkdtemp()
        try:
            self.assertIn(os.path.realpath(d), rp.check_trust([d]))  # owned by the test user, not root
            self.assertIn(os.path.realpath(d), rp.check_trust([os.path.join(os.path.realpath(d), "missing.zip")]))
            os.symlink("/usr", os.path.join(d, "link"))
            self.assertIn(os.path.realpath(d), rp.check_trust([os.path.join(os.path.realpath(d), "link")]))
        finally:
            shutil.rmtree(d)

    def test_urls_are_logged_without_credentials_queries_or_path_secrets(self):
        out = rp.redact("get https://u:secret@host/token/ABC/a.deb?token=x done")
        self.assertEqual(out, "get https://host/.../a.deb done")

    def test_a_log_that_cannot_be_written_never_stops_the_answer(self):
        h = rp.Host(self.h.state_dir)
        os.mkdir(h.log_path)  # cannot be opened as a file
        h.log("x")  # no exception

    def test_a_staged_file_must_be_a_regular_file_of_its_owner(self):
        p = os.path.join(self.h.tmp, "f")
        with open(p, "wb") as f:
            f.write(b"x")
        os.symlink(p, p + ".lnk")
        with self.assertRaises(rp.Fail):
            rp.check_staged_file(p + ".lnk", hashlib.sha256(b"x").hexdigest())

    def test_a_timeout_kills_the_whole_process_group(self):
        import time
        h = rp.Host(self.h.state_dir)
        marker = os.path.join(self.h.tmp, "marker")
        res = h.run(["/bin/sh", "-c", f"(sleep 2; echo late > {marker}) & sleep 5"], timeout=0.5)
        self.assertEqual(res.rc, 124)
        time.sleep(2.5)
        self.assertFalse(os.path.exists(marker))  # the grandchild was killed with its group


class Shebang(unittest.TestCase):
    def test_the_shebang_is_one_flag_linux_can_pass(self):
        with open(PRIV) as f:
            self.assertEqual(f.readline().strip(), "#!/usr/bin/python3 -I")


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
        # The boot time (sysctl on macOS) and the guest probe (pgrep) would take answers from the queue.
        from unittest import mock
        for p in (mock.patch.object(drivers, "boot_time", lambda: 1000.0),
                  mock.patch.object(drivers, "probe_guests", lambda manager: {"guests": [], "guests_unknown": []})):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.drivers._run = self.real_run

    def installed(self, path=None):
        """PRIV_PATH -> an existing file (or the given path) for this test."""
        from unittest import mock
        if path is None:
            fd, path = tempfile.mkstemp()
            os.close(fd)
            self.addCleanup(os.unlink, path)
        p = mock.patch.object(self.drivers, "PRIV_PATH", path)
        p.start()
        self.addCleanup(p.stop)
        return path

    def no_sleep(self):
        from unittest import mock
        slept = []
        p = mock.patch.object(self.drivers.time, "sleep", slept.append)
        p.start()
        self.addCleanup(p.stop)
        return slept

    def fake_run(self, argv, timeout=120.0):
        import subprocess
        self.calls.append(argv)
        if argv[0] == "systemctl":  # the failed-services question: no failed unit, and no answer used up
            return subprocess.CompletedProcess(argv, 0, "", "")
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

    def test_a_scheduled_reboot_says_how_long_to_wait_for_the_machine_to_go_down(self):
        self.answers = [(0, json.dumps({"ok": True, "in_s": 5}), "")]
        out = self.driver().reboot()
        self.assertEqual((out["ok"], out["wait_down_s"]), (True, 5 + self.drivers.REBOOT_GRACE_S))

    def test_a_sudo_refusal_is_summed_up(self):
        self.answers = [(1, "", "sudo: a password is required\n")]
        self.assertIn("not allowed through sudo", self.driver().reboot()["error"])

    def test_a_sudo_rs_refusal_is_summed_up(self):
        self.answers = [(1, "", "sudo: interactive authentication is required\n")]  # sudo-rs on rack1
        self.assertIn("not allowed through sudo", self.driver().reboot()["error"])

    def test_a_timed_out_apply_is_followed_to_its_outcome(self):
        self.answers = [(124, "", "timed out"),
                        (0, json.dumps({"ok": True, "running": True, "txn": {"state": "applying"}}), ""),
                        (0, json.dumps({"ok": True, "running": False, "txn": {"state": "applied", "outcome": "failed"}}), "")]
        real_sleep = self.drivers.time.sleep
        self.drivers.time.sleep = lambda s: None
        try:
            out = self.driver().apply_updates()
        finally:
            self.drivers.time.sleep = real_sleep
        self.assertEqual((out["ok"], out["state"]), (False, "applied"))  # applied, but not as planned

    def test_status_is_numbers_and_booleans_even_when_relay_priv_refuses(self):
        self.answers = [(1, json.dumps({"ok": False, "error": "untrusted_path"}), "")]
        st = self.driver().status()
        self.assertEqual((st["pending"], st["reboot_required"], st["changed"], st["error"]), (0, False, False, "untrusted_path"))
        self.assertEqual(st["priv_error"], "untrusted_path")

    def test_a_failed_privileged_list_says_so(self):
        self.installed()
        self.answers = [(1, "", "sudo: a password is required\n"), (0, "Inst sudo [1.0] (1.1 Ubuntu [amd64])\n", "")]
        d = self.driver()
        self.assertTrue(d.privileged)
        out = d.list_updates()
        self.assertIn("not allowed through sudo", out["priv_error"])
        self.assertEqual((out["count"], out["priv_ok"]), (1, False))
        self.assertEqual(self.calls[0][:2], ["sudo", "-n"])
        self.assertEqual(self.calls[1][0], "apt-get")

    def test_a_working_privileged_list_says_so(self):
        self.installed()
        self.answers = [(0, json.dumps({"ok": True, "count": 2, "packages": [], "manager": "apt",
                                        "running_guests": ["incus:web"]}), "")]
        out = self.driver().list_updates()
        self.assertEqual((out["priv_ok"], out["guests"], out["running_guests"]), (True, ["incus:web"], ["incus:web"]))
        self.assertNotIn("priv_error", out)

    def test_a_missing_relay_priv_is_reported(self):
        self.installed(os.path.join(tempfile.gettempdir(), "relay-priv-that-does-not-exist"))
        self.answers = [(0, "Inst sudo [1.0] (1.1 Ubuntu [amd64])\n", "")]
        out = self.driver().list_updates()
        self.assertIn("not installed", out["priv_error"])
        self.assertEqual(out["count"], 1)
        self.assertFalse(any(argv[0] == "sudo" for argv in self.calls))
        pf = self.driver().preflight()
        self.assertEqual(pf["ok"], False)
        self.assertIn("not installed", pf["error"])
        self.assertFalse(any(argv[0] == "sudo" for argv in self.calls))

    def test_preflight_refuses_a_sudo_refusal(self):
        self.installed()
        slept = self.no_sleep()
        self.answers = [(1, "", "sudo: a password is required\n")] * 3
        pf = self.driver().preflight()
        self.assertEqual(pf["ok"], False)
        self.assertIn("not allowed through sudo", pf["error"])
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(slept, [self.drivers.PREFLIGHT_PAUSE_S] * 2)

    def test_preflight_tries_again_after_a_busy_answer(self):
        self.installed()
        self.no_sleep()
        sha = self.drivers.checkout_sha256()
        self.answers = [(1, json.dumps({"ok": False, "error": "busy"}), ""),
                        (0, json.dumps({"ok": True, "sha256": sha, "txn": {"state": "none"}}), "")]
        pf = self.driver().preflight()
        self.assertEqual((pf["ok"], pf["txn"], len(self.calls)), (True, "none", 2))

    def test_preflight_refuses_another_sha256(self):
        self.installed()
        self.answers = [(0, json.dumps({"ok": True, "sha256": "00" * 32, "txn": {"state": "none"}}), "")]
        pf = self.driver().preflight()
        with open(PRIV, "rb") as f:
            expected = hashlib.sha256(f.read()).hexdigest()
        self.assertEqual((pf["ok"], pf["expected_sha256"], pf["sha256"]), (False, expected, "00" * 32))
        self.assertIn("differs from the one this code expects", pf["error"])

    def test_the_expected_sha256_is_this_revisions_relay_priv(self):
        # R-sha: the constant the preflight compares with must be sha256(tools/relay-priv) of the same revision.
        with open(PRIV, "rb") as f:
            self.assertEqual(self.drivers.RELAY_PRIV_SHA256, hashlib.sha256(f.read()).hexdigest())

    def test_preflight_compares_with_the_constant_without_a_checkout_copy(self):
        # A code copy of relay/ alone (no tools/relay-priv) still compares: a different installed file refuses.
        from unittest import mock
        self.installed()
        gone = mock.patch.object(self.drivers, "CHECKOUT_PRIV", os.path.join(tempfile.gettempdir(), "no-such-relay-priv"))
        gone.start()
        self.addCleanup(gone.stop)
        self.assertIsNone(self.drivers.checkout_sha256())
        self.answers = [(0, json.dumps({"ok": True, "sha256": "00" * 32, "txn": {"state": "none"}}), "")]
        pf = self.driver().preflight()
        self.assertFalse(pf["ok"])  # it used to pass without any comparison
        self.assertEqual(pf["expected_sha256"], self.drivers.RELAY_PRIV_SHA256)
        self.assertIn("differs from the one this code expects", pf["error"])
        self.answers = [(0, json.dumps({"ok": True, "sha256": self.drivers.RELAY_PRIV_SHA256,
                                        "txn": {"state": "none"}}), "")]
        self.assertTrue(self.driver().preflight()["ok"])

    def test_preflight_refuses_when_the_installed_file_cannot_be_hashed(self):
        # relay-priv status without a sha256, and the installed path cannot be read: refused, never "ok".
        path = self.installed()
        os.chmod(path, 0)
        if os.access(path, os.R_OK):  # root reads anything
            self.skipTest("this account can read a mode-0 file")
        self.answers = [(0, json.dumps({"ok": True, "txn": {"state": "none"}}), "")]
        pf = self.driver().preflight()
        self.assertEqual((pf["ok"], pf["sha256"]), (False, None))
        self.assertIn("cannot be hashed", pf["error"])

    def test_preflight_hashes_the_installed_file_when_status_gives_no_sha256(self):
        path = self.installed()
        with open(path, "wb") as f, open(PRIV, "rb") as src:
            f.write(src.read())
        self.answers = [(0, json.dumps({"ok": True, "txn": {"state": "none"}}), "")]
        pf = self.driver().preflight()
        self.assertEqual((pf["ok"], pf["sha256"]), (True, self.drivers.RELAY_PRIV_SHA256))

    def test_dry_preflight_compares_with_the_constant(self):
        from unittest import mock
        path = self.installed()
        with open(path, "wb") as f, open(PRIV, "rb") as src:
            f.write(src.read())
        p = mock.patch.object(self.drivers, "CHECKOUT_PRIV", os.path.join(tempfile.gettempdir(), "no-such-relay-priv"))
        p.start()
        self.addCleanup(p.stop)
        d = self.drivers.RealDriver("rack1", self.cfg, dry_run=True)
        d.manager = "apt"
        self.assertIs(d.preflight()["matches_checkout"], True)
        self.assertEqual(self.calls, [])

    def test_preflight_accepts_an_open_change(self):
        self.installed()
        self.answers = [(0, json.dumps({"ok": True, "sha256": self.drivers.checkout_sha256(), "interrupted": True,
                                        "txn": {"state": "applied", "id": "t1"}}), "")]
        pf = self.driver().preflight()
        self.assertEqual((pf["ok"], pf["txn"], pf["warnings"]), (True, "applied", ["interrupted"]))
        self.assertEqual(self.calls, [self.drivers.PRIV + ["status"]])

    def test_dry_preflight_never_calls_sudo(self):
        path = self.installed()
        with open(path, "wb") as f, open(PRIV, "rb") as src:
            f.write(src.read())
        d = self.drivers.RealDriver("rack1", self.cfg, dry_run=True)
        d.manager = "apt"
        pf = d.preflight()
        self.assertEqual((pf["ok"], pf["dry_run"], pf["installed"], pf["matches_checkout"]), (True, True, True, True))
        self.assertEqual(self.calls, [])

    def test_macos_preflight_makes_no_call(self):
        pf = self.driver("macos").preflight()
        self.assertEqual((pf["ok"], pf["person_step"]), (True, True))
        self.assertEqual(self.calls, [])

    def test_macos_changes_for_real_are_the_persons_step(self):
        d = self.driver("macos")
        self.assertTrue(d.person_step_apply)
        for out in (d.apply_updates(), d.reboot(), d.rollback()):
            self.assertEqual((out["ok"], out["person_step"]), (False, True))
        self.assertEqual(self.calls, [])  # relay-priv is never called on macOS

    def test_dnf5_tells_whether_a_reboot_is_needed(self):
        real_which = self.drivers.shutil.which
        self.drivers.shutil.which = lambda n: "/usr/bin/" + n if n == "dnf5" else None
        self.answers = [(100, "glibc.x86_64  2.44-3.fc45  updates\n", ""),
                        (1, "Core libraries or services have been updated since boot-up:\n  * kernel\n\n"
                            "Reboot is required to fully utilize these updates.\n", "")]
        try:
            out = self.drivers.list_updates_native("dnf")
        finally:
            self.drivers.shutil.which = real_which
        self.assertEqual((out["count"], out["reboot_required"]), (1, True))

    def test_the_apt_listing_without_relay_priv_follows_apts_own_simulation(self):
        self.answers = [(0, "Inst sudo [1.0] (1.1 Ubuntu:24.04/noble-security [amd64])\nInst libz3-4 (4.13 Ubuntu [amd64])\n", "")]
        out = self.drivers.list_updates_native("apt")
        self.assertEqual(out["packages"], [{"name": "sudo", "from": "1.0", "to": "1.1"}, {"name": "libz3-4", "from": "", "to": "4.13"}])


class AgentAndChange(unittest.TestCase):
    def setUp(self):
        import sys
        sys.path.insert(0, HERE)
        from helpers import Script, channel
        from relay.agent import Agent
        from relay.sim import SimDriver, SimWorld, homelab
        from relay.simrun import DEFAULT_CONFIG, LocalClient, SimClock
        from relay.config import loads
        self.clock = SimClock()
        self.cfg = loads(DEFAULT_CONFIG)
        self.world = SimWorld(homelab(self.clock), self.clock, [], [])
        self.ch = channel(self.cfg, clock=self.clock)
        self.s = Script(self.ch)
        self.s.scheduled_and_approved(["rack2", "rack-laptop", "vps1", "rack1", "ms1"])
        self.drv = SimDriver(self.world, "rack2")
        self.answers = []
        self.agent = Agent("rack2", self.cfg, LocalClient(self.ch, self.world, "rack2"), self.drv,
                           lambda m, c: self.answers.pop(0), clock=self.clock)

    def test_the_agent_closes_its_change_once_its_machine_is_done(self):
        results = [{"ok": False, "error": "reboot_pending"}, {"ok": True}]
        closed = []
        self.drv.done = lambda: closed.append(1) or results.pop(0)
        self.agent.prepare()
        self.assertEqual(closed, [])
        self.s.patch("rack2")
        self.agent.prepare()
        self.agent.prepare()  # the first close failed: tried again
        self.agent.prepare()
        self.assertEqual(closed, [1, 1])
        recs = [r for r in self.ch.actions("rack2") if r["action"] == "close_change"]
        self.assertEqual([r["ok"] for r in recs], [False, True])

    def test_a_real_reboot_is_recorded_before_the_agent_waits_for_the_machine_to_go_down(self):
        import relay.agent as agent_mod
        events = []
        self.drv.reboot = lambda: {"ok": True, "in_s": 5, "wait_down_s": 125.0}
        real_log, real_sleep = self.agent.client.log_action, agent_mod.time.sleep
        self.agent.client.log_action = lambda rec: events.append(("logged", rec["action"])) or real_log(rec)
        agent_mod.time.sleep = lambda s: events.append(("slept", s))
        try:
            self.agent.act({"action": "reboot", "args": {}, "why": "x"}, None, 1, 0.0)
        finally:
            agent_mod.time.sleep = real_sleep
            self.agent.client.log_action = real_log
        self.assertEqual(events, [("logged", "reboot"), ("slept", 125.0)])

    def test_back_is_refused_while_the_machine_still_needs_a_reboot(self):
        self.s.ok("rack2", "going_down")
        self.world.apply_updates("rack2")
        self.clock.advance(3600)
        back = json.dumps({"action": "post", "args": {"type": "back", "to": ["all"], "body": "back"}, "why": "done"})
        self.answers = [back, back, back]
        d = self.agent.decide(self.agent.prepare())
        self.assertIsNone(d.act)
        self.assertIn("still needs a reboot", d.error)
        self.world.reboot("rack2")
        self.clock.advance(600)
        self.world.tick()
        self.answers = [back]
        d = self.agent.decide(self.agent.prepare())
        self.assertEqual(d.post["type"], "back")


if __name__ == "__main__":
    unittest.main()
