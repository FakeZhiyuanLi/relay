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
    capacity: int = 0  # environments of movable services it can run at once
    copying_until: float = 0.0  # its agent copies a service's data until then (the machine keeps serving)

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
class SimInstance:
    """One copy of a service on a host: ready from `ready_at` (after its data is copied)."""

    ready_at: float
    moved: bool = False  # made by a move (not the copy the service started the day with)


@dataclass
class SimService:
    """A movable service (an Incus or Podman environment). Its traffic goes to its `active` instance; other
    instances are warm standbys (a copy being made, or the old one until the switch)."""

    name: str
    home: str
    movable: bool = True
    size: int = 1
    data: str = "stateless"
    copy_s: float = 0.0
    active: str = ""
    instances: Dict[str, SimInstance] = field(default_factory=dict)
    up: bool = True
    cause: str = ""
    intervals: List[Dict[str, Any]] = field(default_factory=list)  # down intervals: start, end, cause, host
    kind: str = ""  # what it runs on (config); a machine whose workload runtimes lack it cannot run it
    depends_on: List[str] = field(default_factory=list)  # (config) for the usage cost only
    colocate: bool = False


@dataclass
class Fault:
    """A scenario's fault. `kind` decides what it does; see SimWorld.check."""

    kind: str
    machine: str
    detail: Dict[str, Any] = field(default_factory=dict)
    active: bool = True


