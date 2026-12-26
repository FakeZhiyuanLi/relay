"""The relay command: serve, tokens, status, approve, answer, stop, post, sim, practice."""

from __future__ import annotations

import argparse
import json
import os
import secrets
import signal
import sys
import threading
import time
from typing import Callable, Any, Dict, List, Optional, Tuple

from . import __version__
from .channel import Channel, ConfigMismatch, new_run_name
from .client import HubClient, HubError
from .config import ConfigError, expand, load
from .hub import Hub, Tokens
from .rules import ALLOW_FILE, DECISION_HELPS, allow_file_text, guests_text as rules_guests_text, help_decisions
from .store import Store


def _split_listen(listen: str) -> tuple:
    host, _, port = listen.rpartition(":")
    return host or "127.0.0.1", int(port)


def _tokens_raw(path: str) -> Dict[str, Any]:
    with open(expand(path), "r", encoding="utf-8") as f:
        try:
            raw = json.load(f)
        except ValueError:
            raw = None
    if not isinstance(raw, dict) or not isinstance(raw.get("agents"), dict) or not raw.get("person"):
        raise SystemExit(f"relay: {path} is not a complete tokens file; `relay tokens --force` writes new tokens for "
                         "everyone")
    return raw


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
    if args.j8:
        return _serve_j8(args, cfg, config_text, store, run)
    channel = Channel(cfg, store, run, config_text=config_text)
    hub = Hub(cfg, channel, Tokens.load(cfg.hub.tokens))
    host, port = _split_listen(args.listen or cfg.hub.listen)
    bound = hub.serve(host, port)
    print(f"relay {__version__}: run {run} on http://{bound[0]}:{bound[1]} ({channel.last_id} messages replayed)", flush=True)
    spend = hub.models.spend_view()
    if spend is not None:
        print(f"relay: model {cfg.model.name} through the Anthropic API, effort {cfg.model.effort}, "
              + f"budget ${spend['budget_usd']:.2f} for this run, ${spend['spent_usd']:.2f} spent so far", flush=True)
    if hub.resumed is not None:
        print(f"relay: resumed run {run} (message {hub.resumed['id']}): {hub.resumed['body']}", flush=True)
    done = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: done.set())
    signal.signal(signal.SIGINT, lambda *_: done.set())
    done.wait()
    hub.shutdown()  # closes the channel first: a post in progress finishes, new ones get 503
    store.close()
    return 0


def _stop_signals() -> List[int]:
    """A list that is empty until SIGTERM or SIGINT comes. Not an Event: a loop that waits on one again and again holds its lock for
    a moment each time, and a handler that calls set() in just that moment waits for the lock for ever."""
    done: List[int] = []
    for s in (signal.SIGTERM, signal.SIGINT):
        signal.signal(s, lambda n, _: done.append(n))
    return done


def _serve_j8(args: argparse.Namespace, cfg: Any, config_text: str, store: Store, run: str) -> int:
    from .hub_j8 import J8Hub

    Tokens.load(cfg.hub.tokens)  # the same checks as for the Python hub
    hub = J8Hub(cfg, store, run, _tokens_raw(cfg.hub.tokens), config_text, expand(args.config))
    done = _stop_signals()
    bound = hub.serve(*_split_listen(args.listen or cfg.hub.listen))
    print(f"relay {__version__}: run {run} on http://{bound[0]}:{bound[1]} (the hub on j8; {hub.replayed} messages replayed)", flush=True)
    print(f"relay: model {cfg.model.name} through the Anthropic API, effort {cfg.model.effort}, budget ${cfg.model.budget_usd:.2f} for this run, "
          f"${store.model_cost_usd(run):.2f} spent so far", flush=True)
    if hub.resumed is not None:
        print(f"relay: resumed run {run} (message {hub.resumed['id']}): {hub.resumed['body']}", flush=True)
    while not done:
        time.sleep(0.5)
        hub.check()  # an error, and the end, when the program has ended by itself
    hub.shutdown()
    store.close()
    return 0


def cmd_practice(args: argparse.Namespace) -> int:
    from .practice import practice

    host, port = _split_listen(args.listen)
    stopped = threading.Event()
    for s in (signal.SIGTERM, signal.SIGINT):  # set() from a thread: the main one may hold the event's lock just then (_stop_signals)
        signal.signal(s, lambda *_: threading.Thread(target=stopped.set, daemon=True).start())
    try:
        practice(expand(args.dir), args.scenario, f"{host}:{port}", pace_s=args.pace, stopped=stopped,
                 page_origin=args.page_origin, j8_hub=args.j8_hub and expand(args.j8_hub))
    except ValueError as e:
        raise SystemExit(f"relay: {e}")
    except (OSError, OverflowError) as e:  # OverflowError: no such port number
        raise SystemExit(f"relay: the practice day could not run on {args.listen}: {e}")
    except KeyboardInterrupt:
        pass  # stopped before the day ended
    return 0


