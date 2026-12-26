"""Moving a service for real, on one machine: the real hub, router, movers, agents (scripted), rsync and processes.

Three "machines" share this host: each has its own folder, and a port_offset keeps their copies' ports apart."""

import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)

from relay import cli  # noqa: E402
from relay.agent import Agent  # noqa: E402
from relay.channel import Channel  # noqa: E402
from relay.client import HubClient  # noqa: E402
from relay.config import ConfigError, loads  # noqa: E402
from relay.drivers import RealDriver  # noqa: E402
from relay.hub import Hub, Tokens  # noqa: E402
from relay.mover import Mover  # noqa: E402
from relay.router import Router  # noqa: E402
from relay.scripted import ScriptedModel  # noqa: E402
from relay.store import Store  # noqa: E402

CLAIMS = []
NOTES = os.path.join(ROOT, "bench", "moves", "notes.py")
TRAFFIC = os.path.join(ROOT, "bench", "moves", "traffic.py")


def free_ports(n):
    socks = [socket.socket() for _ in range(n)]
    for s in socks:
        s.bind(("127.0.0.1", 0))
    out = [s.getsockname()[1] for s in socks]
    for s in socks:
        s.close()
    return out


def text(d, hub, control, front, port, extra="", helper_room=2):
    machine = """
[[machine]]
name = "{n}"
checked_by = "{c}"
capacity = {cap}
checks = ["tcp:127.0.0.1:{hub}"]
runtime = "process"
address = "127.0.0.1"
port_offset = {a}
ssh = "local"
services_dir = "{d}/{n}"
{more}
"""
    return f"""
[hub]
listen = "127.0.0.1:{hub}"
db = "{d}/hub.sqlite3"
tokens = "{d}/tokens.json"
[router]
listen = "127.0.0.1:{control}"
state = "{d}/router.json"
step_s = 8
drain_s = 5
hold_s = 25
stop_s = 2
[rules]
check_retries = 0
{extra}
""" + machine.format(hub=hub, cap=2, n="rack2", c="rack-laptop", a=0, d=d, more="") \
      + machine.format(hub=hub, cap=2, n="rack-laptop", c="rack2", a=1, d=d, more="") \
      + machine.format(hub=hub, cap=helper_room, n="ms1", c="rack2", a=2, d=d, more="patched = false") + f"""
[[service]]
name = "notes"
home = "rack2"
data = "local"
listen = "127.0.0.1:{front}"
port = {port}
command = ["{sys.executable}", "{NOTES}"]
"""


def base_port():
    """Twenty ports in a row for the copies, for this test alone: the first one stays taken as the claim."""
    for p in range(21000, 32000, 20):
        claim = socket.socket()
        try:
            claim.bind(("127.0.0.1", p + 19))
        except OSError:
            claim.close()
            continue
        CLAIMS.append(claim)
        try:
            for i in range(19):
                with socket.socket() as s:
                    s.bind(("127.0.0.1", p + i))
            return p
        except OSError:
            continue
    raise RuntimeError("no free ports")


class ScriptedDriver(RealDriver):
    """The real driver in a dry run with a fixed list of updates: no package manager is asked."""

    def _native_list(self, priv_error=None):
        return self._store_list({"count": 4, "packages": [], "reboot_required": False, "restart_expected": True, "manager": "dnf",
                                 "guests": [], "listed_at": time.time(), "boot": None})

    def _guests(self, fresh=False):
        return {"guests": [], "guests_unknown": []}

    def _listed(self, refresh=False):
        return self._cache.get("last_list") or self.list_updates()


