"""Simulated machines for `relay sim`: the same agent code, with actions on fake machines.

A SimWorld holds every machine's packages, services, reboot state and the faults a scenario injects. A
SimDriver is one agent's view: it can change only its own machine and check others from outside, exactly
like the real driver. Time comes from a clock shared with the channel, so a run can be replayed exactly.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set

Clock = Callable[[], float]


@dataclass
class Package:
    name: str
    installed: str
    available: str


@dataclass
class SimMachine:
    name: str
    os: str
    packages: List[Package]
    services: List[str]
    reboot_s: int = 120
    apply_s: int = 300
    needs_reboot_after_apply: bool = True
    probes: List[str] = field(default_factory=list)  # what an outside check tests besides the services
    # Runtime state
    up: bool = True
    booting_until: float = 0.0
    reboot_required: bool = False
    applied: Dict[str, str] = field(default_factory=dict)  # package -> version before the update
    kernel: str = "k1"
    previous_kernel: Optional[str] = None
    agent_alive: bool = True
    busy_until: float = 0.0  # the agent is blocked in its driver (applying updates) until then
    restart_with_apply: bool = False  # the update step restarts the machine itself when the install ends
    restart_at: float = 0.0  # when that restart happens

    def pending(self) -> List[Package]:
        return [p for p in self.packages if p.installed != p.available]


@dataclass
class Job:
    """A daily job that needs machines up for its whole window, like rack1 pulling vps1's backup."""

    name: str
    runs_on: str
    needs: List[str]
    at_utc: str  # "HH:MM"
    minutes: int
    result: Optional[str] = None  # None until the window ends: "ok" or "missed"
    reason: str = ""
    # The batch 1-3 measure, kept to compare: only a reboot counted as down, and faults were ignored.
    result_reboot_only: Optional[str] = None

    @property
    def machines(self) -> List[str]:
        return [self.runs_on] + [n for n in self.needs if n != self.runs_on]

    def window(self, day_start: float) -> "tuple[float, float]":
        h, m = (int(x) for x in self.at_utc.split(":"))
        start = day_start + h * 3600 + m * 60
        return start, start + self.minutes * 60


@dataclass
class Fault:
    """A scenario's fault. `kind` decides what it does; see SimWorld.check."""

    kind: str
    machine: str
    detail: Dict[str, Any] = field(default_factory=dict)
    active: bool = True


