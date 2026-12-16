"""The real driver: an agent's actions on its own machine, and its outside checks of another machine.

Listing updates and outside checks need no privileges. Applying updates, rebooting and rolling back go
through relay-priv (`sudo -n relay-priv <subcommand>`), which is installed only with the person's approval
(milestone 6). A machine with `restart_with_apply` (ms1, which hosts the hub and the model) applies with
`apply-restart`: the install ends in a restart, with no separate reboot step for its agent to decide.
relay-priv must answer `apply-restart` (its JSON result, exit 0) before the restart begins, for example by
scheduling the restart a minute ahead, so the agent can log the apply; it then posts `back` after the boot. In dry-run mode the driver lists and checks for real but changes nothing: apply, reboot
and rollback report what they would do and succeed, so a rehearsal can run the whole protocol.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

from .config import Config

PRIV = ["sudo", "-n", "/usr/local/sbin/relay-priv"]


def _run(argv: List[str], timeout: float = 120.0) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(argv, 124, e.stdout or "", f"timed out after {int(timeout)} s")


def detect_manager() -> str:
    if platform.system() == "Darwin":
        return "macos"
    if shutil.which("apt-get"):
        return "apt"
    if shutil.which("dnf"):
        return "dnf"
    return "unknown"


def list_updates_native(manager: str) -> Dict[str, Any]:
    """Pending updates without root. Package names and versions only."""
    pkgs: List[Dict[str, str]] = []
    reboot: Optional[bool] = None
    if manager == "apt":
        out = _run(["apt", "list", "--upgradable"], 120).stdout
        for line in out.splitlines():
            # name/suite new-version arch [upgradable from: old-version]
            if "/" not in line or "upgradable from" not in line:
                continue
            name = line.split("/", 1)[0]
            parts = line.split()
            new = parts[1] if len(parts) > 1 else ""
            old = line.rsplit("upgradable from: ", 1)[-1].rstrip("]")
            pkgs.append({"name": name, "from": old, "to": new})
        reboot = os.path.exists("/var/run/reboot-required")
    elif manager == "dnf":
        p = _run(["dnf", "-q", "check-upgrade"], 300)
        for line in p.stdout.splitlines():
            parts = line.split()
            if len(parts) == 3 and "." in parts[0] and not line.startswith(" "):
                pkgs.append({"name": parts[0], "from": "", "to": parts[1]})
        if shutil.which("needs-restarting"):
            reboot = _run(["needs-restarting", "-r"], 60).returncode == 1
    elif manager == "macos":
        p = _run(["softwareupdate", "-l"], 300)
        for line in (p.stdout + p.stderr).splitlines():
            line = line.strip()
            if line.startswith("* Label:"):
                pkgs.append({"name": line[len("* Label:"):].strip(), "from": "", "to": ""})
            if "Action: restart" in line:
                reboot = True
        if shutil.which("brew"):
            b = _run(["brew", "outdated", "--json=v2"], 120)
            try:
                for f in json.loads(b.stdout).get("formulae", []):
                    pkgs.append({"name": "brew:" + f["name"], "from": ",".join(f.get("installed_versions", [])),
                                 "to": f.get("current_version", "")})
            except ValueError:
                pass
    return {"count": len(pkgs), "packages": pkgs[:20], "reboot_required": bool(reboot), "manager": manager}


class RealDriver:
    def __init__(self, machine: str, cfg: Config, dry_run: bool = True, priv: Optional[List[str]] = None) -> None:
        self.machine = machine
        self.cfg = cfg
        self.dry_run = dry_run
        self.priv = list(priv or PRIV)
        self.manager = detect_manager()
        self._cache: Dict[str, Any] = {}
        self._dry_state = {"applied": False, "rebooted": False, "rolled_back": False}

    # ---- own machine

    def list_updates(self) -> Dict[str, Any]:
        out = list_updates_native(self.manager)
        self._cache["last_list"] = out
        return out

    def _priv(self, sub: str, timeout: float) -> Dict[str, Any]:
        p = _run(self.priv + [sub], timeout)
        try:
            out = json.loads(p.stdout) if p.stdout.strip() else {}
        except ValueError:
            out = {"output": p.stdout[-500:]}
        out.setdefault("ok", p.returncode == 0)
        if p.returncode != 0:
            out["error"] = (p.stderr or "")[-500:] or f"relay-priv {sub} exited {p.returncode}"
        return out

    def apply_updates(self) -> Dict[str, Any]:
        restart = self.cfg.machine(self.machine).restart_with_apply
        if self.dry_run:
            self._dry_state["applied"] = True
            n = self._cache.get("last_list", {}).get("count")
            return {"ok": True, "dry_run": True, "would_apply": n, "reboot_required": False,
                    **({"would_restart": True} if restart else {})}
        return self._priv("apply-restart" if restart else "apply", 3600)

    def reboot(self) -> Dict[str, Any]:
        if self.dry_run:
            self._dry_state["rebooted"] = True
            return {"ok": True, "dry_run": True, "would_reboot": True}
        return self._priv("reboot", 60)

    def rollback(self) -> Dict[str, Any]:
        if self.dry_run:
            self._dry_state["rolled_back"] = True
            self._dry_state["applied"] = False
            return {"ok": True, "dry_run": True, "would_roll_back": True}
        return self._priv("rollback", 3600)

    def status(self) -> Dict[str, Any]:
        """What the agent needs to decide its next step in its own slot."""
        if self.dry_run:
            listed = self._cache.get("last_list", {})
            return {
                "up": True,
                "pending": 0 if self._dry_state["applied"] else listed.get("count", 0),
                "reboot_required": False,
                "changed": self._dry_state["applied"],
                "dry_run": True,
            }
        out = self._priv("status", 120)
        return {k: out.get(k) for k in ("up", "pending", "reboot_required", "changed")} | {"up": True}

    # ---- outside checks of another machine

    def check(self, target: str) -> Dict[str, Any]:
        """Run the target's configured checks from this machine. Evidence is structured, never content."""
        checks = self.cfg.machine(target).checks
        evidence: Dict[str, Any] = {}
        ok = True
        answered = []  # for network checks: did the machine answer at all (any reply, even an error status)?
        for spec in checks:
            name, result, passed = run_check(spec)
            evidence[name] = result
            ok = ok and passed
            if spec.partition(":")[0] in ("tcp", "http", "https"):
                answered.append(_answered(str(result)))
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
    return not result.startswith("failed:") or any(x in result for x in _ANSWERED_ERRORS)


def run_check(spec: str, timeout: float = 10.0) -> tuple:
    """One check: `tcp:HOST:PORT`, `http:URL` or `https:URL` (2xx/3xx passes), `cmd:NAME` (a local command
    named in the machine's config; exit 0 passes). Returns (name, result, passed)."""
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
            p = _run(argv, 300)
            return rest, f"exit {p.returncode}", p.returncode == 0
        except (OSError, subprocess.TimeoutExpired) as e:
            return rest, f"failed: {type(e).__name__}", False
    return spec, "unknown check kind", False