class Base(unittest.TestCase):
    extra = ""
    helper_room = 2
    more_services = ""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        hub, control, front = free_ports(3)
        self.port = base_port()
        self.cfg = loads(text(self.tmp.name, hub, control, front, self.port, self.extra, self.helper_room) + self.more_services)
        self.front = f"http://127.0.0.1:{front}"
        self.log = []
        self.movers, self.router = {}, None
        self.state = {"services": {}, "phases": {}}
        self.tokens = Tokens({n: f"test-token-of-{n}" for n in self.cfg.names}, "test-token-of-person", "test-token-of-console", "test-token-of-app")
        self.addCleanup(self.down)

    def up(self, hub_state=None):
        self.router = Router(self.cfg, self.tokens.who, hub_state or (lambda: self.state), say=self.log.append)
        self.router.serve()
        for n in self.cfg.names:
            m = self.movers[n] = Mover(n, self.cfg, f"test-token-of-{n}", say=self.log.append)
            m.start()
        self.until(lambda: self.get("/health")[0] == 200, 15, "the service starts at home")

    def down(self):
        for m in self.movers.values():
            m.stop.set()
        for n in self.movers:
            for name in self.router.services if self.router else ():
                p = os.path.join(self.tmp.name, n, name + ".log")
                if os.path.exists(p) and "Address already in use" in open(p).read():
                    print(f"PORT CLASH {n} {name} port {self.cfg.service_addr(name, n)[1]}", file=sys.stderr)
        if self.router:
            self.router.close()
        for m in self.movers.values():
            for n in m.rt.running():
                m.rt.stop(m.services[n], 1)

    def until(self, what, seconds, why):
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            if what():
                return
            time.sleep(0.05)
        for m in (self.hub.channel.store.messages("day") if getattr(self, "hub", None) else [])[-16:]:
            self.log.append(f"{m['id']} {m['from']} {m['type']} {m['body'][:150]} {json.dumps(m['data'])[:200]}")
        self.fail(f"not within {seconds} s: {why}\n" + "\n".join(map(str, self.log[-20:])))

    def get(self, path, method="GET", body=None):
        import urllib.error
        import urllib.request
        req = urllib.request.Request(self.front + path, method=method, data=None if body is None else json.dumps(body).encode())
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, r.headers.get("X-Relay-Machine"), json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, None, None
        except OSError:
            return 0, None, None

    def note(self, i):
        self.assertEqual(self.get("/notes", "POST", {"id": f"n{i}", "text": "x"})[0], 201)

    def ids(self):
        return self.get("/notes")[2]["ids"]

    def want(self, host):
        self.state = {"services": {"notes": {"host": host, "home": "rack2"}}, "phases": {}}

    def live(self):
        return self.router.live["notes"]

    def traffic(self, seconds, rate=40):
        out = os.path.join(self.tmp.name, "traffic.json")
        p = subprocess.Popen([sys.executable, TRAFFIC, self.front, "--rate", str(rate), "--seconds", str(seconds), "--out", out],
                             stdout=subprocess.DEVNULL)

        def result():
            p.send_signal(2)
            p.wait(40)
            with open(out) as f:
                return json.load(f)
        self.addCleanup(lambda: p.poll() is None and p.kill())
        return result


