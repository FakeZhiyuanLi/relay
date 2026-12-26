"""The router: users reach a movable service here, whichever machine runs it.

It runs on one machine that is not patched while services move (ms1). For each `[[service]]` with a `listen` address
it forwards HTTP requests to the live copy. The channel decides where a service runs (a checked move changes its
host); the router carries that out, one step at a time, and only then does traffic change place:

  1. prepare  the target's mover copies the image and the data while the old copy still serves
  2. hold     new requests wait here (they are not refused) and the ones under way finish
  3. stop     the old copy's mover stops it: from now on nothing writes
  4. take     the target's mover copies the last changes, starts the service and sees it healthy
  5. switch   the router sees the new copy healthy itself, stores the new place on disk, lets the requests go

A step that fails or takes too long puts the old copy back in service (stop the new one, start the old one) and the
requests go there: only one copy ever gets traffic, and its data is never older than what a user was told was stored.
Movers (relay/mover.py) run on the machines inside their agents, each for its own machine only; the router never
logs in anywhere. They ask for work here with their agent's token.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .config import Config, expand
from .hub import _raise_nofile
from .practice import write_private

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade"}
MOVER_GONE_S = 40.0  # a mover asks for work at least this often (its question waits up to COMMAND_WAIT_S)
COMMAND_WAIT_S = 20.0
UNHEALTHY_TRIES = 3  # failed health probes in a row before the live copy is started again
RETRY_SWITCH_S = 20.0  # a switch that failed is tried again after this long, at most MAX_SWITCH_TRIES times
MAX_SWITCH_TRIES = 3
PREPARE_TIMES = 4  # copies made while the old copy serves, until one takes no longer than PREPARE_AGAIN_S
PREPARE_AGAIN_S = 5.0
START_AGAIN_S = 15.0


def split_addr(addr: str) -> Tuple[str, int]:
    host, _, port = addr.rpartition(":")
    return host, int(port)


class Live:
    """One service as the router sees it."""

    def __init__(self, live: str, epoch: int = 0) -> None:
        self.live = live  # the only machine that gets this service's requests
        self.epoch = epoch  # counts the switches
        self.holding = False
        self.inflight = 0
        self.held = 0
        self.switching: Optional[Dict[str, Any]] = None  # {"from", "to", "step", "since"}
        self.error = ""  # why the last switch failed ("" after a good one)
        self.tries = 0
        self.tried_for = ""
        self.next_try = 0.0
        self.healthy: Optional[bool] = None
        self.bad = 0
        self.next_start = 0.0
        self.history: List[Dict[str, Any]] = []  # switches, with what each step took
        self.recent: List[float] = []  # request times of the last ten minutes
        self.since = time.time()  # when this router began to count them


    def per_minute(self, now: float) -> float:
        """Requests a minute, now: over the last two minutes, or since the router started if that is less."""
        window = min(120.0, now - self.since)
        return round(sum(1 for t in self.recent if t > now - window) * 60 / window, 1) if window >= 5 else 0.0


class Router:
    def __init__(self, cfg: Config, who: Callable[[Optional[str]], Optional[str]], hub_state: Callable[[], Dict[str, Any]],
                 say: Callable[[str], None] = lambda s: None) -> None:
        self.cfg, self.who, self.hub_state, self.say = cfg, who, hub_state, say
        self.services = {s.name: s for s in cfg.services if s.listen}
        self.path = expand(cfg.router.state)
        self.cond = threading.Condition()
        self.live = {n: Live(s.home) for n, s in self.services.items()}
        self._load()
        self.commands: Dict[str, List[Dict[str, Any]]] = {m: [] for m in cfg.names}
        self.results: Dict[int, Dict[str, Any]] = {}
        self.next_id = 1
        self.seen: Dict[str, float] = {}
        self.running: Dict[str, List[str]] = {}
        self.hub: Dict[str, Any] = {}
        self.stop = threading.Event()
        self.servers: List[ThreadingHTTPServer] = []

    # ---------------------------------------------------------------- where each service is, on disk

    def _load(self) -> None:
        try:
            with open(self.path, encoding="utf-8") as f:
                raw = json.load(f)
        except FileNotFoundError:
            return
        for n, v in raw.items():
            if n in self.live and v.get("live") in self.cfg.names:
                self.live[n] = Live(v["live"], int(v.get("epoch") or 0))

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path), mode=0o700, exist_ok=True)
        write_private(self.path, json.dumps({n: {"live": v.live, "epoch": v.epoch} for n, v in self.live.items()}, indent=2))
        with open(self.path, "rb") as f:
            os.fsync(f.fileno())

    # ---------------------------------------------------------------- the movers' work

    def command(self, machine: str, service: str, op: str, timeout: float, **extra: Any) -> Dict[str, Any]:
        """Ask a machine's mover for one step and wait for its answer. Each mover works through its list in order, so
        a later command never overtakes an earlier one."""
        with self.cond:
            cid = self.next_id
            self.next_id += 1
            self.commands[machine].append({"id": cid, "service": service, "op": op, "fetched": False, **extra})
            self.cond.notify_all()
            end = time.monotonic() + timeout
            while cid not in self.results and not self.stop.is_set():
                left = end - time.monotonic()
                if left <= 0:
                    # Not begun: take it back. Begun: its late answer is dropped, and what follows waits for it.
                    self.commands[machine] = [c for c in self.commands[machine] if c["id"] != cid or c["fetched"]]
                    return {"ok": False, "error": f"{machine} did not finish {op} in {int(timeout)} s"}
                self.cond.wait(left)
            return self.results.pop(cid, {"ok": False, "error": "the router stopped"})

    def next_command(self, machine: str, wait: float, running: List[str]) -> Optional[Dict[str, Any]]:
        with self.cond:
            self.seen[machine] = time.monotonic()
            self.running[machine] = running
            end = time.monotonic() + wait
            while not self.stop.is_set():
                self.seen[machine] = time.monotonic()
                if self.commands[machine]:
                    self.commands[machine][0]["fetched"] = True
                    return {k: v for k, v in self.commands[machine][0].items() if k != "fetched"}
                left = end - time.monotonic()
                if left <= 0:
                    return None
                self.cond.wait(left)
            return None

    def result(self, machine: str, cid: int, res: Dict[str, Any]) -> None:
        with self.cond:
            self.seen[machine] = time.monotonic()
            mine = [c for c in self.commands[machine] if c["id"] == cid]
            if mine:
                self.commands[machine].remove(mine[0])
                self.results[cid] = res
                self.cond.notify_all()

    def connected(self, machine: str) -> bool:
        return time.monotonic() - self.seen.get(machine, -1e9) < MOVER_GONE_S

    # ---------------------------------------------------------------- probes

    def upstream(self, service: str, machine: str) -> Tuple[str, int]:
        return self.cfg.service_addr(service, machine)

    def probe(self, service: str, machine: str, timeout: float = 2.0) -> bool:
        return probe(self.upstream(service, machine), self.services[service].health, timeout)[0]

    def _healthy_within(self, service: str, machine: str, seconds: float) -> bool:
        end = time.monotonic() + seconds
        while True:
            if self.probe(service, machine):
                return True
            if time.monotonic() >= end or self.stop.wait(0.1):
                return False

    # ---------------------------------------------------------------- a switch

    def switch(self, service: str, to: str) -> bool:
        """Carry out one checked move. True when traffic goes to `to`; False when it still goes to the old copy."""
        s, sc, r = self.live[service], self.services[service], self.cfg.router
        frm = s.live
        t0 = time.monotonic()
        took: Dict[str, Any] = {"from": frm, "to": to, "at": time.time()}

        def step(name: str) -> None:
            with self.cond:
                s.switching = {"from": frm, "to": to, "step": name, "since": time.time()}
            took[name + "_at_s"] = round(time.monotonic() - t0, 3)

        def give_up(why: str) -> bool:
            with self.cond:
                s.holding, s.switching, s.error = False, None, why[:300]
                took.update(ok=False, error=s.error, seconds=round(time.monotonic() - t0, 3))
                s.history.append(took)
                self.cond.notify_all()
            self.say(f"{service}: switch {frm} -> {to} failed: {why}; traffic stays on {frm}")
            return False

        step("prepare")
        took["prepare"] = []
        for _ in range(PREPARE_TIMES):
            res = self.command(to, service, "prepare", r.prepare_s, source=frm)
            if not res.get("ok"):
                return give_up(f"prepare: {res.get('error')}")
            took["prepare"].append({k: res[k] for k in ("copy_s", "bytes") if k in res})
            if res.get("copy_s", 0) <= PREPARE_AGAIN_S:
                break  # what changed during a long copy would be copied while users wait: copy again first

        step("quiet")
        with self.cond:
            end = time.monotonic() + r.quiet_s
            while s.inflight and time.monotonic() < end:  # one slow transfer would make everybody wait for its end
                self.cond.wait(max(0.01, end - time.monotonic()))

        step("hold")
        with self.cond:
            s.holding = True
            end = time.monotonic() + r.drain_s
            while s.inflight and time.monotonic() < end:
                self.cond.wait(max(0.01, end - time.monotonic()))
            busy = s.inflight
        if busy:
            return give_up(f"{busy} requests were still under way after {r.drain_s} s")

        step("stop")
        res = self.command(frm, service, "stop", r.step_s)
        if res.get("ok"):
            step("take")
            res = self.command(to, service, "take", r.step_s, source=frm)
            if res.get("ok"):
                step("check")
                if self._healthy_within(service, to, r.step_s / 2):
                    with self.cond:
                        s.live, s.epoch = to, s.epoch + 1
                        self._save()  # the point of no return, on disk before the first request goes there
                        s.holding, s.switching, s.error, s.healthy, s.bad = False, None, "", True, 0
                        took.update(ok=True, held_s=round(time.monotonic() - t0 - took["hold_at_s"], 3), requests_held=s.held,
                                    take={k: res[k] for k in ("copy_s", "bytes") if k in res}, seconds=round(time.monotonic() - t0, 3))
                        s.history.append(took)
                        self.cond.notify_all()
                    self.say(f"{service}: {frm} -> {to}, requests held {took['held_s']} s")
                    return True
                res = {"error": f"the router cannot reach the new copy on {to}"}
        # Nothing was stored anywhere but in the old copy's data (the new one got no request): put it back.
        why = str(res.get("error") or "failed")
        step("undo")
        # Side by side: users wait for the old copy, and the new one may be on a machine that no longer answers.
        threading.Thread(target=self.command, args=(to, service, "stop", r.step_s), daemon=True).start()
        back = self.command(frm, service, "start", r.step_s)
        if not back.get("ok") or not self._healthy_within(service, frm, r.step_s / 2):
            why += f"; and the old copy on {frm} did not start again: {back.get('error') or 'not healthy'}"
        return give_up(why)

    # ---------------------------------------------------------------- the loop: follow the channel, watch the copies

    def tick(self) -> None:
        """Once a second: read the channel, start switches it asks for, restart a dead live copy, drop spare copies."""
        try:
            self.hub = self.hub_state()
        except Exception:
            pass  # the hub is away: every service stays where it is
        svcs, phases = self.hub.get("services") or {}, self.hub.get("phases") or {}
        now = time.monotonic()
        for name, s in self.live.items():
            if s.switching:
                continue
            want = (svcs.get(name) or {}).get("host") or s.live
            if want != s.tried_for:
                s.tried_for, s.tries, s.next_try = want, 0, 0.0
            if want != s.live and s.tries < MAX_SWITCH_TRIES and now >= s.next_try and self.connected(want) and self.connected(s.live):
                s.tries += 1
                s.next_try = now + RETRY_SWITCH_S
                with self.cond:
                    s.switching = {"from": s.live, "to": want, "step": "start", "since": time.time()}
                threading.Thread(target=self._switch, args=(name, want), daemon=True).start()
                continue
            s.healthy = self.probe(name, s.live)
            s.bad = 0 if s.healthy else s.bad + 1
            # A machine in its slot restarts: its mover starts what is live there once it is back.
            if (s.bad >= UNHEALTHY_TRIES or s.epoch == 0 and s.bad) and now >= s.next_start and self.connected(s.live) \
                    and phases.get(s.live) != "down":
                s.next_start = now + START_AGAIN_S
                threading.Thread(target=self.command, args=(s.live, name, "start", self.cfg.router.step_s), daemon=True).start()
            self._drop_spares(name, s, svcs.get(name) or {})

    def _switch(self, name: str, to: str) -> None:
        try:
            self.switch(name, to)
        except Exception as e:  # never leave requests held
            with self.cond:
                s = self.live[name]
                s.holding, s.switching, s.error = False, None, f"{type(e).__name__}: {e}"[:300]
                self.cond.notify_all()
            self.say(f"{name}: switch failed: {e}")

    def _drop_spares(self, name: str, s: Live, v: Dict[str, Any]) -> None:
        """Stop a running copy the channel no longer wants: not live, not its host, not a move's target, not a failed
        copy whose rollback is still to come."""
        mv = v.get("move") or {}
        keep = {s.live, v.get("host"), v.get("stray"), mv.get("to")}
        for m, names in self.running.items():
            if name in names and m not in keep and v and self.connected(m) and not self.commands[m]:
                self.running[m] = [x for x in names if x != name]
                threading.Thread(target=self.command, args=(m, name, "stop", self.cfg.router.step_s), daemon=True).start()

    def view(self) -> Dict[str, Any]:
        with self.cond:
            now = time.time()
            out = {}
            for n, s in self.live.items():
                s.recent = [t for t in s.recent if t > now - 600]
                want = ((self.hub.get("services") or {}).get(n) or {}).get("host") or s.live
                out[n] = {"live": s.live, "wanted": want, "epoch": s.epoch, "healthy": s.healthy, "switching": s.switching,
                          "error": s.error, "gave_up": want != s.live and s.tries >= MAX_SWITCH_TRIES and not s.switching,
                          "requests_per_min": s.per_minute(now), "history": s.history[-20:]}
            return {"services": out, "movers": {m: self.connected(m) for m in self.cfg.names}}

    # ---------------------------------------------------------------- requests

    def enter(self, service: str) -> Optional[str]:
        """Wait while the service is held; then the machine to forward to (None: held too long)."""
        s = self.live[service]
        with self.cond:
            s.recent.append(time.time())
            if s.holding or s.inflight >= self.cfg.router.upstream_max:
                s.held += 1
                end = time.monotonic() + self.cfg.router.hold_s
                try:
                    # The second half lets a crowd that waited in a few at a time: all at once, they would fill the
                    # connection queue of a copy that has only just started, and be refused.
                    while s.holding or s.inflight >= self.cfg.router.upstream_max:
                        left = end - time.monotonic()
                        if left <= 0:
                            return None
                        self.cond.wait(left)
                finally:
                    s.held -= 1
            s.inflight += 1
            return s.live

    def leave(self, service: str) -> None:
        with self.cond:
            self.live[service].inflight -= 1
            self.cond.notify_all()

    # ---------------------------------------------------------------- serving

    def serve(self) -> None:
        _raise_nofile()  # every request that waits during a switch keeps its connection open
        for name, sc in self.services.items():
            srv = _Server(split_addr(sc.listen), _proxy(self, name))
            self.servers.append(srv)
        self.servers.append(_Server(split_addr(self.cfg.router.listen), _control(self)))
        for srv in self.servers:
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self) -> None:
        while not self.stop.wait(1.0):
            try:
                self.tick()
            except Exception as e:
                self.say(f"router: {type(e).__name__}: {e}")

    def close(self) -> None:
        self.stop.set()
        with self.cond:
            self.cond.notify_all()
        for srv in self.servers:
            srv.shutdown()
            srv.server_close()


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 256
    allow_reuse_address = True


def probe(addr: Tuple[str, int], path: str, timeout: float = 2.0) -> Tuple[bool, Any]:
    """(healthy, what it said): a 2xx answer from the service's health page."""
    c = http.client.HTTPConnection(addr[0], addr[1], timeout=timeout)
    try:
        c.request("GET", path)
        r = c.getresponse()
        body = r.read(65536)
        try:
            said: Any = json.loads(body)
        except ValueError:
            said = f"HTTP {r.status}"
        return 200 <= r.status < 300, said if isinstance(said, dict) else f"HTTP {r.status}"
    except (OSError, http.client.HTTPException) as e:
        return False, type(e).__name__
    finally:
        c.close()


