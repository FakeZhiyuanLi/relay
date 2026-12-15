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


@dataclass
class ModelCfg:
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
    allowed = {"machine", "rules", "model", "labmon", "hub", "console"}
    extra = sorted(set(raw) - allowed)
    if extra:
        raise ConfigError("unknown sections: " + ", ".join(extra))
    machines_raw = raw.get("machine") or []
    if not isinstance(machines_raw, list) or not machines_raw:
        raise ConfigError("the config needs at least one [[machine]]")
    machines = [_take(m, Machine, "machine") for m in machines_raw]
    cfg = Config(
        machines=machines,
        rules=_take(raw.get("rules", {}), Rules, "rules"),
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
    reserved = {"all", "person", "channel", "console"}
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
    if cfg.console.reasoning not in REASONING_MODES:
        raise ConfigError("[console] reasoning must be one of " + ", ".join(REASONING_MODES))
    if cfg.model.concurrency < 1:
        raise ConfigError("[model] concurrency must be at least 1")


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