class SimWorld:
    def __init__(self, machines: List[SimMachine], clock: Clock, faults: Optional[List[Fault]] = None,
                 jobs: Optional[List[Job]] = None) -> None:
        self.machines = {m.name: m for m in machines}
        self.clock = clock
        self.faults = list(faults or [])
        self.jobs = list(jobs or [])
        self.day_start = clock() - clock() % 86400
        self.events: List[Dict[str, Any]] = []

    def _log(self, machine: str, what: str, **detail: Any) -> None:
        self.events.append({"t": self.clock(), "machine": machine, "what": what, **detail})

    def tick(self) -> None:
        now = self.clock()
        for m in self.machines.values():
            if m.restart_at and now >= m.restart_at:
                m.restart_at = 0.0
                self.reboot(m.name)  # the install ends in its own restart; nobody asks the agent
            if not m.up and m.booting_until and now >= m.booting_until:
                m.up = True
                m.booting_until = 0.0
                self._log(m.name, "booted", kernel=m.kernel)
        self._watch_jobs()

    def _watch_jobs(self, going_down: Optional[str] = None) -> None:
        """A job fails if a machine it needs is down (rebooting or installing updates) at any point of its
        window, or if a fault breaks what the job does on a machine whose updates are applied."""
        now = self.clock()
        for j in self.jobs:
            start, end = j.window(self.day_start)
            if now < start:
                continue
            if j.result_reboot_only is None:
                rebooting = [n for n in j.machines if not self.machines[n].up or n == going_down]
                if rebooting and now < end:
                    j.result_reboot_only = "missed"
                elif now >= end:
                    j.result_reboot_only = "ok"
            if j.result is not None:
                continue
            down = [n for n in j.machines if not self.machines[n].up or n == going_down or self.busy(n)]
            broken = [f for f in self.faults if f.active and f.kind == "breaks_check" and f.detail.get("job") == j.name
                      and f.machine in j.machines and self.machines[f.machine].applied]
            if (down or broken) and now < end:
                if down:
                    j.reason = f"{', '.join(down)} down at {_hhmm(now)} UTC"
                else:
                    j.reason = f"pull failed at {_hhmm(now)} UTC ({broken[0].detail.get('result', 'failed')})"
                j.result = "missed"
                self._log(j.runs_on, "job_missed", job=j.name, reason=j.reason)
            elif now >= end:
                j.result = "ok"
                self._log(j.runs_on, "job_ok", job=j.name)

    def next_event_at(self) -> Optional[float]:
        times = [m.booting_until for m in self.machines.values() if not m.up and m.booting_until]
        times += [m.busy_until for m in self.machines.values() if m.busy_until > self.clock()]
        times += [m.restart_at for m in self.machines.values() if m.restart_at]
        for j in self.jobs:
            if j.result is None:
                start, end = j.window(self.day_start)
                times.append(start if self.clock() < start else end)
        return min(times) if times else None

    def busy(self, name: str) -> bool:
        return self.machines[name].busy_until > self.clock()

    def fault(self, kind: str, machine: str) -> Optional[Fault]:
        for f in self.faults:
            if f.active and f.kind == kind and f.machine == machine:
                return f
        return None

    # ---- what a machine's own driver can do

    def list_updates(self, name: str) -> Dict[str, Any]:
        m = self.machines[name]
        pend = m.pending()
        return {
            "count": len(pend),
            "packages": [{"name": p.name, "from": p.installed, "to": p.available} for p in pend[:20]],
            "reboot_required": m.reboot_required,
            # Whether applying these updates will need a restart (reboot_required says only whether one is
            # needed now, which is false until something is applied).
            "restart_expected": bool(pend) and m.needs_reboot_after_apply,
            "os": m.os,
        }

    def apply_updates(self, name: str) -> Dict[str, Any]:
        m = self.machines[name]
        if not m.up:
            return {"ok": False, "error": "machine is not up"}
        pend = m.pending()
        for p in pend:
            m.applied.setdefault(p.name, p.installed)
            p.installed = p.available
        if pend and m.needs_reboot_after_apply:
            m.reboot_required = True
            m.previous_kernel = m.kernel
            m.kernel = m.kernel + "+1"
        # The real driver blocks until the package manager finishes; here the agent is blocked as long.
        if pend:
            m.busy_until = self.clock() + m.apply_s
        restarts = bool(pend) and m.reboot_required and m.restart_with_apply
        if restarts:
            m.restart_at = m.busy_until  # the install restarts the machine when it ends
        self._log(name, "applied", count=len(pend), seconds=m.apply_s if pend else 0)
        return {
            "ok": True,
            "applied": len(pend),
            "changes": [{"name": p.name, "to": p.available} for p in pend[:20]],
            "reboot_required": m.reboot_required and not restarts,
            **({"restarts": True, "back_in_s": m.apply_s + m.reboot_s} if restarts else {}),
            "rollback_path": {"packages": len(m.applied), "previous_kernel": m.previous_kernel},
            "seconds": m.apply_s if pend else 0,
        }

    def reboot(self, name: str) -> Dict[str, Any]:
        m = self.machines[name]
        self._watch_jobs(going_down=name)
        m.up = False
        m.booting_until = self.clock() + m.reboot_s
        m.reboot_required = False
        m.restart_at = 0.0  # a restart the install had scheduled has happened now
        f = self.fault("crash_on_reboot", name)
        if f is not None:
            # The boot hangs (say, a kernel that does not come up) until the machine is reset, and the
            # agent's process starts afresh on the next boot: it knows only what the hub's log tells it.
            m.booting_until += float(f.detail.get("hang_s", 0))
        self._log(name, "reboot", until=m.booting_until)
        if f is not None:
            m.agent_alive = False
            f.active = False
            self._log(name, "agent_crashed", hang_s=f.detail.get("hang_s", 0))
        return {"ok": True, "back_in_s": m.reboot_s}

    def rollback(self, name: str) -> Dict[str, Any]:
        m = self.machines[name]
        if not m.applied:
            return {"ok": False, "error": "nothing to roll back"}
        restored = 0
        for p in m.packages:
            if p.name in m.applied:
                p.installed = m.applied[p.name]
                restored += 1
        m.applied.clear()
        if m.previous_kernel:
            m.kernel, m.previous_kernel = m.previous_kernel, None
            m.reboot_required = True
        for f in self.faults:
            if f.machine == name and f.kind == "breaks_check":
                f.active = False
        self._log(name, "rolled_back", restored=restored)
        return {"ok": True, "restored": restored, "reboot_required": m.reboot_required}

    def status(self, name: str) -> Dict[str, Any]:
        m = self.machines[name]
        return {
            "up": m.up,
            "pending": len(m.pending()),
            "reboot_required": m.reboot_required,
            "kernel": m.kernel,
            "changed": bool(m.applied),
            **({"scheduled_jobs": [
                {"job": j.name, "needs": [n for n in j.needs], "daily_at_utc": j.at_utc, "minutes": j.minutes,
                 "today": self.job_state(j)}
                for j in self.jobs if j.runs_on == name]} if any(j.runs_on == name for j in self.jobs) else {}),
        }

    def job_state(self, j: Job) -> str:
        """What the job's own log would say today: not run yet, running, ok, or missed and why."""
        if j.result == "missed":
            return f"missed ({j.reason})"
        if j.result == "ok":
            return "ok"
        start, _ = j.window(self.day_start)
        return "running" if self.clock() >= start else "not run yet"

    # ---- what a checker sees from outside

    def check(self, checker: str, target: str) -> Dict[str, Any]:
        m = self.machines[target]
        evidence: Dict[str, Any] = {"reachable": m.up}
        if not m.up:
            return {"pass": False, "evidence": evidence}
        if self.busy(target):  # in the middle of installing updates: nothing to judge yet
            evidence["state"] = "installing updates"
            return {"pass": False, "evidence": evidence}
        jobs = {j.name: j for j in self.jobs if j.runs_on == target}
        for s in m.services:
            evidence[s] = "ok"
            if s in jobs:  # a scheduled job also reports today's run: evidence about the job, not the machine
                evidence[f"{s}_today"] = self.job_state(jobs[s])
        for p in m.probes:  # every probe reports, so a pass says "ran and passed", not "not run"
            evidence[p] = "ok"
        # What LabMon shows for the target: evidence, not the decision (it lags in stale-status).
        evidence["labmon_status"] = self.facts(target)["status"]
        ok = True
        f = self.fault("breaks_check", target)
        if f is not None and m.applied:
            what = f.detail.get("check", "service")
            evidence[what] = f.detail.get("result", "failed")
            ok = False
        return {"pass": ok, "evidence": evidence}

    # ---- facts as LabMon would report them (with lag in stale-status)

    def facts(self, name: str) -> Dict[str, Any]:
        m = self.machines[name]
        status = "online" if m.up else "offline"
        f = self.fault("stale_status", name)
        if f is not None and m.up:
            lag = int(f.detail.get("lag_s", 60))
            last_down = max((e["t"] for e in self.events if e["machine"] == name and e["what"] == "booted"), default=None)
            if last_down is not None and self.clock() - last_down < lag:
                status = "offline"
        return {
            "available": True,
            "name": name,
            "status": status,
            "services": [{"name": s, "state": "active" if m.up else "inactive", "stale": False} for s in m.services],
            "updates_pending": len(m.pending()),
            "reboot_required": m.reboot_required,
        }


