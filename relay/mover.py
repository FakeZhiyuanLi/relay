"""A machine's own hands for its movable services: copy, start, stop, on this machine only.

It runs as a thread in the machine's agent. The router (relay/router.py) says when; the agent's model never runs these
steps by itself, except start_service, which prepares a copy and starts it so another machine can check it. That trial
copy gets no users: its data is written over by the last copy of the switch.

A service is a container (runtime "podman" or "docker") with one data folder, or a plain process (runtime "process",
for tests). The data comes from the machine that runs the service now, with rsync over ssh; an image this machine does
not have comes from there too. Names, paths and commands come from the config, never from an agent's message.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from .config import Config, Service, expand
from .router import COMMAND_WAIT_S, probe

SSH = ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
PREFIX = "relay-svc-"
CATATONIT = ("/usr/libexec/podman/catatonit", "/usr/libexec/catatonit/catatonit", "/usr/bin/catatonit")  # podman's --init


class MoveError(RuntimeError):
    pass


def _run(argv: List[str], timeout: float, what: str) -> str:
    try:
        p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise MoveError(f"{what} took longer than {int(timeout)} s") from None
    except OSError as e:
        raise MoveError(f"{what}: {e.strerror}") from None
    if p.returncode != 0:
        raise MoveError(f"{what} failed ({p.returncode}): {(p.stderr or p.stdout).strip().splitlines()[-1][:200] if (p.stderr or p.stdout).strip() else ''}")
    return p.stdout


class Containers:
    """podman or docker, as this account."""

    def __init__(self, tool: str) -> None:
        self.tool = tool

    def running(self) -> List[str]:
        out = _run([self.tool, "ps", "--filter", f"name=^{PREFIX}", "--format", "{{.Names}}"], 20, f"{self.tool} ps")
        return sorted(x[len(PREFIX):] for x in out.split() if x.startswith(PREFIX))

    def stop(self, sc: Service, grace: int = 5) -> None:
        name = PREFIX + sc.name
        subprocess.run([self.tool, "stop", "-t", str(grace), name], stdin=subprocess.DEVNULL, capture_output=True, timeout=grace + 20)
        subprocess.run([self.tool, "rm", "-f", name], stdin=subprocess.DEVNULL, capture_output=True, timeout=30)
        if sc.name in self.running():
            raise MoveError(f"{name} is still running")

    def start(self, sc: Service, address: str, port: int, data: str) -> None:
        uid = f"{os.getuid()}:{os.getgid()}"
        argv = [self.tool, "run", "-d", "--name", PREFIX + sc.name, "--restart", "no", "--pull", "never",
                "--security-opt", "no-new-privileges", "--user", uid, "-p", f"{address}:{port}:{sc.container_port or sc.port}"]
        if self.tool == "podman":
            argv += ["--userns", "keep-id"]
        if self.tool == "docker" or any(os.path.exists(p) for p in CATATONIT):
            # A program that does not handle SIGTERM ignores it as a container's first process, and every stop would
            # last until the kill while users wait. A small init in front of it passes the signal on.
            argv += ["--init"]
        if sc.memory_mb:
            argv += ["--memory", f"{sc.memory_mb}m"]
        argv += ["-e", f"PORT={sc.container_port or sc.port}"]  # as a plain process gets it
        if sc.data_dir:
            argv += ["-e", f"DATA_DIR={sc.data_dir}", "-v", f"{data}:{sc.data_dir}" + (":Z" if self.tool == "podman" else "")]
        if sc.program:  # the service's own files, read-only, beside its data
            argv += ["-v", f"{program_dir(data)}:/app:ro" + (",Z" if self.tool == "podman" else "")]
        # podman leaves a small process (conmon) that keeps the container. Started from the agent's systemd unit it would
        # belong to that unit, and systemd would stop the service together with the agent: give it a scope of its own.
        own = ["systemd-run", "--user", "--scope", "--quiet", "--collect", f"--description=relay service {sc.name}"]
        _run((own if self.tool == "podman" and shutil.which("systemd-run") else []) + argv + [sc.image] + list(sc.command),
             60, f"{self.tool} run {sc.name}")

    def has_image(self, image: str) -> bool:
        return subprocess.run([self.tool, "image", "inspect", image], stdin=subprocess.DEVNULL, capture_output=True, timeout=30).returncode == 0

    def fetch_image(self, image: str, ssh: str, their_tool: str) -> None:
        if self.has_image(image):
            return
        src = subprocess.Popen(SSH + [ssh, f"{their_tool} save {shlex.quote(image)}"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            p = subprocess.run([self.tool, "load"], stdin=src.stdout, capture_output=True, text=True, timeout=1500)
        except subprocess.TimeoutExpired:
            raise MoveError(f"copying the image {image} took too long") from None
        finally:
            src.stdout.close()  # type: ignore[union-attr]
            rc = src.wait()
        if rc != 0 or p.returncode != 0 or not self.has_image(image):
            raise MoveError(f"could not copy the image {image} from {ssh}")


class Processes:
    """A plain process with PORT, ADDRESS and DATA_DIR in its environment (tests on one machine)."""

    def __init__(self, base: str) -> None:
        self.base = base

    def _pidfile(self, name: str) -> str:
        return os.path.join(self.base, name + ".pid")

    def _pid(self, name: str) -> Optional[int]:
        try:
            with open(self._pidfile(name)) as f:
                pid = int(f.read())
            done, _ = os.waitpid(pid, os.WNOHANG)
            if done == pid:
                return None
        except ChildProcessError:
            pass
        except (OSError, ValueError):
            return None
        try:
            os.kill(pid, 0)
            return pid
        except OSError:
            return None

    def running(self) -> List[str]:
        if not os.path.isdir(self.base):
            return []
        return sorted(f[:-4] for f in os.listdir(self.base) if f.endswith(".pid") and self._pid(f[:-4]))

    def stop(self, sc: Service, grace: int = 5) -> None:
        pid = self._pid(sc.name)
        if pid is None:
            return
        os.kill(pid, signal.SIGTERM)
        end = time.monotonic() + grace
        while self._pid(sc.name) and time.monotonic() < end:
            time.sleep(0.02)
        if self._pid(sc.name):
            os.kill(pid, signal.SIGKILL)
            end = time.monotonic() + 5  # a busy machine takes its time
            while self._pid(sc.name) and time.monotonic() < end:
                time.sleep(0.02)
        if self._pid(sc.name):
            raise MoveError(f"{sc.name} is still running")

    def start(self, sc: Service, address: str, port: int, data: str) -> None:
        os.makedirs(self.base, exist_ok=True)
        with open(os.path.join(self.base, sc.name + ".log"), "ab") as log:
            p = subprocess.Popen(list(sc.command), stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                                 env={**os.environ, "PORT": str(port), "ADDRESS": address, "DATA_DIR": data})
        with open(self._pidfile(sc.name), "w") as f:
            f.write(str(p.pid))

    def has_image(self, image: str) -> bool:
        return True

    def fetch_image(self, image: str, ssh: str, their_tool: str) -> None:
        return


def program_dir(data: str) -> str:
    return os.path.join(os.path.dirname(data), "program")


def runtime_for(tool: str, base: str) -> Any:
    return Processes(base) if tool == "process" else Containers(tool)


class Mover:
    def __init__(self, machine: str, cfg: Config, token: str, router_url: Optional[str] = None,
                 say: Callable[[str], None] = lambda s: None) -> None:
        self.machine, self.cfg, self.token, self.say = machine, cfg, token, say
        self.me = cfg.machine(machine)
        self.url = (router_url or f"http://{cfg.router.listen}").rstrip("/")
        self.base = expand(self.me.services_dir)
        self.services = {s.name: s for s in cfg.services if s.listen}
        self.rt = runtime_for(self.me.runtime, self.base) if self.me.runtime else None
        self.lock = threading.RLock()  # the agent's start_service and the router's commands, one at a time
        self.stop = threading.Event()
        self.last_error = ""

    # ---------------------------------------------------------------- the router

    def _http(self, path: str, body: Any = None, timeout: float = 15.0) -> Any:
        req = urllib.request.Request(self.url + path, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())

    def where(self) -> Dict[str, Any]:
        """The router's view of every service (raises OSError when it does not answer)."""
        return self._http("/services")["services"]

    # ---------------------------------------------------------------- steps on this machine

    def data(self, name: str) -> str:
        return os.path.join(self.base, name, "data")

    def _source(self, machine: str, path: str) -> str:
        src = self.cfg.machine(machine)
        return path + "/" if src.ssh == "local" else f"{src.ssh or machine}:{path}/"

    def _copy(self, sc: Service, source: str, timeout: float, last: bool = False) -> Dict[str, Any]:
        """This machine's data becomes exactly the source's. While the source still serves this is a first pass. The
        last pass runs with the source stopped and compares the contents (--checksum): by itself rsync skips a file
        whose size and time in seconds match, and so would miss what was written in the second of the first pass."""
        base = self.cfg.machine(source).services_dir
        theirs = (expand(base) if self.cfg.machine(source).ssh == "local" else base.replace("~/", "", 1)) + "/" + sc.name
        t0, total = time.monotonic(), 0
        for sub in (["program"] if sc.program else []) + (["data"] if sc.data_dir or self.me.runtime == "process" else []):
            mine = os.path.join(self.base, sc.name, sub)
            os.makedirs(mine, mode=0o700, exist_ok=True)
            for attempt in range(1 if last else 3):
                try:
                    out = _run(["rsync", "-a", "--delete", "--stats", *(["--checksum"] if last else []), "-e", " ".join(SSH[:1] + SSH[2:]), self._source(source, theirs + "/" + sub), mine + "/"],
                               timeout, f"copying {sc.name}'s {sub} from {source}")
                    break
                except MoveError:  # the service writes meanwhile: a file changed or went away under rsync
                    if last or attempt == 2:
                        raise
                    time.sleep(0.3)
            m = re.search(r"Total (?:transferred file size|file size): ([\d,.]+)", out)
            total += int(re.sub(r"[^\d]", "", m.group(1))) if m else 0
        return {"copy_s": round(time.monotonic() - t0, 3), "bytes": total}

    def _launch(self, sc: Service) -> None:
        """Start this machine's copy, whose earlier one was stopped. Nothing may answer on its port before that: another
        program there would pass for the copy, and users' writes would go to it and be lost."""
        addr, end = self.cfg.service_addr(sc.name, self.machine), time.monotonic() + 3
        while True:
            try:
                socket.create_connection(addr, timeout=1).close()
            except OSError:
                break
            if time.monotonic() >= end:  # a moment for the stopped copy's port to be let go
                raise MoveError(f"something else answers on {sc.name}'s port ({addr[1]}) on {self.machine}")
            time.sleep(0.1)
        self.rt.start(sc, *addr, self.data(sc.name))

    def _healthy(self, sc: Service, seconds: float) -> None:
        end, said = time.monotonic() + seconds, None
        while time.monotonic() < end:
            ok, said = probe(self.cfg.service_addr(sc.name, self.machine), sc.health, 2.0)
            if ok:
                # The port was free before the start (_launch). A copy that lost it since then has ended.
                if sc.name in self.rt.running():
                    return
                raise MoveError(f"something else answers on {sc.name}'s port on {self.machine}: the copy itself ended")
            time.sleep(0.05)
        raise MoveError(f"{sc.name} started on {self.machine} but is not healthy ({said})")

    def do(self, op: str, service: str, source: Optional[str] = None) -> Dict[str, Any]:
        """One step. Never raises: the answer says what went wrong."""
        sc = self.services.get(service)
        if sc is None or self.rt is None:
            return {"ok": False, "error": f"{self.machine} cannot run {service}"}
        if source is not None and (source not in self.cfg.names or source == self.machine):
            return {"ok": False, "error": f"no copy to take from {source}"}
        r = self.cfg.router
        try:
            with self.lock:
                if op == "stop":
                    self.rt.stop(sc, r.stop_s)
                    return {"ok": True}
                if op == "start":
                    if service not in self.rt.running():
                        os.makedirs(self.data(service), mode=0o700, exist_ok=True)
                        self.rt.stop(sc, r.stop_s)  # a stopped container of that name
                        self._launch(sc)
                    self._healthy(sc, r.step_s * 0.8)
                    return {"ok": True}
                if op in ("prepare", "take", "trial") and source:
                    if op != "take":
                        self.rt.fetch_image(sc.image, self.cfg.machine(source).ssh or source, self.cfg.machine(source).runtime)
                    self.rt.stop(sc, 1)  # a trial copy: nothing of it is kept
                    out = self._copy(sc, source, r.step_s * 0.6 if op == "take" else r.prepare_s, last=op == "take")
                    if op != "prepare":
                        self._launch(sc)
                        self._healthy(sc, r.step_s * 0.8)
                    return {"ok": True, **out}
                return {"ok": False, "error": f"unknown step {op}"}
        except MoveError as e:
            return {"ok": False, "error": str(e)[:300]}
        except Exception as e:
            return {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]}

    # ---------------------------------------------------------------- for the agent

    def start_copy(self, service: str) -> Dict[str, Any]:
        """The agent's start_service: a copy of the service runs here and another machine can check it."""
        sc = self.services.get(service)
        if sc is None:
            return {"ok": False, "error": f"no service {service}"}
        try:
            live = self.where()[service]["live"]
        except (OSError, KeyError, ValueError) as e:
            return {"ok": False, "error": f"the router does not answer: {type(e).__name__}"}
        if live == self.machine:
            return {"ok": True, "service": service, "running": True, "live": True}
        out = self.do("trial", service, live)
        return {**out, "service": service, **({"running": True, "copied_from": live} if out["ok"] else {})}

    def check(self, target: str, service: str) -> Dict[str, Any]:
        """Is the service healthy on `target`, seen from here?"""
        sc = self.services.get(service)
        if sc is None or target not in self.cfg.names:
            return {"pass": False, "evidence": {service: "no such service"}}
        ok, said = False, None
        for i in range(5):
            ok, said = probe(self.cfg.service_addr(service, target), sc.health, 5.0)
            if ok or self.stop.wait(1.0):
                break
        ev: Dict[str, Any] = {service: "ok" if ok else f"failed: {said if isinstance(said, str) else 'not healthy'}", "host": target}
        if isinstance(said, dict):
            ev.update({str(k)[:40]: v for k, v in list(said.items())[:6] if isinstance(v, (int, float, str, bool)) and k not in ev})
        return {"pass": ok, "evidence": ev}

    def serving(self) -> Dict[str, Any]:
        """What the agent must know before its machine goes down: services whose users still come here."""
        try:
            w = self.where()
        except (OSError, ValueError, KeyError) as e:
            return {"router_error": f"the router does not answer: {type(e).__name__}"}
        here = sorted(n for n, v in w.items() if v["live"] == self.machine or self.machine in
                      ((v.get("switching") or {}).get("from"), (v.get("switching") or {}).get("to")))
        stuck = {n: v["error"] for n, v in w.items() if n in here and v.get("gave_up")}
        settled = all(v["live"] == v["wanted"] and not v["switching"] for v in w.values())
        return {"serving": here, "traffic_settled": settled, **({"switch_failed": stuck} if stuck else {})}

    # ---------------------------------------------------------------- the thread

    def start(self) -> None:
        threading.Thread(target=self._loop, daemon=True, name="relay-mover").start()

    def _loop(self) -> None:
        errors = 0
        while not self.stop.is_set():
            try:
                running = self.rt.running() if self.rt else []
                c = self._http(f"/commands?wait={COMMAND_WAIT_S}&running={','.join(running)}", timeout=COMMAND_WAIT_S + 15)["command"]
                errors = 0
                if c is None:
                    continue
                res = self.do(c["op"], c["service"], c.get("source"))
                self.say(f"mover {self.machine}: {c['op']} {c['service']}: {'ok' if res['ok'] else res['error']}")
                self._answer(c["id"], res)
            except (OSError, ValueError, KeyError, MoveError, subprocess.SubprocessError) as e:
                errors += 1
                if errors == 1:
                    self.say(f"mover {self.machine}: {type(e).__name__}: {e}; trying again")
                self.stop.wait(min(5.0, 0.2 * 2 ** min(errors, 5)))

    def _answer(self, cid: int, res: Dict[str, Any]) -> None:
        for i in range(5):
            try:
                self._http("/results", {"id": cid, "result": res})
                return
            except OSError:
                self.stop.wait(0.2 * 2 ** i)
