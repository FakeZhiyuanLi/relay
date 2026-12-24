"""relay.toml: the run's machines, rules and services."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

try:  # Python 3.11+
    import tomllib as _toml

    def _loads(text: str) -> Dict[str, Any]:
        return _toml.loads(text)

except ImportError:  # Python 3.9, 3.10
    from . import tomlite as _tomlite

    def _loads(text: str) -> Dict[str, Any]:
        return _tomlite.loads(text)


REASONING_MODES = ("hidden", "summary", "full")


class ConfigError(ValueError):
    pass


@dataclass
class Machine:
    name: str
    checked_by: str
    production: bool = False
    depends_on: List[str] = field(default_factory=list)
    actions: List[str] = field(default_factory=list)
    # Outside checks its checker runs: "tcp:HOST:PORT", "https://URL", "cmd:COMMAND" (on the checker).
    checks: List[str] = field(default_factory=list)
    # Expected minutes to apply the updates and restart, from the last patch day (0 = unknown).
    patch_minutes: int = 0
    # The update step restarts the machine itself (no separate reboot action). For the machine that hosts the
    # hub and the model: its agent cannot be asked anything once its install has started.
    restart_with_apply: bool = False
    # Environments it can run at once (movable services count by size). 0: it hosts no movable services.
    capacity: int = 0
    # Seconds it has to post back (or roll back) after going_down, a Help while down or the person's answer;
    # None: rules.back_within_s. For a machine whose update can run longer than that before it restarts (ms1's
    # console install).
    back_within_s: Optional[int] = None
    # T5: the host name the agent runs on (socket.gethostname(), short and case-insensitive). The --for-real
    # preflight (and --preflight-only) refuses with exit 4 on another host; None: not checked, with a warning.
    hostname: Optional[str] = None


@dataclass
class Rules:
    max_rounds: int = 3
    message_budget: int = 80
    one_machine_down: bool = True
    checker_must_pass: bool = True
    check_within_s: int = 900
    back_within_s: int = 2700
    approve_within_s: int = 3600
    slot_within_s: int = 1800
    # A machine that missed its `back` deadline: how long one more wait lasts when the person says "wait".
    overdue_wait_s: int = 900
    # The shortest slot length assumed near a job window (and in projections): agreed minutes and patch_minutes
    # can only lengthen it.
    job_guard_minutes: int = 30
    # Machines whose slots the person fixed: they take the last slots, in this order (empty: agents choose).
    last_slots: List[str] = field(default_factory=list)
    # Machines whose slot, when it has no agreed start, opens no earlier than its projected start at the approval
    # (the time the person approved). Other slots without a start open as soon as the previous slot passes.
    pin_starts: List[str] = field(default_factory=list)
    # T6: a failing outside check is tried again up to check_retries times, check_retry_s apart, before its
    # result is pass false (a service may still be starting right after the boot).
    check_retries: int = 2
    check_retry_s: int = 30
    # How the agents' view words the service moves: "guided" names each step (move X to one of the targets);
    # "options" (the placement scenarios) leaves the choice of target and order to the agents.
    service_guidance: str = "guided"
    # Options mode only (docs/PLACEMENT-DESIGN.md, "Round 2"): the channel takes no propose until every machine has
    # posted a note, or until this long after the run's first message (a silent agent cannot hold the day).
    notes_within_s: int = 120
    # Options mode only: when the last note closes that window, proposals open this long after it, so every agent
    # has read the closing note before a propose is taken (an answer decided before it is refused, not accepted).
    notes_grace_s: int = 5

    @property
    def placement_data(self) -> bool:
        """Options mode reserves the placement data (a note's forecast, offer and plan, a propose's placement): the
        channel checks their shapes and the approval brief shows the placements. In guided mode they are free."""
        return self.service_guidance == "options"


SERVICE_GUIDANCE = ("guided", "options")


@dataclass
class Job:
    """A daily job on one machine that needs other machines up for its whole window."""

    name: str
    runs_on: str
    at_utc: str  # "HH:MM"
    minutes: int
    needs: List[str] = field(default_factory=list)

    @property
    def machines(self) -> List[str]:
        return [self.runs_on] + [n for n in self.needs if n != self.runs_on]


@dataclass
class Service:
    """A service (for example an Incus or Podman environment) that can move to another machine during its
    home's slot, so it stays up while the home is patched."""

    name: str
    home: str
    movable: bool = True
    size: int = 1  # environments it takes on a host
    data: str = "stateless"  # or "local": its data is copied when it moves
    copy_minutes: int = 0  # in the simulation: how long copying its data takes
    # What it runs on, for example "incus" or "podman" ("": anything). A machine that lacks it cannot run it.
    kind: str = ""
    # Services it needs: while one is down, it is no use to its users.
    depends_on: List[str] = field(default_factory=list)
    # It should run on the same machine as the services it depends on (apart, its users lose some service).
    colocate: bool = False


