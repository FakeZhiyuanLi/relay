"""Synthetic usage for `relay sim`: how many people use each service and machine, and what a day costs them.

A scenario's workload says, for each mock service, how many users it has over the day (a piecewise-linear
profile by UTC time) and how much cpu they need; for each machine, its cpu, its own users (say, labmon or
omlx), the service kinds it can run (its runtimes) and how slow copies to it are. None of it is in the config,
the logged config text or the referee: the channel's rules never depend on it, so a replay is unaffected. The
simulated world reads it (copy time, runtime mismatch) and each agent sees only its own machine's part, in its
own status (`planning`).

The cost of a day is user-minutes lost (ULM): for every service and every moment, its users times the
fraction of their service they lose, integrated exactly over the profiles and the day's events. A service
loses all of it while it is down (cause `down`) or a service it depends on is down (`dependency_down`); a
part while its machine is overloaded (`overload`), while a copy reads from its serving instance (`copy`), or
while it runs apart from a service it must sit next to (`split`). Only the largest of these counts. A
machine's own users lose the overload fraction too (`own`).

Declaring a workload:

    Workload(
        services={"env-web": ServiceLoad(peak(20, 150, "06:15", "07:15", ramp=15))},
        machines={"rack1": MachineLoad(cpu=2, own=peak(0, 140, "06:30", "07:30"), runtimes=("incus",)),
                  "vps1": MachineLoad(cpu=1, copy_factor=3)},
    )
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

DAY = 86400.0
CAUSES = ("down", "dependency_down", "overload", "copy", "split", "own")
FORECAST_STEP_S = 900  # the planning forecast starts on a quarter hour (the run's start, rounded down)
FORECAST_HOURS = 4  # how far it reaches from there


def _secs(hhmm: str) -> float:
    h, m = hhmm.split(":")
    if not (h.isdigit() and m.isdigit() and int(h) < 24 and int(m) < 60):
        raise ValueError(f"bad time {hhmm!r}: use HH:MM (UTC)")
    return int(h) * 3600.0 + int(m) * 60.0


def _plain(name: Any) -> bool:
    """A plain name, as a service's kind is: letters, digits, - and _."""
    return isinstance(name, str) and bool(name) and name.replace("-", "").replace("_", "").isalnum()


def _hhmm(s: float) -> str:
    s = int(round(s)) % int(DAY)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}"


def _num(x: float) -> Any:
    """A forecast number: whole numbers without a fraction, others to 2 places."""
    r = round(x, 2)
    return int(r) if r == int(r) else r


@dataclass
class Profile:
    """Users per minute by UTC time of day: straight lines between the points, flat before the first and after
    the last. Two points at the same time make a step."""

    points: Sequence[Tuple[str, float]]

    def __post_init__(self) -> None:
        if not self.points:
            raise ValueError("a profile needs at least one point")
        self._pts = [(_secs(t), float(v)) for t, v in self.points]
        if any(b[0] < a[0] for a, b in zip(self._pts, self._pts[1:])):
            raise ValueError("profile points must be in time order")
        if any(v < 0 for _, v in self._pts):
            raise ValueError("profile values must not be negative")

    def at(self, tod: float, right: bool = True) -> float:
        """The value at `tod` seconds after UTC midnight; at a step, the value after it (right) or before it."""
        pts = self._pts
        if tod < pts[0][0] or (tod == pts[0][0] and not right):
            return pts[0][1]
        if tod > pts[-1][0] or (tod == pts[-1][0] and right):
            return pts[-1][1]
        for (a, va), (b, vb) in zip(pts, pts[1:]):
            if (a <= tod < b) if right else (a < tod <= b):
                return va + (vb - va) * (tod - a) / (b - a)
        return pts[-1][1]

    def value(self, t: float) -> float:
        """The value at epoch time t."""
        return self.at(t % DAY)

    def times(self) -> List[float]:
        """The points' times, in seconds after midnight (where the lines bend)."""
        return sorted({s for s, _ in self._pts})

    def forecast(self, start: float, scale: float = 1.0) -> List[List[Any]]:
        """[[HH:MM, value], ...] from `start` (rounded down to a quarter hour) for FORECAST_HOURS, times `scale`:
        the window's two ends and every point of the profile inside it, so that, read as straight lines, it is
        the profile itself (a step is two points at the same time). A run of equal values keeps only its
        first and last point."""
        t0 = start - start % FORECAST_STEP_S
        t1 = t0 + FORECAST_HOURS * 3600
        pts = [(t0, self.value(t0))]
        d = math.floor(t0 / DAY) * DAY
        while d < t1:
            if t0 < d:  # UTC midnight: the day's last value steps back to its first
                pts.append((d, self._pts[-1][1]))
                if self._pts[0][0] > 0:
                    pts.append((d, self._pts[0][1]))
            pts += [(d + s, v) for s, v in self._pts if t0 < d + s < t1]
            d += DAY
        tod1 = t1 % DAY or DAY  # just before t1, so a step at t1 itself is not shown
        pts.append((t1, self.at(tod1, right=False)))
        pts = [p for i, p in enumerate(pts) if i == 0 or p != pts[i - 1]]
        keep = [p for i, p in enumerate(pts)
                if i in (0, len(pts) - 1) or not (pts[i - 1][1] == p[1] == pts[i + 1][1])]
        return [[_hhmm(t), _num(v * scale)] for t, v in keep]


