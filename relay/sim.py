"""Simulated machines for `relay sim`: the same agent code, with actions on fake machines.

A SimWorld holds every machine's packages, services, reboot state and the faults a scenario injects. A
SimDriver is one agent's view: it can change only its own machine and check others from outside, exactly
like the real driver. Time comes from a clock shared with the channel, so a run can be replayed exactly.
"""

from __future__ import annotations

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
    # Runtime state
    up: bool = True
    booting_until: float = 0.0
    reboot_required: bool = False
    applied: Dict[str, str] = field(default_factory=dict)  # package -> version before the update
    kernel: str = "k1"
    previous_kernel: Optional[str] = None
    agent_alive: bool = True

    def pending(self) -> List[Package]:
        return [p for p in self.packages if p.installed != p.available]


@dataclass
class Fault:
    """A scenario's fault. `kind` decides what it does; see SimWorld.check."""

    kind: str
    machine: str
    detail: Dict[str, Any] = field(default_factory=dict)
    active: bool = True


class SimWorld:
    def __init__(self, machines: List[SimMachine], clock: Clock, faults: Optional[List[Fault]] = None) -> None:
        self.machines = {m.name: m for m in machines}
        self.clock = clock
        self.faults = list(faults or [])
        self.events: List[Dict[str, Any]] = []

    def _log(self, machine: str, what: str, **detail: Any) -> None:
        self.events.append({"t": self.clock(), "machine": machine, "what": what, **detail})

    def tick(self) -> None:
        now = self.clock()
        for m in self.machines.values():
            if not m.up and m.booting_until and now >= m.booting_until:
                m.up = True
                m.booting_until = 0.0
                self._log(m.name, "booted", kernel=m.kernel)

    def next_event_at(self) -> Optional[float]:
        times = [m.booting_until for m in self.machines.values() if not m.up and m.booting_until]
        return min(times) if times else None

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
        self._log(name, "applied", count=len(pend))
        return {
            "ok": True,
            "applied": len(pend),
            "changes": [{"name": p.name, "to": p.available} for p in pend[:20]],
            "reboot_required": m.reboot_required,
            "rollback_path": {"packages": len(m.applied), "previous_kernel": m.previous_kernel},
            "seconds": m.apply_s,
        }

    def reboot(self, name: str) -> Dict[str, Any]:
        m = self.machines[name]
        m.up = False
        m.booting_until = self.clock() + m.reboot_s
        m.reboot_required = False
        self._log(name, "reboot", until=m.booting_until)
        f = self.fault("crash_on_reboot", name)
        if f is not None:
            m.agent_alive = False
            f.active = False
            self._log(name, "agent_crashed")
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
        }

    # ---- what a checker sees from outside

    def check(self, checker: str, target: str) -> Dict[str, Any]:
        m = self.machines[target]
        evidence: Dict[str, Any] = {"reachable": m.up}
        if not m.up:
            return {"pass": False, "evidence": evidence}
        for s in m.services:
            evidence[s] = "ok"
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

    def check(self, target: str) -> Dict[str, Any]:
        return self.world.check(self.machine, target)


def homelab(clock: Clock) -> List[SimMachine]:
    """The five machines with their real backlog sizes (2026-12-14), as fake packages."""

    def pkgs(prefix: str, n: int) -> List[Package]:
        return [Package(f"{prefix}-pkg{i:03d}", "1.0", "1.1") for i in range(n)]

    return [
        SimMachine("rack1", "Ubuntu 26.04", pkgs("ubuntu", 144), ["labmon-hub", "backup-pull"], reboot_s=150),
        SimMachine("vps1", "Ubuntu 24.04", pkgs("ubuntu", 85), ["nginx", "lcp-sync"], reboot_s=90),
        SimMachine("rack2", "Fedora 44", pkgs("fedora", 485), ["incus"], reboot_s=120),
        SimMachine("rack-laptop", "Fedora 44", pkgs("fedora", 488), ["podman-env"], reboot_s=120),
        SimMachine("ms1", "macOS 27.2.1", pkgs("macos", 4), ["omlx", "relay-hub"], reboot_s=300),
    ]


def scenario_faults(name: str) -> List[Fault]:
    if name in ("clean", "slot-clash", "stubborn", "backup-window"):
        return []
    if name == "rsync-break":
        return [Fault("breaks_check", "vps1", {"check": "backup_pull", "result": "rsync exit 23"})]
    if name == "stale-status":
        return [Fault("stale_status", "rack2", {"lag_s": 90})]
    if name == "crash-mid-reboot":
        return [Fault("crash_on_reboot", "rack-laptop")]
    raise ValueError(f"unknown scenario {name}")


SCENARIOS = ("clean", "backup-window", "rsync-break", "slot-clash", "stale-status", "crash-mid-reboot", "stubborn")


def touched(world: SimWorld) -> Set[str]:
    return {e["machine"] for e in world.events if e["what"] in ("applied", "reboot", "rolled_back")}