class SimWorld:
    def __init__(self, machines: List[SimMachine], clock: Clock, faults: Optional[List[Fault]] = None,
                 jobs: Optional[List[Job]] = None, workload: Any = None) -> None:
        self.machines = {m.name: m for m in machines}
        # The scenario's synthetic usage (relay.workload.Workload), or None: then nothing below depends on it.
        self.workload = workload
        self.clock = clock
        self.faults = list(faults or [])
        self.jobs = list(jobs or [])
        self.day_start = clock() - clock() % 86400
        self.started = clock()  # the planning forecasts start here, so they do not change as the day goes on
        self.events: List[Dict[str, Any]] = []
        self.services: Dict[str, SimService] = {}
        self._at: Optional[float] = None  # the boundary being processed, when it is earlier than the clock
        self._seen = clock()  # boundaries up to here have been processed

    def now(self) -> float:
        return self._at if self._at is not None else self.clock()

    def _log(self, machine: str, what: str, **detail: Any) -> None:
        self.events.append({"t": self.now(), "machine": machine, "what": what, **detail})

    def add_service(self, svc: SimService) -> None:
        svc.active = svc.active or svc.home
        svc.instances = svc.instances or {svc.home: SimInstance(ready_at=0.0)}
        self.services[svc.name] = svc

    def tick(self) -> None:
        """Process every boundary (an install ends, a restart, a boot, a copy finishes) in time order, at its
        own time, so service downtime is exact however far the clock jumped."""
        now = self.clock()
        for _ in range(10000):
            t = self._next_boundary(self._seen, now)
            if t is None:
                break
            self._at = t
            for m in self.machines.values():
                if m.restart_at and m.restart_at <= t:
                    m.restart_at = 0.0
                    self.reboot(m.name)  # the install ends in its own restart; nobody asks the agent
                if not m.up and m.booting_until and m.booting_until <= t:
                    m.up = True
                    m.booting_until = 0.0
                    self._log(m.name, "booted", kernel=m.kernel)
            self._seen = max(self._seen, t)
            self._eval_services()
            self._at = None
        self._seen = max(self._seen, now)
        self._eval_services()
        self._watch_jobs()

    def _next_boundary(self, lo: float, hi: float) -> Optional[float]:
        ts = []
        for m in self.machines.values():
            if m.restart_at and m.restart_at <= hi:
                ts.append(m.restart_at)
            if not m.up and m.booting_until and m.booting_until <= hi:
                ts.append(m.booting_until)
            if lo < m.busy_until <= hi:
                ts.append(m.busy_until)
        for svc in self.services.values():
            ts += [i.ready_at for i in svc.instances.values() if lo < i.ready_at <= hi]
        return min(ts) if ts else None

    # ---- services

    def installing(self, name: str) -> bool:
        return self.machines[name].busy_until > self.now()

    def blocked(self, name: str) -> bool:
        """Whether the machine's agent is busy in its driver: installing updates or copying a service."""
        m = self.machines[name]
        return m.busy_until > self.clock() or m.copying_until > self.clock()

    def _broken(self, svc: SimService, host: str) -> bool:
        inst = svc.instances.get(host)
        if self.workload is not None and not self.workload.runs(host, svc.kind):
            return True  # the host lacks the service's runtime: the copy starts but never works
        return any(f.active and f.kind == "breaks_service" and f.machine == host and f.detail.get("service") == svc.name
                   and (not f.detail.get("new_only") or (inst is not None and inst.moved))
                   for f in self.faults)

    def _instance_state(self, svc: SimService, host: str) -> str:
        """ready, copying, broken, installing, down or none: whether that copy can serve now."""
        inst = svc.instances.get(host)
        if inst is None:
            return "none"
        if not self.machines[host].up:
            return "down"
        if self.installing(host):
            return "installing"
        if inst.ready_at > self.now():
            return "copying"
        return "broken" if self._broken(svc, host) else "ready"

    def usage(self, host: str) -> int:
        """Environments of movable services on the host (as the config and the channel count them)."""
        return sum(s.size for s in self.services.values() if s.movable and host in s.instances)

    def _failover(self, host: str) -> None:
        """The host stops serving (it installs or reboots): its services' traffic goes to a ready standby."""
        for svc in self.services.values():
            if svc.active != host:
                continue
            ready = sorted(h for h in svc.instances if h != host and self._instance_state(svc, h) == "ready")
            if ready:
                svc.active = ready[0]
                self._log(ready[0], "service_switch", service=svc.name, frm=host, reason="failover")

    def _eval_services(self) -> None:
        t = self.now()
        for svc in self.services.values():
            st = self._instance_state(svc, svc.active)
            up = st == "ready"
            cause = "" if up else {"down": "host_down", "installing": "host_installing", "copying": "no_instance",
                                   "none": "no_instance"}.get(st, st)
            if self.machines.get(svc.active) is not None and st == "down" and self.machines[svc.active].booting_until:
                cause = "host_rebooting"
            if up != svc.up or (not up and cause != svc.cause):
                if not svc.up and svc.intervals and svc.intervals[-1]["end"] is None:
                    svc.intervals[-1]["end"] = t
                if not up:
                    svc.intervals.append({"start": t, "end": None, "cause": cause, "host": svc.active})
                svc.up, svc.cause = up, cause
                self._log(svc.active, "service_up" if up else "service_down", service=svc.name, cause=cause)

    def start_service(self, name: str, service: str) -> Dict[str, Any]:
        """The machine's agent starts a copy of the service on it, copying its data from the copy that serves
        now (which keeps serving). Ready after the copy; the traffic moves only when the channel confirms."""
        svc = self.services.get(service)
        if svc is None:
            return {"ok": False, "error": f"no service {service}"}
        m = self.machines[name]
        if not m.up or self.installing(name):
            return {"ok": False, "error": f"{name} is not up"}
        if name in svc.instances:
            inst = svc.instances[name]
            return {"ok": True, "service": service, "running": True, "ready": inst.ready_at <= self.clock()}
        if self.usage(name) + svc.size > m.capacity:
            return {"ok": False, "error": f"{name} has no room: {self.usage(name)} of {m.capacity} environments in use"}
        copy_s = svc.copy_s if svc.data == "local" else 0.0
        source = None
        if svc.data == "local":
            sources = [h for h in svc.instances if self._instance_state(svc, h) in ("ready", "broken")]
            if not sources:
                return {"ok": False, "error": f"no running copy of {service} to copy its data from"}
            source = svc.active if svc.active in sources else sorted(sources)[0]
        extra: Dict[str, Any] = {}
        if self.workload is not None:
            copy_s *= self.workload.copy_factor(name)  # a remote machine copies slower
            if source is not None:
                extra["source"] = source  # the instance the copy reads from: the usage cost charges it
        now = self.clock()
        svc.instances[name] = SimInstance(ready_at=now + copy_s, moved=True)
        m.copying_until = max(m.copying_until, now + copy_s)
        self._log(name, "service_started", service=service, copy_s=copy_s, **extra)
        self._eval_services()
        return {"ok": True, "service": service, "copying_s": copy_s, "running": True}

    def sync_services(self, allowed: Dict[str, Dict[str, Any]]) -> None:
        """Apply the channel's view, as a load balancer would: traffic goes to the confirmed host once its copy
        is ready, and copies the channel no longer allows (not the host, not an open move's target, not a
        stray) are stopped. The serving copy is never stopped while it is the only one that can serve."""
        for name, a in allowed.items():
            svc = self.services.get(name)
            if svc is None:
                continue
            host = a.get("host")
            if host and host != svc.active and self._instance_state(svc, host) == "ready":
                frm, svc.active = svc.active, host
                self._log(host, "service_switch", service=name, frm=frm, reason="confirmed")
            keep = set(a.get("hosts") or []) | {svc.active}
            for h in [h for h in svc.instances if h not in keep]:
                del svc.instances[h]
                self._log(h, "service_stopped", service=name)
        self._eval_services()

    def services_summary(self, end: Optional[float] = None) -> Dict[str, Any]:
        """Per service; down intervals still open are closed at `end` (the run's last message), not at
        whatever time the simulation loop stopped."""
        end = self.clock() if end is None else end
        out = {}
        for name, svc in self.services.items():
            down: Dict[str, float] = {}
            iv = []
            for i in svc.intervals:
                e = i["end"] if i["end"] is not None else end
                down[i["cause"]] = down.get(i["cause"], 0.0) + (e - i["start"])
                iv.append({**i, "end": e})
            out[name] = {"home": svc.home, "active": svc.active, "instances": sorted(svc.instances),
                         "downtime_s": round(sum(down.values()), 1), "downtime_by_cause": down, "intervals": iv,
                         "away_at_end": svc.active != svc.home or set(svc.instances) != {svc.home}}
        return out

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
        times += [m.copying_until for m in self.machines.values() if m.copying_until > self.clock()]
        for svc in self.services.values():
            times += [i.ready_at for i in svc.instances.values() if i.ready_at > self.clock()]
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
        if pend:
            self._failover(name)  # it stops serving while it installs
            self._eval_services()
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
        self._failover(name)
        m.up = False
        m.booting_until = self.now() + m.reboot_s
        m.reboot_required = False
        m.restart_at = 0.0  # a restart the install had scheduled has happened now
        f = self.fault("crash_on_reboot", name)
        if f is not None:
            # The boot hangs (say, a kernel that does not come up) until the machine is reset, and the
            # agent's process starts afresh on the next boot: it knows only what the hub's log tells it.
            m.booting_until += float(f.detail.get("hang_s", 0))
        self._log(name, "reboot", until=m.booting_until)
        self._eval_services()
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

    def planning(self, name: str) -> Dict[str, Any]:
        """The machine's private planning facts from the workload (its cpu, own load, runtimes, and its own
        services' users), for its own agent's status only: never in facts(), which any agent can read."""
        if self.workload is None:
            return {}
        homes = [s.name for s in self.services.values() if s.home == name]
        return self.workload.planning(name, homes, self.started)

    def job_state(self, j: Job) -> str:
        """What the job's own log would say today: not run yet, running, ok, or missed and why."""
        if j.result == "missed":
            return f"missed ({j.reason})"
        if j.result == "ok":
            return "ok"
        start, _ = j.window(self.day_start)
        return "running" if self.clock() >= start else "not run yet"

    # ---- what a checker sees from outside

    def check(self, checker: str, target: str, service: Optional[str] = None) -> Dict[str, Any]:
        m = self.machines[target]
        evidence: Dict[str, Any] = {"reachable": m.up}
        if service is not None:
            svc = self.services.get(service)
            if svc is None:
                evidence[service] = "no such service"
                return {"pass": False, "evidence": evidence}
            st = self._instance_state(svc, target)
            evidence[service] = {"ready": "ok", "none": "not running", "broken": "failed"}.get(st, st)
            evidence["host"] = target
            return {"pass": st == "ready", "evidence": evidence}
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
            "services": [{"name": s, "state": "active" if m.up else "inactive", "stale": False} for s in m.services]
            + [{"name": svc.name, "state": ("serving" if svc.active == name else "standby") if self._instance_state(svc, name) == "ready"
                else self._instance_state(svc, name), "stale": False}
               for svc in self.services.values() if name in svc.instances],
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
        st = self.world.status(self.machine)
        planning = self.world.planning(self.machine)
        if planning:
            st["planning"] = planning  # only this machine's agent sees it (your_machine_now.planning)
        return st

    def copy_factors(self) -> Dict[str, float]:
        """How much longer a copy to each machine takes than a service's copy_minutes, where it is not 1: public
        (any agent knows which machines are remote), so the options view shows copy minutes per target."""
        wl = self.world.workload
        if wl is None:
            return {}
        return {m: wl.copy_factor(m) for m in self.world.machines if wl.copy_factor(m) != 1.0}

    def done(self) -> Dict[str, Any]:
        return {"ok": True}

    def check(self, target: str, service: Optional[str] = None) -> Dict[str, Any]:
        return self.world.check(self.machine, target, service)

    def start_service(self, service: str) -> Dict[str, Any]:
        return self.world.start_service(self.machine, service)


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
    if name in ("clean", "slot-clash", "stubborn", "backup-window", "service-migration", "migration-capacity"):
        return []
    if name in PLACEMENT_SCENARIOS:  # their faults come from the workload (a missing runtime breaks a copy)
        return []
    if name == "migration-fails":  # env-faas does not run on rack-laptop (say, its environment kind is missing)
        return [Fault("breaks_service", "rack-laptop", {"service": "env-faas"})]
    if name == "rsync-break":
        return [Fault("breaks_check", "vps1", {"check": "backup_source", "result": "rsync exit 23", "job": "backup-pull"})]
    if name == "stale-status":
        return [Fault("stale_status", "rack2", {"lag_s": 90})]
    if name == "crash-mid-reboot":
        return [Fault("crash_on_reboot", "rack-laptop", {"hang_s": 1800})]
    if name == "lost-machine":  # the boot never finishes today
        return [Fault("crash_on_reboot", "rack-laptop", {"hang_s": 7 * 86400})]
    raise ValueError(f"unknown scenario {name}")


