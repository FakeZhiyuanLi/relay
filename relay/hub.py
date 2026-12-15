"""The relay hub: the channel's HTTP API, the model queue and the LabMon facts reader."""

from __future__ import annotations

import heapq
import hmac
import itertools
import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .channel import Channel
from .config import Config, ModelCfg
from .protocol import PERSON, InvalidMessage, maybe_int, public_view, visible_to
from .rules import AWAITING_CHECK, DOWN, FAILED
from .store import Store

MAX_BODY = 64 * 1024
MAX_WAIT_S = 30.0

# ---------------------------------------------------------------------- tokens


class Tokens:
    """Bearer tokens: one per agent, one for the person, one for the console (read-only)."""

    def __init__(self, agents: Dict[str, str], person: str, console: str = "") -> None:
        self._by_token: Dict[str, str] = {}
        for name, tok in agents.items():
            self._add(tok, name)
        self._add(person, PERSON)
        if console:
            self._add(console, "console")

    def _add(self, tok: str, who: str) -> None:
        if not tok or len(tok) < 16:
            raise ValueError(f"the token for {who} is missing or shorter than 16 characters")
        if tok in self._by_token:
            raise ValueError("two identities share a token")
        self._by_token[tok] = who

    def who(self, header: Optional[str]) -> Optional[str]:
        if not header or not header.startswith("Bearer "):
            return None
        given = header[7:].strip()
        for tok, who in self._by_token.items():
            if hmac.compare_digest(tok, given):
                return who
        return None

    @classmethod
    def load(cls, path: str) -> "Tokens":
        with open(os.path.expanduser(path), "r", encoding="utf-8") as f:
            raw = json.load(f)
        return cls(raw.get("agents", {}), raw.get("person", ""), raw.get("console", ""))


# ----------------------------------------------------------------- model queue

Transport = Callable[[str, bytes, Dict[str, str], float], Tuple[int, bytes]]


