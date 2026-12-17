"""The relay command: serve, tokens, status, approve, answer, stop, post."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import signal
import sys
import threading
import time
from typing import Any, Dict, List, Optional

from . import __version__
from .channel import Channel, ConfigMismatch, new_run_name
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
    run = pick_run(store, args.run, args.new_run)
    channel = Channel(cfg, store, run, config_text=config_text)
    hub = Hub(cfg, channel, Tokens.load(cfg.hub.tokens))
    host, port = _split_listen(args.listen or cfg.hub.listen)
    bound = hub.serve(host, port)
    print(f"relay {__version__}: run {run} on http://{bound[0]}:{bound[1]} ({channel.last_id} messages replayed)", flush=True)
    done = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    signal.signal(signal.SIGINT, lambda *_: done.set())
    done.wait()
    hub.shutdown()  # closes the channel first: a post in progress finishes, new ones get 503
    store.close()
    return 0


def pick_run(store: Store, named: Optional[str], new: bool) -> str:
    """The run to serve: the named one, a new one, or (by default) the latest one, so a restart resumes."""
    if named:
        return named
    if new:
        return new_run_name()
    return store.latest_run() or new_run_name()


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
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(raw, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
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
    for h in st.get("helps") or [{"id": x} for x in st["help_open"]]:
        if h.get("reason") in ("overdue", "timeout", "no_checker"):
            print(f"  help {h['id']} ({h['reason']}, {h.get('machine')}): relay answer {h['id']} \"...\" --decision wait|skip")
        else:
            print(f"  help {h['id']}" + (f" ({h['reason']})" if h.get("reason") else "") + f": relay answer {h['id']} \"...\"")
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
    data = {"decision": args.decision} if args.decision else None
    out = _client(args, "person").send("answer", ["all"], re=args.help_id, body=args.text, data=data)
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


def _say(line: str, stream=None) -> None:
    """A line (on stderr unless told) that never ends the agent: a closed pipe or terminal only loses the line,
    and is never mistaken for a hub failure."""
    try:
        print(line, file=stream or sys.stderr, flush=True)
    except (BrokenPipeError, OSError):
        pass


def cmd_agent(args: argparse.Namespace) -> int:
    """Run one machine's agent against the hub until the run is finished or stopped."""
    import time as _time

    from .agent import Agent
    from .drivers import RealDriver
    from .llm import HubModel
    from .scripted import ScriptedModel

    cfg = load(args.config)
    if args.machine not in cfg.names:
        print(f"relay: {args.machine} is not a machine in the config", file=sys.stderr)
        return 2
    if cfg.services:
        # The real driver cannot start a service copy or check one; an agent asked to would crash mid-run.
        print("relay: [[service]] entries are for the simulation only; the real driver cannot move services",
              file=sys.stderr)
        return 2
    with open(expand(args.token_file), "r", encoding="utf-8") as f:
        token = f.read().strip()
    host, port = _split_listen(cfg.hub.listen)
    client = HubClient(args.hub or f"http://{host}:{port}", token, timeout=90)
    driver = RealDriver(args.machine, cfg, dry_run=not args.for_real)
    model = ScriptedModel(args.scripted) if args.scripted else HubModel(client)
    mode = "FOR REAL" if args.for_real else "dry run"
    agent = None
    errors = 0
    while True:
        try:
            if agent is None:  # the hub may not be up yet (or restarting): retry like any later call
                agent = Agent(args.machine, cfg, client, driver, model)
                _say(f"relay agent {args.machine} ({mode}): {len(agent.inbox)} messages replayed", sys.stdout)
            st = client.state()
            if st["stopped"] or all(p in ("done", "skipped") for p in st["phases"].values()):
                agent._close_if_done(st)  # this machine's change, if its check passed last
                _say(f"relay agent {args.machine}: run {'stopped' if st['stopped'] else 'finished'}", sys.stdout)
                return 0
            rec = agent.step(wait=args.wait)
            errors = 0
            if args.verbose or rec["action"] != "wait":
                _say(json.dumps({k: rec.get(k) for k in ("action", "args", "why", "accepted", "refused", "tries")}), sys.stdout)
        except (HubError, OSError) as e:
            if isinstance(e, HubError) and e.status in (401, 403):
                _say(f"relay agent {args.machine}: the hub refused this token ({e}); not retrying")
                return 3
            errors += 1
            _say(f"relay agent {args.machine}: {e}; retrying")
            _time.sleep(min(60, 2 ** min(errors, 6)))


