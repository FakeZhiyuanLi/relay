// The run's config. The Python side parses and validates relay.toml (relay/config.py) and hands over plain data
// (every default filled in), so this file only adds what the rules ask of it.
import { sorted } from './py.js';

export class Config {
  constructor(raw) {
    this.machines = raw.machines;
    this.rules = { ...raw.rules, placement_data: raw.rules.service_guidance === 'options' };
    this.jobs = raw.jobs.map((j) => ({ ...j, machines: [j.runs_on, ...j.needs.filter((n) => n !== j.runs_on)] }));
    this.services = raw.services;
    this.conditions = raw.conditions ?? [];
    this.reasoning = raw.reasoning; // [console] reasoning
    this.names = this.machines.map((m) => m.name);
    this.by_name = new Map(this.machines.map((m) => [m.name, m]));
    this.slotted = this.machines.filter((m) => m.patched).map((m) => m.name); // those that take a slot: all but the helpers
    this.helpers = this.machines.filter((m) => !m.patched).map((m) => m.name);
  }

  machine(name) {
    const m = this.by_name.get(name);
    if (m === undefined) throw new Error(`KeyError: ${name}`);
    return m;
  }

  /** Machines that `name` depends on, or that depend on it. */
  related(name) {
    const out = new Set(this.machine(name).depends_on);
    for (const m of this.machines) if (m.depends_on.includes(name)) out.add(m.name);
    out.delete(name);
    return sorted(out);
  }

  back_within_s(name) {
    const m = this.by_name.get(name);
    return m !== undefined && m.back_within_s !== null ? m.back_within_s : this.rules.back_within_s;
  }

  dependents(name) {
    return sorted(this.machines.filter((m) => m.depends_on.includes(name) && m.name !== name).map((m) => m.name));
  }
}
