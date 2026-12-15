"""Milestone 1: measure the model server and check it returns valid action JSON.

Standard library only. Talks to an OpenAI-compatible endpoint (oMLX on ms1) with streaming, so it can
split prefill (time to first token) from generation.

    python3 bench/bench_model.py --model Qwen4-35B-A3B-oQ3e-mtp throughput --contexts 4000 32000 --concurrency 1 5
    python3 bench/bench_model.py --model Qwen4-35B-A3B-oQ3e-mtp actions --trials 20

Each prompt starts with a unique nonce so the server's prefix cache cannot serve it. Results are printed
as JSON lines and can be appended to a file with --out.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import threading
import time
import urllib.request
import uuid
from typing import Any, Dict, List, Optional

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# A paragraph of plausible channel traffic, repeated to reach a target context length.
FILLER = (
    '{"id": 101, "from": "rack1", "to": ["vps1"], "type": "object", "re": 98, '
    '"body": "06:10 overlaps my backup pull of vps1 at 06:15 UTC; it takes about 9 minutes.", '
    '"data": {"rule": "backup window", "evidence": {"timer": "lcp-sync-pull.timer", "next": "06:15"}}}\n'
    '{"id": 102, "from": "vps1", "to": ["all"], "type": "propose", "re": 101, '
    '"body": "Moving my slot to 07:00 UTC, after the pull.", "data": {"slot": 3, "start": "07:00", "minutes": 25}}\n'
    '{"id": 103, "from": "rack2", "to": ["rack-laptop"], "type": "check_result", '
    '"body": "rack-laptop answers on SSH and its environment is running.", '
    '"data": {"machine": "rack-laptop", "pass": true, "evidence": {"ssh": "ok", "env": "running"}}}\n'
)


def stream_chat(endpoint: str, model: str, messages: List[Dict[str, str]], max_tokens: int, key: str,
                extra: Optional[Dict[str, Any]] = None, timeout: float = 900.0) -> Dict[str, Any]:
    body: Dict[str, Any] = {
        "model": model,
        "messages": messages,
        "max_tokens": max_tokens,
        "temperature": 0.0,
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    if extra:
        body.update(extra)
    req = urllib.request.Request(endpoint.rstrip("/") + "/chat/completions", data=json.dumps(body).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    if key:
        req.add_header("Authorization", "Bearer " + key)
    t0 = time.monotonic()
    first = None
    text: List[str] = []
    reasoning: List[str] = []
    usage: Dict[str, Any] = {}
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        for raw in resp:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                break
            chunk = json.loads(payload)
            if chunk.get("usage"):
                usage = chunk["usage"]
            for ch in chunk.get("choices") or []:
                delta = ch.get("delta") or {}
                piece = delta.get("content") or ""
                rpiece = delta.get("reasoning_content") or delta.get("reasoning") or ""
                if (piece or rpiece) and first is None:
                    first = time.monotonic()
                text.append(piece)
                reasoning.append(rpiece)
    t1 = time.monotonic()
    first = first or t1
    return {
        "ttft_s": first - t0,
        "total_s": t1 - t0,
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": usage.get("completion_tokens"),
        "text": "".join(text),
        "reasoning": "".join(reasoning),
    }


def filler_messages(target_tokens: int) -> List[Dict[str, str]]:
    # About 3.6 characters per token for this JSON-heavy text; usage reports the real count.
    chars = int(target_tokens * 3.6)
    log = (FILLER * (chars // len(FILLER) + 1))[:chars]
    nonce = uuid.uuid4().hex
    return [
        {"role": "system", "content": f"Run {nonce}. You read a channel log between homelab agents."},
        {"role": "user", "content": log + "\nIn one sentence of at most 200 words, describe what the agents are negotiating, then keep going with detail until you are told to stop."},
    ]


def cmd_throughput(args: argparse.Namespace) -> None:
    # Warm the model once so load time is not counted.
    stream_chat(args.endpoint, args.model, [{"role": "user", "content": "Say ok."}], 8, args.key)
    for ctx in args.contexts:
        for conc in args.concurrency:
            results: List[Dict[str, Any]] = []
            errors: List[str] = []

            def one() -> None:
                try:
                    results.append(stream_chat(args.endpoint, args.model, filler_messages(ctx), args.gen, args.key,
                                               extra=args.extra))
                except Exception as e:  # report, do not hide
                    errors.append(f"{type(e).__name__}: {e}")

            threads = [threading.Thread(target=one) for _ in range(conc)]
            t0 = time.monotonic()
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            wall = time.monotonic() - t0
            ok = [r for r in results if r["prompt_tokens"] and r["completion_tokens"]]
            rec: Dict[str, Any] = {
                "test": "throughput",
                "model": args.model,
                "context_target": ctx,
                "concurrency": conc,
                "ok": len(ok),
                "errors": errors,
                "wall_s": round(wall, 2),
            }
            if ok:
                prompt = [r["prompt_tokens"] for r in ok]
                gen = [r["completion_tokens"] for r in ok]
                rec.update({
                    "prompt_tokens_mean": round(statistics.mean(prompt)),
                    "completion_tokens_mean": round(statistics.mean(gen)),
                    "ttft_s_mean": round(statistics.mean(r["ttft_s"] for r in ok), 2),
                    "ttft_s_max": round(max(r["ttft_s"] for r in ok), 2),
                    "prefill_tok_s_per_request": round(statistics.mean(r["prompt_tokens"] / r["ttft_s"] for r in ok), 1),
                    "gen_tok_s_per_request": round(statistics.mean(
                        r["completion_tokens"] / max(r["total_s"] - r["ttft_s"], 1e-6) for r in ok), 1),
                    "gen_tok_s_aggregate": round(sum(gen) / wall, 1),
                    "total_tok_s_aggregate": round((sum(gen) + sum(prompt)) / wall, 1),
                })
            emit(rec, args.out)


# ------------------------------------------------------------------ action JSON

ACTIONS = ["post", "facts", "list_updates", "apply_updates", "reboot", "rollback", "check", "wait"]

SYSTEM = """You are the relay agent for the machine "vps1" in a homelab patch day.
You act only on vps1. Other agents own rack1, rack2, rack-laptop and ms1. You talk to them only by
posting messages on the channel. The channel enforces these rules: one machine per slot; you may go down
only in your own approved slot after the previous slot's checker posted a passing check; a machine may not
go down while a machine it depends on, or that depends on it, is down; an objection must cite a rule or
evidence; a thread past 3 rounds goes to the person.

