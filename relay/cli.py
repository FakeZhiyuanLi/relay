"""The relay command: serve, tokens, status, approve, answer, stop, post."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import signal
import sys
import threading
from typing import Any, Dict, List, Optional

from . import __version__
from .channel import Channel, new_run_name
from .client import HubClient, HubError
from .config import ConfigError, expand, load
from .hub import Hub, Tokens
from .store import Store


def _split_listen(listen: str) -> tuple:
    host, _, port = listen.rpartition(":")
    return host or "127.0.0.1", int(port)


def _tokens_raw(path: str) -> Dict[str, Any]:
    with open(expand(path), "r", encoding="utf-8") as f:
        return json.load(f)


def _client(args: argparse.Namespace, who: str) -> HubClient:
    cfg = load(args.config)
    raw = _tokens_raw(cfg.hub.tokens)
    token = raw["person"] if who == "person" else raw["agents"][who]
    host, port = _split_listen(cfg.hub.listen)
    url = args.hub or f"http://{host}:{port}"
    return HubClient(url, token)


def cmd_serve(args: argparse.Namespace) -> int:
    cfg = load(args.config)
    with open(expand(args.config), "r", encoding="utf-8") as f:
        config_text = f.read()
    store = Store(args.db or cfg.hub.db)
    run = args.run or new_run_name()
    channel = Channel(cfg, store, run, config_text=config_text)
    hub = Hub(cfg, channel, Tokens.load(cfg.hub.tokens))
    host, port = _split_listen(args.listen or cfg.hub.listen)
    bound = hub.serve(host, port)
    print(f"relay {__version__}: run {run} on http://{bound[0]}:{bound[1]} ({channel.last_id} messages replayed)", flush=True)
    done = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    signal.signal(signal.SIGINT, lambda *_: done.set())
    done.wait()
    hub.shutdown()
    store.close()
    return 0


def cmd_tokens(args: argparse.Namespace) -> int:
    cfg = load(args.config)
    path = expand(cfg.hub.tokens)
    if os.path.exists(path) and not args.force:
        print(f"{path} exists; pass --force to replace it", file=sys.stderr)
        return 1
    raw = {
        "agents": {m: secrets.token_urlsafe(24) for m in cfg.names},
        "person": secrets.token_urlsafe(24),
        "console": secrets.token_urlsafe(24),
    }
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(raw, f, indent=2)
    print(f"wrote {path} (mode 0600) with tokens for {', '.join(cfg.names)}, the person and the console")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    st = _client(args, "person").state()
    if args.json:
        print(json.dumps(st, indent=2))
        return 0
    print(f"run {st['run']}  schedule v{st['version']}  approved: {st['approved'] or 'no'}  open slot: {st['open_slot']}")
    for row in st["schedule"]:
        m = row["machine"]
        print(f"  slot {row['slot']}: {m:<12} {st['phases'][m]:<15} start {row['start'] or '-'}  sent {st['sent'][m]}")
    unscheduled = [m for m in st["phases"] if m not in {r['machine'] for r in st['schedule']}]
    for m in unscheduled:
        print(f"  no slot: {m:<12} {st['phases'][m]}")
    if st["help_open"]:
        print("  help waiting: " + ", ".join(str(h) for h in st["help_open"]))
    if st["stopped"]:
        print("  STOPPED")
    return 0


def cmd_approve(args: argparse.Namespace) -> int:
    try:
        out = _client(args, "person").approve(args.version, args.note or "")
    except HubError as e:
        print(f"not approved: {e.message}", file=sys.stderr)
        return 1
    print(f"approved schedule version {args.version} (message {out['message']['id']})")
    return 0


def cmd_answer(args: argparse.Namespace) -> int:
    out = _client(args, "person").send("answer", ["all"], re=args.help_id, body=args.text)
    print(json.dumps(out["message"], indent=2))
    return 0 if out["accepted"] else 1


def cmd_stop(args: argparse.Namespace) -> int:
    out = _client(args, "person").send("stop", ["all"], body=args.reason or "Stopped by the person.")
    print(f"stopped (message {out['message']['id']})")
    return 0


def cmd_post(args: argparse.Namespace) -> int:
    msg = json.loads(args.message)
    try:
        out = _client(args, args.as_).post(msg)
    except HubError as e:
        print(e, file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2))
    return 0 if out["accepted"] else 1


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="relay", description="Local agents that patch a homelab together.")
    p.add_argument("--version", action="version", version=f"relay {__version__}")
    p.add_argument("--config", default=os.environ.get("RELAY_CONFIG", "relay.toml"))
    p.add_argument("--hub", help="hub URL (default: from the config)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the hub")
    s.add_argument("--run", help="run name (default: the current UTC time); an existing run is resumed")
    s.add_argument("--listen", help="host:port (default: [hub] listen)")
    s.add_argument("--db", help="SQLite file (default: [hub] db)")
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("tokens", help="create the tokens file")
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_tokens)

    s = sub.add_parser("status", help="show the run's state")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("approve", help="approve a schedule version")
    s.add_argument("version", type=int)
    s.add_argument("--note")
    s.set_defaults(func=cmd_approve)

    s = sub.add_parser("answer", help="answer a help message")
    s.add_argument("help_id", type=int)
    s.add_argument("text")
    s.set_defaults(func=cmd_answer)

    s = sub.add_parser("stop", help="halt every agent")
    s.add_argument("--reason")
    s.set_defaults(func=cmd_stop)

    s = sub.add_parser("post", help="post a message as an agent (for testing)")
    s.add_argument("--as", dest="as_", required=True, help="machine name, or person")
    s.add_argument("message", help="the message as JSON")
    s.set_defaults(func=cmd_post)

    args = p.parse_args(argv)
    try:
        return int(args.func(args))
    except (ConfigError, FileNotFoundError) as e:
        print(f"relay: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