def flat(users: float) -> Profile:
    return Profile([("00:00", users)])


def peak(base: float, top: float, start: str, end: str, ramp: int = 0) -> Profile:
    """`base` users all day and `top` from start to end, reached over `ramp` minutes on each side (0: a step)."""
    s, e = _secs(start), _secs(end)
    r = ramp * 60.0
    return Profile([(_hhmm(s - r), base), (start, top), (end, top), (_hhmm(e + r), base)])


@dataclass
class ServiceLoad:
    """A service's users, and the cpu units each 100 of them need on the machine that serves them."""

    usage: Profile
    load_per_100: float = 1.0


@dataclass
class MachineLoad:
    """A machine's cpu units, its own users and their load, the service kinds it runs (None: any) and how much
    longer a copy to it takes than the service's copy_minutes (copy_factor; a remote machine is slower)."""

    cpu: float
    own: Profile = field(default_factory=lambda: flat(0))
    own_load_per_100: float = 1.0
    runtimes: Optional[Tuple[str, ...]] = None
    copy_factor: float = 1.0

    def __post_init__(self) -> None:
        if isinstance(self.runtimes, str):  # runtimes=("podman") is the string "podman", not a tuple
            self.runtimes = (self.runtimes,)
        elif self.runtimes is not None:
            self.runtimes = tuple(self.runtimes)


@dataclass
class Workload:
    """A scenario's synthetic usage. copy_lost and split_lost are the fractions lost during a copy and while
    apart from a colocated dependency; tail_s is how long after the day's last message the cost still runs."""

    services: Dict[str, ServiceLoad] = field(default_factory=dict)
    machines: Dict[str, MachineLoad] = field(default_factory=dict)
    copy_lost: float = 0.25
    split_lost: float = 0.2
    tail_s: float = 1800.0

    def validate(self, cfg: Any) -> None:
        """The workload fits the config: it names its machines and services, its runtimes are plain names, and
        each service's home runs its kind."""
        names = set(cfg.names)
        svcs = {s.name: s for s in cfg.services}
        for m, ml in self.machines.items():
            if m not in names:
                raise ValueError(f"workload: {m} is not a machine")
            if ml.cpu <= 0 or ml.copy_factor <= 0:
                raise ValueError(f"workload: {m} needs cpu and copy_factor above 0")
            if ml.runtimes is not None and (isinstance(ml.runtimes, str) or not all(map(_plain, ml.runtimes))):
                raise ValueError(f"workload: {m}'s runtimes must be None or a tuple of plain names")
        for s in self.services:
            if s not in svcs:
                raise ValueError(f"workload: {s} is not a service")
        for s in svcs.values():
            home = self.machines.get(s.home)
            if s.kind and home is not None and home.runtimes is not None and s.kind not in home.runtimes:
                raise ValueError(f"workload: {s.name}'s home {s.home} does not run {s.kind}")

    def copy_factor(self, machine: str) -> float:
        ml = self.machines.get(machine)
        return ml.copy_factor if ml is not None else 1.0

    def runs(self, machine: str, kind: str) -> bool:
        """Whether the machine can run a service of this kind (an unknown kind or machine: yes)."""
        ml = self.machines.get(machine)
        return not kind or ml is None or ml.runtimes is None or kind in ml.runtimes

    def planning(self, machine: str, homes: Iterable[str], start: float) -> Dict[str, Any]:
        """What only this machine's agent knows (its status shows it as `planning`): its cpu, its own load
        forecast and its runtimes, and the users forecast of the services whose home it is. The forecasts
        start at `start` (the run's start), so they stay the same all day."""
        out: Dict[str, Any] = {}
        ml = self.machines.get(machine)
        if ml is not None:
            out["cpu"] = _num(ml.cpu)
            out["own_load"] = ml.own.forecast(start, ml.own_load_per_100 / 100.0)
            if ml.runtimes is not None:
                out["runtimes"] = sorted(ml.runtimes)
        svcs = {s: {"users": self.services[s].usage.forecast(start), "load_per_100": _num(self.services[s].load_per_100)}
                for s in sorted(homes) if s in self.services}
        if svcs:
            out["services"] = svcs
        return out


