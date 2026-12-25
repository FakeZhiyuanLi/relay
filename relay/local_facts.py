"""What an agent finds out about its own machine before a debate (relay/debate.py): short sentences, measured here and now, read-only and
without root. Names, counts and times only: no file contents, no arguments of processes, no addresses, nobody's logins."""

from __future__ import annotations

import os
import platform
import shutil
import time
from typing import Any, Dict, List, Optional

from .drivers import _try_run, boot_time, detect_manager, list_updates_native

# Packages worth naming among many: they decide whether a restart is needed or a service stops meanwhile.
TELLING = ("linux-image", "kernel", "docker", "containerd", "systemd", "libc6", "glibc", "openssl", "openssh", "nvidia", "tailscale", "podman", "incus",
           "nginx", "postgresql", "mesa")


def _out(argv: List[str], timeout: float = 20) -> str:
    p = _try_run(argv, timeout)
    return p.stdout.strip() if p.returncode == 0 else ""


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return ""


def measure() -> List[str]:
    manager = detect_manager()
    return [f for f in (_system(), _updates(manager), _size(), *_guests(), _failed(), _timers(), _last_start(), _mac() if manager == "macos" else None) if f]


def _system() -> str:
    name = next((x.split("=", 1)[1].strip('"') for x in _read("/etc/os-release").splitlines() if x.startswith("PRETTY_NAME=")), "")
    if not name:
        name = "macOS " + _out(["sw_vers", "-productVersion"]) if platform.system() == "Darwin" else platform.system()
    up = boot_time()
    return f"System: {name}, running kernel {platform.release()}" + (f", up for {_span(time.time() - up)}." if up else ".")


def _span(s: float) -> str:
    return f"{int(s // 86400)} days" if s >= 2 * 86400 else f"{int(s // 3600)} hours" if s >= 7200 else f"{int(s // 60)} minutes"


def _updates(manager: str) -> str:
    u = list_updates_native(manager)
    if u.get("list_error"):
        return f"Updates: the list could not be read ({u['list_error']})."
    n = int(u.get("count") or 0)
    text = f"Updates waiting: {n}."
    names = [str(p.get("name") or "") for p in u.get("packages") or []]
    if manager == "apt" and n:  # the driver keeps only the first names
        names = [x.split()[1] for x in _out(["apt-get", "-s", "-o", "Debug::NoLocking=1", "--with-new-pkgs", "upgrade"], 120).splitlines() if x.startswith("Inst ")]
    told = [x for x in names if any(x.startswith(t) for t in TELLING)] if n > 6 else names
    if told:
        text += f" {'Among them' if n > 6 else 'They are'}: {', '.join(told[:14])}."
    if manager == "macos":
        return text + (" Installing them restarts the machine." if u.get("reboot_required") else "")
    text += {True: " A restart is already asked for by earlier updates.", False: " No restart is waiting.", None: ""}[u.get("reboot_required")]
    return text


def _size() -> str:
    mem = {k: int(v.split()[0]) for k, _, v in (x.partition(":") for x in _read("/proc/meminfo").splitlines()) if v.split()}
    free = f", {mem['MemAvailable'] / 1048576:.0f} GB of memory free" if "MemAvailable" in mem else ""
    try:
        load = f", load {os.getloadavg()[1]:.1f} over five minutes"
    except OSError:
        load = ""
    return f"Size: {os.cpu_count()} processor threads{free}, {shutil.disk_usage('/').free / 1e9:.0f} GB of disk free{load}."


def _guests() -> List[str]:
    out = []
    for tool in ("docker", "podman"):
        ids = _out([tool, "ps", "-q"]).split()
        if not ids:
            continue
        rows = _out([tool, "inspect", "--format", "{{.Name}} {{.HostConfig.RestartPolicy.Name}}"] + ids[:12]).splitlines()
        parts = []
        for r in rows:
            name, _, policy = r.strip().lstrip("/").partition(" ")
            parts.append(f"{name} ({'starts again after a restart' if policy in ('always', 'unless-stopped') else 'stays stopped after a restart until somebody starts it'})")
        out.append(f"{tool.capitalize()} containers running: {', '.join(parts)}.")
    rows = [r.split(",") for r in _out(["incus", "list", "-c", "n,s,config:boot.autostart", "--format", "csv"]).splitlines()]
    running = [r for r in rows if len(r) > 1 and r[1].upper() == "RUNNING"]
    if running:
        auto = [r[0] for r in running if len(r) > 2 and r[2] == "true"]
        out.append(f"Incus environments running: {', '.join(r[0] for r in running)}. " + ("All start by themselves after a restart." if len(auto) == len(running) else
                                                                                            f"Only {', '.join(auto) or 'none'} is set to start by itself after a restart; the others come back only if they ran before."))
    return out


def _failed() -> str:
    if not shutil.which("systemctl"):
        return ""
    names = [x.split()[0] for x in _out(["systemctl", "--failed", "--no-legend", "--plain"]).splitlines() if x.split()]
    return f"Services that failed: {', '.join(names)}." if names else "No system service has failed."


def _timers() -> str:
    """The jobs of the next twelve hours that somebody set up here (the system's own housekeeping left out)."""
    dull = ("sysstat", "dpkg", "logrotate", "man-db", "motd", "apt-daily", "update-notifier", "systemd-", "fstrim", "e2scrub", "anacron", "fwupd", "snap.", "launchpad",
            "ubuntu-", "plocate", "dnf-", "unbound", "raid-check", "grub-", "certbot", "fedora", "flatpak")
    out = []
    for scope in ([], ["--user"]):
        for line in _out(["systemctl"] + scope + ["list-timers", "--output=json"]).splitlines()[:1]:
            import json

            try:
                rows = json.loads(line)
            except ValueError:
                continue
            for r in rows:
                unit, at = str(r.get("unit") or ""), r.get("next")
                if not unit or unit.startswith(dull) or not isinstance(at, (int, float)) or not at:
                    continue
                t = at / 1e6
                if 1800 < t - time.time() < 12 * 3600:  # sooner ones run all the time
                    out.append((t, unit[:-6] if unit.endswith(".timer") else unit))
    return "Jobs in the next twelve hours: " + ", ".join(f"{n} in {_span(t - time.time())} ({time.strftime('%H:%M', time.gmtime(t))} UTC)" for t, n in sorted(out)[:8]) + "." if out else ""


def _last_start() -> str:
    text = _out(["systemd-analyze", "time"])
    first = text.splitlines()[0] if text else ""
    return f"The last start took {first.rsplit('=', 1)[1].strip()} until the system was up." if "=" in first else ""


def _mac() -> Optional[str]:
    on = "On" in _out(["fdesetup", "status"])
    return ("The disk is encrypted with FileVault: after a restart nothing of this machine runs, and nobody reaches it, until somebody types the password at it."
            if on else None)


def report() -> Dict[str, Any]:
    return {"facts": measure(), "measured_at": time.time()}
