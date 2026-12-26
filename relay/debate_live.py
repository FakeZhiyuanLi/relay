"""A debate between agents that run on their own machines (relay/debate.py holds the rules).

The hub (`relay debate serve`) waits until every machine's agent has joined with what it measured there (relay/local_facts.py), opens the debate, and
passes words on. An agent (`relay debate join`) is a small program on its machine: it asks the hub what is asked of it, thinks with the model through
the hub's queue (one budget for the whole debate), and says its answer. It keeps nothing in memory that it needs, so it can be started again
at any time. Neither the hub nor an agent changes anything on a machine.
"""

from __future__ import annotations

import json
import threading
import time
from http.server import ThreadingHTTPServer
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from .client import HubClient, HubError
from .config import Config
from .debate import Debate, Refused
from .hub import MAX_WAIT_S, ModelQueue, Tokens, _CappedServer, _Handler
from .protocol import InvalidMessage
from .store import Store

MAX_BODY = 512 * 1024  # a model call carries the whole debate
TRIES = 6  # answers the hub refused, or model calls that failed, in a row


class DebateHub:
    def __init__(self, cfg: Config, store: Store, run: str, tokens: Tokens, question: Dict[str, Any], claude: Any = None) -> None:
        """`question`: {"question", "public", "max_rounds", "machines": {name: {"facts": [what its owner knows], "services", "restart_minutes"}}}."""
        if sorted(question["machines"]) != sorted(cfg.names):
            raise ValueError(f"the question must be about the config's machines: {', '.join(cfg.names)}")
        self.cfg, self.store, self.run, self.tokens, self.question = cfg, store, run, tokens, question
        self.models = ModelQueue(cfg.model, store, run, claude=claude)
        self.joined: Dict[str, List[str]] = {}
        self.cond = threading.Condition()
        self.debate = Debate(store, run) if store.messages(run, limit=1) else None  # served again after a stop
        self._server: Optional[ThreadingHTTPServer] = None

    def join(self, who: str, facts: Any) -> None:
        if not isinstance(facts, list) or len(facts) > 40 or not all(isinstance(f, str) and 0 < len(f) <= 1200 for f in facts):
            raise Refused("facts must be a list of at most 40 short texts")
        with self.cond:
            if self.debate is not None:
                return
            self.joined[who] = facts
            if set(self.joined) == set(self.cfg.names):
                machines = {m: {**self.question["machines"][m], "facts": self.joined[m] + list(self.question["machines"][m].get("facts", ())),
                                "measured": len(self.joined[m])} for m in self.cfg.names}
                self.debate = Debate.open(self.store, self.run, self.question["question"], machines, self.question.get("public", ""),
                                          self.question.get("max_rounds", 3))
            self.cond.notify_all()

    def turn(self, who: str, wait_s: float) -> Dict[str, Any]:
        """What `who` is asked now, or that it has to wait, or that the debate is over."""
        end = time.monotonic() + wait_s
        with self.cond:
            while True:
                if self.debate is not None:
                    self.debate.load()
                    if self.debate.outcome is not None:
                        return {"over": True, "text": self.debate.log[-1]["body"]}
                    text = self.debate.ask(who)
                    if text:
                        return {"over": False, "text": text, "phase": self.debate.phase, "round": self.debate.round}
                left = end - time.monotonic()
                if left <= 0:
                    missing = [m for m in self.cfg.names if m not in self.joined] if self.debate is None else self.debate.must_speak()
                    return {"over": False, "text": None, "waiting_for": missing}
                self.cond.wait(min(left, 5.0))

    def say(self, who: str, answer: Any) -> None:
        with self.cond:
            if self.debate is None:
                raise Refused("the debate has not begun")
            self.debate.say(who, answer)
            self.cond.notify_all()

    def serve(self, host: str, port: int) -> Tuple[str, int]:
        class Handler(_DebateHandler):
            hub = self  # type: ignore[assignment]

        self._server = _CappedServer((host, port), Handler)
        self._server.daemon_threads = True
        threading.Thread(target=self._server.serve_forever, name="relay-debate", daemon=True).start()
        a = self._server.server_address
        return str(a[0]), int(a[1])

    def shutdown(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()


class _DebateHandler(_Handler):
    hub: DebateHub  # type: ignore[assignment]

    def _body(self) -> Any:
        n = self.headers.get("Content-Length") or ""
        if not n.isdigit() or int(n) > MAX_BODY:
            raise InvalidMessage(f"a JSON body of at most {MAX_BODY} bytes is required")
        try:
            return json.loads(self.rfile.read(int(n)).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise InvalidMessage("the body is not valid JSON") from None

    def _agent(self) -> Optional[str]:
        who = self._who()
        if who is not None and who not in self.hub.cfg.names:
            self._send(403, {"error": "only the machines' agents take part"})
            return None
        return who

    def _get(self) -> None:
        url = urlparse(self.path)
        who = self._agent()
        if who is None:
            return
        if url.path != "/debate/turn":
            self._send(404, {"error": "not found"})
            return
        try:
            wait = min(max(float((parse_qs(url.query).get("wait") or ["0"])[0]), 0.0), MAX_WAIT_S)
        except ValueError:
            wait = 0.0
        self._send(200, self.hub.turn(who, wait))

    def _post(self) -> None:
        who = self._agent()
        if who is None:
            return
        path = urlparse(self.path).path
        try:
            body = self._body()
            if not isinstance(body, dict):
                raise InvalidMessage("a JSON object is required")
            if path == "/debate/join":
                self.hub.join(who, body.get("facts"))
                self._send(200, {"ok": True})
            elif path == "/debate/say":
                self.hub.say(who, body.get("answer"))
                self._send(200, {"accepted": True})
            elif path == "/model":
                self._send(*self.hub.models.call(who, 1, body))
            else:
                self._send(404, {"error": "not found"})
        except Refused as e:
            self._send(200, {"accepted": False, "why": str(e)})
        except InvalidMessage as e:
            self._send(400, {"error": str(e)})


class GaveUp(RuntimeError):
    pass


def take_part(client: HubClient, model: Callable[[List[Dict[str, str]], Dict[str, Any]], str], facts: List[str], say: Callable[[str], None] = print,
              sleep: Callable[[float], None] = time.sleep) -> str:
    """One machine's agent, from joining to the end of the debate. Returns the hub's closing words."""
    joined = False
    lost = 0
    while True:
        try:
            if not joined:
                r = client._request("POST", "/debate/join", {"facts": facts})
                if not r.get("ok"):
                    raise GaveUp(f"the hub did not take this machine's facts: {r.get('why')}")
                joined = True
                say(f"joined with {len(facts)} measured facts")
            turn = client._request("GET", "/debate/turn?wait=25", timeout=60)
            lost = 0
        except HubError as e:
            if e.status in (401, 403):
                raise GaveUp(f"the hub refused this agent: {e.message}") from None
            turn = None
        except OSError:
            turn = None
        if turn is None:  # the hub is not up yet, or was stopped for a moment
            lost += 1
            if lost > 120:
                raise GaveUp("the hub cannot be reached")
            sleep(min(5.0, lost))
            continue
        if turn["over"]:
            return str(turn["text"])
        if turn["text"]:
            _speak(client, model, turn, say, sleep)


def _speak(client: HubClient, model: Any, turn: Dict[str, Any], say: Callable[[str], None], sleep: Callable[[float], None]) -> None:
    head, _, rest = turn["text"].partition("\n\nWHAT WAS SAID\n")  # the rules and one's own facts stay the same, so they are cached
    if not rest:
        head, _, rest = turn["text"].partition("\n\nNOW: ")
        rest = "NOW: " + rest
    else:
        rest = "WHAT WAS SAID\n" + rest
    messages = [{"role": "system", "content": head}, {"role": "user", "content": rest}]
    why = ""
    for n in range(TRIES):
        try:
            answer = model(messages, {})
        except Exception as e:  # the model's queue, its budget or the network
            why = f"the model call failed: {e}"[:300]
            say(f"{turn['phase']}: {why}")
            if "budget" in why:
                raise GaveUp(why) from None
            sleep(3.0 * (n + 1))
            continue
        r = client._request("POST", "/debate/say", {"answer": answer})
        if r.get("accepted"):
            say(f"{turn['phase']}{', round %d' % turn['round'] if turn['round'] else ''}: said")
            return
        why = str(r.get("why"))
        say(f"{turn['phase']}: not accepted: {why}")
        messages = messages[:2] + [{"role": "assistant", "content": answer[:12000] or "(empty)"},
                                   {"role": "user", "content": f"NOT ACCEPTED: {why}. Answer the same question again, as exactly one JSON object."}]
    raise GaveUp(f"no answer the hub could take after {TRIES} tries: {why}")