def cmd_app_config(args: argparse.Namespace) -> int:
    """Write what the approval app (apps/approve) needs: the hub's address and the app's own token, which can read,
    approve and answer, and nothing else."""
    from .practice import write_private

    cfg = load(args.config)
    host, port = _split_listen(cfg.hub.listen)
    token = _tokens_raw(cfg.hub.tokens).get("app")
    if not token:
        raise SystemExit("relay: the tokens file has no token for the app yet: run `relay tokens`, then restart the hub")
    app = {"hub": args.hub or f"http://{host}:{port}", "token": token}
    path = expand(args.out)
    write_private(path, json.dumps(app, indent=2) + "\n")
    print(f"wrote {path} (mode 0600): copy it to ~/.config/relay/approve-app.json on the machine with the app")
    return 0


def pick_run(store: Store, named: Optional[str], new: bool) -> str:
    """The run to serve: the named one, a new one, or (by default) the latest one, so a restart resumes."""
    if named:
        return named
    if new:
        return new_run_name()
    return store.latest_run() or new_run_name()


def cmd_tokens(args: argparse.Namespace) -> int:
    from .practice import write_private

    cfg = load(args.config)
    path = expand(cfg.hub.tokens)
    if os.path.exists(path) and not args.force:
        raw = _tokens_raw(path)
        if raw.get("app"):
            print(f"{path} exists; pass --force to replace it", file=sys.stderr)
            return 1
        raw["app"] = secrets.token_urlsafe(24)  # a file from before the app had its own
        write_private(path, json.dumps(raw, indent=2))
        print(f"added the approval app's token to {path}; the others stay. Restart the hub so that it takes it")
        return 0
    raw = {
        "agents": {m: secrets.token_urlsafe(24) for m in cfg.names},
        **{who: secrets.token_urlsafe(24) for who in ("person", "console", "app")},
    }
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    write_private(path, json.dumps(raw, indent=2))
    print(f"wrote {path} (mode 0600) with tokens for {', '.join(cfg.names)}, the person, the console and the approval app")
    return 0


def decision_choices(reason: str) -> str:
    """The decisions a help of this reason takes, as relay answer --decision lists them (down only for services
    that hold a machine up)."""
    return "|".join(help_decisions(reason))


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
        if h.get("reason") in DECISION_HELPS:
            print(f"  help {h['id']} ({h['reason']}, {h.get('machine')}): relay answer {h['id']} \"...\" "
                  f"--decision {decision_choices(h['reason'])}")
        else:
            print(f"  help {h['id']}" + (f" ({h['reason']})" if h.get("reason") else "") + f": relay answer {h['id']} \"...\"")
    if st.get("allow_reboot"):
        print(f"  allowed to reboot with containers or VMs running: {', '.join(st['allow_reboot'])}")
    if st.get("reboot_blocked"):
        print("  " + reboot_blocked_line(st))
    if st.get("resumed"):
        last = time.strftime("%H:%M", time.gmtime(st["resumed"][-1]))
        print(f"  hub resumed this run {len(st['resumed'])} time(s), last at {last} UTC: open deadlines moved later "
              "by the time the hub was not running")
    if st["stopped"]:
        print("  STOPPED")
    return 0


def _dry(st: Dict[str, Any], m: str) -> Optional[bool]:
    """Whether the machine's survey says it runs dry (None: no survey said)."""
    v = ((st.get("survey_facts") or {}).get(m) or {}).get("dry_run")
    return v if isinstance(v, bool) else None


def _guests_of(st: Dict[str, Any], m: str) -> Any:
    """The guests the machine's survey saw, for the T1 texts (rules.guest_names names them)."""
    g = ((st.get("survey_facts") or {}).get(m) or {}).get("guests")
    return [str(x) for x in g] if isinstance(g, list) else []


def _agent_help(st: Dict[str, Any], m: str) -> Any:
    """The id of the machine's open help (its agent's), or HELP_ID when it has none open."""
    for h in st.get("helps") or []:
        if h.get("reason") == "agent" and h.get("machine") == m:
            return h["id"]
    return "HELP_ID"


def guests_text(st: Dict[str, Any], m: str) -> str:
    """T1: what the person can do about machine m's guests-blocked reboot, by its mode (its survey's dry_run) and
    the moment (before or after approval: approve --allow-reboot is refused once a version is approved)."""
    approved = bool(st.get("approved"))
    version = st.get("approved") or st.get("approve_requested") or st.get("version") or "N"
    help_id = _agent_help(st, m)
    h = next((x for x in st.get("helps") or [] if x.get("id") == help_id and x.get("guests")), None)
    guests = [str(g) for g in h["guests"]] if h else _guests_of(st, m)  # the help's guests first, as the console
    dry = _dry(st, m) is True
    return rules_guests_text(m, guests, version, dry=dry, approved=approved, help_id=help_id,
                             stopped=bool(h and h.get("guests_stopped")) and not dry)


def reboot_blocked_line(st: Dict[str, Any]) -> str:
    """`relay status`: the machines whose reboot the newest approve_request said guests block, and what the person
    can do (T1: only an allowance lifts the block; a dry run is never told to stop guests or create the file)."""
    allowed = set(st.get("allow_reboot") or [])
    blocked = list(st.get("reboot_blocked") or [])
    open_ = [m for m in blocked if m not in allowed]
    line = ("reboot blocked by containers or VMs (approval request v" + str(st.get("approve_requested")) + "): "
            + ", ".join(m + (" (allowed)" if m in allowed else "") for m in blocked))
    if open_:
        line += "; " + "; ".join(f"{m}: {guests_text(st, m)}" for m in open_)
    return line