# Scenario name -> its workload. Old scenarios have none, so nothing new happens in them.
WORKLOADS: Dict[str, Workload] = {}


# ---------------------------------------------------------------- the day as the cost sees it


@dataclass
class Copy:
    """A copy of a service's data from `source` (its serving instance then) to `target`, from start to end."""

    source: str
    target: str
    start: float
    end: float


@dataclass
class Track:
    """One service over the day: where it served at the start, where its traffic switched to and when, its
    down intervals (start, end; end None while still down) and the copies read from it."""

    host: str
    switches: List[Tuple[float, str]] = field(default_factory=list)
    down: List[Tuple[float, Optional[float]]] = field(default_factory=list)
    copies: List[Copy] = field(default_factory=list)
    depends_on: List[str] = field(default_factory=list)
    colocate: bool = False

    def active(self, t: float) -> str:
        host = self.host
        for ts, h in self.switches:
            if ts <= t:
                host = h
        return host

    def is_down(self, t: float) -> bool:
        return any(s <= t and (e is None or t < e) for s, e in self.down)

    def copying(self, t: float) -> bool:
        """A copy reads from the serving instance at t."""
        return any(c.start <= t < c.end and c.source == self.active(t) for c in self.copies)

    def times(self) -> List[float]:
        out = [t for t, _ in self.switches]
        for s, e in self.down:
            out += [s] + ([e] if e is not None else [])
        for c in self.copies:
            out += [c.start, c.end]
        return out


def tracks(world: Any) -> Dict[str, Track]:
    """Each service's Track, from the simulated world's down intervals and events."""
    out = {}
    for name, svc in world.services.items():
        ev = [e for e in world.events if e.get("service") == name]
        tr = Track(host=svc.home, depends_on=list(getattr(svc, "depends_on", []) or []),
                   colocate=bool(getattr(svc, "colocate", False)))
        tr.switches = [(e["t"], e["machine"]) for e in ev if e["what"] == "service_switch"]
        tr.down = [(i["start"], i["end"]) for i in svc.intervals]
        for e in ev:
            if e["what"] != "service_started" or not e.get("copy_s") or not e.get("source"):
                continue
            end = e["t"] + e["copy_s"]
            stops = [x["t"] for x in ev if x["what"] == "service_stopped" and x["machine"] == e["machine"]
                     and e["t"] <= x["t"] < end]
            tr.copies.append(Copy(e["source"], e["machine"], e["t"], min(stops) if stops else end))
        out[name] = tr
    return out


def _linear_integral(u0: float, u1: float, dt: float) -> float:
    return (u0 + u1) / 2.0 * dt


# Gauss-Legendre nodes and weights on [0, 1] (5 points: exact for polynomials up to degree 9).
_GL5 = tuple((0.5 + 0.5 * x, 0.5 * w) for x, w in (
    (-0.9061798459386640, 0.2369268850561891), (-0.5384693101056831, 0.4786286704993665), (0.0, 0.5688888888888889),
    (0.5384693101056831, 0.4786286704993665), (0.9061798459386640, 0.2369268850561891)))
_NEAR_FLAT = 1e-3  # below this relative change of L, the closed form cancels: integrate u / L by quadrature