def _proxy(router: Router, service: str) -> Any:
    class Proxy(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        timeout = 75

        def log_message(self, *a: Any) -> None:
            pass

        def _answer(self, status: int, text: str) -> None:
            body = (text + "\n").encode()
            self.send_response(status)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            if status == 503:
                self.send_header("Retry-After", "2")
            self.end_headers()
            self.wfile.write(body)

        def _forward(self) -> None:
            n = self.headers.get("Content-Length")
            if self.headers.get("Transfer-Encoding") or (n is not None and (not n.isdigit() or int(n) > router.cfg.router.max_request_mb * 1024 * 1024)):
                self.close_connection = True
                self._answer(413, f"send a body of at most {router.cfg.router.max_request_mb} MB with Content-Length")
                return
            body = self.rfile.read(int(n)) if n else None
            t0 = time.monotonic()
            while True:
                machine = router.enter(service)
                if machine is None:
                    self._answer(503, f"{service} is moving and took too long")
                    return
                conn = None
                sent = False
                try:
                    host, port = router.upstream(service, machine)
                    conn = http.client.HTTPConnection(host, port, timeout=router.cfg.router.upstream_s)
                    conn.connect()
                    sent = True  # from here on the service may have seen it: never sent twice
                    headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP and k.lower() != "content-length"}
                    headers["X-Forwarded-For"] = self.client_address[0]
                    conn.request(self.command, self.path, body=body, headers=headers)
                    r = conn.getresponse()
                    data = r.read()
                    status, out = r.status, [(k, v) for k, v in r.getheaders() if k.lower() not in HOP and k.lower() != "content-length"]
                except (OSError, http.client.HTTPException) as e:
                    if not sent and time.monotonic() - t0 < router.cfg.router.connect_s:
                        failed = None  # refused before anything was sent: a copy that is still starting
                    else:
                        failed = f"{service} on {machine}: {type(e).__name__}"
                else:
                    failed = ""
                finally:
                    if conn is not None:
                        conn.close()
                    router.leave(service)
                if failed is None:
                    time.sleep(0.1)
                    continue
                if failed:
                    self._answer(502 if sent else 503, failed)
                    return
                break
            self.send_response(status)
            for k, v in out:
                self.send_header(k, v)
            self.send_header("X-Relay-Machine", machine)
            if not (self.command == "HEAD" or status in (204, 304)):
                self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _safe(self) -> None:
            try:
                self._forward()
            except (BrokenPipeError, ConnectionResetError, socket.timeout):
                self.close_connection = True

        do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = do_HEAD = do_OPTIONS = _safe

    return Proxy