def machine_list(text: str, names: List[str], option: str = "--allow-reboot") -> List[str]:
    """A comma list of machine names (m1,m2), each a machine of the config and named once; ValueError otherwise."""
    given = [x.strip() for x in (text or "").split(",") if x.strip()]
    if not given:
        raise ValueError(f"{option} needs machine names, for example {option} {','.join(names[:2])}")
    unknown = [x for x in given if x not in names]
    if unknown:
        raise ValueError(f"{option}: {', '.join(unknown)} {'is' if len(unknown) == 1 else 'are'} not a machine in "
                         f"the config ({', '.join(names)})")
    twice = sorted({x for x in given if given.count(x) > 1})
    if twice:
        raise ValueError(f"{option} names {', '.join(twice)} more than once")
    return given


def _other_run(args: argparse.Namespace, state: Callable[[], Dict[str, Any]]) -> bool:
    """With --run: whether the hub now serves another run, so a command written for that run must not act on this
    one (schedule versions and help ids start again in every run)."""
    named = getattr(args, "run", None)
    if named is None:
        return False
    try:
        serving = state().get("run")
    except (HubError, OSError) as e:
        print(f"relay: could not ask the hub which run it serves, so nothing was sent: {e}", file=sys.stderr)
        return True
    if serving == named:
        return False
    print(f"relay: this command is for run {named}, but the hub serves {serving}; nothing was sent", file=sys.stderr)
    return True


def cmd_approve(args: argparse.Namespace) -> int:
    if _other_run(args, lambda: _client(args, "person").state()):
        return 1
    allow = None
    if getattr(args, "allow_reboot", None) is not None:
        # Checked here as the hub checks it (approved data.allow_reboot: distinct machine names), so a typo never
        # reaches the hub as a refused approval.
        allow = machine_list(args.allow_reboot, load(args.config).names)
    try:
        out = _client(args, "person").approve(args.version, args.note or "", allow_reboot=allow)
    except HubError as e:
        print(f"not approved: {e.message}", file=sys.stderr)
        return 1
    print(f"approved schedule version {args.version} (message {out['message']['id']})")
    if allow:
        print(f"allowed to reboot with containers or VMs running: {', '.join(allow)}")
        try:
            st = _client(args, "person").state()
        except (HubError, OSError, ValueError):
            st = {}
        # R-dry-allow: only a real run needs relay-priv's file; a dry run is told never to create it.
        dry = [m for m in allow if _dry(st, m) is True]
        real = [m for m in allow if _dry(st, m) is False]
        unknown = [m for m in allow if m not in dry and m not in real]
        if real:
            where = real[0] if len(real) == 1 else "each"
            print(f"  {', '.join(real)}: {allow_file_text(where)} (Only a reboot that finds guests running uses "
                  "the file up.)")
        if dry:
            print(f"  {', '.join(dry)}: dry run: do not stop any guest and do not create the allow-reboot file in a "
                  "dry run.")
        if unknown:
            where = unknown[0] if len(unknown) == 1 else "each"
            print(f"  {', '.join(unknown)}: no survey says whether it runs dry. In a real run: {allow_file_text(where)} "
                  "In a dry run: do not stop any guest and do not create the allow-reboot file in a dry run.")
    return 0


ANSWER_ALLOW_TEXT = "reboot allowed"  # `relay answer HELP --allow-reboot` without a text


def cmd_answer(args: argparse.Namespace) -> int:
    if args.text is None and not getattr(args, "allow_reboot", False):
        print('relay answer: give the answer\'s text (relay answer HELP "TEXT"); only --allow-reboot may leave it out',
              file=sys.stderr)
        return 2
    client = _client(args, "person")
    if _other_run(args, client.state):
        return 1
    data: Dict[str, Any] = {}
    if args.decision:
        data["decision"] = args.decision
    if getattr(args, "allow_reboot", False):
        # Only a help from a machine's agent can carry the allowance (the hub refuses others with rule cite).
        helps = {h.get("id"): h for h in client.state().get("helps") or []}
        h = helps.get(args.help_id)
        if h is not None and h.get("reason") != "agent":
            print(f"relay: help {args.help_id} is a {h.get('reason')} help; --allow-reboot answers a help that a "
                  "machine's agent posted (it allows that machine's reboot with containers or VMs running)",
                  file=sys.stderr)
            return 2
        data["allow_reboot"] = True
    text = args.text if args.text is not None else ANSWER_ALLOW_TEXT
    out = client.send("answer", ["all"], re=args.help_id, body=text, data=data or None)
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


EXIT_REFUSED = 4  # --for-real (or --preflight-only) refused by the preflight; agent units: RestartPreventExitStatus=2 3 4
EXIT_MODE = 2  # T2: the agent's mode differs from its machine's survey in this run