class Switching(Base):
    """The router and the movers, with the test in the channel's place."""

    def test_a_move_and_the_way_back_lose_no_request_and_no_note(self):
        self.up()
        done = self.traffic(60)
        time.sleep(1)
        for i, host in enumerate(("rack-laptop", "rack2"), 1):
            self.want(host)
            self.until(lambda: self.live().live == host and not self.live().switching, 20, f"traffic goes to {host}")
            self.assertEqual(self.live().epoch, i)
            time.sleep(1)
        r = done()
        self.assertEqual((r["failed"], r["lost_notes"]), (0, 0), {**{k: v for k, v in r.items() if k != "rows"}, "log": self.log,
                                                                  "history": self.live().history})
        self.assertGreater(r["answered_by"]["rack-laptop"], 10)
        self.assertGreater(r["requests"], 100)
        self.assertLess(r["slowest_s"], 6)
        self.assertEqual({n: m.rt.running() for n, m in self.movers.items()}, {"rack2": ["notes"], "rack-laptop": [], "ms1": []})

    def fails(self, host, break_it, says):
        """A switch that cannot be finished: users keep the old copy and every note."""
        self.up()
        for i in range(5):
            self.note(i)
        break_it()
        done = self.traffic(60)
        time.sleep(0.5)
        self.want(host)
        self.until(lambda: self.live().history, 40, "the switch ends")
        self.assertFalse(self.live().history[0]["ok"])
        self.assertIn(says, self.live().history[0]["error"])
        self.want("rack2")
        time.sleep(1)
        r = done()
        self.assertEqual((self.live().live, self.live().epoch), ("rack2", 0))
        self.assertEqual((r["failed"], r["lost_notes"]), (0, 0), {k: v for k, v in r.items() if k != "rows"})
        self.assertTrue({f"n{i}" for i in range(5)} <= set(self.ids()))

    def test_a_copy_that_does_not_start_puts_the_old_one_back(self):
        def broken():
            rt = self.movers["rack-laptop"].rt
            rt.start = lambda *a: None  # it "starts" and never answers
        self.fails("rack-laptop", broken, "not healthy")
        self.assertLess(self.live().history[0]["seconds"], 12)

    def test_a_mover_that_dies_during_the_last_copy_puts_the_old_one_back(self):
        def dies():
            m = self.movers["rack-laptop"]
            real = m.do

            def do(op, service, source=None):
                if op == "take":
                    m.stop.set()
                    raise SystemExit
                return real(op, service, source)
            m.do = do
        self.fails("rack-laptop", dies, "did not finish take")

    def test_users_never_reach_a_stranger_on_the_target_port(self):
        """Another, empty service of the same kind holds the port there and answers its health page."""
        def stranger():
            host, port = self.cfg.service_addr("notes", "rack-laptop")
            p = subprocess.Popen([sys.executable, NOTES], env={**os.environ, "PORT": str(port), "ADDRESS": host,
                                                               "DATA_DIR": os.path.join(self.tmp.name, "stranger")})
            self.addCleanup(lambda: (p.kill(), p.wait()))
            self.until(lambda: self.router.probe("notes", "rack-laptop"), 10, "the stranger answers")
        self.fails("rack-laptop", stranger, "something else answers")

    def test_an_old_copy_that_will_not_stop_keeps_serving(self):
        def stuck():
            from relay.mover import MoveError
            m = self.movers["rack2"]
            real, n = m.rt.stop, []

            def stop(sc, grace=5):
                n.append(1)
                if len(n) == 1:
                    raise MoveError("it does not stop")
                return real(sc, grace)
            m.rt.stop = stop
        self.fails("rack-laptop", stuck, "it does not stop")

    def test_a_copy_that_cannot_be_made_never_holds_a_request(self):
        self.up()
        os.makedirs(os.path.join(self.tmp.name, "rack-laptop"))
        with open(os.path.join(self.tmp.name, "rack-laptop", "notes"), "w"):
            pass  # a file where the copy's folder belongs
        self.want("rack-laptop")
        self.until(lambda: self.live().history, 20, "the switch ends")
        self.assertNotIn("hold_at_s", self.live().history[0])
        self.assertEqual(self.get("/health")[1], "rack2")

    def test_a_request_larger_than_allowed_is_refused_and_one_within_is_passed_on(self):
        self.cfg.router.max_request_mb = 1
        self.up()
        for size, want in ((900_000, 201), (1_200_000, 413)):
            self.assertIn(self.get("/notes", "POST", {"id": f"s{size}", "text": "x" * size})[0], (want, 0) if want == 413 else (want,))

    def test_a_long_first_copy_is_followed_by_another_before_users_wait(self):
        from relay import router
        self.up()
        m, n = self.movers["rack-laptop"], []
        real = m.do

        def do(op, service, source=None):
            out = real(op, service, source)
            if op == "prepare":
                n.append(1)
                out["copy_s"] = router.PREPARE_AGAIN_S + 1 if len(n) < 3 else 0.1
            return out
        m.do = do
        self.want("rack-laptop")
        self.until(lambda: self.live().history, 20, "the switch")
        h = self.live().history[0]
        self.assertEqual((h["ok"], len(h["prepare"])), (True, 3))
        self.assertLess(h["prepare_at_s"], h["quiet_at_s"])

    def test_a_slow_request_is_waited_for_before_the_others_are_held(self):
        self.up()
        self.router.enter("notes")  # one request under way
        threading.Timer(2.0, self.router.leave, ("notes",)).start()
        self.want("rack-laptop")
        self.until(lambda: self.live().switching and self.live().switching["step"] == "quiet", 10, "it waits for a quiet moment")
        self.assertEqual(self.get("/health")[0], 200)  # nobody is held meanwhile
        self.until(lambda: self.live().history, 20, "the switch")
        self.assertGreater(self.live().history[0]["hold_at_s"] - self.live().history[0]["quiet_at_s"], 0.5)
        self.assertLess(self.live().history[0]["held_s"], 4)

    def test_a_restarted_router_remembers_where_the_service_is(self):
        self.up()
        self.want("rack-laptop")
        self.until(lambda: self.live().live == "rack-laptop", 20, "the move")
        self.assertEqual(Router(self.cfg, self.tokens.who, lambda: {}).live["notes"].live, "rack-laptop")

    def test_the_live_copy_is_started_again_when_it_dies(self):
        self.up()
        self.note(1)
        os.kill(self.movers["rack2"].rt._pid("notes"), 9)
        self.until(lambda: self.get("/health")[0] == 200, 25, "it runs again")
        self.assertEqual(self.ids(), ["n1"])

    def test_a_copy_nobody_wants_is_stopped(self):
        self.up()
        self.want("rack2")
        self.assertTrue(self.movers["rack-laptop"].start_copy("notes")["ok"])
        self.until(lambda: not self.movers["rack-laptop"].rt.running(), 30, "the spare copy stops")

    def test_only_an_agents_token_gets_work_and_only_its_own(self):
        import urllib.error
        import urllib.request
        self.up()
        base = f"http://{self.cfg.router.listen}"
        for token, path, status in (("nope", "/services", 401), ("test-token-of-person", "/commands", 404), ("test-token-of-app", "/services", 200)):
            req = urllib.request.Request(base + path, headers={"Authorization": "Bearer " + token})
            try:
                got = urllib.request.urlopen(req, timeout=5).status
            except urllib.error.HTTPError as e:
                got = e.code
            self.assertEqual(got, status, (token, path))


