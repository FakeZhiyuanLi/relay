"""The real driver: an agent's actions on its own machine, and its outside checks of another machine.

Listing updates and outside checks need no privileges. On Linux, applying updates, rebooting and rolling
back go through relay-priv (`sudo -n /usr/local/sbin/relay-priv <subcommand>`, tools/relay-priv), which the
person installs with tools/install-relay-priv; see docs/RELAY-PRIV.md. On macOS (ms1) the update needs a
volume owner's password and, with FileVault on, the person at the console after the restart, so applying,
rebooting and rolling back for real are the person's step: the driver says so (`person_step`) and the agent
asks for Help. In dry-run mode the driver lists and checks for real but changes nothing: apply, reboot and
rollback report what they would do and succeed, so a rehearsal can run the whole protocol.
"""

from __future__ import annotations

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
from typing import Any, Dict, List, Optional

from .config import Config

PRIV_PATH = "/usr/local/sbin/relay-priv"
PRIV = ["sudo", "-n", PRIV_PATH]
REBOOT_GRACE_S = 120.0  # how long a scheduled reboot may take to stop the agent
PERSON_STEP = ("On macOS the update needs a volume owner's password, and with FileVault on the person must unlock "
               "the machine after its restart: ask the person (help) to install the update at the console, and post "
               "back once the machine is up and you are running again.")


def _run(argv: List[str], timeout: float = 120.0) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        out = e.stdout or ""
        if isinstance(out, bytes):  # TimeoutExpired keeps the partial output undecoded, even with text=True
            out = out.decode("utf-8", "replace")
        return subprocess.CompletedProcess(argv, 124, out, f"timed out after {int(timeout)} s")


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


def list_updates_native(manager: str) -> Dict[str, Any]:
    """Pending updates without root. Package names and versions only."""
    pkgs: List[Dict[str, str]] = []
    reboot: Optional[bool] = None
    if manager == "apt":
        # What `upgrade` would really do (held, phased and kept-back packages excluded), as relay-priv counts it.
        out = _run(["apt-get", "-s", "-o", "Debug::NoLocking=1", "--with-new-pkgs", "upgrade"], 300).stdout
        for line in out.splitlines():
            m = re.match(r"^Inst (\S+) (?:\[([^\]]+)\] )?\((\S+) ", line)
            if m:
                pkgs.append({"name": m.group(1), "from": m.group(2) or "", "to": m.group(3)})
        reboot = os.path.exists("/var/run/reboot-required")
    elif manager == "dnf":
        p = _run(["dnf", "-q", "check-upgrade"], 300)
        for line in p.stdout.splitlines():
            parts = line.split()
            if len(parts) == 3 and "." in parts[0] and not line.startswith(" "):
                pkgs.append({"name": parts[0], "from": "", "to": parts[1]})
        # dnf5 has no needs-restarting binary: `dnf5 needs-restarting` exits 1 when a reboot is needed, but also
        # on errors (without root and without a user cache: 'Cache-only enabled but no cache for repository').
        if shutil.which("dnf5"):
            reboot = _dnf5_reboot(_run(["dnf5", "-C", "-q", "needs-restarting"], 120))
        elif shutil.which("needs-restarting"):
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

    def _privileged(self) -> bool:
        return not self.dry_run and self.manager in ("apt", "dnf")

    @property
    def person_step_apply(self) -> bool:
        """On macOS for real, applying the update is the person's step (the agent's prompt says so)."""
        return not self.dry_run and self.manager == "macos"

    def list_updates(self) -> Dict[str, Any]:
        if self._privileged() and os.path.exists(PRIV_PATH):
            out = self._priv("list", 1800)
            if out.get("ok"):
                out = {"count": out.get("count", 0), "packages": out.get("packages", [])[:20],
                       "reboot_required": bool(out.get("reboot_required")), "manager": out.get("manager"),
                       "held_back": out.get("relay_holds", []), "running_guests": out.get("running_guests", []),
                       "restart_expected": True}
                self._cache["last_list"] = out
                return out
        out = list_updates_native(self.manager)
        self._cache["last_list"] = out
        return out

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

    def apply_updates(self) -> Dict[str, Any]:
        restart = self.cfg.machine(self.machine).restart_with_apply
        if self.dry_run:
            self._dry_state["applied"] = True
            n = self._cache.get("last_list", {}).get("count")
            return {"ok": True, "dry_run": True, "would_apply": n, "reboot_required": False,
                    **({"would_restart": True} if restart else {})}
        if self.manager == "macos":
            return {"ok": False, "person_step": True, "error": PERSON_STEP}
        return self._change("apply")

    def reboot(self) -> Dict[str, Any]:
        if self.dry_run:
            self._dry_state["rebooted"] = True
            return {"ok": True, "dry_run": True, "would_reboot": True}
        if self.manager == "macos":
            return {"ok": False, "person_step": True, "error": PERSON_STEP}
        out = self._priv("reboot", 300)
        if out.get("ok"):
            # The machine goes down within seconds and takes the agent with it: the agent records this result,
            # then waits this long instead of asking its model again (and calling reboot again).
            out["wait_down_s"] = float(out.get("in_s", 5)) + REBOOT_GRACE_S
        return out

    def rollback(self) -> Dict[str, Any]:
        if self.dry_run:
            self._dry_state["rolled_back"] = True
            self._dry_state["applied"] = False
            return {"ok": True, "dry_run": True, "would_roll_back": True}
        if self.manager == "macos":
            return {"ok": False, "person_step": True, "error": "macOS has no rollback of system updates: ask the person (help)."}
        return self._change("rollback")

    def done(self) -> Dict[str, Any]:
        """The machine's outside check passed: close its transaction (relay-priv keeps the staged copies a week)."""
        if not self._privileged():
            return {"ok": True}
        return self._priv("done", 120)

    def status(self) -> Dict[str, Any]:
        """What the agent needs to decide its next step in its own slot: always numbers and booleans, with
        relay-priv's error (if any) and the state of its open change beside them."""
        listed = self._cache.get("last_list", {})
        fallback = {
            "up": True,
            "pending": 0 if self._dry_state["applied"] else int(listed.get("count") or 0),
            "reboot_required": False if self.dry_run else bool(listed.get("reboot_required")),
            "changed": self._dry_state["applied"],
        }
        if self.dry_run or not self._privileged():
            return {**fallback, **({"dry_run": True} if self.dry_run else {})}
        out = self._priv("status", 120)
        if not out.get("ok"):
            return {**fallback, "error": out.get("error", "relay-priv status failed")}
        txn = out.get("txn") or {}
        res = {"up": True, "pending": int(out.get("pending") or 0), "reboot_required": bool(out.get("reboot_required")),
               "changed": bool(out.get("changed")), "change": txn.get("state", "none")}
        for k in ("held", "interrupted", "dpkg_broken", "running"):
            if out.get(k):
                res[k] = out[k]
        if txn.get("outcome") and txn.get("outcome") != "ok":
            res["change_outcome"] = txn["outcome"]
        return res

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