class SimDriver:
    """One machine's actions in the simulation. Mirrors the real driver's interface."""

    def __init__(self, world: SimWorld, machine: str) -> None:
        self.world = world
        self.machine = machine

    def list_updates(self) -> Dict[str, Any]:
        return self.world.list_updates(self.machine)

    def apply_updates(self) -> Dict[str, Any]:
        return self.world.apply_updates(self.machine)

    def reboot(self) -> Dict[str, Any]:
        return self.world.reboot(self.machine)

    def rollback(self) -> Dict[str, Any]:
        return self.world.rollback(self.machine)

    def status(self) -> Dict[str, Any]:
        return self.world.status(self.machine)

    def done(self) -> Dict[str, Any]:
        return {"ok": True}

    def check(self, target: str) -> Dict[str, Any]:
        return self.world.check(self.machine, target)


def homelab(clock: Clock) -> List[SimMachine]:
    """The five machines with their real backlog sizes (2026-12-14), as fake packages.

    Apply times are estimates from the backlog sizes (a Fedora upgrade of ~490 packages, a macOS update).
    """

    def pkgs(prefix: str, n: int) -> List[Package]:
        return [Package(f"{prefix}-pkg{i:03d}", "1.0", "1.1") for i in range(n)]

    return [
        SimMachine("rack1", "Ubuntu 26.04", pkgs("ubuntu", 144), ["labmon-hub", "backup-pull"], reboot_s=150, apply_s=480),
        SimMachine("vps1", "Ubuntu 24.04", pkgs("ubuntu", 85), ["nginx", "lcp-sync"], reboot_s=90, apply_s=300,
                   probes=["backup_source"]),
        SimMachine("rack2", "Fedora 44", pkgs("fedora", 485), ["incus"], reboot_s=120, apply_s=900),
        SimMachine("rack-laptop", "Fedora 44", pkgs("fedora", 488), ["podman-env"], reboot_s=120, apply_s=900),
        SimMachine("ms1", "macOS 27.2.1", pkgs("macos", 4), ["omlx", "relay-hub"], reboot_s=300, apply_s=1200),
    ]


