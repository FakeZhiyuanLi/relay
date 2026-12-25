"""The real driver: an agent's actions on its own machine, and its outside checks of another machine.

Listing updates and outside checks need no privileges. On Linux, applying updates, rebooting and rolling
back go through relay-priv (`sudo -n /usr/local/sbin/relay-priv <subcommand>`, tools/relay-priv), which the
person installs with tools/install-relay-priv; see docs/RELAY-PRIV.md. On macOS (ms1) the update needs a
volume owner's password and, with FileVault on, the person at the console after the restart, so applying,
rebooting and rolling back for real are the person's step: the driver says so (`person_step`) and the agent
asks for Help. In dry-run mode the driver lists and checks for real but changes nothing, and never calls sudo
or relay-priv: apply, reboot and rollback answer as relay-priv would (a second apply is `transaction_open`,
a reboot without a reason is `no_reboot_needed`, a rollback without a change is `nothing_to_roll_back`), so a
rehearsal runs the whole protocol, reboot and back gate included. With `person_step` (macOS, dry run only)
the dry run rehearses the real day's person step instead.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from .config import Config
from .rules import dry_allow_text, guest_names, guests_text

PRIV_PATH = "/usr/local/sbin/relay-priv"
PRIV = ["sudo", "-n", PRIV_PATH]
# The relay-priv this code was written for: the installed /usr/local/sbin/relay-priv must have this sha256 for a
# --for-real start. It is sha256(tools/relay-priv) of the same revision (a test asserts that they match), so a
# deployed copy of the relay/ package alone, without tools/, still checks the installed file.
RELAY_PRIV_SHA256 = "383694186edb7e7d85076e408b9a1d6912086a9b9ca3ae85c69a1a51b5e76fa9"
# The checkout's own copy (only the test that keeps RELAY_PRIV_SHA256 current reads it).
CHECKOUT_PRIV = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools", "relay-priv")
REBOOT_GRACE_S = 120.0  # how long a scheduled reboot may take to stop the agent
LIST_REUSE_S = 300.0  # a same-boot listing this young is reused instead of running the package manager again
GUESTS_CACHE_S = 60.0  # how long a guest probe is reused (counted from the end of the probe)
GUESTS_PROBE_BUDGET_S = 30.0  # the slow guest listings stop after this long; what they did not check is guests_unknown
GUESTS_COUNT_TIMEOUT_S = 5.0  # each cheap process count (pgrep), outside the listings' budget: it always runs
MAX_FAILED = 30  # failed services named in a status or a record
MAX_GUESTS = 20
# A failing outside check is tried this many more times, this many seconds apart, before it counts as failed
# (rules.check_retries / rules.check_retry_s override them).
CHECK_RETRIES = 2
CHECK_RETRY_S = 30.0
ATTEMPTS_SEP = "; earlier: "
# The checks of one check request (every attempt and the pauses between them) take at most this share of
# rules.check_within_s, so the agent still has the rest to post its check_result before that deadline.
CHECK_TIME_SHARE = 0.5
CHECK_MIN_ATTEMPT_S = 1.0  # an attempt is not started with less time than this left
PLANNING_KEEP_S = 300.0  # how long a machine's measured planning facts stand
SERVICES_TIMEOUT_S = 15.0  # one systemctl question
STARTING_MAX_S = 300.0  # how long after a boot the agent waits for systemd to finish starting services
CHECK_TIMEOUT_S = 10.0  # one network attempt (tcp, http, https)
CHECK_CMD_TIMEOUT_S = 300.0  # one cmd: attempt
PREFLIGHT_TRIES = 3
PREFLIGHT_PAUSE_S = 10.0
LINUX = ("apt", "dnf")
PERSON_STEP = ("On macOS the update needs a volume owner's password, and with FileVault on the person must unlock "
               "the machine after its restart: ask the person (help) to install the update at the console, and post "
               "back once the machine is up and you are running again.")
DRY_PERSON_NOTE = " Dry run: the person is asked but installs nothing and does not restart; post back after their answer."
PERSON_STEP_DRY = PERSON_STEP + DRY_PERSON_NOTE
NO_MACOS_ROLLBACK = "macOS has no rollback of system updates: ask the person (help)."
# relay-priv's own texts (tools/relay-priv _ensure_staged and cmd_reboot), so a dry run reads like the real day.
TRANSACTION_OPEN = ("your last change is still open: it closes once its outside check passed and the machine "
                    "rebooted as needed. If you are in your slot, reboot if required and post back.")
NO_REBOOT_NEEDED = "nothing changed in this boot that needs a reboot"
# A dry run never tells anyone to create relay-priv's allow-reboot file (it would outlive the rehearsal and disarm
# relay-priv's guest guard for the real day's first reboot), nor to stop a guest: only an allowance lifts a guests
# block, and a rehearsal stops nothing. The shared guests text for a dry run (T1); {machine} is filled in.
DRY_ALLOW_REBOOT = dry_allow_text("N", "{machine}")  # rules.dry_allow_text as a template
# relay-priv's own guests_running detail still offers "stop them" (tools/relay-priv is not changed here); a real
# reboot comes after the approval, so the agent reads the shared after-approval text (T1, rules.guests_text) instead.
# fixed4#3: a dry reboot with guests running says what the real day needs, by whether the person allowed the reboot.
DRY_REFUSE_NOTE = " For real, relay-priv would refuse the reboot."  # the agent's dry gate refusal ends the same way


def dry_guests_note(machine: str, guests: List[str], allowed: Optional[bool], version: Any = "N") -> str:
    """The note of a dry reboot that finds guests running. Allowed (the gate passed on the person's allowance): what
    relay-priv also needs for real, and no request to allow it again. Not allowed or not known (guests that started
    after the gate): the T1 dry text (rules.guests_text), which asks for the allowance and never for the file."""
    if allowed is True:
        return (f"dry run: the reboot with guests running ({guest_names(guests)}) was allowed; for real, relay-priv "
                "also needs the guests stopped or its allow-reboot file.")
    return guests_text(machine, guests, version if version is not None else "N", dry=True) + DRY_REFUSE_NOTE


def _run(argv: List[str], timeout: float = 120.0) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        out = e.stdout or ""
        if isinstance(out, bytes):  # TimeoutExpired keeps the partial output undecoded, even with text=True
            out = out.decode("utf-8", "replace")
        return subprocess.CompletedProcess(argv, 124, out, f"timed out after {int(timeout)} s")


def _try_run(argv: List[str], timeout: float) -> subprocess.CompletedProcess:
    """_run for optional tools: a missing binary is an answer (rc 127), not an exception."""
    try:
        return _run(argv, timeout)
    except OSError as e:
        return subprocess.CompletedProcess(argv, 127, "", type(e).__name__)


def _dnf5_reboot(p: subprocess.CompletedProcess) -> Optional[bool]:
    """True only when dnf5 says a reboot is needed; an error exit (also rc 1) is unknown (None), not a reboot."""
    if p.returncode == 0:
        return False
    text = ((p.stdout or "") + (p.stderr or "")).lower()
    if p.returncode == 1 and ("reboot" in text or "since boot" in text):
        return True
    return None


def detect_manager() -> str:
    if platform.system() == "Darwin":
        return "macos"
    if shutil.which("apt-get"):
        return "apt"
    if shutil.which("dnf"):
        return "dnf"
    return "unknown"


_BOOT: Dict[str, float] = {}


def boot_time() -> Optional[float]:
    """When this machine booted (epoch seconds), read once per process; None if it cannot be read. Linux reads
    btime from /proc/stat (no process); macOS asks sysctl kern.boottime."""
    if "t" not in _BOOT:
        t: Optional[float] = None
        try:
            if platform.system() == "Darwin":
                m = re.search(r"sec = (\d+)", _run(["sysctl", "-n", "kern.boottime"], 10).stdout or "")
                t = float(m.group(1)) if m else None
            else:
                with open("/proc/stat", "r", encoding="ascii", errors="replace") as f:
                    for line in f:
                        if line.startswith("btime "):
                            t = float(line.split()[1])
                            break
        except (OSError, ValueError, IndexError):
            t = None
        if t is None:
            return None  # not cached: asked again next time
        _BOOT["t"] = t
    return _BOOT["t"]


def _sha256(path: str) -> Optional[str]:
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def checkout_sha256() -> Optional[str]:
    """The sha256 of this checkout's tools/relay-priv (None if it cannot be read). Only the test that keeps
    RELAY_PRIV_SHA256 current needs it: the preflight compares with the constant."""
    return _sha256(CHECKOUT_PRIV)


def priv_file_facts() -> Dict[str, Any]:
    """The installed relay-priv as any account sees it (install-relay-priv installs it 0755): no sudo, so a
    dry run may ask. matches_checkout says whether it is the relay-priv this code expects (RELAY_PRIV_SHA256);
    None when the installed file cannot be read."""
    installed = os.path.exists(PRIV_PATH)
    sha = _sha256(PRIV_PATH) if installed else None
    return {"installed": installed, "sha256": sha,
            "matches_checkout": (sha == RELAY_PRIV_SHA256) if sha else None}


def _count(p: subprocess.CompletedProcess) -> Optional[int]:
    """pgrep -c's answer: a number (rc 1 with 0 means none), or None when it said something else."""
    out = (p.stdout or "").strip()
    if p.returncode in (0, 1) and out.isdigit():
        return int(out)
    if p.returncode == 1 and not out:
        return 0
    return None


def probe_guests(manager: str, budget: float = GUESTS_PROBE_BUDGET_S) -> Dict[str, List[str]]:
    """Containers and VMs running on this machine, seen without root, in relay-priv's running_guests strings
    (tools/relay-priv). Only on Linux (apt, dnf): elsewhere nothing is run. What the probe could not tell goes
    to guests_unknown, never into the count.

    The slow listings (incus list, docker ps) share `budget` seconds: each gets what is left of it, and one with
    no time left is not run (guests_unknown says which). The cheap process counts (pgrep for the lxc monitor,
    qemu-system, conmon and containerd-shim) are outside that budget: they always run, each with its own
    GUESTS_COUNT_TIMEOUT_S, so a wedged daemon that used up the budget cannot hide its containers."""
    guests: List[str] = []
    unknown: List[str] = []
    if manager not in LINUX:
        return {"guests": guests, "guests_unknown": unknown}
    used = [0.0]  # seconds the slow listings took
    skipped: List[str] = []

    def listing(argv: List[str], timeout: float) -> Optional[subprocess.CompletedProcess]:
        """A slow listing inside the shared budget; None when no time was left for it (not run)."""
        left = budget - used[0]
        if left < 1.0:
            skipped.append(" ".join(argv[:2]))
            return None
        t0 = time.monotonic()
        try:
            return _try_run(argv, min(timeout, left))
        finally:
            used[0] += max(0.0, time.monotonic() - t0)

    def count(argv: List[str]) -> subprocess.CompletedProcess:
        return _try_run(argv, GUESTS_COUNT_TIMEOUT_S)

    def why(what: str, r: Optional[subprocess.CompletedProcess]) -> str:
        if r is None:
            return f"{what} not run (the guest probe's {int(budget)} s were used)"
        return f"{what} timed out" if r.returncode == 124 else f"{what} refused for this account"

    if shutil.which("incus"):
        r = listing(["incus", "list", "--all-projects", "-f", "csv", "-c", "ns"], 15)
        if r is not None and r.returncode == 0:
            guests += [f"incus:{line.split(',')[0]}" for line in r.stdout.splitlines() if line.endswith(",RUNNING")]
        else:
            # Not in incus-admin (or incus did not answer): count from the processes. A container's monitor is
            # titled "[lxc monitor] /var/lib/incus/containers NAME"; a VM is a qemu-system process.
            p = count(["pgrep", "-a", "-f", "^\\[lxc monitor\\]"])
            if p.returncode == 0:
                for line in p.stdout.splitlines():
                    parts = line.split()
                    if len(parts) >= 2:
                        guests.append(f"incus:{parts[-1]}")
            vms = _count(count(["pgrep", "-c", "-f", "qemu-system-"]))
            if vms:
                guests.append(f"incus VMs (process count): {vms}")
            counted = p.returncode in (0, 1) and vms is not None
            unknown.append(why("incus list", r) + ("; counted from processes" if counted else
                                                   "; not counted: the process count gave no answer"))
    n = _count(count(["pgrep", "-c", "-x", "conmon"]))
    if n is None:
        unknown.append("podman: pgrep -c -x conmon gave no count")
    elif n:
        guests.append(f"podman containers: {n}")
    if shutil.which("docker"):
        r = listing(["docker", "ps", "-q"], 15)
        if r is not None and r.returncode == 0:
            k = len([x for x in r.stdout.splitlines() if x.strip()])
            if k:
                guests.append(f"docker containers: {k}")
        else:
            k2 = _count(count(["pgrep", "-c", "-f", "containerd-shim"]))
            if k2:
                guests.append(f"docker containers (process count): {k2}")
            unknown.append(why("docker ps", r) + ("; counted from processes" if k2 is not None else
                                                  "; not counted: pgrep -c -f containerd-shim gave no count"))
    if skipped:
        unknown.append(f"the guest probe's listings stopped after {int(budget)} s; not run: {', '.join(skipped)}")
    return {"guests": guests[:MAX_GUESTS], "guests_unknown": unknown}


def failed_services() -> Optional[List[str]]:
    """The systemd units that are failed now, the system's and this account's ("user:" before the name), names
    only. None when systemd did not answer for either: unknown, never "none failed"."""
    out: List[str] = []
    for prefix, argv in (("", ["systemctl"]), ("user:", ["systemctl", "--user"])):
        p = _try_run(argv + ["--failed", "--no-legend", "--plain", "--no-pager"], SERVICES_TIMEOUT_S)
        if p.returncode != 0:
            return None
        out += [prefix + line.split()[0][:100] for line in p.stdout.splitlines() if line.split()]
    return sorted(set(out))


def still_starting() -> bool:
    """systemd has not finished starting this boot's services (asked only in the first STARTING_MAX_S)."""
    booted = boot_time()
    if booted is None or time.time() - booted > STARTING_MAX_S:
        return False
    p = _try_run(["systemctl", "is-system-running"], SERVICES_TIMEOUT_S)
    return p.stdout.strip() in ("initializing", "starting")


def _int_or_none(v: Any) -> Optional[int]:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _exit_error(what: str, rc: int) -> str:
    return f"{what} timed out" if rc == 124 else f"{what} exited {rc}"


def list_updates_native(manager: str) -> Dict[str, Any]:
    """Pending updates without root. Package names and versions only. A listing that failed says so in
    list_error (its count is then not the machine's truth); a failed brew listing on macOS is brew_error."""
    pkgs: List[Dict[str, str]] = []
    reboot: Optional[bool] = None
    extra: Dict[str, Any] = {}
    if manager == "apt":
        # What `upgrade` would really do (held, phased and kept-back packages excluded), as relay-priv counts it.
        p = _run(["apt-get", "-s", "-o", "Debug::NoLocking=1", "--with-new-pkgs", "upgrade"], 300)
        for line in p.stdout.splitlines():
            m = re.match(r"^Inst (\S+) (?:\[([^\]]+)\] )?\((\S+) ", line)
            if m:
                pkgs.append({"name": m.group(1), "from": m.group(2) or "", "to": m.group(3)})
        if p.returncode != 0:
            extra["list_error"] = _exit_error("apt-get -s", p.returncode)
        reboot = os.path.exists("/var/run/reboot-required")
        extra["restart_expected"] = True  # relay-priv's apply always asks for a reboot
    elif manager == "dnf":
        p = _run(["dnf", "-q", "check-upgrade"], 300)
        for line in p.stdout.splitlines():
            parts = line.split()
            if len(parts) == 3 and "." in parts[0] and not line.startswith(" "):
                pkgs.append({"name": parts[0], "from": "", "to": parts[1]})
        if p.returncode not in (0, 100):  # 100: updates are available
            extra["list_error"] = _exit_error("dnf check-upgrade", p.returncode)
        # dnf5 has no needs-restarting binary: `dnf5 needs-restarting` exits 1 when a reboot is needed, but also
        # on errors (without root and without a user cache: 'Cache-only enabled but no cache for repository').
        if shutil.which("dnf5"):
            reboot = _dnf5_reboot(_run(["dnf5", "-C", "-q", "needs-restarting"], 120))
        elif shutil.which("needs-restarting"):
            reboot = _run(["needs-restarting", "-r"], 60).returncode == 1
        extra["restart_expected"] = True
    elif manager == "macos":
        p = _run(["softwareupdate", "-l"], 300)
        text = (p.stdout or "") + (p.stderr or "")
        labels: List[str] = []
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("* Label:"):
                labels.append(line[len("* Label:"):].strip())
            if "Action: restart" in line:
                reboot = True
        pkgs += [{"name": n, "from": "", "to": ""} for n in labels]
        if p.returncode != 0 and "No new software available" not in text:
            extra["list_error"] = _exit_error("softwareupdate -l", p.returncode)
        # The person's console install covers the softwareupdate labels only, never brew. A failed listing knows
        # nothing about them: None, never 0 (RealDriver fills in the last good listing's number).
        extra.update(system_pending=None if extra.get("list_error") else len(labels), names=labels[:10],
                     restart_expected=bool(reboot))
        if shutil.which("brew"):
            b = _run(["brew", "outdated", "--json=v2"], 120)
            try:
                for f in json.loads(b.stdout).get("formulae", []):
                    pkgs.append({"name": "brew:" + f["name"], "from": ",".join(f.get("installed_versions", [])),
                                 "to": f.get("current_version", "")})
            except ValueError:
                extra["brew_error"] = _exit_error("brew outdated", b.returncode) if b.returncode else "brew outdated: no JSON"
    return {"count": len(pkgs), "packages": pkgs[:20], "reboot_required": bool(reboot), "manager": manager, **extra}


def _fresh_dry_state() -> Dict[str, Any]:
    # txn mirrors relay-priv's transaction: none | applied | rolled_back
    return {"txn": "none", "reboot_pending": False, "rebooted": False, "would_apply": None}


class RealDriver:
    def __init__(self, machine: str, cfg: Config, dry_run: bool = True, priv: Optional[List[str]] = None,
                 person_step: bool = False) -> None:
        self.machine = machine
        self.cfg = cfg
        self.dry_run = dry_run
        self.dry_person_step = bool(person_step)
        self.priv = list(priv or PRIV)
        self.manager = detect_manager()
        self._cache: Dict[str, Any] = {}
        self._dry_state: Dict[str, Any] = _fresh_dry_state()
        # Moves this machine's services (relay/mover.py), also in a dry run: dry is about packages and reboots.
        self.mover: Optional[Any] = None

    # ---- own machine

    def _privileged(self) -> bool:
        return not self.dry_run and self.manager in LINUX

    @property
    def privileged(self) -> bool:
        """Changes go through relay-priv (real run on Linux)."""
        return self._privileged()

    @property
    def person_step_apply(self) -> bool:
        """On macOS for real, applying the update is the person's step (the agent's prompt says so); a macOS dry
        run started with person_step rehearses that step."""
        return self.manager == "macos" and (not self.dry_run or self.dry_person_step)

    @property
    def last_list(self) -> Dict[str, Any]:
        """The newest listing (a copy): the survey's numbers come from it."""
        return dict(self._cache.get("last_list") or {})

    def invalidate(self) -> None:
        """Forget the listing of pending updates: the next status lists again (after the person acted).
        relay-priv's (root) guest list of this boot stays: any answer to any help calls this, not only one that
        allowed the reboot or followed stopping the guests, and a real Linux status never lists again, so the probe
        alone (which may miss guests without saying so) would let the guests gate pass. Only a newer privileged
        listing (relay-priv list, as list_updates makes) or a new boot replaces it."""
        self._cache.pop("last_list", None)

    def _store_list(self, out: Dict[str, Any]) -> Dict[str, Any]:
        self._cache["last_list"] = out
        if not out.get("list_error"):
            self._cache["last_good"] = out
        if "running_guests" in out:  # relay-priv's (root) listing: its guests count even after a later fallback
            self._cache["priv_list"] = out
        return out

    def _good_list(self) -> Dict[str, Any]:
        """The newest listing that did not fail ({} if none): what is known to be pending."""
        return self._cache.get("last_good") or {}

    def _listed(self, refresh: bool = False) -> Dict[str, Any]:
        """The listing of this boot, made now if there is none (or refresh)."""
        out = self._cache.get("last_list")
        if out is not None and not refresh and out.get("boot") == boot_time():
            return out
        return self.list_updates()

    def _guests(self, fresh: bool = False) -> Dict[str, List[str]]:
        cached = self._cache.get("guests")
        if cached and not fresh and time.time() - cached[0] < GUESTS_CACHE_S:
            return cached[1]
        out = probe_guests(self.manager)
        out["guests"] = self._without_services(out["guests"])
        self._cache["guests"] = (time.time(), out)  # stamped when the probe ended: a slow probe is still reused
        return out

    def _without_services(self, guests: List[str]) -> List[str]:
        """The guest counts without the movable services' own containers: those move away before the machine goes
        down, so they need nobody's leave. Only counts are known, so what is left over still blocks."""
        tool = getattr(getattr(self.mover, "rt", None), "tool", None)
        if tool is None or not guests:
            return guests
        try:
            own = len(self.mover.rt.running())
        except Exception:
            return guests
        out = []
        for g in guests:
            head, _, n = g.partition(" containers: ")
            if head == tool and n.isdigit():
                if int(n) - own <= 0:
                    continue
                g = f"{head} containers: {int(n) - own}"
            out.append(g)
        return out

    def start_service(self, service: str) -> Dict[str, Any]:
        if self.mover is None:
            return {"ok": False, "error": f"{self.machine} cannot run services"}
        return self.mover.start_copy(service)

    def _planning(self) -> Dict[str, Any]:
        """What this machine can offer and what its services need, measured now, in the units the agents compare
        (options mode): cpu, own load, runtimes, free memory; for its own services the requests a minute. Kept for
        PLANNING_KEEP_S: a load that moves a little every second would ask the model again at every step, and agents
        would post corrections to each other all day (a real run: 123 calls, four corrections from one helper)."""
        kept = self._cache.get("planning")
        if kept and time.time() - kept[0] < PLANNING_KEEP_S:
            return dict(kept[1])
        out = self._measure()
        self._cache["planning"] = (time.time(), out)
        return dict(out)

    def _measure(self) -> Dict[str, Any]:
        now = time.strftime("%H:%M", time.gmtime())
        out: Dict[str, Any] = {"cpu": os.cpu_count() or 1, "measured_at": now}
        try:
            out["own_load"] = [[now, round(os.getloadavg()[1], 2)]]
            with open("/proc/meminfo") as f:
                free = next(line for line in f if line.startswith("MemAvailable"))
            out["mem_free_mb"] = int(free.split()[1]) // 1024
        except (OSError, StopIteration, ValueError):
            pass
        if self.mover.me.runtime:
            out["runtimes"] = [self.mover.me.runtime]
        try:
            where = self.mover.where()
        except Exception:
            where = {}
        svcs = {s.name: {"users": [[now, round(where[s.name]["requests_per_min"])]], "load_per_100": s.load_per_100}
                for s in self.cfg.services if s.home == self.machine and s.name in where}
        if svcs:
            out["services"] = svcs
        return out

    def list_updates(self) -> Dict[str, Any]:
        if self._privileged():
            if not os.path.exists(PRIV_PATH):
                return self._native_list(f"relay-priv is not installed at {PRIV_PATH}")
            out = self._priv("list", 1800)
            if not out.get("ok"):
                return self._native_list(str(out.get("error") or "relay-priv list failed"))
            guests = self._without_services([str(g) for g in (out.get("running_guests") or [])])[:MAX_GUESTS]
            return self._store_list({
                "count": out.get("count", 0), "packages": out.get("packages", [])[:20],
                "reboot_required": bool(out.get("reboot_required")), "manager": out.get("manager"),
                "held_back": out.get("relay_holds", []), "running_guests": guests, "guests": list(guests),
                "restart_expected": True, "priv_ok": True, "listed_at": time.time(), "boot": boot_time(),
                **self._failed("failed_services")})
        last = self._cache.get("last_list")
        if last and not last.get("list_error") and last.get("boot") == boot_time() \
                and time.time() - float(last.get("listed_at") or 0) < LIST_REUSE_S:
            return {**last, "reused": True}
        return self._native_list()

    def _native_list(self, priv_error: Optional[str] = None) -> Dict[str, Any]:
        out = list_updates_native(self.manager)
        if self.manager == "macos" and out.get("list_error"):
            # A failed listing is no news about the system updates: carry the last good number (None if none),
            # so a back made after the person's step is never "0 pending" from a list that did not run.
            out["system_pending"] = _int_or_none(self._good_list().get("system_pending"))
        g = self._guests()
        out["guests"] = list(g["guests"])
        if g["guests_unknown"]:
            out["guests_unknown"] = list(g["guests_unknown"])
        if priv_error:
            out["priv_error"] = priv_error
            out["priv_ok"] = False
        if self.dry_run and self.manager in LINUX:
            out["priv"] = priv_file_facts()
        out["listed_at"] = time.time()
        out["boot"] = boot_time()
        return self._store_list(out)

    def _priv(self, sub: str, timeout: float) -> Dict[str, Any]:
        """relay-priv's JSON answer. Its own `error` is kept as is; sudo's refusal (no JSON) is summed up in a
        short line. Raw output never reaches the agent: it may carry repository URLs."""
        p = _run(self.priv + [sub], timeout)
        try:
            out = json.loads(p.stdout) if p.stdout.strip() else {}
        except ValueError:
            out = {}
        if not isinstance(out, dict):
            out = {}
        out.setdefault("ok", p.returncode == 0)
        if p.returncode != 0 and "error" not in out:
            if p.returncode == 124:
                out["error"] = "timeout"
            elif any(t in (p.stderr or "") for t in ("password is required", "interactive authentication is required")):
                # sudo, and sudo-rs (Ubuntu 25.10 and later)
                out["error"] = "relay-priv is not allowed through sudo here (not installed, or no sudoers rule)"
            else:
                out["error"] = f"relay-priv {sub} exited {p.returncode}"
        return out

    def _change(self, sub: str) -> Dict[str, Any]:
        """apply or rollback. If the call outlives its timeout, relay-priv carries on (it ignores the caller's
        signals and never kills a package transaction): follow it until it stops running, then report how the
        transaction ended."""
        out = self._priv(sub, 3600)
        if out.get("error") != "timeout":
            return out
        failures = 0
        for _ in range(240):
            time.sleep(30)
            st = self._priv("status", 120)
            if not st.get("ok"):
                failures += 1
                if failures >= 5:
                    return {"ok": False, "error": f"{sub}: status cannot be read after the timeout ({st.get('error')})"}
                continue
            failures = 0
            if st.get("running"):
                continue
            txn = st.get("txn") or {}
            state, outcome = txn.get("state"), txn.get("outcome")
            ok = (sub == "apply" and state == "applied" and outcome == "ok") or (sub == "rollback" and state == "rolled_back")
            return {"ok": ok, "state": state, "txn": txn, "reboot_required": bool(st.get("reboot_required")),
                    **({} if ok else {"error": f"{sub} ended in state {state} ({outcome or 'no outcome'})"})}
        return {"ok": False, "error": f"{sub} still running after 120 minutes more"}

    def _dry_person_step(self, text: str = PERSON_STEP_DRY) -> Dict[str, Any]:
        return {"ok": False, "person_step": True, "dry_run": True, "error": text}

    def _reboot_after_apply(self) -> bool:
        """Whether relay-priv would ask for a reboot after this apply. A machine whose apply restarts it
        (restart_with_apply) needs none after it; relay-priv's apply always asks on Linux; on macOS the
        listing's restart flag says."""
        if self.cfg.machine(self.machine).restart_with_apply:
            return False
        if self.manager in LINUX:
            return True
        return bool(self._good_list().get("reboot_required"))

    def _listed_reboot(self) -> bool:
        """Linux: the system's own reboot flag from this boot's listing, until a (dry) reboot."""
        return self.manager in LINUX and bool(self._good_list().get("reboot_required")) \
            and not self._dry_state["rebooted"]

    def apply_updates(self) -> Dict[str, Any]:
        restart = self.cfg.machine(self.machine).restart_with_apply
        if self.dry_run:
            if self.person_step_apply:
                return self._dry_person_step()
            ds = self._dry_state
            if ds["txn"] == "applied":
                return {"ok": False, "dry_run": True, "error": "transaction_open", "txn": {"state": "applied"},
                        "detail": TRANSACTION_OPEN}
            listed = self._good_list()
            n = listed.get("count")  # no listing here; None (never listed) is unknown, not nothing
            if n == 0:
                return {"ok": True, "dry_run": True, "applied": 0, "nothing_to_apply": True,
                        "reboot_required": bool(listed.get("reboot_required"))}
            ds.update(txn="applied", would_apply=n, reboot_pending=self._reboot_after_apply())
            return {"ok": True, "dry_run": True, "applied": 0, "would_apply": n,
                    "reboot_required": ds["reboot_pending"], **({"would_restart": True} if restart else {})}
        if self.manager == "macos":
            return {"ok": False, "person_step": True, "error": PERSON_STEP}
        before = self._failed("failed_services_before")  # what the agent compares with after the reboot
        return {**self._change("apply"), **before}

    # The agent passes the person's allowance and the schedule version to reboot (for the dry note).
    reboot_takes_allowance = True

    def reboot(self, allowed: Optional[bool] = None, version: Any = "N") -> Dict[str, Any]:
        if self.dry_run:
            if self.person_step_apply:
                return self._dry_person_step()
            ds = self._dry_state
            if not (ds["reboot_pending"] or self._listed_reboot()):
                return {"ok": False, "dry_run": True, "error": "no_reboot_needed", "detail": NO_REBOOT_NEEDED}
            ds.update(reboot_pending=False, rebooted=True)
            out: Dict[str, Any] = {"ok": True, "dry_run": True, "would_reboot": True}
            guests = [str(g) for g in self._guests()["guests"]] if self.manager in LINUX else []
            if guests:
                out.update(running_guests=list(guests), note=dry_guests_note(self.machine, guests, allowed, version))
            return out  # no wait_down_s: nothing goes down, the agent keeps running
        if self.manager == "macos":
            return {"ok": False, "person_step": True, "error": PERSON_STEP}
        if self.mover is not None and self.mover.rt is not None:
            # Whatever still runs here goes down with the machine because the person said so (the agent's gate): stop
            # it properly instead of letting the reboot cut it off.
            for name in self.mover.rt.running():
                if name in self.mover.services:
                    self.mover.do("stop", name)
        out = self._priv("reboot", 300)
        if out.get("error") == "guests_running":
            guests = out.get("guests") if isinstance(out.get("guests"), list) else []
            if out.get("detail"):
                out["priv_detail"] = out["detail"]
            out["detail"] = guests_text(self.machine, [str(g) for g in guests], approved=True)
        if out.get("ok"):
            # The machine goes down within seconds and takes the agent with it: the agent records this result,
            # then waits this long instead of asking its model again (and calling reboot again).
            out["wait_down_s"] = float(out.get("in_s", 5)) + REBOOT_GRACE_S
        return out

    def rollback(self) -> Dict[str, Any]:
        if self.dry_run:
            if self.person_step_apply:
                return self._dry_person_step(NO_MACOS_ROLLBACK + DRY_PERSON_NOTE)
            ds = self._dry_state
            if ds["txn"] != "applied":
                return {"ok": False, "dry_run": True, "error": "nothing_to_roll_back", "txn": {"state": ds["txn"]}}
            ds.update(txn="rolled_back", reboot_pending=self.manager in LINUX)
            return {"ok": True, "dry_run": True, "would_roll_back": True, "restored": 0,
                    "reboot_required": ds["reboot_pending"]}
        if self.manager == "macos":
            return {"ok": False, "person_step": True, "error": NO_MACOS_ROLLBACK}
        return self._change("rollback")

    def restore(self, records: List[Dict[str, Any]], down_msg_id: Optional[int]) -> Dict[str, Any]:
        """Rebuild the dry run's change after the agent restarted. The dry state is reset first, then every dry
        apply, reboot and rollback record of the run is replayed in order: they all make the transaction's state
        (txn, would_apply), as relay-priv's would stay applied across a rollback message. Only the records of this
        span (record `seen` >= the id of the machine's latest going_down/rollback message) make reboot_pending
        and rebooted. A real run keeps nothing here: relay-priv's state, or a fresh macOS list, is the truth."""
        self._dry_state = _fresh_dry_state()
        if not self.dry_run:
            return dict(self._dry_state)
        ds = self._dry_state
        for r in records:
            seen = r.get("seen")
            res = r.get("result") or {}
            if not isinstance(res, dict) or not res.get("dry_run") or not r.get("ok", res.get("ok")):
                continue
            in_span = bool(down_msg_id) and isinstance(seen, int) and seen >= down_msg_id
            a = r.get("action")
            if a == "apply_updates" and "would_apply" in res:
                ds.update(txn="applied", would_apply=res.get("would_apply"))
                if in_span:
                    pending = res.get("reboot_required")
                    ds["reboot_pending"] = bool(pending) if pending is not None else self._reboot_after_apply()
            elif a == "reboot" and res.get("would_reboot"):
                if in_span:
                    ds.update(reboot_pending=False, rebooted=True)
            elif a == "rollback" and res.get("would_roll_back"):
                ds.update(txn="rolled_back")
                if in_span:
                    pending = res.get("reboot_required")
                    ds["reboot_pending"] = bool(pending) if pending is not None else self.manager in LINUX
        return dict(ds)

    def done(self) -> Dict[str, Any]:
        """The machine's outside check passed: close its transaction (relay-priv keeps the staged copies a week)."""
        if not self._privileged():
            return {"ok": True}
        return self._priv("done", 120)

    def preflight(self) -> Dict[str, Any]:
        """Can this agent change its machine? Checked before a --for-real start. macOS and dry runs make no call
        at all (no sudo). For real on Linux: relay-priv status through sudo (read-only), up to 3 tries 10 s
        apart, and the installed relay-priv must be the one this code expects (sha256 RELAY_PRIV_SHA256, as
        relay-priv status reports it, else hashed here); one that cannot be hashed refuses. An open change does
        not refuse: an agent restarting after its reboot, mid-slot, must start; interrupted or dpkg_broken are
        warnings, so the agent can roll back."""
        if self.manager == "macos":
            return {"ok": True, "person_step": self.person_step_apply, **({"dry_run": True} if self.dry_run else {})}
        if self.dry_run:
            return {"ok": True, "dry_run": True, **priv_file_facts()}
        if self.manager not in LINUX:
            return {"ok": False, "error": f"no supported package manager on {self.machine} ({self.manager})"}
        if not os.path.exists(PRIV_PATH):
            return {"ok": False, "error": f"relay-priv is not installed at {PRIV_PATH}"}
        st: Dict[str, Any] = {}
        for i in range(PREFLIGHT_TRIES):
            if i:
                time.sleep(PREFLIGHT_PAUSE_S)
            st = self._priv("status", 120)
            if st.get("ok"):
                break
        if not st.get("ok"):
            return {"ok": False, "error": str(st.get("error") or "relay-priv status failed"), "tries": PREFLIGHT_TRIES}
        expected = RELAY_PRIV_SHA256
        sha = st.get("sha256") if isinstance(st.get("sha256"), str) and st.get("sha256") else _sha256(PRIV_PATH)
        txn = st.get("txn")
        out: Dict[str, Any] = {"ok": sha is not None and sha == expected, "sha256": sha, "expected_sha256": expected,
                               "txn": txn.get("state", "none") if isinstance(txn, dict) else "none",
                               "warnings": [k for k in ("interrupted", "dpkg_broken") if st.get(k)]}
        if sha is None:
            out["error"] = (f"the installed relay-priv cannot be hashed (relay-priv status gave no sha256 and "
                            f"{PRIV_PATH} cannot be read), so it cannot be compared with the expected one")
        elif sha != expected:
            out["error"] = (f"the installed relay-priv differs from the one this code expects (sha256 {sha[:16]} vs "
                            f"{expected[:16]}, RELAY_PRIV_SHA256 in relay/drivers.py): install this revision's "
                            "tools/relay-priv")
        return out

    def _failed(self, key: str) -> Dict[str, Any]:
        """{key: the failed services}, or nothing when systemd did not answer. Only for a real run on Linux."""
        failed = failed_services() if self._privileged() else None
        return {} if failed is None else {key: failed[:MAX_FAILED]}

    def _status_extras(self, res: Dict[str, Any]) -> Dict[str, Any]:
        """booted_at, the person step, the guests and the failed services, beside any status."""
        if self._privileged():
            failed = self._failed("failed_services")
            res.update(failed or {"failed_services_unknown": True})
            if still_starting():
                res["starting"] = True
        if self.mover is not None:
            res.update(self.mover.serving())
            if self.cfg.rules.placement_data:
                res["planning"] = self._planning()
        booted = boot_time()
        if booted is not None:
            res["booted_at"] = booted
        if self.person_step_apply:
            res["person_step"] = True
        if self.manager in LINUX:
            g = self._guests()
            guests = list(g["guests"])
            if g["guests_unknown"]:
                res["guests_unknown"] = list(g["guests_unknown"])
            listed = self._cache.get("priv_list") or {}
            if self._privileged() and listed.get("running_guests") and listed.get("boot") == booted:
                # relay-priv's own (root) view from this boot's latest privileged listing always counts: the probe
                # may see less without telling (an account whose incus answers for its own project only).
                guests += [x for x in listed["running_guests"] if x not in guests]
                res["guests_source"] = "relay-priv list"
            res["guests"] = guests[:MAX_GUESTS]
        return res

    def status(self) -> Dict[str, Any]:
        """What the agent needs to decide its next step in its own slot: always numbers and booleans, with
        relay-priv's error (if any) and the state of its open change beside them. Without relay-priv (macOS,
        every dry run) pending is this boot's listing (made now if needed), never a silent 0: a failed listing
        keeps the last known count and says list_error."""
        if self.dry_run or not self._privileged():
            return self._status_extras(self._local_status())
        out = self._priv("status", 120)
        if not out.get("ok"):
            listed = self._good_list()
            err = out.get("error", "relay-priv status failed")
            return self._status_extras({
                "up": True, "pending": int(listed.get("count") or 0),
                "reboot_required": bool(listed.get("reboot_required")), "changed": False,
                "error": err, "priv_error": err})
        txn = out.get("txn") or {}
        res = {"up": True, "pending": int(out.get("pending") or 0), "reboot_required": bool(out.get("reboot_required")),
               "changed": bool(out.get("changed")), "change": txn.get("state", "none")}
        for k in ("held", "interrupted", "dpkg_broken", "running"):
            if out.get(k):
                res[k] = out[k]
        if txn.get("outcome") and txn.get("outcome") != "ok":
            res["change_outcome"] = txn["outcome"]
        return self._status_extras(res)

    def _local_status(self) -> Dict[str, Any]:
        lst = self._listed()
        good = self._good_list()
        res: Dict[str, Any] = {"up": True, "pending": int(good.get("count") or 0)}
        if self.dry_run:
            ds = self._dry_state
            # relay-priv's reboot_needed: a change in this boot that asks for one, or (Linux) the system's own
            # flag from the listing. On macOS the listed restart is the update's, shown as update_needs_restart.
            res.update(reboot_required=bool(ds["reboot_pending"] or self._listed_reboot()),
                       changed=ds["txn"] == "applied", change=ds["txn"], dry_run=True)
            if ds["txn"] == "applied":
                res["would_apply"] = ds["would_apply"]
        elif self.manager == "macos":
            # No relay-tracked change awaits a reboot: the restart is part of the person's step.
            res.update(reboot_required=False, changed=False)
        else:
            res.update(reboot_required=bool(good.get("reboot_required")), changed=False)
        if self.manager == "macos":
            # system_pending is None until a listing worked: unknown, never 0.
            res.update(pending_names=list(good.get("names") or [])[:10],
                       update_needs_restart=bool(good.get("restart_expected")),
                       system_pending=_int_or_none(good.get("system_pending")))
        if lst.get("list_error"):
            res["list_error"] = lst["list_error"]
        return res

    # ---- outside checks of another machine

    def _sleep(self, seconds: float) -> None:
        """The pause between check rounds (tests replace it)."""
        time.sleep(seconds)

    def _clock(self) -> float:
        """The clock the check rounds are timed by (tests replace it)."""
        return time.monotonic()

    def check(self, target: str, service: Optional[str] = None) -> Dict[str, Any]:
        """A service's copy on the target (its health page, from this machine), or, with no service: run the target's configured checks from this machine. Evidence is structured, never content.

        T6, in rounds: every check runs once; then, up to rules.check_retries times, check_retry_s later, only the
        checks still failing run again. The whole request takes at most CHECK_TIME_SHARE of rules.check_within_s
        (each attempt's timeout is cut to the time left, and no pause starts that would not leave time for an
        attempt), so the check_result can still be posted in time. A check's evidence names every attempt."""
        if service is not None:
            if self.mover is None:
                return {"pass": False, "evidence": {service: "this run moves no services"}}
            return self.mover.check(target, service)
        checks = list(self.cfg.machine(target).checks)
        rules = getattr(self.cfg, "rules", None)
        retries = max(0, int(getattr(rules, "check_retries", CHECK_RETRIES)))
        retry_s = max(0.0, float(getattr(rules, "check_retry_s", CHECK_RETRY_S)))
        within = getattr(rules, "check_within_s", None)
        budget = (float(within) * CHECK_TIME_SHARE
                  if isinstance(within, (int, float)) and not isinstance(within, bool) and within > 0 else None)
        start = self._clock()

        def left() -> Optional[float]:
            return None if budget is None else budget - (self._clock() - start)

        runs: List[List[tuple]] = [[] for _ in checks]  # per check: its (name, result, passed) attempts

        def attempt(i: int) -> None:
            rem = left()
            if rem is not None and rem < CHECK_MIN_ATTEMPT_S:
                return
            net = CHECK_TIMEOUT_S if rem is None else min(CHECK_TIMEOUT_S, rem)
            cmd = CHECK_CMD_TIMEOUT_S if rem is None else min(CHECK_CMD_TIMEOUT_S, rem)
            runs[i].append(_check_once(checks[i], net, cmd))

        for i in range(len(checks)):
            attempt(i)
        stopped = False
        for _ in range(retries):
            failing = [i for i, r in enumerate(runs) if not (r and r[-1][2])]
            if not failing:
                break
            rem = left()
            if rem is not None and rem < retry_s + CHECK_MIN_ATTEMPT_S:
                stopped = True
                break
            self._sleep(retry_s)
            for i in failing:
                attempt(i)
        evidence: Dict[str, Any] = {}
        ok = True
        answered = []  # for network checks: did the machine answer at all (any reply, even an error status)?
        for spec, r in zip(checks, runs):
            if not r:
                evidence[_check_name(spec)] = f"not run: the checks used up their {int(budget or 0)} s"
                ok = False
                continue
            name, result, passed = r[-1][0], _attempts_text([x[1] for x in r]), r[-1][2]
            evidence[name] = result
            ok = ok and passed
            if spec.partition(":")[0] in ("tcp", "http", "https"):
                answered.append(_answered(str(result)))
        if stopped or any(not r for r in runs):
            evidence["time_limit"] = (f"retries stopped: the checks of one request take at most {int(budget or 0)} s "
                                      f"({int(CHECK_TIME_SHARE * 100)}% of check_within_s)")
        if not checks:
            evidence["note"] = "no checks configured"
            ok = False
        if answered:
            # The channel's late-machine rules read this: unreachable on every network check counts as gone.
            evidence["reachable"] = any(answered)
        return {"pass": ok, "evidence": evidence}


# A refused or reset connection, or a TLS error, comes from the target's own network stack: the host is up even
# if the service is not. Only a timeout, an unreachable host or network, or a name that does not resolve is no
# answer at all.
_ANSWERED_ERRORS = ("ConnectionRefusedError", "ConnectionResetError", "ConnectionAbortedError", "SSL", "BadStatusLine",
                    "RemoteDisconnected")


def _answered(result: str) -> bool:
    """Did the machine answer in any attempt of this check (a retried check lists the earlier ones)?"""
    last, _, earlier = result.partition(ATTEMPTS_SEP)
    attempts = [last.split(" (attempt ", 1)[0]] + ([x for x in earlier.rstrip(")").split(", ")] if earlier else [])
    return any(not a.startswith("failed:") or any(x in a for x in _ANSWERED_ERRORS) for a in attempts)


def _attempts_text(results: List[str]) -> str:
    """A check's evidence: the last attempt's result, and with more than one attempt every earlier one."""
    if len(results) < 2:
        return results[-1]
    return f"{results[-1]} (attempt {len(results)} of {len(results)}{ATTEMPTS_SEP}{', '.join(results[:-1])})"


def _check_name(spec: str) -> str:
    """The evidence key of a check (what _check_once names it)."""
    kind, _, rest = spec.partition(":")
    if kind in ("http", "https"):
        return spec if rest.startswith("//") else rest
    return rest if kind == "cmd" else spec


def run_check(spec: str, timeout: float = CHECK_TIMEOUT_S, retries: int = 0, retry_s: float = CHECK_RETRY_S,
              sleep: Callable[[float], None] = time.sleep) -> tuple:
    """One check: `tcp:HOST:PORT`, `http:URL` or `https:URL` (2xx/3xx passes), `cmd:NAME` (a local command
    named in the machine's config; exit 0 passes). Returns (name, result, passed).

    A failing check is tried again up to `retries` times, `retry_s` seconds apart, before it counts as failed.
    With more than one attempt the result names every attempt: "HTTP 200 (attempt 2 of 2; earlier: failed:
    ConnectionRefusedError)". RealDriver.check runs a machine's checks in rounds instead (and bounds their time)."""
    name, result, passed = _check_once(spec, timeout)
    seen = [result]
    while not passed and len(seen) <= max(0, int(retries)):
        sleep(max(0.0, float(retry_s)))
        name, result, passed = _check_once(spec, timeout)
        seen.append(result)
    return name, _attempts_text(seen), passed


def _check_once(spec: str, timeout: float, cmd_timeout: float = CHECK_CMD_TIMEOUT_S) -> tuple:
    kind, _, rest = spec.partition(":")
    if kind == "tcp":
        host, _, port = rest.rpartition(":")
        t0 = time.monotonic()
        try:
            with socket.create_connection((host, int(port)), timeout=timeout):
                return spec, f"open in {int((time.monotonic() - t0) * 1000)} ms", True
        except OSError as e:
            return spec, f"failed: {type(e).__name__}", False
    if kind in ("http", "https"):
        url = spec if rest.startswith("//") else rest
        try:
            req = urllib.request.Request(url, method="GET", headers={"User-Agent": "relay-check"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return url, f"HTTP {r.status}", 200 <= r.status < 400
        except urllib.error.HTTPError as e:
            return url, f"HTTP {e.code}", False
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", None)  # a URLError wraps the socket error that says what happened
            return url, f"failed: {type(reason if isinstance(reason, BaseException) else e).__name__}", False
    if kind == "cmd":
        argv = rest.split()
        try:
            p = _run(argv, cmd_timeout)
            return rest, f"exit {p.returncode}", p.returncode == 0
        except (OSError, subprocess.TimeoutExpired) as e:
            return rest, f"failed: {type(e).__name__}", False
    return spec, "unknown check kind", False
