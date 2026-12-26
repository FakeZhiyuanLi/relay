"""Calls Claude for the hub on j8 (hubs/j8/), which starts this program: `python -m relay.model_helper MODEL EFFORT TIMEOUT_S`.

Each line on stdin is `NUMBER {"messages": [...], "max_tokens": n}`, each line on stdout `NUMBER {"data", "cost", "record"}` or
`NUMBER {"error", "cost", "record"}`, in any order. The sign-in stays here, in Anthropic's library (relay/claude.py): the hub sees
answers and prices only. It decides nothing: who may call, and whether there is money left, is the hub's.
"""

from __future__ import annotations

import json
import sys
import threading
from typing import Any, Callable, Dict, Optional, TextIO

from .claude import Claude, ClaudeError, record_fields


def answer(claude: Any, question: Dict[str, Any]) -> Dict[str, Any]:
    try:
        data, cost = claude(question["messages"], int(question["max_tokens"]))
    except ClaudeError as e:  # a refusal or a cut-off answer is still billed
        return {"error": str(e), "cost": e.cost_usd, "record": record_fields(e.usage, e.cost_usd) if e.usage else {}, **_unpriced(e.usage)}
    except Exception as e:  # noqa: BLE001 - the agent's lost turn, not the hub's; the text could hold more than it should
        return {"error": f"the call failed: {type(e).__name__}", "cost": 0.0, "record": {}}
    usage = (data.get("usage") or {}).get("claude") or {}
    return {"data": data, "cost": cost, "record": record_fields(usage, cost), **_unpriced(usage)}


def _unpriced(usage: Any) -> Dict[str, bool]:
    return {"unpriced": True} if usage and usage.get("unpriced") else {}


def serve(claude: Any, questions: TextIO, out: TextIO, more: Optional[Dict[str, Callable[[Dict[str, Any]], Dict[str, Any]]]] = None) -> None:
    """`more`: what answers a question that has "op" (relay/hub_helper.py)."""
    lock = threading.Lock()

    def work(number: str, text: str) -> None:
        question = json.loads(text)
        if "op" in question:
            try:
                result = (more or {})[question["op"]](question)
            except Exception as e:  # noqa: BLE001 - that one request fails, not the helper
                result = {"error": f"{question['op']} failed: {type(e).__name__}"}
        else:
            result = answer(claude, question)
        line = f"{number} {json.dumps(result)}\n"
        with lock:
            out.write(line)
            out.flush()

    for line in questions:  # until the hub ends
        number, _, text = line.partition(" ")
        threading.Thread(target=work, args=(number, text), daemon=True).start()


if __name__ == "__main__":
    model, effort, timeout_s = sys.argv[1:4]
    serve(Claude(model, effort, float(timeout_s), max_retries=1), sys.stdin, sys.stdout)
