"""The relay hub: the channel's HTTP API, the model queue and the LabMon facts reader."""

from __future__ import annotations

import heapq
import hmac
import itertools
import json
import os
import socket
import stat
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .channel import Channel, ChannelClosed
from .claude import Claude, ClaudeError, Spend, record_fields
from .config import Config, ModelCfg
from .protocol import APP, PERSON, InvalidMessage, maybe_int, public_view, visible_to
from .rules import AWAITING_CHECK, DECISION_HELPS, DOWN, FAILED
from .services import SERVICE_HELPS
from .store import Store

MAX_BODY = 64 * 1024
MAX_WAIT_S = 30.0
MAX_CONNECTIONS = 64
MAX_EVENT_STREAMS = 8
SOCKET_TIMEOUT_S = 20

# ---------------------------------------------------------------------- tokens


class Tokens:
    """Bearer tokens: one per agent, one for the person, one for the console (read-only) and one for the approval app
    (it reads the state and the messages, approves and answers, and nothing else)."""

    def __init__(self, agents: Dict[str, str], person: str, console: str = "", app: str = "") -> None:
        self._by_token: Dict[str, str] = {}
        for name, tok in agents.items():
            self._add(tok, name)
        self._add(person, PERSON)
        if console:
            self._add(console, "console")
        if app:
            self._add(app, APP)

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
        path = os.path.expanduser(path)
        mode = os.stat(path).st_mode
        if mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise ValueError(f"{path} is readable by other users; run: chmod 600 {path}")
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        return cls(raw.get("agents", {}), raw.get("person", ""), raw.get("console", ""), raw.get("app", ""))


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

    def __init__(self, cfg: ModelCfg, store: Store, run: str, transport: Transport = urllib_transport,
                 claude: Any = None) -> None:
        self.cfg = cfg
        # Claude (provider = "anthropic") replaces the HTTP transport; tests pass a stand-in.
        # max_retries 1: an overloaded API is tried once more, and the agent (which waits 600 s for the hub)
        # is not left waiting through several long attempts.
        self.claude = (claude or Claude(cfg.name, cfg.effort, float(cfg.timeout_s), max_retries=1)) \
            if cfg.provider == "anthropic" else None
        # A restarted hub serving the same run keeps what the run has already spent.
        self.spend = Spend(cfg.budget_usd if cfg.provider == "anthropic" else 0.0,
                           store.model_cost_usd(run) if cfg.provider == "anthropic" else 0.0)
        self.store = store
        self.run = run
        self.transport = transport
        self._cond = threading.Condition()
        self._heap: List[Tuple[int, int]] = []
        self._seq = itertools.count()
        self._active = 0
        self._per_agent: Dict[str, int] = {}
        self.max_per_agent = 1
        self.queue_wait_s = float(cfg.timeout_s)

    def _acquire(self, priority: int, wait_s: float) -> bool:
        deadline = time.monotonic() + wait_s
        with self._cond:
            ticket = (priority, next(self._seq))
            heapq.heappush(self._heap, ticket)
            while not (self._active < self.cfg.concurrency and self._heap[0] == ticket):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    self._heap.remove(ticket)
                    heapq.heapify(self._heap)
                    self._cond.notify_all()
                    return False
                self._cond.wait(remaining)
            heapq.heappop(self._heap)
            self._active += 1
            self._cond.notify_all()
            return True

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
            return 400, {"error": "unsupported fields: " + ", ".join(repr(x)[:40] for x in extra[:5])}
        if self.claude is not None:
            if self.spend.exhausted():
                return 503, {"error": self._budget_spent()}
            # The hub decides how Claude runs: model, effort and max_tokens (thinking counts toward it) come from
            # the config; sampling fields are not sent (the current models refuse them).
            return self._per_agent_call(agent, priority, {"messages": payload["messages"],
                                                           "max_tokens": int(self.cfg.max_tokens)}, {})
        mt = payload.get("max_tokens", self.cfg.max_tokens)
        if not isinstance(mt, int) or isinstance(mt, bool) or not (1 <= mt <= 8192):
            return 400, {"error": "max_tokens must be an integer from 1 to 8192"}
        body = dict(payload)
        body["model"] = self.cfg.name
        body["stream"] = False
        body["max_tokens"] = mt
        # The hub, not the agent, decides how the model runs.
        body["chat_template_kwargs"] = {"enable_thinking": bool(self.cfg.thinking)}
        if self.cfg.json_mode:
            body["response_format"] = {"type": "json_object"}
        headers = {"Content-Type": "application/json"}
        key = os.environ.get(self.cfg.api_key_env, "")
        if key:
            headers["Authorization"] = "Bearer " + key

        return self._per_agent_call(agent, priority, body, headers)

    def _per_agent_call(self, agent: str, priority: int, body: Dict[str, Any],
                        headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
        with self._cond:
            if self._per_agent.get(agent, 0) >= self.max_per_agent:
                return 429, {"error": "you already have a model call queued or running"}
            self._per_agent[agent] = self._per_agent.get(agent, 0) + 1
        try:
            return self._call(agent, priority, body, headers)
        finally:
            with self._cond:
                self._per_agent[agent] -= 1

    def _call(self, agent: str, priority: int, body: Dict[str, Any], headers: Dict[str, str]) -> Tuple[int, Dict[str, Any]]:
        queued = time.time()
        call_id = self.store.model_call_start(self.run, agent, priority, queued)
        if not self._acquire(priority, self.queue_wait_s):
            self.store.model_call_update(call_id, ended=time.time(), status="expired", error="waited too long in the queue")
            return 503, {"error": "the model queue is full; try again"}
        started = time.time()
        self.store.model_call_update(call_id, started=started, status="running")
        if self.claude is not None:
            return self._call_claude(call_id, queued, started, body)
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

    def _budget_spent(self) -> str:
        return (f"this run's model budget (${self.spend.budget_usd:.2f}) is spent; the person can raise "
                "[model] budget_usd and restart the hub (what the run has spent is kept)")

    def _call_claude(self, call_id: int, queued: float, started: float, body: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
        # The slot was taken in _call; release it here, whatever happens.
        try:
            if self.spend.exhausted():  # spent while this call waited in the queue
                self.store.model_call_update(call_id, ended=time.time(), status="error", error="budget spent")
                return 503, {"error": self._budget_spent()}
            data, cost = self.claude(body["messages"], body["max_tokens"])
        except ClaudeError as e:
            # A refusal or a cut-off answer is still billed: count it against the budget.
            self.spend.add(e.cost_usd, e.usage)
            extra = record_fields(e.usage, e.cost_usd) if e.usage else {}
            self.store.model_call_update(call_id, ended=time.time(), status="error", error=str(e)[:300], **extra)
            return 502, {"error": f"Claude: {e}"[:300]}
        except Exception as e:  # a bug in the stand-in or the SDK: still the agent's lost turn, not the hub's
            self.store.model_call_update(call_id, ended=time.time(), status="error", error=f"{type(e).__name__}"[:300])
            return 502, {"error": f"Claude call failed: {type(e).__name__}"}
        finally:
            self._release()
        usage = data.get("usage") or {}
        self.spend.add(cost, usage.get("claude"))
        ended = time.time()
        self.store.model_call_update(call_id, ended=ended, status="ok", prompt_tokens=usage.get("prompt_tokens"),
                                     completion_tokens=usage.get("completion_tokens"),
                                     **record_fields(usage.get("claude") or {}, cost))
        return 200, {"response": data, "queued_ms": int((started - queued) * 1000), "run_ms": int((ended - started) * 1000)}

    def spend_view(self) -> Optional[Dict[str, Any]]:
        if self.claude is None:
            return None
        return {"model": self.cfg.name, "spent_usd": round(self.spend.spent_usd, 4), "budget_usd": self.spend.budget_usd,
                "unpriced_calls": self.spend.unpriced_calls}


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
        self._inflight: Dict[str, threading.Lock] = {}

    @staticmethod
    def _run(argv: List[str]) -> str:
        # stdin from /dev/null: an ssh child must not read the hub's terminal (SIGTTIN in the background,
        # swallowed keystrokes in the foreground).
        return subprocess.run(argv, check=True, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              timeout=20).stdout

    def __call__(self, machine: str) -> Dict[str, Any]:
        if not self.command:
            return {"available": False, "reason": "no [labmon] command configured"}
        with self._lock:
            gate = self._inflight.setdefault(machine, threading.Lock())
        with gate:  # one LabMon read per machine at a time; others wait and share it
            now = time.monotonic()
            with self._lock:
                hit = self._cache.get(machine)
                if hit and 0 <= now - hit[0] < self.cache_s:
                    return hit[1]
            try:
                out = self.runner(self.command + ["node", machine])
                facts = filter_labmon_node(json.loads(out))
                facts["available"] = True
            except Exception as e:
                facts = {"available": False, "reason": f"LabMon read failed: {type(e).__name__}"}
            facts["read_at"] = time.time()
            with self._lock:
                self._cache[machine] = (time.monotonic(), facts)
            return facts


# ------------------------------------------------------------------------- hub


class Hub:
    handler: Optional[type] = None  # the HTTP handler; None: _Handler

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
        self.resumed: Optional[Dict[str, Any]] = None  # the channel's resumed message when serve() resumed a run
        self._streams = threading.BoundedSemaphore(MAX_EVENT_STREAMS)

    # Priority 0 goes to an agent in the middle of a change, or whose check others wait for.
    def priority(self, agent: str) -> int:
        st = self.channel.referee.state
        busy = (DOWN, AWAITING_CHECK, FAILED)
        if st.phase.get(agent) in busy:
            return 0
        if any(r["open"] and r["checker"] == agent for r in st.check_requests.values()):
            return 0
        return 1

    def down_spans(self) -> Dict[str, List[List[Optional[float]]]]:
        """Each machine's down spans by the hub's clock (State.down_spans): [going_down or rollback ts, back ts or
        None]. The console shows them beside each back, as the hub's truth about when a machine was down."""
        with self.channel.cond:
            return {m: [list(sp) for sp in spans] for m, spans in self.channel.referee.state.down_spans.items()}

    def serve(self, host: str, port: int) -> Tuple[str, int]:
        hub = self

        class Handler(self.handler or _Handler):  # type: ignore[misc]
            pass

        Handler.hub = hub
        _raise_nofile()
        self._server = _CappedServer((host, port), Handler)
        self._server.daemon_threads = True
        # A run served again (the hub restarted): open deadlines move later by the time the hub was not running
        # (from its heartbeat, Store.alive; nothing for a restart under a minute), before the first tick could fire
        # them for it, and before any message is taken (the port is bound, so a hub that cannot start logs nothing).
        try:
            self.resumed = self.channel.resume()
        except BaseException:
            self._server.server_close()
            raise
        t = threading.Thread(target=self._server.serve_forever, name="relay-http", daemon=True)
        t.start()
        ticker = threading.Thread(target=self._tick_loop, name="relay-tick", daemon=True)
        ticker.start()
        self._threads = [t, ticker]
        addr = self._server.server_address
        return str(addr[0]), int(addr[1])

    def _tick_loop(self) -> None:
        # Each tick also records the hub's heartbeat (at most every channel.ALIVE_EVERY_S), so a resume after a
        # restart moves deadlines by the real outage only.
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


class _CappedServer(ThreadingHTTPServer):
    """Refuses connections beyond MAX_CONNECTIONS instead of starting a thread for each."""

    request_queue_size = 64

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._slots = threading.BoundedSemaphore(MAX_CONNECTIONS)
        super().__init__(*args, **kwargs)

    def process_request(self, request: Any, client_address: Any) -> None:
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def _raise_nofile() -> None:
    try:
        import resource

        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        want = 4096 if hard == resource.RLIM_INFINITY else min(4096, hard)
        if soft < want:
            resource.setrlimit(resource.RLIMIT_NOFILE, (want, hard))
    except (ImportError, ValueError, OSError):
        pass


class _Handler(BaseHTTPRequestHandler):
    hub: Hub
    protocol_version = "HTTP/1.1"
    server_version = "relay"
    timeout = SOCKET_TIMEOUT_S

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet; the log is the database
        pass

    # ---- helpers

    def handle_one_request(self) -> None:
        try:
            super().handle_one_request()
        except (socket.timeout, ConnectionError):
            self.close_connection = True

    def _guard(self, fn: Any) -> None:
        try:
            fn()
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            self.close_connection = True
        except ChannelClosed as e:
            self._try_send(503, {"error": str(e)})
        except Exception as e:  # never drop the connection without an answer
            print(f"relay: {self.command} {self.path.split('?')[0]} failed: {type(e).__name__}: {e}", flush=True)
            self._try_send(500, {"error": "internal error"})

    def _try_send(self, status: int, payload: Any) -> None:
        try:
            self._send(status, payload)
        except Exception:
            self.close_connection = True

    def _send(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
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
        self._guard(self._get)

    def do_POST(self) -> None:  # noqa: N802
        self._guard(self._post)

    def _get(self) -> None:
        url = urlparse(self.path)
        if url.path == "/healthz":
            body = b"ok\n"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if url.path in ("/", "/console", "/console.js"):
            self._console(url.path)
            return
        who = self._who()
        if who is None:
            return
        if who == APP and url.path not in ("/messages", "/state"):
            self._send(403, {"error": "the app's token reads only the state and the messages"})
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
            spend = self.hub.models.spend_view()
            if spend is not None and who in (PERSON, "console"):
                st["model_spend"] = spend
            st["down_spans"] = self.hub.down_spans()
            for h in st.get("helps") or []:
                if h.get("reason") in DECISION_HELPS:  # what `relay answer --decision` takes for this help
                    h["decisions"] = list(SERVICE_HELPS.get(h["reason"], ("wait", "skip")))
            if who in (PERSON, "console", APP):
                from .report import machine_results

                st["results"] = machine_results(self.hub.channel.store, self.hub.channel.run, st)
            self._send(200, st)
        elif url.path.startswith("/facts/"):
            machine = url.path[len("/facts/") :]
            if machine not in self.hub.cfg.names:
                self._send(404, {"error": f"unknown machine {machine}"})
                return
            self._send(200, self.hub.facts(machine))
        elif url.path == "/actions":
            self._send(200, {"actions": self.hub.channel.actions(who)})
        elif url.path == "/report":
            if who not in (PERSON, "console"):
                self._send(403, {"error": "the report is for the person and the console"})
                return
            from .report import render

            # mode=None: the report infers dry or real from the agents' own records (the hub cannot know).
            page = render(self.hub.cfg, self.hub.channel.store, self.hub.channel.run,
                          reasoning=self.hub.cfg.console.reasoning, model_name=self.hub.cfg.model.name,
                          mode=None).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(page)
        elif url.path == "/events":
            if who not in (PERSON, "console"):
                self._send(403, {"error": "the event stream is for the person and the console"})
                return
            if not self.hub._streams.acquire(blocking=False):
                self._send(429, {"error": "too many event streams"})
                return
            try:
                self._events(who)
            finally:
                self.hub._streams.release()
        else:
            self._send(404, {"error": "not found"})

    def _post(self) -> None:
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
            if who == APP:
                self._send(403, {"error": "the app's token only approves and answers"})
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
        elif url.path in ("/approve", "/answer"):
            if who not in (PERSON, APP):
                self._send(403, {"error": f"only the person {'approves' if url.path == '/approve' else 'answers'}"})
                return
            asked = payload if isinstance(payload, dict) else {}
            # Schedule versions and help ids start again in every run, so the app always names the run it shows.
            if (who == APP or "run" in asked) and asked.get("run") != self.hub.channel.run:
                self._send(409, {"error": f"this is for another run; the hub serves {self.hub.channel.run}"})
                return
            if url.path == "/approve":
                msg = self._approved(asked)
            elif str(asked.get("body") or "").strip() and set(asked) <= {"run", "help", "body", "decision", "allow_reboot"}:
                msg = self._answer(asked)
            else:  # an answer closes its question for good, so nothing may get lost on the way
                self._send(400, {"error": 'an answer is {"run", "help", "body"}, and "decision" or "allow_reboot"'})
                return
            try:
                result = self.hub.channel.post(msg, PERSON)
            except InvalidMessage as e:
                self._send(400, {"error": str(e)})
                return
            self._send(200 if result["accepted"] else 409, {"accepted": result["accepted"], "message": public_view(result["message"])})
        elif url.path == "/actions":
            if who not in self.hub.cfg.names:
                self._send(403, {"error": "only agents record actions"})
                return
            try:
                out = self.hub.channel.log_action(who, payload)
            except InvalidMessage as e:
                self._send(400, {"error": str(e)})
                return
            self._send(200, out)
        elif url.path == "/model":
            if who not in self.hub.cfg.names:
                self._send(403, {"error": "only agents call the model"})
                return
            status, out = self.hub.models.call(who, self.hub.priority(who), payload)
            self._send(status, out)
        else:
            self._send(404, {"error": "not found"})

    @staticmethod
    def _approved(asked: Dict[str, Any]) -> Dict[str, Any]:
        msg: Dict[str, Any] = {"type": "approved", "to": ["all"], "data": {"version": asked.get("version")}}
        if asked.get("body"):
            msg["body"] = asked["body"]
        if asked.get("allow_reboot") is not None:
            # The machines the person allows to reboot with containers or VMs running. Passed as given: the
            # protocol refuses anything but a list of distinct machine names (HTTP 400).
            msg["data"]["allow_reboot"] = asked["allow_reboot"]
        return msg

    @staticmethod
    def _answer(asked: Dict[str, Any]) -> Dict[str, Any]:
        data = {k: asked[k] for k in ("decision", "allow_reboot") if asked.get(k) is not None}
        return {"type": "answer", "to": ["all"], "re": asked.get("help"), "body": asked.get("body"), "data": data}

    def _console(self, path: str) -> None:
        """The console page and its script; no token needed (the data calls need one)."""
        from .console import CONSOLE_CSP, CONSOLE_HTML, CONSOLE_JS

        if path == "/":
            self.send_response(302)
            self.send_header("Location", "/console")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = (CONSOLE_JS if path == "/console.js" else CONSOLE_HTML).encode("utf-8")
        ctype = "text/javascript; charset=utf-8" if path == "/console.js" else "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Content-Security-Policy", CONSOLE_CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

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
                    try:
                        data = json.dumps(public_view(m, full), ensure_ascii=True)
                    except (ValueError, RecursionError):
                        data = json.dumps({"id": m["id"], "type": m["type"], "error": "unprintable"})
                    self.wfile.write(f"id: {m['id']}\nevent: message\ndata: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            return


def visible(messages: List[Dict[str, Any]], who: str) -> List[Dict[str, Any]]:
    return [m for m in messages if visible_to(m, who)]