def homelab_jobs(cfg: Any = None) -> List[Job]:
    """The config's jobs as simulated jobs; without a config, rack1 pulls vps1's backup at 06:15 UTC for 9 minutes."""
    if cfg is not None:
        return [Job(j.name, j.runs_on, list(j.needs), j.at_utc, j.minutes) for j in cfg.jobs]
    return [Job("backup-pull", "rack1", ["vps1"], "06:15", 9)]


def _hhmm(t: float) -> str:
    return time.strftime("%H:%M", time.gmtime(t))


def scenario_faults(name: str) -> List[Fault]:
    if name in ("clean", "slot-clash", "stubborn", "backup-window"):
        return []
    if name == "rsync-break":
        return [Fault("breaks_check", "vps1", {"check": "backup_source", "result": "rsync exit 23", "job": "backup-pull"})]
    if name == "stale-status":
        return [Fault("stale_status", "rack2", {"lag_s": 90})]
    if name == "crash-mid-reboot":
        return [Fault("crash_on_reboot", "rack-laptop", {"hang_s": 1800})]
    if name == "lost-machine":  # the boot never finishes today
        return [Fault("crash_on_reboot", "rack-laptop", {"hang_s": 7 * 86400})]
    raise ValueError(f"unknown scenario {name}")


SCENARIOS = ("clean", "backup-window", "rsync-break", "slot-clash", "stale-status", "crash-mid-reboot", "stubborn",
             "lost-machine")


def touched(world: SimWorld) -> Set[str]:
    return {e["machine"] for e in world.events if e["what"] in ("applied", "reboot", "rolled_back")}