class WholeDay(Base):
    """The channel decides, the agents act (scripted), the router and the movers carry it out."""

    helper_room = 0  # it only checks: the service has one place to go

    def day(self, seconds=90, **models):
        hub = Hub(self.cfg, Channel(self.cfg, Store(":memory:"), "day"), self.tokens, facts=lambda m: {}, transport=None)
        self.hub = hub
        host, port = self.cfg.hub.listen.split(":")
        hub.serve(host, int(port))
        self.addCleanup(hub.shutdown)
        client = {n: HubClient(f"http://{self.cfg.hub.listen}", f"test-token-of-{n}", timeout=20) for n in (*self.cfg.names, "person")}
        self.up(client["person"].state)
        end = threading.Event()
        self.addCleanup(end.set)
        errors = []

        def run(n):
            d = ScriptedDriver(n, self.cfg)
            d.mover, d.manager = self.movers[n], "dnf"
            try:
                a = Agent(n, self.cfg, client[n], d, models.get(n.replace("-", "_")) or ScriptedModel("clean"))
                while not end.is_set():
                    st = client[n].state()
                    if all(p in ("done", "skipped") for p in st["phases"].values()) and cli.services_home(st, d):
                        return
                    a.step(wait=1.0)
            except Exception as e:
                errors.append(f"{n}: {type(e).__name__}: {e}")
        ts = [threading.Thread(target=run, args=(n,), daemon=True) for n in self.cfg.names]
        for t in ts:
            t.start()
        self.until(lambda: errors or any(m["type"] == "approve_request" for m in hub.channel.store.messages("day")), 30, "the agents agree")
        self.assertEqual(errors, [])
        client["person"].approve(client["person"].state()["version"])
        limit = time.monotonic() + seconds
        for t in ts:
            t.join(max(0.1, limit - time.monotonic()))
        self.log += errors + [f"{m['from']} {m['type']} {m['body'][:140]} {json.dumps(m['data'])[:160]}" for m in hub.channel.store.messages("day")][-14:]
        self.assertFalse([t for t in ts if t.is_alive()], "the day ends\n" + "\n".join(map(str, self.log[-20:])))
        self.assertEqual(errors, [])
        return hub.channel.store.messages("day")

    def test_the_service_leaves_before_its_home_goes_down_and_comes_back(self):
        done = []
        real_up = self.up

        def up(state):
            real_up(state)
            done.append(self.traffic(120, rate=20))
        self.up = up
        msgs = self.day()
        r = done[0]()
        self.assertEqual((r["failed"], r["lost_notes"]), (0, 0), {k: v for k, v in r.items() if k != "rows"})
        self.assertEqual([(h["from"], h["to"], h["ok"]) for h in self.live().history],
                         [("rack2", "rack-laptop", True), ("rack-laptop", "rack2", True)])
        kinds = [(m["from"], m["type"]) for m in msgs]
        self.assertLess(kinds.index(("rack2", "move_service")), kinds.index(("rack2", "going_down")))
        self.assertLess(kinds.index(("rack2", "back")), kinds.index(("rack2", "move_back")))
        self.assertEqual([m["body"] for m in msgs if m["type"] == "help"], [])  # nobody is asked for a switch that works
        checks = [m for m in msgs if m["type"] == "check_result" and m["data"].get("service")]
        self.assertEqual([(m["from"], m["data"]["pass"]) for m in checks], [("ms1", True)] * 2)  # a third machine each time
        down = next(m for m in msgs if m["type"] == "going_down" and m["from"] == "rack2")
        self.assertGreater(down["ts"], self.live().history[0]["at"] + self.live().history[0]["seconds"])  # its users had left
        self.assertNotIn("ms1", [m["from"] for m in msgs if m["type"] in ("survey", "propose", "agree", "going_down")])