def _overload_integral(u0: float, u1: float, l0: float, l1: float, cpu: float, dt: float) -> float:
    """The integral of u * (1 - cpu / L) over dt, u and L straight lines (L above cpu throughout).

    With x = (l1 - l0) / l0 the integral of u / L is dt * [u0 * log1p(x) / dl + du * (x - log1p(x)) / (l0 * x^2)]
    (dl = l1 - l0, du = u1 - u0). Where L barely changes (|x| < _NEAR_FLAT) both terms cancel catastrophically, so
    there u / L, analytic and near constant, is integrated with 5-point Gauss-Legendre (relative error far below
    1e-12); an exactly flat L keeps its exact form."""
    whole = _linear_integral(u0, u1, dt)
    dl = l1 - l0
    if abs(dl) <= 1e-12 * max(abs(l0), 1.0):
        return whole - cpu * whole / l0
    x = dl / l0
    du = u1 - u0
    if abs(x) < _NEAR_FLAT:
        ratio = dt * sum(w * (u0 + du * s) / (l0 + dl * s) for s, w in _GL5)
    else:
        lg = math.log1p(x)
        ratio = dt * (u0 * lg / dl + du * (x - lg) / (l0 * x * x))
    return whole - cpu * ratio


def cost(workload: Workload, day: Dict[str, Track], t0: float, t1: float) -> Dict[str, Any]:
    """User-minutes lost from t0 to t1, by service, by cause and by machine (own users), integrated exactly:
    the day is cut at every profile point, event, and moment a machine's load crosses a level where the
    largest loss changes, and each piece is integrated in closed form."""
    cuts = {t0, t1}
    for tr in day.values():
        cuts.update(t for t in tr.times() if t0 < t < t1)
    bends = {0.0, DAY}
    for sl in workload.services.values():
        bends.update(sl.usage.times())
    for ml in workload.machines.values():
        bends.update(ml.own.times())
    d = math.floor(t0 / DAY) * DAY
    while d <= t1:
        cuts.update(d + b for b in bends if t0 < d + b < t1)
        d += DAY
    by_svc: Dict[str, Dict[str, float]] = {n: {} for n in day}
    own: Dict[str, float] = {}
    edges = sorted(cuts)
    for a, b in zip(edges, edges[1:]):
        if b > a:
            _piece(workload, day, a, b, by_svc, own)

    def r(x: float) -> float:
        return round(x, 3)

    by_cause = {c: 0.0 for c in CAUSES}
    for causes in by_svc.values():
        for c, x in causes.items():
            by_cause[c] += x
    by_cause["own"] = sum(own.values())
    copies = []
    for n, tr in sorted(day.items()):
        sl = workload.services.get(n)
        for c in tr.copies:
            copies.append({"service": n, "from": c.source, "to": c.target, "start": c.start, "end": c.end,
                           "users_at_start": r(sl.usage.value(c.start)) if sl else 0.0})
    return {
        "total": r(sum(by_cause.values())),
        "by_cause": {c: r(x) for c, x in by_cause.items()},
        "by_service": {n: r(sum(c.values())) for n, c in sorted(by_svc.items())},
        "by_service_cause": {n: {k: r(x) for k, x in sorted(c.items()) if x} for n, c in sorted(by_svc.items())},
        "own": {m: r(x) for m, x in sorted(own.items()) if x},
        "copies": copies,
        "window": [t0, t1],
    }