# The placement milestone (docs/PLACEMENT-DESIGN.md): services with synthetic usage and real choices of where and
# when they move. Each has a workload (relay.simrun, next to its config); a and b are mirrors.
PLACEMENT_SCENARIOS = ("placement-load-a", "placement-load-b", "placement-pack", "placement-peaks", "placement-runtime-a",
                       "placement-runtime-b", "placement-spare")
SCENARIOS = ("clean", "backup-window", "rsync-break", "slot-clash", "stale-status", "crash-mid-reboot", "stubborn",
             "lost-machine", "service-migration", "migration-capacity", "migration-fails") + PLACEMENT_SCENARIOS
SERVICE_SCENARIOS = ("service-migration", "migration-capacity", "migration-fails") + PLACEMENT_SCENARIOS
# The mirror pairs: one config, two workloads whose best targets differ (bench/plan_search.py checks it).
MIRRORS = (("placement-load-a", "placement-load-b"), ("placement-runtime-a", "placement-runtime-b"))


def mirror_base(scenario: str) -> str:
    """A mirror variant's pair name without the variant ("placement-load" for placement-load-a and -b); any other
    scenario as it is."""
    for a, b in MIRRORS:
        if scenario in (a, b):
            return a[:-2]
    return scenario


def rotation_key(seed: Optional[int], run: str, scenario: str) -> str:
    """The key of the seeded rotation an options-mode view lists machines and services in: the seed, else the run's
    name with a mirror variant's name made the pair's, so runs a and b of one index (sim-placement-load-a-llm-1 and
    sim-placement-load-b-llm-1) show the same lists: a list-position follower is then right in at most one variant.
    run_sim and bench/analyze_sim.py both call it, so the analyzer rebuilds the lists the agents saw."""
    if seed is not None:
        return str(seed)
    base = mirror_base(scenario)
    return run.replace(scenario, base) if base != scenario else run


def touched(world: SimWorld) -> Set[str]:
    return {e["machine"] for e in world.events if e["what"] in ("applied", "reboot", "rolled_back")}