def _control(router: Router) -> Any:
    class Control(BaseHTTPRequestHandler):
        """For the movers and `relay route status`: /commands and /results with an agent's token, /services with any."""

        protocol_version = "HTTP/1.1"
        timeout = 60

        def log_message(self, *a: Any) -> None:
            pass

        def _send(self, status: int, payload: Any) -> None:
            body = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _who(self) -> Optional[str]:
            who = router.who(self.headers.get("Authorization"))
            if who is None:
                self.close_connection = True
                self._send(401, {"error": "missing or unknown token"})
            return who

        def do_GET(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            if url.path == "/healthz":
                self._send(200, {"ok": True})
                return
            who = self._who()
            if who is None:
                return
            if url.path == "/services":
                self._send(200, router.view())
            elif url.path == "/commands" and who in router.cfg.names:
                q = parse_qs(url.query)
                wait = min(COMMAND_WAIT_S, float((q.get("wait") or ["0"])[0]))
                running = [x for x in (q.get("running") or [""])[0].split(",") if x in router.services]
                self._send(200, {"command": router.next_command(who, wait, running)})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self) -> None:  # noqa: N802
            who = self._who()
            if who is None:
                return
            n = self.headers.get("Content-Length") or "0"
            if not n.isdigit() or int(n) > 65536:
                self.close_connection = True
                self._send(400, {"error": "bad body"})
                return
            try:
                raw = json.loads(self.rfile.read(int(n)))
                cid, res = int(raw["id"]), dict(raw["result"])
            except (ValueError, KeyError, TypeError):
                self._send(400, {"error": "bad body"})
                return
            if self.path != "/results" or who not in router.cfg.names:
                self._send(404, {"error": "not found"})
                return
            router.result(who, cid, res)
            self._send(200, {"ok": True})

    return Control