AGENT_EPILOG = """exit status:
  0  the run finished or was stopped (with --preflight-only: the preflight passed)
  2  bad arguments or config (for example --dry-person-step with --for-real, or on a machine that is not macOS),
     or the agent's mode differs from this run's: a machine keeps one mode for a whole run. When its survey in
     the hub says dry run, a --for-real agent is refused, and the other way round: "this run is a DRY|REAL run
     for MACHINE (its survey says so)". Start a new run (relay serve --new-run) or the agent in the same mode.
  3  the hub refused this agent's token
  4  --for-real refused: relay-priv did not pass the preflight (not installed, no sudoers rule, or not the
     relay-priv this code expects: RELAY_PRIV_SHA256), or this is not the machine's host ([[machine]] hostname
     differs from this host's name); nothing was changed.
A service unit must not restart on 2, 3 or 4 (systemd: RestartPreventExitStatus=2 3 4).

--preflight-only checks without contacting the hub (no token file needed). With --for-real on Linux it runs
`sudo -n relay-priv status` (read-only); a dry run never calls sudo. Both compare this host's name (short,
case-insensitive) with [[machine]] hostname; without one they warn that the host cannot be checked."""


def _dry_person_step_error(manager: str, for_real: bool) -> Optional[str]:
    """Why --dry-person-step cannot be used here (None if it can): it rehearses macOS's person step in a dry run."""
    if for_real:
        return "--dry-person-step is for dry runs"
    if manager != "macos":
        return f"--dry-person-step is only for a macOS machine (this one uses {manager})"
    return None


def _preflight_line(machine: str, pf: Dict[str, Any]) -> str:
    """One line for a preflight that passed."""
    if pf.get("person_step") is not None and "sha256" not in pf and "installed" not in pf:  # macOS: no relay-priv
        if not pf.get("dry_run"):
            how = "the person installs the updates at the console"
        elif pf.get("person_step"):
            how = "dry run, the person's step is rehearsed and nothing is installed"
        else:
            how = "dry run, nothing is installed"
        return f"relay agent {machine}: preflight ok (macOS, no relay-priv: {how})"
    if pf.get("dry_run"):
        if not pf.get("installed"):
            facts = "relay-priv is not installed (a --for-real start would be refused)"
        else:
            match = {True: "the expected one (RELAY_PRIV_SHA256)",
                     False: "NOT the expected one, RELAY_PRIV_SHA256 (a --for-real start would be refused)",
                     None: "not compared"}[pf.get("matches_checkout")]
            facts = f"relay-priv installed, sha256 {str(pf.get('sha256'))[:8]}, {match}"
        return f"relay agent {machine}: preflight ok (dry run, no sudo call): {facts}"
    return f"relay agent {machine}: relay-priv ok, sha256 {str(pf.get('sha256'))[:8]}, change {pf.get('txn', 'none')}"


def _short_host(name: str) -> str:
    return (name or "").strip().split(".")[0].lower()