def urllib_transport(url: str, body: bytes, headers: Dict[str, str], timeout: float) -> Tuple[int, bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


class ModelQueue:
    """The only caller of the model server. Lower priority numbers go first; ties go in arrival order."""

    def __init__(self, cfg: ModelCfg, store: Store, run: str, transport: Transport = urllib_transport) -> None:
        self.cfg = cfg
        self.store = store
        self.run = run
        self.transport = transport
        self._cond = threading.Condition()
        self._heap: List[Tuple[int, int]] = []
        self._seq = itertools.count()
        self._active = 0

    def _acquire(self, priority: int) -> None:
        with self._cond:
            ticket = (priority, next(self._seq))
            heapq.heappush(self._heap, ticket)
            while not (self._active < self.cfg.concurrency and self._heap[0] == ticket):
                self._cond.wait()
            heapq.heappop(self._heap)
            self._active += 1
            self._cond.notify_all()

    def _release(self) -> None:
        with self._cond:
            self._active -= 1
            self._cond.notify_all()

    def waiting(self) -> int:
        with self._cond:
            return len(self._heap)

    def call(self, agent: str, priority: int, payload: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        if not isinstance(payload, dict) or not isinstance(payload.get("messages"), list) or not payload["messages"]:
            return 400, {"error": "model calls need a non-empty messages list"}
        allowed = {"messages", "max_tokens", "temperature", "top_p", "response_format", "stop", "seed"}
        extra = sorted(set(payload) - allowed)
        if extra:
            return 400, {"error": "unsupported fields: " + ", ".join(extra)}
        body = dict(payload)
        body["model"] = self.cfg.name
        body["stream"] = False
        body["max_tokens"] = min(int(body.get("max_tokens") or 1024), 8192)
        headers = {"Content-Type": "application/json"}
        key = os.environ.get(self.cfg.api_key_env, "")
        if key:
            headers["Authorization"] = "Bearer " + key

        queued = time.time()
        call_id = self.store.model_call_start(self.run, agent, priority, queued)
        self._acquire(priority)
        started = time.time()
        self.store.model_call_update(call_id, started=started, status="running")
        try:
            status, raw = self.transport(
                self.cfg.endpoint.rstrip("/") + "/chat/completions",
                json.dumps(body).encode("utf-8"),
                headers,
                float(self.cfg.timeout_s),
            )
        except Exception as e:  # network errors, timeouts
            self.store.model_call_update(call_id, ended=time.time(), status="error", error=str(e)[:300])
            return 502, {"error": f"model server unreachable: {e}"}
        finally:
            self._release()
        ended = time.time()
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            data = None
        if status != 200 or not isinstance(data, dict):
            self.store.model_call_update(call_id, ended=ended, status="error", error=f"HTTP {status}")
            return 502, {"error": f"model server answered HTTP {status}"}
        usage = data.get("usage") or {}
        self.store.model_call_update(
            call_id,
            ended=ended,
            status="ok",
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
        )
        return 200, {
            "response": data,
            "queued_ms": int((started - queued) * 1000),
            "run_ms": int((ended - started) * 1000),
        }


# ----------------------------------------------------------------------- facts

FactsSource = Callable[[str], Dict[str, Any]]

_METRICS = ("cpuPercent", "memoryPercent", "diskPercent", "load1", "uptimeSeconds", "cpuCores")


def filter_labmon_node(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Keep only facts an agent needs; drop logins, sessions, processes and addresses."""
    node = raw.get("node", raw) if isinstance(raw, dict) else {}
    metrics = node.get("metrics") or {}
    services = node.get("services") or []
    envs = node.get("environments") or []
    return {
        "name": node.get("name") or node.get("id"),
        "role": node.get("role"),
        "status": node.get("status"),
        "checked_at": node.get("checkedAt"),
        "metrics": {k: metrics.get(k) for k in _METRICS if metrics.get(k) is not None},
        "services": [
            {"name": s.get("name"), "state": s.get("state"), "stale": bool(s.get("stale"))}
            for s in services
            if isinstance(s, dict)
        ][:40],
        "environments": [
            {"name": e.get("name"), "state": e.get("state") or e.get("status")} for e in envs if isinstance(e, dict)
        ][:20],
        "stale": bool(node.get("servicesStale") or node.get("factsStale")),
    }


class LabMonFacts:
    def __init__(self, command: List[str], cache_s: int = 30, runner: Optional[Callable[[List[str]], str]] = None) -> None:
        self.command = list(command)
        self.cache_s = cache_s
        self.runner = runner or self._run
        self._cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def _run(argv: List[str]) -> str:
        return subprocess.run(argv, check=True, capture_output=True, text=True, timeout=20).stdout

    def __call__(self, machine: str) -> Dict[str, Any]:
        if not self.command:
            return {"available": False, "reason": "no [labmon] command configured"}
        now = time.time()
        with self._lock:
            hit = self._cache.get(machine)
            if hit and now - hit[0] < self.cache_s:
                return hit[1]
        try:
            out = self.runner(self.command + ["node", machine])
            facts = filter_labmon_node(json.loads(out))
            facts["available"] = True
        except Exception as e:
            facts = {"available": False, "reason": f"LabMon read failed: {type(e).__name__}"}
        facts["read_at"] = now
        with self._lock:
            self._cache[machine] = (now, facts)
        return facts


# ------------------------------------------------------------------------- hub


class Hub:
    def __init__(
        self,
        cfg: Config,
        channel: Channel,
        tokens: Tokens,
        facts: Optional[FactsSource] = None,
        transport: Transport = urllib_transport,
    ) -> None:
        self.cfg = cfg
        self.channel = channel
        self.tokens = tokens
        self.facts = facts or LabMonFacts(cfg.labmon.command, cfg.labmon.cache_s)
        self.models = ModelQueue(cfg.model, channel.store, channel.run, transport)
        self._server: Optional[ThreadingHTTPServer] = None
        self._threads: List[threading.Thread] = []
        self._stop = threading.Event()

    # Priority 0 goes to an agent in the middle of a change, or whose check others wait for.
    def priority(self, agent: str) -> int:
        st = self.channel.referee.state
        busy = (DOWN, AWAITING_CHECK, FAILED)
        if st.phase.get(agent) in busy:
            return 0
        for m in self.cfg.machines:
            if m.checked_by == agent and st.phase.get(m.name) == AWAITING_CHECK:
                return 0
        return 1

    def serve(self, host: str, port: int) -> Tuple[str, int]:
        hub = self

        class Handler(_Handler):
            pass

        Handler.hub = hub
        self._server = ThreadingHTTPServer((host, port), Handler)
        self._server.daemon_threads = True
        t = threading.Thread(target=self._server.serve_forever, name="relay-http", daemon=True)
        t.start()
        ticker = threading.Thread(target=self._tick_loop, name="relay-tick", daemon=True)
        ticker.start()
        self._threads = [t, ticker]
        addr = self._server.server_address
        return str(addr[0]), int(addr[1])

    def _tick_loop(self) -> None:
        while not self._stop.wait(1.0):
            try:
                self.channel.tick()
            except Exception as e:  # keep ticking; the error is visible in the hub's output
                print(f"relay: tick failed: {e}", flush=True)

    def shutdown(self) -> None:
        self._stop.set()
        self.channel.close()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


class _Handler(BaseHTTPRequestHandler):
    hub: Hub
    protocol_version = "HTTP/1.1"
    server_version = "relay"

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet; the log is the database
        pass

    # ---- helpers

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _who(self) -> Optional[str]:
        who = self.hub.tokens.who(self.headers.get("Authorization"))
        if who is None:
            self._send(401, {"error": "missing or unknown token"})
        return who

    def _body(self) -> Any:
        length = self.headers.get("Content-Length")
        if length is None or not length.isdigit():
            raise InvalidMessage("a JSON body with Content-Length is required")
        n = int(length)
        if n > MAX_BODY:
            raise InvalidMessage(f"the body is larger than {MAX_BODY} bytes")
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise InvalidMessage("the body is not valid JSON") from None

    def _reasoning_for(self, who: str) -> bool:
        return who in (PERSON, "console") and self.hub.cfg.console.reasoning == "full"

    # ---- routes

    def do_GET(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        if url.path == "/healthz":
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        who = self._who()
        if who is None:
            return
        q = parse_qs(url.query)
        if url.path == "/messages":
            after = maybe_int((q.get("after") or ["0"])[0]) or 0
            try:
                wait = min(float((q.get("wait") or ["0"])[0]), MAX_WAIT_S)
            except ValueError:
                wait = 0.0
            msgs = self.hub.channel.read(who, after=after, wait=wait)
            full = self._reasoning_for(who)
            self._send(200, {"messages": [public_view(m, full) for m in msgs], "last_id": self.hub.channel.last_id})
        elif url.path == "/state":
            st = self.hub.channel.state()
            st["model_waiting"] = self.hub.models.waiting()
            self._send(200, st)
        elif url.path.startswith("/facts/"):
            machine = url.path[len("/facts/") :]
            if machine not in self.hub.cfg.names:
                self._send(404, {"error": f"unknown machine {machine}"})
                return
            self._send(200, self.hub.facts(machine))
        elif url.path == "/events":
            self._events(who)
        else:
            self._send(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        url = urlparse(self.path)
        who = self._who()
        if who is None:
            return
        try:
            payload = self._body()
        except InvalidMessage as e:
            self._send(400, {"error": str(e)})
            return
        if url.path == "/messages":
            if who == "console":
                self._send(403, {"error": "the console token is read-only"})
                return
            try:
                result = self.hub.channel.post(payload, who)
            except InvalidMessage as e:
                self._send(400, {"error": str(e)})
                return
            full = self._reasoning_for(who)
            self._send(
                200,
                {
                    "accepted": result["accepted"],
                    "message": public_view(result["message"], full),
                    "derived": [public_view(m, full) for m in result["derived"]],
                },
            )
        elif url.path == "/approve":
            if who != PERSON:
                self._send(403, {"error": "only the person approves"})
                return
            version = payload.get("version") if isinstance(payload, dict) else None
            msg = {"type": "approved", "to": ["all"], "data": {"version": version}}
            if isinstance(payload, dict) and payload.get("body"):
                msg["body"] = payload["body"]
            try:
                result = self.hub.channel.post(msg, PERSON)
            except InvalidMessage as e:
                self._send(400, {"error": str(e)})
                return
            self._send(200 if result["accepted"] else 409, {"accepted": result["accepted"], "message": public_view(result["message"])})
        elif url.path == "/model":
            if who not in self.hub.cfg.names:
                self._send(403, {"error": "only agents call the model"})
                return
            status, out = self.hub.models.call(who, self.hub.priority(who), payload)
            self._send(status, out)
        else:
            self._send(404, {"error": "not found"})

    def _events(self, who: str) -> None:
        """Server-sent events: one `message` event per logged message the caller may see."""
        q = parse_qs(urlparse(self.path).query)
        after = maybe_int((q.get("after") or ["0"])[0]) or 0
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        full = self._reasoning_for(who)
        try:
            while not self.hub._stop.is_set():
                msgs = self.hub.channel.read(who, after=after, wait=15.0)
                if not msgs:
                    self.wfile.write(b": keep-alive\n\n")
                for m in msgs:
                    after = m["id"]
                    data = json.dumps(public_view(m, full), ensure_ascii=False)
                    self.wfile.write(f"id: {m['id']}\nevent: message\ndata: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return


def visible(messages: List[Dict[str, Any]], who: str) -> List[Dict[str, Any]]:
    return [m for m in messages if visible_to(m, who)]