class OneSlot(WholeDay):
    """Only rack2 is patched, so nothing keeps the agents busy after its service's last check. On the first real
    restart they left before the router had read that check, and the service stayed away from home."""

    def setUp(self):
        super().setUp()
        self.cfg.machine("rack-laptop").patched = False

    def up(self, hub_state=None):
        seen = []

        def late():  # the router learns everything two seconds after the channel does
            seen.append((time.monotonic(), hub_state()))
            old = [s for t, s in seen if t <= time.monotonic() - 2]
            return old[-1] if old else {}
        super().up(late)


class Choosing(WholeDay):
    """Options mode: where the services go is the agents' choice, from facts each machine measures."""

    extra = """service_guidance = "options"
notes_within_s = 20
notes_grace_s = 1"""
    helper_room = 1

    def setUp(self):
        a, b = free_ports(1)[0], base_port()
        self.more_services = f"""
[[service]]
name = "wiki"
home = "rack2"
data = "local"
listen = "127.0.0.1:{a}"
port = {b}
command = ["{sys.executable}", "{NOTES}"]
"""
        super().setUp()

    def test_the_service_leaves_before_its_home_goes_down_and_comes_back(self):
        """Two services, two machines that can take them: both leave, each to where its host sent it, and come home."""
        seen = []

        class Host(ScriptedModel):
            def decide(self, ctx):
                if ctx["machine"] == "rack2":
                    seen.append((ctx["status"].get("planning"), {k: v["host"] for k, v in ctx["state"]["services"].items()}))
                return super().decide(ctx)
        msgs = self.day(rack2=Host("clean"))
        sent = {m["data"]["service"]: m["data"]["to"] for m in msgs if m["type"] == "move_service" and m["from"] == "rack2"}
        self.assertEqual(sorted(sent), ["notes", "wiki"])
        for name, to in sent.items():
            self.assertEqual([(h["from"], h["to"], h["ok"]) for h in self.router.live[name].history],
                             [("rack2", to, True), (to, "rack2", True)])
        down = next(m["ts"] for m in msgs if m["type"] == "going_down" and m["from"] == "rack2")
        self.assertTrue(all(down > self.router.live[n].history[0]["at"] + self.router.live[n].history[0]["seconds"] for n in sent))
        planning = seen[0][0]
        self.assertGreater(planning["cpu"], 0)
        self.assertEqual(sorted(planning["services"]), ["notes", "wiki"])
        self.assertEqual(planning["runtimes"], ["process"])


