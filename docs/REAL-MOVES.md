# Moving a service for real

A service can leave a machine before the machine is updated, run on another one meanwhile, and come home, while its
users keep using one address. The channel's rules, messages and Helps are those of [DESIGN.md](DESIGN.md) (Services);
this page is about the parts that touch real machines.

| Part | Where | What it does |
| --- | --- | --- |
| Agents | each machine | Decide: who takes the service, when, and whether the copy is good. They never touch another machine |
| Router (`relay router`) | one machine that is not updated in the run | Users reach the service here. Forwards to the live copy, holds requests during a switch, and tells the movers what to do and when |
| Mover (a thread in `relay agent`) | each machine | Copies, starts and stops the service on its own machine. Plain code: names, paths and commands come from the config |

A **helper** (`patched = false`) takes no slot and is not changed. It checks copies (the check is made by a machine that
neither gave nor took the service) and may host services.

## A move

1. The agent of the machine whose slot is open posts `move_service`. The target's agent runs `start_service`: its mover
   copies the image (if missing) and the data, and starts a trial copy. It gets no users.
2. A third machine checks the trial copy. A pass changes the service's host in the channel.
3. The router sees the new host and switches: copy again while the old copy serves, until a copy is quick; wait up to
   `quiet_s` for a moment with no request under way; **hold** new requests and let the
   ones under way finish; **stop** the old copy; the **last copy**; start; check; write the new place to disk; let the
   held requests go.
4. Only when no user reaches the machine any more may its agent post `going_down`.
5. After the machine's own check, `move_back`: the same steps home.

If a step of 3 fails or takes too long, the new copy is stopped, the old one is started again and the held requests go
there. The router tries three times, then the agent must ask the person: the machine does not go down under its users.

## What it promises, and what it does not

- One copy gets requests at any time. A write the service confirmed before the switch is in the new copy: the old one
  is stopped before the last copy, which compares file contents (`rsync --checksum`).
- A request is held, not refused, for up to `hold_s`. A request that was sent and got no answer is reported as failed
  and never sent twice.
- Users wait as long as stopping, the last copy and starting take. The last copy reads all of the data on both sides,
  so a large service waits longer. There is no streaming replication.
- A request body may have up to `max_request_mb` (32); each one waits in the router's memory during a switch. A service
  that takes few connections at once needs a lower `upstream_max` (Python's `http.server` queues five).
- HTTP only: no WebSockets, and a service with open connections that never end cannot be drained (the switch gives up).
- The router opens a connection for each request. A computer has about 16,000 ports for them and frees one after 30
  seconds (macOS), so it is for services with up to a few hundred requests a second.
- The router is a single point: while it is down, its services cannot be reached.
- If a machine dies unplanned, its services stay down until it is back: the copy elsewhere is old, and is not used.

## Config

```toml
[router]
listen = "100.64.0.1:8195"     # movers and `relay router --status`

[[machine]]
name = "box-a"
checked_by = "box-b"
capacity = 1
runtime = "podman"             # or "docker"
address = "100.64.0.2"         # where its copies listen
services_dir = "~/relay-services"

[[machine]]
name = "hub"
checked_by = "box-a"
patched = false                # a helper

[[service]]
name = "notes"
home = "box-a"
data = "local"
listen = "100.64.0.1:8200"     # the address users use
port = 8201                    # the copies' port on each machine
image = "docker.io/library/python:3-alpine"
command = ["python3", "/app/notes.py"]
data_dir = "/data"
program = true                 # ~/relay-services/notes/program is mounted at /app, read-only
```

The machines copy from each other with `rsync` over `ssh` as the agents' account, so each must be able to log in to the
others without a password. A container gets `PORT` and `DATA_DIR` in its environment. Containers run as that account with `--pull never`: an image comes from the machine the
service leaves, never from the internet during a move.

`relay agent` without `--for-real` moves services too: dry is about packages and reboots. That makes a rehearsal.

`bench/moves/` has a throwaway service (`notes.py`) and `traffic.py`, which sends steady requests and reports the failed
ones, the slowest one, and whether every confirmed note is still there.

## Found while building

- rsync skips files whose size and time in seconds match. A test run lost 24 confirmed notes to it: hence `--checksum`.
- A copy whose port was taken by another program ended, and that program answered the health check in its place: users
  wrote 41 notes to a stranger. The mover now makes sure that nothing answers on the port before it
  starts a copy (a first fix, which looked only afterwards, failed on a busy machine).
- On the first two real machines the service moved and came back without a failed request, and died when the agents'
  units ended: systemd stopped the container with the agent that started it. Containers now get a scope of their own.
- After a failed switch that held 700 requests, letting them all go at once overran the copy that had just started, and
  half were refused. The router now passes on at most `upstream_max` at a time.
- On the first real restart the service stayed up but did not come home: the agents ended their run in the second before
  the router had read the last check. They now stay until the router's place is the channel's.
- Every held request keeps its connection open, and macOS starts programs with 256 files: the router raises its limit.
- An agent waited for the helper to take a slot. The state and the prompt now name the helpers.