def _scutil(key: str) -> Optional[str]:
    """macOS: `scutil --get KEY` (read-only), or None when it is not set, fails or takes over 5 s."""
    import subprocess

    try:
        r = subprocess.run(["scutil", "--get", key], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                           timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    name = (r.stdout or "").strip()
    return name if r.returncode == 0 and name and " " not in name else None


def host_names() -> List[Tuple[str, str]]:
    """This host's names, (source, name): socket.gethostname(), and on macOS also the LocalHostName and the HostName
    (when set). A Mac's kernel host name comes from DHCP or reverse DNS (ms1: "Mac.lan", which changes with the
    network); its LocalHostName is set by its owner and stays."""
    import platform
    import socket

    out = [("socket.gethostname()", socket.gethostname())]
    if platform.system() == "Darwin":
        for key in ("LocalHostName", "HostName"):
            name = _scutil(key)
            if name:
                out.append((f"scutil --get {key}", name))
    return out


def host_check(cfg: Any, machine: str, here: Optional[str] = None,
               names: Optional[List[Tuple[str, str]]] = None) -> Tuple[Optional[str], Optional[str]]:
    """T5: (why the preflight refuses, a warning) for an agent of `machine` started on this host. [[machine]]
    hostname, when set, must match one of this host's names (host_names(): socket.gethostname(), and on macOS the
    LocalHostName and HostName; short names, case-insensitive), so a unit copied to the wrong host never patches and
    reboots that host; unset, nothing is compared and the preflight warns. `here` (tests): the one name to compare."""
    want = cfg.machine(machine).hostname
    if not want:
        return None, f"hostname not configured for {machine}: cannot check the agent runs on the right machine"
    if names is None:
        names = [("socket.gethostname()", here)] if here is not None else host_names()
    if any(_short_host(n) == _short_host(want) for _, n in names):
        return None, None
    seen = ", ".join(f"{n} ({src})" for src, n in names)
    return (f"this host is {seen}, but the config says {machine} runs on {want} ([[machine]] hostname) and none of "
            f"these names matches it (short names compared); start {machine}'s agent on {want}"), None


def mode_conflict(st: Dict[str, Any], machine: str, dry: bool) -> Optional[str]:
    """T2: why this agent may not run in this run (None: it may). A machine keeps one mode for the whole run: its
    survey in the hub's state says which (dry_run), and an agent in the other mode must not continue its span (a
    real agent would act on a dry run's allowance and records; a dry one would turn a real install into no apply)."""
    f = (st.get("survey_facts") or {}).get(machine) or {}
    run_dry = f.get("dry_run")
    if not isinstance(run_dry, bool) or run_dry == dry:
        return None
    return (f"this run is a {'DRY' if run_dry else 'REAL'} run for {machine} (its survey says so); start a new run "
            "with relay serve --new-run, or start the agent in the same mode")


def cmd_agent(args: argparse.Namespace) -> int:
    """Run one machine's agent against the hub until the run is finished or stopped."""
    import time as _time

    from . import drivers
    from .agent import Agent
    from .llm import HubModel
    from .scripted import ScriptedModel

    cfg = load(args.config)
    if args.machine not in cfg.names:
        print(f"relay: {args.machine} is not a machine in the config", file=sys.stderr)
        return 2
    if cfg.services and not cfg.real_services:
        # Without a router the real driver cannot move a service; an agent asked to would fail mid-run.
        print("relay: these [[service]] entries are for the simulation only: moving services for real needs [router] listen "
              "and a listen address for each service", file=sys.stderr)
        return 2
    # Flags added later are read with getattr: callers (and tests) may build the Namespace without them.
    for_real = bool(getattr(args, "for_real", False))
    preflight_only = bool(getattr(args, "preflight_only", False))
    person_step = bool(getattr(args, "dry_person_step", False))
    token_file = getattr(args, "token_file", None)
    if not token_file and not preflight_only:
        print("relay: --token-file is required (only --preflight-only runs without it)", file=sys.stderr)
        return 2
    if for_real and not cfg.machine(args.machine).patched:
        print(f"relay: {args.machine} is a helper (patched = false): start its agent without --for-real", file=sys.stderr)
        return 2
    if person_step:
        why = _dry_person_step_error("" if for_real else drivers.detect_manager(), for_real)
        if why:
            print(f"relay: {why}", file=sys.stderr)
            return 2
    driver = drivers.RealDriver(args.machine, cfg, dry_run=not for_real, person_step=person_step)
    if for_real or preflight_only:
        # Before the hub: an agent that cannot change its machine must not take a slot. A dry run never calls sudo.
        # T5: first, that this is the machine's own host (before any sudo call).
        wrong_host, host_warning = host_check(cfg, args.machine)
        if wrong_host:
            _say(f"relay: {'--for-real' if for_real else 'the preflight'} refused on {args.machine}: {wrong_host}")
            return EXIT_REFUSED
        if host_warning:
            _say(f"relay agent {args.machine}: warning: {host_warning}")
        pf = driver.preflight()
        if not pf.get("ok"):
            what = "--for-real" if for_real else "the preflight"
            _say(f"relay: {what} refused on {args.machine}: {pf.get('error') or 'relay-priv did not pass'}")
            return EXIT_REFUSED
        _say(_preflight_line(args.machine, pf), sys.stdout)
        for w in pf.get("warnings") or []:
            _say(f"relay agent {args.machine}: warning: relay-priv reports {w}; the agent starts so it can roll back")
        if preflight_only:
            return 0
    with open(expand(token_file), "r", encoding="utf-8") as f:
        token = f.read().strip()
    host, port = _split_listen(cfg.hub.listen)
    client = HubClient(args.hub or f"http://{host}:{port}", token, timeout=90)
    model = ScriptedModel(args.scripted) if args.scripted else HubModel(client)
    mode = "FOR REAL" if for_real else ("dry run, person step" if person_step else "dry run")
    if cfg.real_services:
        from .mover import Mover

        driver.mover = Mover(args.machine, cfg, token, router_url=getattr(args, "router", None),
                             say=lambda s: _say(f"relay {s}", sys.stdout))
        driver.mover.start()
        mode += "; services move for real" if not for_real else ""
    agent = None
    errors = 0
    while True:
        try:
            if agent is None:  # the hub may not be up yet (or restarting): retry like any later call
                agent = Agent(args.machine, cfg, client, driver, model)
                _say(f"relay agent {args.machine} ({mode}): {len(agent.inbox)} messages replayed", sys.stdout)
            st = client.state()
            conflict = mode_conflict(st, args.machine, not for_real)
            if conflict:  # T2: before this agent acts on the run (even its closing relay-priv done)
                _say(f"relay agent {args.machine}: {conflict}")
                return EXIT_MODE
            if st["stopped"] or (all(p in ("done", "skipped") for p in st["phases"].values()) and services_home(st, driver)):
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


def services_home(st: Dict[str, Any], driver: Any) -> bool:
    """Every service is where the channel wants it for good, and its users too (the router gave up counts: the person
    was told). Until then every agent stays: it copies, checks and stops for the others."""
    if not st.get("services"):
        return True
    if not st.get("services_settled", True):
        return False
    if getattr(driver, "mover", None) is None:
        return True
    try:
        where = driver.mover.where()
    except (OSError, ValueError, KeyError):
        return False
    # Against the channel's own word, not the router's idea of it: the router reads the channel once a second, and in
    # that second it still calls the old place right. Agents that left then took their movers with them.
    return all(v.get("gave_up") or (v["live"] == st["services"][n]["host"] and not v["switching"])
               for n, v in where.items() if n in st["services"])


def cmd_router(args: argparse.Namespace) -> int:
    """Forward the services' requests and carry out checked moves, until stopped; or show where every service is."""
    import urllib.request

    from .router import Router

    cfg = load(args.config)
    if not cfg.real_services:
        print("relay: the config has no [router] listen, or a service without listen", file=sys.stderr)
        return 2
    raw = _tokens_raw(cfg.hub.tokens)
    if args.status:
        req = urllib.request.Request(f"http://{cfg.router.listen}/services", headers={"Authorization": "Bearer " + raw["person"]})
        with urllib.request.urlopen(req, timeout=10) as r:
            print(json.dumps(json.loads(r.read()), indent=2))
        return 0
    tokens = Tokens(raw["agents"], raw["person"], raw.get("console", ""), raw.get("app", ""))
    host, port = _split_listen(cfg.hub.listen)
    hub = HubClient(args.hub or f"http://{host}:{port}", raw["person"], timeout=5)
    router = Router(cfg, tokens.who, hub.state, say=lambda s: _say(f"{time.strftime('%H:%M:%SZ', time.gmtime())} {s}", sys.stdout))
    router.serve()
    for s in cfg.services:
        if s.listen:
            _say(f"relay router: {s.name} at http://{s.listen}, live on {router.live[s.name].live}", sys.stdout)
    signal.signal(signal.SIGTERM, lambda *_: router.stop.set())
    try:
        while not router.stop.wait(1.0):
            pass
    except KeyboardInterrupt:
        pass
    router.close()
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    from .report import render

    cfg = load(args.config)
    store = Store(args.db or cfg.hub.db)
    run = args.run or store.latest_run()
    if not run:
        print("no runs in the database", file=sys.stderr)
        return 1
    # Without --mode the report infers dry or real from the agents' own records (dry_run in their results).
    page = render(cfg, store, run, reasoning=cfg.console.reasoning, model_name=cfg.model.name,
                  mode=getattr(args, "mode", None))
    with open(args.out, "w", encoding="utf-8") as f:
        f.write(page)
    print(f"wrote {args.out} for run {run}")
    return 0


def cmd_debate(args: argparse.Namespace) -> int:
    """One agent for each machine debates how an upgrade should go (relay/debate.py). Nothing is changed on any machine."""
    import time as _time

    from .debate import Debate, Refused
    from .debate_page import page

    if args.what in ("serve", "join"):
        return _debate_live(args)
    path = expand(args.db)
    if args.what != "open" and not os.path.exists(path):
        raise FileNotFoundError(f"no debate at {path}")
    store = Store(path)
    if args.what == "open":
        with open(expand(args.file), encoding="utf-8") as f:
            q = json.load(f)
        d = Debate.open(store, args.run or _time.strftime("debate-%Y%m%dT%H%M%SZ", _time.gmtime()), q["question"], q["machines"], q.get("public", ""),
                        q.get("max_rounds", 3))
        print(d.run)
        return 0
    d = Debate(store, args.run or store.latest_run() or "")
    if args.what == "page":
        with open(expand(args.file or "debate.html"), "w", encoding="utf-8") as f:
            f.write(page(d))
        return 0
    if args.what == "carry":
        from .carry import carry

        with open(expand(args.config), encoding="utf-8") as f:
            base = f.read()
        text, told = carry(d, base, args.plan, args.utc_offset)
        with open(expand(args.file or "relay-plan.toml"), "x", encoding="utf-8") as f:
            f.write(text)
        print("\n".join(told))
        return 0
    if args.what == "status":
        print(json.dumps({"run": d.run, "phase": d.phase, "round": d.round, "waiting_for": d.must_speak(), "plans": d.live(), "outcome": d.outcome}))
        return 0
    who = args.file or ""
    if who not in d.machines:
        raise ValueError(f"name the machine you speak for: {', '.join(d.names)}")
    if args.what == "say":
        try:
            d.say(who, sys.stdin.read())
        except Refused as e:
            print(f"NOT ACCEPTED: {e}. Answer the same question again with `say`.")
            return 0
    end = _time.monotonic() + args.wait
    while True:  # what I am asked next, once everybody has spoken
        d.load()
        if d.outcome is not None:
            print(f"END. {d.log[-1]['body']} The debate is over.")
            return 0
        text = d.ask(who, d.seen_by(who))
        if text:
            print(text)
            return 0
        if _time.monotonic() > end:
            print("THE OTHERS ARE STILL SPEAKING. Run `next` again.")
            return 0
        _time.sleep(0.3)


def _debate_live(args: argparse.Namespace) -> int:
    """`relay debate serve`: the hub of a debate; `relay debate join MACHINE`: that machine's agent, run on the machine itself."""
    import time as _time

    from .debate_live import DebateHub, GaveUp, take_part
    from .llm import HubModel

    cfg = load(args.config)
    if args.what == "join":
        from .local_facts import measure

        if args.file not in cfg.names or not args.token_file:
            raise ValueError(f"name the machine this runs on ({', '.join(cfg.names)}) and give --token-file")
        wrong, _ = host_check(cfg, args.file)
        if wrong:
            raise ValueError(wrong)  # its facts would be another machine's
        with open(expand(args.token_file), encoding="utf-8") as f:
            token = f.read().strip()
        host, port = _split_listen(cfg.hub.listen)
        client = HubClient(args.hub or f"http://{host}:{port}", token, timeout=90)
        try:
            print(f"relay debate {args.file}: {take_part(client, HubModel(client), measure(), lambda s: _say(f'relay debate {args.file}: {s}', sys.stdout))}", flush=True)
        except GaveUp as e:
            print(f"relay debate {args.file}: gave up: {e}", file=sys.stderr, flush=True)
            return 1
        return 0
    with open(expand(args.file), encoding="utf-8") as f:
        question = json.load(f)
    store = Store(args.db)
    run = args.run or _time.strftime("debate-%Y%m%dT%H%M%SZ", _time.gmtime())
    tokens = Tokens.load(cfg.hub.tokens)
    if args.j8:
        from .debate_j8 import J8DebateHub

        with open(expand(cfg.hub.tokens), encoding="utf-8") as f:
            hub: Any = J8DebateHub(cfg, args.db, run, json.load(f), question)
    else:
        hub = DebateHub(cfg, store, run, tokens, question)
    bound = hub.serve(*_split_listen(cfg.hub.listen))
    print(f"relay {__version__}: debate {run} on http://{bound[0]}:{bound[1]}{' (the hub on j8)' if args.j8 else ''}, model {cfg.model.name}, budget ${cfg.model.budget_usd:.2f}", flush=True)
    done = _stop_signals()
    while not done:
        _time.sleep(0.5)
        if args.j8:
            hub.check()
    hub.shutdown()
    store.close()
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
    spend = claude = None  # Claude only: one client and one spend cap across the batch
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
            if mc is not None and mc.provider == "anthropic":
                from .claude import Claude, Spend

                name = args.model_name or mc.name
                from .claude import PRICES

                if name not in PRICES:
                    raise SystemExit(f"relay: budget_usd needs a known price; relay knows {', '.join(sorted(PRICES))}")
                if spend is None:
                    claude = Claude(name, mc.effort, float(mc.timeout_s), max_retries=1)
                    spend = Spend(mc.budget_usd)  # one cap for the whole batch: every run of this command
                factory = lambda m, run=run: DirectModel(  # noqa: E731
                    "", name, m, store=store, run=run, max_tokens=mc.max_tokens, claude=claude, spend=spend)
            else:
                key = os.environ.get(mc.api_key_env if mc else "RELAY_MODEL_KEY", "")
                name = args.model_name or (cfg.model.name if cfg else "") or _first_model(endpoint, key)
                factory = lambda m, run=run: DirectModel(  # noqa: E731
                    endpoint, name, m, store=store, run=run, api_key=key,
                    max_tokens=mc.max_tokens if mc else 2048, json_mode=mc.json_mode if mc else True,
                    thinking=mc.thinking if mc else True)
        concurrency = args.concurrency if args.concurrency is not None else (5 if args.model == "llm" else 1)
        # --seed S: run i (from 0) of the batch uses seed S + i, which orders the concurrent answers of every round
        # (instead of their arrival, which follows call latency) and keys the options lists; give each scenario, and
        # both variants of a mirror pair, the same S (docs/PLACEMENT-DESIGN.md, Round 2 step 3).
        seed = (args.seed + i if args.seed is not None else
                None if args.model == "llm" else (i if concurrency > 1 else None))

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
                               model_name=name, mode="sim",
                               title=f"Simulated patch day: {args.scenario}", note="Simulation · scripted machines"))
        out = res.to_dict()
        out.pop("events")
        # What produced the run, so batches can be compared later (the key itself is never recorded).
        out["harness"] = {"model": name, "seed": seed, "concurrency": concurrency, "revision": _revision(),
                          "max_tokens": mc.max_tokens if args.model == "llm" and mc else None}
        if spend is not None:
            out["harness"].update({"provider": "anthropic", "effort": mc.effort,
                                   "spent_usd_so_far": round(spend.spent_usd, 4)})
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
    s.add_argument("--j8", action="store_true", help="run the hub on j8 (hubs/j8; build it first)")
    s.set_defaults(func=cmd_serve)

    s = sub.add_parser("tokens", help="create the tokens file, or add the approval app's token to an older one")
    s.add_argument("--force", action="store_true", help="replace every token: each agent then needs its new one")
    s.set_defaults(func=cmd_tokens)

    s = sub.add_parser("status", help="show the run's state")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("approve", help="approve a schedule version")
    s.add_argument("version", type=int)
    s.add_argument("--note")
    s.add_argument("--allow-reboot", metavar="MACHINES",
                   help="comma list of machines allowed to reboot while their containers or VMs run (only this "
                        "allowance lifts a guests block; in a real run with the guests kept running each also needs, "
                        "as root: touch /var/lib/relay-priv/allow-reboot; never in a dry run)")
    s.add_argument("--run", help="refuse if the hub serves another run than this one")
    s.set_defaults(func=cmd_approve)

    s = sub.add_parser("answer", help="answer a help message")
    s.add_argument("help_id", type=int)
    s.add_argument("text", nargs="?", help=f'the answer (with --allow-reboot it may be left out: "{ANSWER_ALLOW_TEXT}")')
    s.add_argument("--decision", choices=["wait", "skip", "down", "confirmed"],
                   help="for a condition before a machine's start: confirmed, or skip the machine today; for a machine that is late or did not act in time: wait longer, or skip it for today; for "
                        "a machine's services that hold it up in its slot (services_held, also the machine's own "
                        "planned down): down lets them go down with it")
    s.add_argument("--allow-reboot", action="store_true",
                   help="answering a machine agent's help: allow that machine to reboot while its containers or "
                        "VMs run (the way to allow it after approval; in a real run with the guests kept running it "
                        "also needs, as root: touch /var/lib/relay-priv/allow-reboot; never in a dry run)")
    s.add_argument("--run", help="refuse if the hub serves another run than this one")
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
    s.add_argument("--seed", type=int, help="carry out concurrent answers in a seeded order instead of arrival order, "
                   "and key the options lists by the seed; run i of --runs uses seed + i - 1 (give both mirror "
                   "variants the same seed)")
    s.add_argument("--max-turns", type=int, default=0, help="end a run after this many model turns (0: no limit)")
    s.add_argument("--max-wall-s", type=float, default=0.0, help="end a run after this many real seconds (0: no limit)")
    s.add_argument("--progress", action="store_true", help="print each round's phases to stderr")
    s.set_defaults(func=cmd_sim)

    s = sub.add_parser("app-config", help="write the approval app's settings (with its own token)")
    s.add_argument("--out", required=True, metavar="FILE", help="where to write them (mode 0600)")
    s.set_defaults(func=cmd_app_config)

    s = sub.add_parser("practice", help="a simulated patch day that waits for your approval and answers")
    s.add_argument("--scenario", default="clean")
    s.add_argument("--listen", default="127.0.0.1:8191", help="host:port of the practice hub (default: %(default)s)")
    s.add_argument("--dir", default="~/.local/state/relay/practice", help="its config, tokens and log (default: %(default)s)")
    s.add_argument("--pace", type=float, default=0.3, help="real seconds per simulated round (default: %(default)s)")
    s.add_argument("--page-origin", metavar="ORIGIN", help="let pages of this origin use the day's hub (apps/j8.js uses it)")
    from .practice_j8 import PROGRAM

    s.add_argument("--j8-hub", metavar="PROGRAM", nargs="?", const=PROGRAM,
                   help="run the day's hub on the j8 JavaScript engine (a trial; hubs/j8/README.md says how to build it)")
    s.set_defaults(func=cmd_practice)

    s = sub.add_parser("agent", help="run one machine's agent against the hub", epilog=AGENT_EPILOG,
                       formatter_class=argparse.RawDescriptionHelpFormatter)
    s.add_argument("--machine", required=True)
    s.add_argument("--token-file", help="a file holding this agent's token (required, except with --preflight-only)")
    s.add_argument("--for-real", action="store_true",
                   help="apply, reboot and roll back through relay-priv (default: dry run); refused with exit 4 when "
                        "relay-priv does not pass the preflight")
    s.add_argument("--preflight-only", action="store_true",
                   help="only check that this agent could start (relay-priv with --for-real), print the result and "
                        "exit: 0 ok, 4 refused; the hub is not contacted")
    s.add_argument("--dry-person-step", action="store_true",
                   help="macOS dry run: treat the update as the person's step (Help, answer, back) as on the real day")
    s.add_argument("--scripted", metavar="SCENARIO", help="use the scripted model instead of the hub's model")
    s.add_argument("--wait", type=float, default=25.0, help="longest wait for a new message, in seconds")
    s.add_argument("--verbose", action="store_true")
    s.set_defaults(func=cmd_agent)

    s = sub.add_parser("router", help="forward the services' requests to the live copies and carry out checked moves")
    s.add_argument("--status", action="store_true", help="show where every service is, from the running router")
    s.set_defaults(func=cmd_router)

    s = sub.add_parser("debate", help="one agent for each machine debates how an upgrade should go; changes nothing")
    s.add_argument("what", choices=["open", "next", "say", "status", "page", "carry", "serve", "join"])
    s.add_argument("file", nargs="?", help="open: the question (JSON); next and say: the machine that speaks; page: the file to write; carry: the run's config to write; serve: the "
                   "question (JSON), for agents that run on their own machines; join: the machine this runs on")
    s.add_argument("--j8", action="store_true", help="serve: run the hub on j8 (hubs/j8; build it first)")
    s.add_argument("--token-file", help="join: the file with this machine's token")
    s.add_argument("--plan", metavar="MACHINE", help="carry: whose plan the person chose, when the agents did not agree")
    s.add_argument("--utc-offset", type=float, metavar="HOURS", help="carry: the time zone of the plan's times (default: this machine's)")
    s.add_argument("--db", default="~/.local/state/relay/debates.sqlite3")
    s.add_argument("--run", help="the debate (default: the latest)")
    s.add_argument("--wait", type=float, default=540.0, help="next and say: how long to wait for the others, in seconds")
    s.set_defaults(func=cmd_debate)

    s = sub.add_parser("report", help="write a run's report page")
    s.add_argument("--run", help="run name (default: the latest)")
    s.add_argument("--mode", choices=["real", "dry", "sim"],
                   help="what kind of run it was (default: inferred from the agents' records)")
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
