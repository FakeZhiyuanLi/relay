"""Claude through the Anthropic Messages API: the hub's model when `[model] provider = "anthropic"`.

The agents keep speaking the OpenAI-style chat shape they use with oMLX (`messages` in, `choices[0].message.content`
out). This module turns that request into a Messages API call and the answer back into that shape, so nothing on
the machines changes. Only the hub (and `relay sim`) import it, and only they need the `anthropic` package, which
needs Python 3.10 or later: run them from the venv (`.venv/bin/python -m relay ...`). The agents stay stdlib-only.

Credentials: the SDK's own lookup (ANTHROPIC_API_KEY, then ANTHROPIC_AUTH_TOKEN, then the `ant auth login`
profile). relay never reads, prints or stores them.

Money: every call is priced at list price, also a call that ends in an error the API still bills (a refusal, an
answer cut off by max_tokens), and also the declined attempt behind a server-side fallback (usage.iterations).
"""

from __future__ import annotations

import threading
from typing import Any, Dict, List, Optional, Tuple

# USD per million tokens: (input, 5-minute cache write, cache read, output). From the pricing page, 2026-12-22.
# Besides the models relay runs, the models a server-side fallback may answer with.
PRICES: Dict[str, Tuple[float, float, float, float]] = {
    "claude-opus-5-6": (4.00, 5.00, 0.20, 20.00),
    "claude-sonnet-5-6": (2.00, 2.50, 0.10, 10.00),
    "claude-opus-5-5": (4.00, 5.00, 0.20, 20.00),
    "claude-sonnet-5-5": (2.00, 2.50, 0.10, 10.00),
    "claude-fable-5-2": (8.00, 10.00, 0.20, 40.00),
    "claude-fable-5-1": (10.00, 12.50, 0.25, 50.00),
    "claude-fable-5": (10.00, 12.50, 1.00, 50.00),
    "claude-opus-5": (5.00, 6.25, 0.50, 25.00),
    "claude-opus-4-8": (5.00, 6.25, 0.50, 25.00),
    "claude-opus-4-7": (5.00, 6.25, 0.50, 25.00),
    "claude-opus-4-6": (5.00, 6.25, 0.50, 25.00),
    "claude-sonnet-5": (2.00, 2.50, 0.20, 10.00),
    "claude-sonnet-4-6": (3.00, 3.75, 0.30, 15.00),
}
# A model not in the table is charged at the highest of each price, so a budget errs on the safe side.
UNKNOWN_PRICE = tuple(max(p[i] for p in PRICES.values()) for i in range(4))

EFFORTS = ("low", "medium", "high", "xhigh", "max")

# Server-side fallback when a safety classifier declines: the API retries on a model it picks by category.
FALLBACK_BETA = "server-side-fallback-2026-07-01"

USAGE_FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


class ClaudeError(Exception):
    """The call failed or gave no usable text. The message is safe to log: it never holds the prompt or a key.

    cost_usd: what the failed call was still billed (a refusal or a cut-off answer), else 0.
    """

    def __init__(self, msg: str, cost_usd: float = 0.0, usage: Optional[Dict[str, Any]] = None) -> None:
        super().__init__(msg)
        self.cost_usd = cost_usd
        self.usage = usage or {}


def _get(obj: Any, name: str, default: Any = None) -> Any:
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _tokens(u: Any) -> Dict[str, int]:
    return {k: int(_get(u, k, 0) or 0) for k in USAGE_FIELDS}


def price(model: str) -> Tuple[Tuple[float, float, float, float], bool]:
    """(prices, known): an unknown model gets UNKNOWN_PRICE."""
    p = PRICES.get(model)
    return (p, True) if p is not None else (UNKNOWN_PRICE, False)


def cost_usd(model: str, usage: Dict[str, int]) -> float:
    """What a call cost at list price (an unknown model at the highest prices)."""
    (inp, write, read, out), _ = price(model)
    return (
        usage.get("input_tokens", 0) * inp
        + usage.get("cache_creation_input_tokens", 0) * write
        + usage.get("cache_read_input_tokens", 0) * read
        + usage.get("output_tokens", 0) * out
    ) / 1_000_000


def billed(resp: Any, asked: str) -> Tuple[float, Dict[str, Any]]:
    """(cost, summary) for a response: every attempt in usage.iterations at its own model's price, else the
    top-level usage at the model that answered."""
    u = _get(resp, "usage")
    answered = _get(resp, "model") or asked
    top = _tokens(u)
    iterations = _get(u, "iterations") or []
    attempts = [(_get(it, "model") or answered, _tokens(it)) for it in iterations
                if _get(it, "type") in ("message", "fallback_message")]
    if not attempts:
        attempts = [(answered, top)]
    cost = sum(cost_usd(m, t) for m, t in attempts)
    summary = {
        "model": answered,
        **top,
        "unpriced": sorted({m for m, _ in attempts if m not in PRICES}),
        "attempts": len(attempts),
    }
    return cost, summary