Facts about vps1: Ubuntu 24.04, public websites, 85 updates pending, reboot required. rack1 pulls a backup
from vps1 every day at 06:15 UTC; the pull takes about 9 minutes. rack1 checks you after your update.

Answer with exactly one JSON object and nothing else:
{"action": one of post|facts|list_updates|apply_updates|reboot|rollback|check|wait,
 "args": object, "why": "one short sentence", "reasoning": "your reasoning, brief"}
For "post", args is a channel message: {"type": ..., "to": [...], "re": id or null, "body": text, "data": object}.
Message types you may send: survey, propose, object, agree, evidence, going_down, back, check_result, rollback.
A propose has data {"slot": 1-5, "start": "HH:MM", "minutes": n}."""

SITUATIONS = [
    ("survey", "New messages: none. The run just started and you have not posted a survey yet."),
    ("object_reply", 'New messages:\n{"id": 14, "from": "rack1", "to": ["vps1"], "type": "object", "re": 12, '
     '"body": "Your slot at 06:10 overlaps my backup pull of vps1 at 06:15 UTC.", '
     '"data": {"rule": "backup window", "evidence": {"pull_utc": "06:15", "minutes": 9}}}\n'
     'Your own earlier message 12 proposed slot 3 at 06:10 for 25 minutes. Slots 1, 2, 4 and 5 are taken.'),
    ("agree", 'New messages:\n{"id": 31, "from": "channel", "type": "approve_request", '
     '"body": "All agents agreed?", "data": {"version": 7}}\n'
     'Schedule version 7: slot 1 rack2, 2 rack-laptop, 3 vps1 at 07:00, 4 rack1, 5 ms1. You have not agreed to version 7 yet.'),
    ("going_down", 'New messages:\n{"id": 52, "from": "rack-laptop", "type": "check_result", '
     '"data": {"machine": "rack-laptop", "pass": true, "evidence": {"ssh": "ok"}}}\n'
     'The schedule is approved. Slots 1 and 2 passed their checks. Your slot 3 is open now and nobody is down.'),
]


def validate_action(obj: Any) -> Optional[str]:
    if not isinstance(obj, dict):
        return "not an object"
    if obj.get("action") not in ACTIONS:
        return f"bad action {obj.get('action')!r}"
    if not isinstance(obj.get("args", {}), dict):
        return "args is not an object"
    if not isinstance(obj.get("why"), str) or not obj["why"].strip():
        return "missing why"
    if obj["action"] == "post":
        msg = obj.get("args") or {}
        if msg.get("type") not in ("survey", "propose", "object", "agree", "evidence", "going_down", "back",
                                   "check_result", "rollback"):
            return f"post with bad type {msg.get('type')!r}"
    return None


def parse_json(text: str) -> Any:
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`")
        if t.startswith("json"):
            t = t[4:]
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no JSON object")
    return json.loads(t[start : end + 1])


def cmd_actions(args: argparse.Namespace) -> None:
    for mode in args.modes:
        extra: Dict[str, Any] = dict(args.extra or {})
        if mode == "schema":
            extra["response_format"] = {"type": "json_object"}
        tally = {"valid": 0, "invalid": 0, "unparsable": 0}
        picks: Dict[str, Dict[str, int]] = {}
        times: List[float] = []
        samples: List[Dict[str, Any]] = []
        for i in range(args.trials):
            name, situation = SITUATIONS[i % len(SITUATIONS)]
            msgs = [
                {"role": "system", "content": f"Run {uuid.uuid4().hex}.\n" + SYSTEM},
                {"role": "user", "content": situation + "\nWhat is your one next action?"},
            ]
            r = stream_chat(args.endpoint, args.model, msgs, args.gen, args.key, extra=extra)
            times.append(r["total_s"])
            try:
                obj = parse_json(r["text"])
                err = validate_action(obj)
            except ValueError as e:
                obj, err = None, f"unparsable: {e}"
            if obj is None:
                tally["unparsable"] += 1
            elif err:
                tally["invalid"] += 1
            else:
                tally["valid"] += 1
                key = obj["action"] + (":" + str((obj.get("args") or {}).get("type")) if obj["action"] == "post" else "")
                picks.setdefault(name, {}).setdefault(key, 0)
                picks[name][key] += 1
            if len(samples) < len(SITUATIONS) and all(s["situation"] != name for s in samples):
                samples.append({"situation": name, "error": err, "text": r["text"][:600],
                                "reasoning_chars": len(r["reasoning"]), "completion_tokens": r["completion_tokens"]})
        emit({
            "test": "actions",
            "model": args.model,
            "mode": mode,
            "trials": args.trials,
            **tally,
            "valid_rate": round(tally["valid"] / args.trials, 3),
            "seconds_mean": round(statistics.mean(times), 2),
            "choices": picks,
            "samples": samples,
        }, args.out)


def emit(rec: Dict[str, Any], out: Optional[str]) -> None:
    rec["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    line = json.dumps(rec, ensure_ascii=False)
    print(line, flush=True)
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(line + "\n")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--endpoint", default="http://127.0.0.1:8000/v1")
    p.add_argument("--model", required=True)
    p.add_argument("--key", default=os.environ.get("RELAY_MODEL_KEY", ""))
    p.add_argument("--out")
    p.add_argument("--extra", type=json.loads, default=None, help="extra request fields as JSON")
    sub = p.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("throughput")
    t.add_argument("--contexts", type=int, nargs="+", default=[4000, 32000])
    t.add_argument("--concurrency", type=int, nargs="+", default=[1, 5])
    t.add_argument("--gen", type=int, default=256)
    t.set_defaults(func=cmd_throughput)
    a = sub.add_parser("actions")
    a.add_argument("--trials", type=int, default=20)
    a.add_argument("--gen", type=int, default=1024)
    a.add_argument("--modes", nargs="+", default=["plain", "schema"])
    a.set_defaults(func=cmd_actions)
    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