@dataclass
class ModelCfg:
    # "openai": an OpenAI-compatible server (oMLX on ms1) at endpoint. "anthropic": Claude through the Messages
    # API (relay/claude.py); endpoint, api_key_env, thinking and json_mode are then unused, and the hub runs
    # from the venv (Python 3.10+, the anthropic package).
    provider: str = "openai"
    endpoint: str = "http://127.0.0.1:8000/v1"
    name: str = ""
    concurrency: int = 2
    timeout_s: int = 300
    api_key_env: str = "RELAY_MODEL_KEY"
    # Benchmark 2026-12-15: thinking makes slot decisions right (4/5 vs 0/5 in the open-slot case) at
    # about 4x the time; JSON mode lifts valid answers from 60% to 95%. Thinking needs room in max_tokens.
    thinking: bool = True
    json_mode: bool = True
    max_tokens: int = 2048
    # anthropic only. effort: how hard Claude thinks (adaptive thinking; its tokens count toward max_tokens).
    # budget_usd: the hub refuses model calls once a run has cost this much at list price (0: no cap).
    effort: str = "high"
    budget_usd: float = 0.0


@dataclass
class LabMonCfg:
    command: List[str] = field(default_factory=list)
    project: str = ""
    note: bool = True
    cache_s: int = 30


@dataclass
class HubCfg:
    listen: str = "127.0.0.1:8190"
    db: str = "~/.local/state/relay/relay.sqlite3"
    tokens: str = "~/.config/relay/tokens.json"


@dataclass
class ConsoleCfg:
    reasoning: str = "summary"


@dataclass
class Config:
    machines: List[Machine]
    rules: Rules = field(default_factory=Rules)
    jobs: List[Job] = field(default_factory=list)
    services: List[Service] = field(default_factory=list)
    model: ModelCfg = field(default_factory=ModelCfg)
    labmon: LabMonCfg = field(default_factory=LabMonCfg)
    hub: HubCfg = field(default_factory=HubCfg)
    console: ConsoleCfg = field(default_factory=ConsoleCfg)

    @property
    def names(self) -> List[str]:
        return [m.name for m in self.machines]

    def machine(self, name: str) -> Machine:
        for m in self.machines:
            if m.name == name:
                return m
        raise KeyError(name)

    def related(self, name: str) -> List[str]:
        """Machines that `name` depends on, or that depend on it."""
        out = set(self.machine(name).depends_on)
        for m in self.machines:
            if name in m.depends_on:
                out.add(m.name)
        out.discard(name)
        return sorted(out)

    def back_within_s(self, name: Optional[str]) -> int:
        """The back deadline length for machine `name`: its own [[machine]] back_within_s, else rules.back_within_s."""
        for m in self.machines:
            if m.name == name and m.back_within_s is not None:
                return m.back_within_s
        return self.rules.back_within_s

    def dependents(self, name: str) -> List[str]:
        """Machines that depend on `name` (its depends_on, the other way round)."""
        return sorted(m.name for m in self.machines if name in m.depends_on and m.name != name)


def _take(section: Dict[str, Any], cls: Any, where: str) -> Any:
    known = set(cls.__dataclass_fields__)
    extra = sorted(set(section) - known)
    if extra:
        raise ConfigError(f"[{where}] has unknown keys: {', '.join(extra)}")
    try:
        return cls(**section)
    except TypeError as e:
        raise ConfigError(f"[{where}]: {e}") from None


def from_dict(raw: Dict[str, Any]) -> Config:
    allowed = {"machine", "rules", "model", "labmon", "hub", "console", "job", "service"}
    extra = sorted(set(raw) - allowed)
    if extra:
        raise ConfigError("unknown sections: " + ", ".join(extra))
    machines_raw = raw.get("machine") or []
    if not isinstance(machines_raw, list) or not machines_raw:
        raise ConfigError("the config needs at least one [[machine]]")
    machines = [_take(m, Machine, "machine") for m in machines_raw]
    jobs_raw = raw.get("job") or []
    if not isinstance(jobs_raw, list):
        raise ConfigError("[[job]] must be a list of tables")
    services_raw = raw.get("service") or []
    if not isinstance(services_raw, list):
        raise ConfigError("[[service]] must be a list of tables")
    cfg = Config(
        machines=machines,
        rules=_take(raw.get("rules", {}), Rules, "rules"),
        jobs=[_take(j, Job, "job") for j in jobs_raw],
        services=[_take(s, Service, "service") for s in services_raw],
        model=_take(raw.get("model", {}), ModelCfg, "model"),
        labmon=_take(raw.get("labmon", {}), LabMonCfg, "labmon"),
        hub=_take(raw.get("hub", {}), HubCfg, "hub"),
        console=_take(raw.get("console", {}), ConsoleCfg, "console"),
    )
    validate(cfg)
    return cfg