class RightPlace(Choosing):
    """Two services, two places with room for one each: the busy one fits only the big machine. Who is busy, and how big
    each machine is, no agent is told: the host measures its services, each machine offers what it has, in notes."""

    def setUp(self):
        super().setUp()
        for m in ("rack2", "rack-laptop", "ms1"):
            self.cfg.machine(m).patched = m == "rack2"
            self.cfg.machine(m).capacity = 2 if m == "rack2" else 1

    def test_the_service_leaves_before_its_home_goes_down_and_comes_back(self):
        for busy, quiet in (("notes", "wiki"), ("wiki", "notes")):
            with self.subTest(busy=busy):
                self.place(busy, quiet)
                self.down()
                self.setUp()

    def place(self, busy, quiet):
        case = self

        class Sharing(ScriptedModel):
            """Tells the others its planning facts, and puts its services by theirs (what a good model should do)."""

            def __init__(self, cpu):
                super().__init__("clean")
                self.cpu = cpu

            def decide(self, ctx):
                me, st, p = ctx["machine"], ctx["state"], ctx["status"].get("planning") or {}
                if st["approved"] is None and me in ((st.get("notes_window") or {}).get("waiting_for") or []):
                    data = {"offer": {"cpu": self.cpu, "own_load": p["own_load"], "runtimes": p["runtimes"]}}
                    if p.get("services"):
                        data["forecast"] = p["services"]
                    return json.dumps({"action": "post", "args": {"type": "note", "to": ["all"], "body": "my facts", "data": data}, "why": "x"})
                case.notes.update({m["from"]: m["data"] for m in ctx["recent"] if m["type"] == "note"})
                return super().decide(ctx)

            def _target(self, ctx, name, v):
                users = {n: f["users"][0][1] for n, f in case.notes["rack2"]["forecast"].items()}
                cpu = {m: n["offer"]["cpu"] for m, n in case.notes.items() if m != "rack2"}
                order = sorted(cpu, key=cpu.get, reverse=users[name] == max(users.values()))
                return next((m for m in order if m in ctx["state"]["targets"].get(name, [])), None)
        self.notes = {}
        real_up, stop = self.up, threading.Event()
        self.addCleanup(stop.set)

        def up(state):
            real_up(state)

            def load(name, every):
                host, port = self.router.services[name].listen.split(":")
                while not stop.wait(every):
                    try:
                        with socket.create_connection((host, int(port)), timeout=5) as s:
                            s.sendall(b"GET /health HTTP/1.0\r\n\r\n")
                            s.recv(100)
                    except OSError:
                        pass
            for name, every in ((busy, 0.03), (quiet, 0.5)):
                threading.Thread(target=load, args=(name, every), daemon=True).start()
            time.sleep(6)
        self.up = up
        msgs = self.day(rack2=Sharing(12), rack_laptop=Sharing(8), ms1=Sharing(24))
        stop.set()
        sent = {m["data"]["service"]: m["data"]["to"] for m in msgs if m["type"] == "move_service"}
        self.assertEqual(sent, {busy: "ms1", quiet: "rack-laptop"}, self.notes)
        rate = {n: f["users"][0][1] for n, f in self.notes["rack2"]["forecast"].items()}
        self.assertGreater(rate[busy], 5 * rate[quiet])


class NeverDownWithUsers(WholeDay):
    """The channel says the service moved, but its users did not: the machine must not go down under them."""

    def test_the_service_leaves_before_its_home_goes_down_and_comes_back(self):
        from relay import router
        self.addCleanup(setattr, router, "RETRY_SWITCH_S", router.RETRY_SWITCH_S)
        router.RETRY_SWITCH_S = 0.5
        real_up = self.up

        def up(state):
            real_up(state)
            m = self.movers["rack-laptop"]
            real = m.do
            m.do = lambda op, svc, source=None: {"ok": False, "error": "the disk is full"} if op == "take" else real(op, svc, source)
        self.up = up
        with self.assertRaises(AssertionError):
            self.day(seconds=20)  # it cannot end: it waits for the person
        msgs = self.hub.channel.store.messages("day")
        self.assertEqual([m for m in msgs if m["type"] == "going_down" and m["from"] == "rack2"], [])
        self.assertEqual(len(self.live().history), router.MAX_SWITCH_TRIES)
        self.assertEqual((self.live().live, self.get("/health")[1]), ("rack2", "rack2"))
        self.assertTrue(self.router.view()["services"]["notes"]["gave_up"])