def cmd_report(args: argparse.Namespace) -> int:
    from .report import render

    cfg = load(args.config)
    store = Store(args.db or cfg.hub.db)
    run = args.run or store.latest_run()
    if not run:
        print("no runs in the database", file=sys.stderr)
        return 1
    page = render(cfg, store, run, reasoning=cfg.console.reasoning, model_name=cfg.model.name)
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(page)
    print(f"wrote {args.out} for run {run}")
    return 0


def _revision() -> str:
    """The checkout's commit, with "+" if it has changes; "" outside a git checkout."""
    import subprocess

    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        rev = subprocess.run(["git", "-C", here, "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                             timeout=5).stdout.strip()
        dirty = subprocess.run(["git", "-C", here, "status", "--porcelain", "--", "relay"], capture_output=True,
                               text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    return rev + ("+" if rev and dirty else "")


def _first_model(endpoint: str, key: str = "") -> str:
    """The endpoint's first model, when neither --model-name nor the config names one."""
    import urllib.request

    req = urllib.request.Request(endpoint.rstrip("/") + "/models")
    if key:
        req.add_header("Authorization", "Bearer " + key)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read().decode("utf-8"))["data"][0]["id"]
    except (OSError, ValueError, KeyError, IndexError) as e:
        raise SystemExit(f"relay: no model name given and {endpoint}/models did not name one: {e}")


def cmd_sim(args: argparse.Namespace) -> int:
    from .llm import DirectModel
    from .scripted import ScriptedModel
    from .simrun import run_sim

    store = Store(args.db) if args.db else Store(":memory:")
    results = []
    for i in range(args.runs):
        run = f"sim-{args.scenario}-{args.model}-{i + 1}" + (f"-{args.tag}" if args.tag else "")
        if store.messages(run, limit=1):
            # Running again under the same name would resume the finished log and print a false summary.
            raise SystemExit(f"relay: run {run} is already in {args.db}; give another --tag or --db")
        name = args.model
        if args.model == "scripted":
            factory = lambda m: ScriptedModel(args.scenario)  # noqa: E731
        else:
            cfg = load(args.config) if os.path.exists(expand(args.config)) else None
            endpoint = args.endpoint or (cfg.model.endpoint if cfg else "http://127.0.0.1:8000/v1")
            mc = cfg.model if cfg else None
            key = os.environ.get(mc.api_key_env if mc else "RELAY_MODEL_KEY", "")
            name = args.model_name or (cfg.model.name if cfg else "") or _first_model(endpoint, key)
            factory = lambda m, run=run: DirectModel(  # noqa: E731
                endpoint, name, m, store=store, run=run, api_key=key,
                max_tokens=mc.max_tokens if mc else 2048, json_mode=mc.json_mode if mc else True,
                thinking=mc.thinking if mc else True)
        concurrency = args.concurrency if args.concurrency is not None else (5 if args.model == "llm" else 1)
        seed = args.seed if args.seed is not None else (None if args.model == "llm" else (i if concurrency > 1 else None))

        def progress(step: int, t: float, phases: Dict[str, str], run: str = run) -> None:
            if args.progress:
                print(f"  {run} round {step} {time.strftime('%H:%M:%S', time.gmtime(t))} "
                      + " ".join(f"{k}={v}" for k, v in phases.items()), file=sys.stderr, flush=True)

        res = run_sim(args.scenario, factory, store=store, run=run, max_steps=args.max_steps,
                      concurrency=concurrency, seed=seed, max_turns=args.max_turns, max_wall_s=args.max_wall_s,
                      on_round=progress)
        if args.report:
            from .report import render
            from .simrun import scenario_config_text
            from .config import loads as _loads

            os.makedirs(args.report, exist_ok=True)
            path = os.path.join(args.report, f"{run}.html")
            with open(path, "w", encoding="utf-8") as f:
                f.write(render(_loads(scenario_config_text(args.scenario)), store, run, reasoning="full",
                               model_name=name,
                               title=f"Simulated patch day: {args.scenario}", note="Simulation · scripted machines"))
        out = res.to_dict()
        out.pop("events")
        # What produced the run, so batches can be compared later (the key itself is never recorded).
        out["harness"] = {"model": name, "seed": seed, "concurrency": concurrency, "revision": _revision(),
                          "max_tokens": mc.max_tokens if args.model == "llm" and mc else None}
        results.append(out)
        print(json.dumps(out) if args.json else
              f"{run}: {res.outcome} in {res.steps} steps, {res.sim_seconds:.0f} sim-s, {res.messages} messages, "
              f"order {' > '.join(res.order)}, helps {res.helps}, timeouts {res.timeouts}, rollbacks {res.rollbacks}, "
              f"interventions {len(res.interventions)}, invalid answers {res.invalid_answers}, "
              f"model turns {res.model_turns} (skipped {res.skipped_turns}, lost {res.lost_decisions}), "
              f"jobs {res.jobs}, {res.wall_seconds:.0f} s" + (f", stopped by {res.stop_reason}" if res.stop_reason else ""),
              flush=True)
    # A day that skipped a machine the person gave up on ("partial") ended as designed.
    return 0 if all(r["outcome"] in ("done", "partial") for r in results) else 1


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="relay", description="Local agents that patch a homelab together.")
    p.add_argument("--version", action="version", version=f"relay {__version__}")
    p.add_argument("--config", default=os.environ.get("RELAY_CONFIG", "relay.toml"))
    p.add_argument("--hub", help="hub URL (default: from the config)")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="run the hub")
    s.add_argument("--run", help="serve this run (created if new, resumed if it exists)")
    s.add_argument("--new-run", action="store_true", help="start a new run (default: resume the latest run)")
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
    s.add_argument("--decision", choices=["wait", "skip"],
                   help="for a machine that is late or did not act in time: wait longer, or skip it for today")
    s.set_defaults(func=cmd_answer)

    s = sub.add_parser("stop", help="halt every agent")
    s.add_argument("--reason")
    s.set_defaults(func=cmd_stop)

    s = sub.add_parser("post", help="post a message as an agent (for testing)")
    s.add_argument("--as", dest="as_", required=True, help="machine name, or person")
    s.add_argument("message", help="the message as JSON")
    s.set_defaults(func=cmd_post)

    s = sub.add_parser("sim", help="run a simulated patch day")
    s.add_argument("--scenario", default="clean")
    s.add_argument("--model", choices=["scripted", "llm"], default="scripted")
    s.add_argument("--endpoint", help="model endpoint (default: [model] endpoint)")
    s.add_argument("--model-name", help="model name (default: [model] name)")
    s.add_argument("--runs", type=int, default=1)
    s.add_argument("--max-steps", type=int, default=3000)
    s.add_argument("--db", help="keep the runs in this SQLite file (default: in memory)")
    s.add_argument("--tag", help="added to each run's name")
    s.add_argument("--json", action="store_true")
    s.add_argument("--report", metavar="DIR", help="write each run's report page into DIR")
    s.add_argument("--concurrency", type=int, help="agents asked at once per round (default: 5 with llm, 1 scripted)")
    s.add_argument("--seed", type=int, help="carry out concurrent answers in a seeded order instead of arrival order")
    s.add_argument("--max-turns", type=int, default=0, help="end a run after this many model turns (0: no limit)")
    s.add_argument("--max-wall-s", type=float, default=0.0, help="end a run after this many real seconds (0: no limit)")
    s.add_argument("--progress", action="store_true", help="print each round's phases to stderr")
    s.set_defaults(func=cmd_sim)

    s = sub.add_parser("agent", help="run one machine's agent against the hub")
    s.add_argument("--machine", required=True)
    s.add_argument("--token-file", required=True, help="a file holding this agent's token")
    s.add_argument("--for-real", action="store_true", help="apply, reboot and roll back through relay-priv (default: dry run)")
    s.add_argument("--scripted", metavar="SCENARIO", help="use the scripted model instead of the hub's model")
    s.add_argument("--wait", type=float, default=25.0, help="longest wait for a new message, in seconds")
    s.add_argument("--verbose", action="store_true")
    s.set_defaults(func=cmd_agent)

    s = sub.add_parser("report", help="write a run's report page")
    s.add_argument("--run", help="run name (default: the latest)")
    s.add_argument("--db", help="SQLite file (default: [hub] db)")
    s.add_argument("--out", default="report.html")
    s.set_defaults(func=cmd_report)

    args = p.parse_args(argv)
    try:
        return int(args.func(args))
    except (ConfigError, FileNotFoundError, ConfigMismatch, ValueError) as e:
        print(f"relay: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