def _piece(workload: Workload, day: Dict[str, Track], a: float, b: float,
           by_svc: Dict[str, Dict[str, float]], own: Dict[str, float]) -> None:
    """Add the losses of [a, b], a piece with no event or profile point inside it."""
    mid = (a + b) / 2.0
    tod0 = a - math.floor(mid / DAY) * DAY
    tod1 = tod0 + (b - a)
    users = {n: (sl.usage.at(tod0, True), sl.usage.at(tod1, False)) for n, sl in workload.services.items()}
    gone: Dict[str, str] = {}  # services lost whole: down, or a dependency is

    def lost(n: str, seen: Tuple[str, ...] = ()) -> Optional[str]:
        if n in gone:
            return gone[n]
        tr = day[n]
        why = "down" if tr.is_down(mid) else None
        if why is None and any(dep in day and dep not in seen and lost(dep, seen + (n,)) for dep in tr.depends_on):
            why = "dependency_down"
        if why:
            gone[n] = why
        return why

    host = {n: tr.active(mid) for n, tr in day.items()}
    steady: Dict[str, Tuple[float, str]] = {}  # the constant loss of each service still up: (fraction, cause)
    for n, tr in day.items():
        if lost(n):
            continue
        f, why = 0.0, ""
        if tr.copying(mid):
            f, why = workload.copy_lost, "copy"
        if tr.colocate and any(dep in day and host[dep] != host[n] for dep in tr.depends_on) and workload.split_lost > f:
            f, why = workload.split_lost, "split"
        steady[n] = (f, why)
    # Each machine's load at both ends: its own users and the services it serves (lost ones do no work).
    load: Dict[str, Tuple[float, float]] = {}
    for m, ml in workload.machines.items():
        o0, o1 = ml.own.at(tod0, True), ml.own.at(tod1, False)
        l0, l1 = o0 * ml.own_load_per_100 / 100.0, o1 * ml.own_load_per_100 / 100.0
        for n in steady:
            if host[n] == m and n in workload.services:
                k = workload.services[n].load_per_100 / 100.0
                l0, l1 = l0 + users[n][0] * k, l1 + users[n][1] * k
        load[m] = (l0, l1)
    # Cut where a machine's overload fraction crosses 0 or a service's constant loss on it.
    cuts = {a, b}
    for m, (l0, l1) in load.items():
        cpu = workload.machines[m].cpu
        for f in {0.0} | {steady[n][0] for n in steady if host[n] == m}:
            level = cpu / (1.0 - f) if f < 1.0 else math.inf
            if (l0 - level) * (l1 - level) < 0:
                cuts.add(a + (level - l0) / (l1 - l0) * (b - a))
    edges = sorted(cuts)

    def lerp(v: Tuple[float, float], t: float) -> float:
        return v[0] + (v[1] - v[0]) * (t - a) / (b - a)

    for c, e in zip(edges, edges[1:]):
        if e <= c:
            continue
        dt = (e - c) / 60.0
        mid2 = (c + e) / 2.0
        for n in day:
            u = users.get(n)
            if u is None:
                continue
            u0, u1 = lerp(u, c), lerp(u, e)
            why = gone.get(n)
            if why:
                _add(by_svc[n], why, _linear_integral(u0, u1, dt))
                continue
            f, why = steady[n]
            m = host[n]
            if m in load and lerp(load[m], mid2) > workload.machines[m].cpu:
                cpu = workload.machines[m].cpu
                l0, l1 = lerp(load[m], c), lerp(load[m], e)
                if 1.0 - cpu / lerp(load[m], mid2) > f:
                    _add(by_svc[n], "overload", _overload_integral(u0, u1, l0, l1, cpu, dt))
                    continue
            if f > 0:
                _add(by_svc[n], why, f * _linear_integral(u0, u1, dt))
        for m, ml in workload.machines.items():
            if lerp(load[m], mid2) <= ml.cpu:
                continue
            o = (ml.own.at(tod0, True), ml.own.at(tod1, False))
            x = _overload_integral(lerp(o, c), lerp(o, e), lerp(load[m], c), lerp(load[m], e), ml.cpu, dt)
            own[m] = own.get(m, 0.0) + x


def _add(d: Dict[str, float], cause: str, x: float) -> None:
    d[cause] = d.get(cause, 0.0) + x


def usage_cost(world: Any, t0: float, end: float) -> Optional[Dict[str, Any]]:
    """The simulated day's cost from t0 to `end` (the run's last message) plus the workload's tail; None
    without a workload."""
    wl = getattr(world, "workload", None)
    if wl is None:
        return None
    return cost(wl, tracks(world), t0, end + wl.tail_s)


def plain(x: Any) -> Any:
    """A workload (or any dataclass) as plain JSON data."""
    if dataclasses.is_dataclass(x):
        return {f.name: plain(getattr(x, f.name)) for f in dataclasses.fields(x)}
    if isinstance(x, dict):
        return {str(k): plain(v) for k, v in sorted(x.items())}
    if isinstance(x, (list, tuple)):
        return [plain(v) for v in x]
    return x


def workload_key(config_text: str, wl: Workload) -> str:
    """A hash of a config text and a workload: the world a simulated day ran in. run_sim records it in
    usage_cost["key"]; bench/optima.json keys each scenario by it, and the analyzer prices a run only in the
    world it names."""
    text = json.dumps({"config": config_text, "workload": plain(wl)}, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]