class Gate(unittest.TestCase):
    """The agent's own check before going_down, and the real driver's facts."""

    def agent(self, status):
        class C:
            def messages(self, after=0, wait=0.0):
                return {"messages": [], "last_id": 0}

            def actions(self):
                return {"actions": []}
        cfg = loads(text("/tmp/x", 1, 2, 3, 4))
        a = Agent("rack2", cfg, C(), type("D", (), {"status": lambda s: status, "dry_run": False})(), lambda m, c: "")
        a._last_status = status
        return a

    def refusal(self, status, **state):
        from relay.agent import ActionError
        with self.assertRaises(ActionError) as e:
            self.agent(status)._change_gate("going_down", {"phases": {}, "approved": 1, **state})
        return str(e.exception)

    def test_it_waits_while_users_still_come(self):
        self.assertIn("still reach rack2", self.refusal({"serving": ["notes"]}))
        self.assertIn("disk is full", self.refusal({"serving": ["notes"], "switch_failed": {"notes": "the disk is full"}}))
        self.assertIn("nobody can say", self.refusal({"router_error": "the router does not answer: URLError"}))

    def test_a_service_the_person_let_go_down_does_not_hold_it(self):
        self.agent({"serving": ["notes"]})._change_gate("going_down", {"phases": {}, "approved": 1, "waivers": {"rack2": ["notes"]}})

    def test_the_services_own_containers_are_no_guests_but_others_are(self):
        d = RealDriver("rack2", loads(text("/tmp/x", 1, 2, 3, 4)), dry_run=True)
        d.mover = type("M", (), {"rt": type("R", (), {"tool": "podman", "running": lambda s: ["notes"]})()})()
        self.assertEqual(d._without_services(["podman containers: 1"]), [])
        self.assertEqual(d._without_services(["podman containers: 3", "incus:x"]), ["podman containers: 2", "incus:x"])

    def test_a_measurement_stands_for_a_while(self):
        from unittest import mock

        from relay import drivers
        d = RealDriver("rack2", loads(text("/tmp/x", 1, 2, 3, 4)), dry_run=True)
        with mock.patch.object(d, "_measure", side_effect=[{"cpu": 1}, {"cpu": 2}]), mock.patch.object(drivers.time, "time") as now:
            now.return_value = 1000.0
            self.assertEqual(d._planning(), {"cpu": 1})
            now.return_value += drivers.PLANNING_KEEP_S - 1
            self.assertEqual(d._planning(), {"cpu": 1})
            now.return_value += 2
            self.assertEqual(d._planning(), {"cpu": 2})

    def test_without_a_router_the_agent_refuses_services_as_before(self):
        cfg = loads("""
[[machine]]
name = "a"
checked_by = "b"
capacity = 1
[[machine]]
name = "b"
checked_by = "a"
[[service]]
name = "s"
home = "a"
""")
        self.assertFalse(cfg.real_services)