def to_request(messages: List[Dict[str, Any]], model: str, max_tokens: int, effort: str) -> Dict[str, Any]:
    """OpenAI-style chat messages -> keyword arguments for `messages.stream`.

    Leading system messages become the top-level system prompt, with a cache breakpoint on it: an agent's
    system prompt (rules, the action schema) is the same on every turn, so later turns read it from the cache.
    A system message after the first user turn is sent as user text (relay's agents never send one).
    """
    system: List[str] = []
    out: List[Dict[str, Any]] = []
    for m in messages:
        if not isinstance(m, dict):
            raise ClaudeError("each message must be an object")
        role, content = m.get("role"), m.get("content")
        if not isinstance(content, str):
            raise ClaudeError("message content must be text")
        if role == "system" and not out:
            system.append(content)
            continue
        if role == "system":
            role, content = "user", "[note] " + content
        if role not in ("user", "assistant"):
            raise ClaudeError(f"unsupported role {str(role)[:20]!r}")
        if out and out[-1]["role"] == role:
            out[-1]["content"] += "\n\n" + content  # the API wants turns to alternate
        else:
            out.append({"role": role, "content": content})
    if not out or out[0]["role"] != "user":
        raise ClaudeError("the conversation must start with a user message")
    if out[-1]["role"] != "user":
        raise ClaudeError("the last message must be from the user (prefill is not supported)")
    req: Dict[str, Any] = {
        "model": model,
        "max_tokens": max_tokens,
        "messages": out,
        "thinking": {"type": "adaptive"},
        "output_config": {"effort": effort},
        "betas": [FALLBACK_BETA],
        "fallbacks": "default",
    }
    if system:
        req["system"] = [{"type": "text", "text": "\n\n".join(system), "cache_control": {"type": "ephemeral"}}]
    return req


def from_response(resp: Any, asked: str) -> Tuple[Dict[str, Any], float]:
    """A Messages API response -> (the OpenAI-style dict the agents read, its cost). Raises ClaudeError, with
    the cost, for a refusal and for an answer cut off before any text."""
    cost, summary = billed(resp, asked)
    stop = _get(resp, "stop_reason")
    if stop == "refusal":
        details = _get(resp, "stop_details")
        category = _get(details, "category") if details is not None else None
        raise ClaudeError(f"the model declined (refusal, category {category or 'none'})", cost, summary)
    text = "".join(_get(b, "text", "") or "" for b in (_get(resp, "content") or []) if _get(b, "type") == "text")
    if not text.strip():
        # Thinking used the whole max_tokens (or nothing came back): a retry at the same limit would likely
        # cut off again, at full price.
        raise ClaudeError(f"no answer text (stop_reason {stop}); raise [model] max_tokens or lower effort",
                          cost, summary)
    return {
        "choices": [{"message": {"role": "assistant", "content": text}, "finish_reason": stop}],
        "usage": {
            # prompt_tokens counts every input token, cached or not, as oMLX's did.
            "prompt_tokens": summary["input_tokens"] + summary["cache_creation_input_tokens"]
            + summary["cache_read_input_tokens"],
            "completion_tokens": summary["output_tokens"],
            "claude": summary,
        },
        "model": summary["model"],
    }, cost


def record_fields(usage: Dict[str, Any], cost: float) -> Dict[str, Any]:
    """Store columns (relay.store MODEL_CALL_COLUMNS) for a call's Claude usage summary."""
    return {
        "model": usage.get("model"),
        "cache_read_tokens": usage.get("cache_read_input_tokens"),
        "cache_write_tokens": usage.get("cache_creation_input_tokens"),
        "cost_usd": round(cost, 6),
    }


class Claude:
    """One client for the process. Callable as `claude(messages, max_tokens) -> (openai_style_dict, cost_usd)`;
    raises ClaudeError (with the cost billed, if any)."""

    def __init__(self, model: str, effort: str = "high", timeout_s: float = 300.0, max_retries: int = 2,
                 client: Any = None) -> None:
        if effort not in EFFORTS:
            raise ValueError(f"effort must be one of {', '.join(EFFORTS)}")
        self.model = model
        self.effort = effort
        if client is None:
            try:
                import anthropic  # noqa: PLC0415 - only the hub and simulations need it
            except ImportError as e:
                raise ClaudeError(
                    "provider = \"anthropic\" needs the anthropic package (Python 3.10+): "
                    "run relay from the venv, .venv/bin/python -m relay ..."
                ) from e
            # Streaming: timeout_s bounds each wait for the next piece, not the whole answer, so a long
            # thinking turn is not cut off (and retried, and billed again) at a fixed total time.
            client = anthropic.Anthropic(timeout=anthropic.Timeout(float(timeout_s), connect=10.0),
                                         max_retries=max_retries)
        self.client = client

    def __call__(self, messages: List[Dict[str, Any]], max_tokens: int) -> Tuple[Dict[str, Any], float]:
        req = to_request(messages, self.model, max_tokens, self.effort)
        try:
            with self.client.beta.messages.stream(**req) as stream:
                resp = stream.get_final_message()
        except Exception as e:  # the SDK's typed errors; their text names the status, never the key
            status = getattr(e, "status_code", None)
            raise ClaudeError(f"{type(e).__name__}" + (f" (HTTP {status})" if status else "") + f": {str(e)[:200]}") from e
        return from_response(resp, self.model)


class Spend:
    """Running cost of one hub run or simulation batch, with an optional cap. Thread-safe."""

    def __init__(self, budget_usd: float = 0.0, spent_usd: float = 0.0) -> None:
        self.budget_usd = float(budget_usd)
        self.spent_usd = float(spent_usd)
        self.unpriced_calls = 0
        self._lock = threading.Lock()

    def exhausted(self) -> bool:
        with self._lock:
            return self.budget_usd > 0 and self.spent_usd >= self.budget_usd

    def add(self, cost: float, usage: Optional[Dict[str, Any]] = None) -> None:
        with self._lock:
            self.spent_usd += float(cost or 0.0)
            if usage and usage.get("unpriced"):
                self.unpriced_calls += 1