def validate(cfg: Config) -> None:
    names = cfg.names
    if len(set(names)) != len(names):
        raise ConfigError("machine names must be unique")
    reserved = {"all", "person", "channel", "console", "app"}
    for m in cfg.machines:
        if not m.name or m.name in reserved or not m.name.replace("-", "").replace("_", "").isalnum():
            raise ConfigError(f"bad machine name {m.name!r}")
        if m.checked_by not in names:
            raise ConfigError(f"{m.name}: checked_by {m.checked_by!r} is not a machine")
        if m.checked_by == m.name and len(names) > 1:
            raise ConfigError(f"{m.name} cannot check itself")
        for d in m.depends_on:
            if d not in names or d == m.name:
                raise ConfigError(f"{m.name}: bad dependency {d!r}")
    r = cfg.rules
    if r.max_rounds < 1 or r.message_budget < 1:
        raise ConfigError("[rules] max_rounds and message_budget must be at least 1")
    for k in ("check_within_s", "back_within_s", "approve_within_s", "slot_within_s"):
        if getattr(r, k) < 5:
            raise ConfigError(f"[rules] {k} must be at least 5 seconds")
    for m in cfg.machines:
        if not isinstance(m.patch_minutes, int) or not (0 <= m.patch_minutes <= 1440):
            raise ConfigError(f"{m.name}: patch_minutes must be 0 to 1440")
        if not isinstance(m.restart_with_apply, bool):
            raise ConfigError(f"{m.name}: restart_with_apply must be true or false")
        if not isinstance(m.capacity, int) or isinstance(m.capacity, bool) or not (0 <= m.capacity <= 100):
            raise ConfigError(f"{m.name}: capacity must be 0 to 100")
        if m.back_within_s is not None and (not isinstance(m.back_within_s, int) or isinstance(m.back_within_s, bool)
                                            or not (5 <= m.back_within_s <= 86400)):
            raise ConfigError(f"{m.name}: back_within_s must be 5 to 86400 seconds")
        if m.hostname is not None and (not isinstance(m.hostname, str) or not m.hostname.strip()
                                       or any(c.isspace() for c in m.hostname)):
            raise ConfigError(f"{m.name}: hostname must be a host name (no spaces), or left out")
    snames = [s.name for s in cfg.services]
    if len(set(snames)) != len(snames):
        raise ConfigError("service names must be unique")
    for s in cfg.services:
        if not s.name or not s.name.replace("-", "").replace("_", "").isalnum() or s.name in names:
            raise ConfigError(f"bad service name {s.name!r}")
        if s.home not in names:
            raise ConfigError(f"service {s.name}: home {s.home!r} is not a machine")
        if not isinstance(s.movable, bool):
            raise ConfigError(f"service {s.name}: movable must be true or false")
        if not isinstance(s.size, int) or isinstance(s.size, bool) or s.size < 1:
            raise ConfigError(f"service {s.name}: size must be at least 1")
        if s.data not in ("stateless", "local"):
            raise ConfigError(f"service {s.name}: data must be stateless or local")
        if not isinstance(s.copy_minutes, int) or isinstance(s.copy_minutes, bool) or not (0 <= s.copy_minutes <= 1440):
            raise ConfigError(f"service {s.name}: copy_minutes must be 0 to 1440")
        if not isinstance(s.kind, str) or (s.kind and not s.kind.replace("-", "").replace("_", "").isalnum()):
            raise ConfigError(f"service {s.name}: kind must be a plain name, or left out")
        if (not isinstance(s.depends_on, list) or any(d not in snames or d == s.name for d in s.depends_on)
                or len(set(s.depends_on)) != len(s.depends_on)):
            raise ConfigError(f"service {s.name}: depends_on must name other services, each once")
        if not isinstance(s.colocate, bool):
            raise ConfigError(f"service {s.name}: colocate must be true or false")
        if s.colocate and not s.depends_on:
            raise ConfigError(f"service {s.name}: colocate needs depends_on (the services to run next to)")
    _no_service_cycle(cfg.services)
    for m in cfg.machines:
        home = sum(s.size for s in cfg.services if s.home == m.name and s.movable)
        if home > m.capacity:
            raise ConfigError(f"{m.name}: its movable services need {home} environments, more than its capacity {m.capacity}")
    for k in ("overdue_wait_s", "notes_within_s"):
        if getattr(r, k) < 5:
            raise ConfigError(f"[rules] {k} must be at least 5 seconds")
    if not 1 <= r.notes_grace_s <= 300:
        raise ConfigError("[rules] notes_grace_s must be 1 to 300 seconds")
    for k, lo, hi in (("check_retries", 0, 5), ("check_retry_s", 5, 300)):
        v = getattr(r, k)
        if not isinstance(v, int) or isinstance(v, bool) or not (lo <= v <= hi):
            raise ConfigError(f"[rules] {k} must be {lo} to {hi}")
    if not (1 <= r.job_guard_minutes <= 1440):
        raise ConfigError("[rules] job_guard_minutes must be 1 to 1440")
    if r.service_guidance not in SERVICE_GUIDANCE:
        raise ConfigError("[rules] service_guidance must be " + " or ".join(f'"{g}"' for g in SERVICE_GUIDANCE))
    if r.service_guidance == "options" and not cfg.services:
        # Without services the agents' view and prompt stay guided while the channel would check the placement
        # shapes: one mode for the whole run, or none.
        raise ConfigError('[rules] service_guidance "options" needs [[service]] entries')
    if len(set(r.last_slots)) != len(r.last_slots) or any(x not in names for x in r.last_slots):
        raise ConfigError("[rules] last_slots must name distinct machines")
    if len(set(r.pin_starts)) != len(r.pin_starts) or any(x not in names for x in r.pin_starts):
        raise ConfigError("[rules] pin_starts must name distinct machines")
    seen = set()
    for j in cfg.jobs:
        if not j.name or j.name in seen:
            raise ConfigError(f"job names must be unique and not empty: {j.name!r}")
        seen.add(j.name)
        if j.runs_on not in names or any(n not in names for n in j.needs):
            raise ConfigError(f"job {j.name}: runs_on and needs must name machines")
        if not isinstance(j.at_utc, str) or len(j.at_utc) != 5 or j.at_utc[2] != ":" or not (
                j.at_utc[:2].isdigit() and j.at_utc[3:].isdigit() and int(j.at_utc[:2]) < 24 and int(j.at_utc[3:]) < 60):
            raise ConfigError(f"job {j.name}: at_utc must be HH:MM")
        if not isinstance(j.minutes, int) or not (1 <= j.minutes <= 1440):
            raise ConfigError(f"job {j.name}: minutes must be 1 to 1440")
    if cfg.console.reasoning not in REASONING_MODES:
        raise ConfigError("[console] reasoning must be one of " + ", ".join(REASONING_MODES))
    if cfg.model.concurrency < 1:
        raise ConfigError("[model] concurrency must be at least 1")
    mc = cfg.model
    if mc.provider not in ("openai", "anthropic"):
        raise ConfigError('[model] provider must be "openai" or "anthropic"')
    if mc.provider == "anthropic":
        from .claude import EFFORTS, PRICES

        if not mc.name:
            raise ConfigError('[model] name is required with provider = "anthropic", e.g. "claude-opus-5-5"')
        if mc.effort not in EFFORTS:
            raise ConfigError("[model] effort must be one of " + ", ".join(EFFORTS))
        if not isinstance(mc.max_tokens, int) or not (4096 <= mc.max_tokens <= 64000):
            raise ConfigError("[model] max_tokens must be 4096 to 64000 with Claude: its thinking counts toward it")
        # Any agent token can ask for model calls, so Claude always runs under a cap.
        if not isinstance(mc.budget_usd, (int, float)) or isinstance(mc.budget_usd, bool) or not (0 < mc.budget_usd <= 1000):
            raise ConfigError("[model] budget_usd (USD per run, more than 0, at most 1000) is required with Claude")
        if mc.name not in PRICES:
            raise ConfigError(f"[model] name: relay knows the prices of {', '.join(sorted(PRICES))}")


def _no_service_cycle(services: List[Service]) -> None:
    """Services may not depend on each other in a circle."""
    deps = {s.name: list(s.depends_on) for s in services}
    done: set = set()

    def visit(n: str, path: List[str]) -> None:
        if n in path:
            raise ConfigError(f"services depend on each other in a circle: {' -> '.join(path + [n])}")
        if n in done:
            return
        for d in deps.get(n, []):
            visit(d, path + [n])
        done.add(n)

    for n in deps:
        visit(n, [])


def loads(text: str) -> Config:
    return from_dict(_loads(text))


def load(path: str) -> Config:
    with open(os.path.expanduser(path), "r", encoding="utf-8") as f:
        return loads(f.read())


def expand(path: str) -> str:
    return os.path.expanduser(path)


def example() -> Optional[str]:
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    p = os.path.join(here, "relay.example.toml")
    return p if os.path.exists(p) else None