class ContainerCommands(unittest.TestCase):
    def test_a_container_runs_as_this_account_with_only_its_data(self):
        from unittest import mock

        from relay import mover
        cfg = loads(text("/tmp/x", 1, 2, 3, 4).replace('data = "local"', 'data = "local"\nimage = "python:3-alpine"\ndata_dir = "/data"\nprogram = true\nmemory_mb = 128'))
        with mock.patch.object(mover, "_run", return_value="") as run, mock.patch.object(mover.shutil, "which", return_value="/x"):
            mover.Containers("podman").start(cfg.services[0], "100.1.2.3", 8123, "/home/u/relay-services/notes/data")
        argv = run.call_args[0][0]
        self.assertEqual(argv[:3], ["systemd-run", "--user", "--scope"])  # or it would end with the agent's unit
        argv = argv[argv.index("podman"):]
        self.assertEqual(argv[:6], ["podman", "run", "-d", "--name", "relay-svc-notes", "--restart"])
        for pair in (("--userns", "keep-id"), ("-e", "PORT=4"), ("-e", "DATA_DIR=/data"), ("-p", "100.1.2.3:8123:4"), ("--memory", "128m"), ("--pull", "never"),
                     ("-v", "/home/u/relay-services/notes/data:/data:Z"), ("--user", f"{os.getuid()}:{os.getgid()}")):
            self.assertIn(pair, list(zip(argv, argv[1:])))
        self.assertIn("/home/u/relay-services/notes/program:/app:ro,Z", argv)
        self.assertNotIn("--privileged", argv)
        for there in (True, False):
            with mock.patch.object(mover, "_run", return_value="") as run, mock.patch.object(mover.os.path, "exists", return_value=there):
                mover.Containers("podman").start(cfg.services[0], "100.1.2.3", 8123, "/x/data")
            self.assertEqual("--init" in run.call_args[0][0], there)


class LastCopy(unittest.TestCase):
    def test_a_file_that_changes_under_the_first_copy_is_no_failure_but_the_last_copy_must_be_whole(self):
        from unittest import mock

        from relay import mover
        with tempfile.TemporaryDirectory() as d:
            m = Mover("rack-laptop", loads(text(d, 1, 2, 3, base_port())), "t")
            for op, calls, ok in (("prepare", 2, True), ("take", 1, False)):
                bad = [mover.MoveError("rsync failed (24): some files vanished"), "Total file size: 3 B"]
                with mock.patch.object(mover, "_run", side_effect=bad) as run, mock.patch.object(m.rt, "start"):
                    self.assertEqual((m.do(op, "notes", "rack2")["ok"], run.call_count), (ok, calls), op)

    def test_another_program_on_the_port_is_not_taken_for_the_copy(self):
        import http.server
        with tempfile.TemporaryDirectory() as d:
            cfg = loads(text(d, 1, 2, 3, base_port()))

            class Other(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    self.send_response(200)
                    self.end_headers()

                def log_message(self, *a):
                    pass
            srv = http.server.HTTPServer(cfg.service_addr("notes", "rack2"), Other)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            out = Mover("rack2", cfg, "t").do("start", "notes")
            self.assertIn("something else answers", out.get("error", ""))

    def test_a_change_in_the_same_second_and_of_the_same_size_is_copied(self):
        """rsync skips a file whose size and time (in seconds) match: a real run lost 24 stored notes to that."""
        with tempfile.TemporaryDirectory() as d:
            cfg = loads(text(d, 1, 2, 3, base_port()))
            here, there = (os.path.join(d, m, "notes", "data") for m in ("rack-laptop", "rack2"))
            for path, body in ((here, "old-old"), (there, "new-new")):
                os.makedirs(path)
                with open(os.path.join(path, "x"), "w") as f:
                    f.write(body)
                os.utime(os.path.join(path, "x"), (1e9, 1e9))
            m = Mover("rack-laptop", cfg, "t")
            out = m.do("take", "notes", "rack2")
            m.do("stop", "notes")
            self.assertTrue(out["ok"], out)
            with open(os.path.join(here, "x")) as f:
                self.assertEqual(f.read(), "new-new")


class Settings(unittest.TestCase):
    def base(self, **k):
        return text("/tmp/x", 1, 2, 3, 4)

    def test_values_that_end_up_in_commands_are_plain(self):
        for a, b in (('command = [', 'image = "x; rm -rf /"\ncommand = ['), ('ssh = "local"', 'ssh = "-oProxyCommand=x"'),
                     ('health', 'health')):
            if a == b:
                continue
            with self.assertRaises(ConfigError):
                loads(self.base().replace(a, b))
        self.assertTrue(loads(self.base()).real_services)

    def test_a_helper_takes_no_slot(self):
        cfg = loads(self.base())
        self.assertEqual(cfg.slotted, ["rack2", "rack-laptop"])
        with self.assertRaises(ConfigError):
            loads(self.base().replace("[rules]", '[rules]\nlast_slots = ["ms1"]'))


if __name__ == "__main__":
    unittest.main()
