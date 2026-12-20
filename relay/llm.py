"""The model as an agent sees it: chat messages in, the answer's text out.

`HubModel` asks through the hub's queue (real runs). `DirectModel` calls the OpenAI-compatible endpoint
itself and records each call in the store, for simulations that run in one process.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from typing import Any, Dict, List, Optional

from .store import Store

JSON_FORMAT = {"type": "json_object"}


class ModelError(Exception):
    """A model call failed: network, HTTP status, a cut-off body or an answer that is not JSON."""


def _content(resp: Dict[str, Any]) -> str:
    choice = (resp.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    return msg.get("content") or ""


class HubModel:
    """Through the hub's queue. The hub sets thinking and JSON mode from its own config."""

    def __init__(self, client: Any, max_tokens: int = 2048, temperature: float = 0.2, json_mode: bool = True) -> None:
        self.client = client
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.json_mode = json_mode

    def __call__(self, messages: List[Dict[str, str]], ctx: Dict[str, Any]) -> str:
        payload: Dict[str, Any] = {"messages": messages, "max_tokens": self.max_tokens, "temperature": self.temperature}
        if self.json_mode:
            payload["response_format"] = JSON_FORMAT
        return _content(self.client.model(payload)["response"])


class DirectModel:
    def __init__(
        self,
        endpoint: str,
        name: str,
        agent: str,
        store: Optional[Store] = None,
        run: str = "",
        max_tokens: int = 2048,
        temperature: float = 0.2,
        json_mode: bool = True,
        timeout_s: float = 600.0,
        api_key: Optional[str] = None,
        thinking: bool = True,
        claude: Any = None,
        spend: Any = None,
    ) -> None:
        # claude: a relay.claude.Claude (provider = "anthropic"); endpoint, key, thinking and json_mode are then
        # unused. spend: a relay.claude.Spend shared by the run's agents; past its budget calls fail.
        self.claude = claude
        self.spend = spend
        self.endpoint = endpoint.rstrip("/") + "/chat/completions"
        self.name = name
        self.agent = agent
        self.store = store
        self.run = run
        self.max_tokens = max_tokens
        self.temperature = temperature
        self.json_mode = json_mode
        self.timeout_s = timeout_s
        self.api_key = api_key if api_key is not None else os.environ.get("RELAY_MODEL_KEY", "")
        self.thinking = thinking

    def __call__(self, messages: List[Dict[str, str]], ctx: Dict[str, Any]) -> str:
        if self.claude is not None:
            return self._call_claude(messages)
        body: Dict[str, Any] = {
            "model": self.name,
            "messages": messages,
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "stream": False,
            "chat_template_kwargs": {"enable_thinking": self.thinking},
        }
        if self.json_mode:
            body["response_format"] = JSON_FORMAT
        req = urllib.request.Request(self.endpoint, data=json.dumps(body).encode("utf-8"), method="POST")
        req.add_header("Content-Type", "application/json")
        if self.api_key:
            req.add_header("Authorization", "Bearer " + self.api_key)
        t0 = time.time()
        call_id = self.store.model_call_start(self.run, self.agent, 1, t0) if self.store else None
        if call_id is not None:
            self.store.model_call_update(call_id, started=t0, status="running")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout_s) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("the response is not a JSON object")
        except Exception as e:
            if call_id is not None:
                self.store.model_call_update(call_id, ended=time.time(), status="error", error=str(e)[:300])
            raise ModelError(f"{type(e).__name__}: {e}"[:500]) from e
        usage = data.get("usage") or {}
        if call_id is not None:
            self.store.model_call_update(
                call_id, ended=time.time(), status="ok",
                prompt_tokens=usage.get("prompt_tokens"), completion_tokens=usage.get("completion_tokens"),
            )
        return _content(data)

    def _call_claude(self, messages: List[Dict[str, str]]) -> str:
        if self.spend is not None and self.spend.exhausted():
            raise ModelError(f"the simulation's model budget (${self.spend.budget_usd:.2f}) is spent")
        t0 = time.time()
        call_id = self.store.model_call_start(self.run, self.agent, 1, t0) if self.store else None
        if call_id is not None:
            self.store.model_call_update(call_id, started=t0, status="running")
        from .claude import record_fields  # noqa: PLC0415

        try:
            data, cost = self.claude(messages, self.max_tokens)
        except Exception as e:
            billed = float(getattr(e, "cost_usd", 0.0) or 0.0)  # a refusal or a cut-off answer is still billed
            usage_e = getattr(e, "usage", None) or {}
            if self.spend is not None:
                self.spend.add(billed, usage_e)
            if call_id is not None:
                self.store.model_call_update(call_id, ended=time.time(), status="error", error=str(e)[:300],
                                             **(record_fields(usage_e, billed) if usage_e else {}))
            raise ModelError(f"{type(e).__name__}: {e}"[:500]) from e
        usage = data.get("usage") or {}
        if self.spend is not None:
            self.spend.add(cost, usage.get("claude"))
        if call_id is not None:
            self.store.model_call_update(
                call_id, ended=time.time(), status="ok",
                prompt_tokens=usage.get("prompt_tokens"), completion_tokens=usage.get("completion_tokens"),
                **record_fields(usage.get("claude") or {}, cost),
            )
        return _content(data)
