"""Services that move to another machine during their home's slot, so they stay up (rules for the referee).

A movable service (for example an Incus or Podman environment) runs on its `host`. Before the host goes down
for its slot, its owner moves the service elsewhere: `move_service` (the owner of the host asks a machine with
room to take it), the target's agent starts a copy and posts `service_moved`, and a third agent checks the
service there. Only a passing check moves `host`; the old copy keeps serving until then. After its own check
passes, the home takes its services back with `move_back`. A copy that fails its check is rolled back with
`move_back` before anything is patched.

The referee mixes these rules in (class Referee(ServiceRules)). Every state change here, like everywhere in the
referee, comes from a logged message, so a replay reaches the same state.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Set

SERVICE_TYPES = ("move_service", "move_back", "service_moved")
# Helps about services: the person's decisions for each.
SERVICE_HELPS = {"services_held": ("down", "wait", "skip"), "move": ("wait", "skip"), "services_away": ("wait", "skip")}
SERVICE_RULES = {"services_held", "moves_open", "capacity", "not_host", "move_target", "move_open", "move_failed",
                 "guests_first", "no_move_pending"}
# Rules other agents' messages can change (a refusal may come from a race in a concurrent round).
SERVICE_RACE_RULES = {"services_held", "moves_open", "capacity", "move_target", "move_open", "guests_first",
                      "no_move_pending"}


def init_service_state(state: Any, cfg: Any) -> None:
    state.svc = {s.name: {"home": s.home, "host": s.home, "size": s.size, "movable": s.movable, "move": None,
                          "stray": None, "failed_on": [], "left": False} for s in cfg.services}
    state.moves: Dict[int, Dict[str, Any]] = {}  # move id (the move_service or move_back message) -> record
    state.service_checks: Dict[int, Dict[str, Any]] = {}  # check_request id -> {machine, service, checker, move, open}
    state.waivers: Dict[str, List[str]] = {}  # machine -> services the person let go down with it in its slot
    state.held_wait: Dict[str, float] = {}  # machine -> until when the person asked to wait (no new Help)


class ServiceRules:
    """Mixed into Referee: self.state, self.cfg, self.names, Refusal and the phase names come from rules.py."""

    # ----------------------------------------------------------------- helpers

    def capacity(self, m: str) -> int:
        return self.cfg.machine(m).capacity

    def usage(self, m: str) -> int:
        """Environments in use on m, as the channel must assume: services hosted there, open moves to it, and a
        copy that failed its check there and is not rolled back yet."""
        s = self.state
        n = 0
        for name, v in s.svc.items():
            if not v["movable"]:
                continue
            mv = s.moves.get(v["move"]) if v["move"] else None
            here = v["host"] == m or v["stray"] == m or (mv is not None and mv["to"] == m)
            n += v["size"] if here else 0
        return n

    def room(self, m: str) -> int:
        return self.capacity(m) - self.usage(m)

    def home_reserve(self, m: str) -> int:
        """Room kept for m's own services that are away and will come back (no move of them open yet)."""
        return sum(v["size"] for v in self.state.svc.values()
                   if v["movable"] and v["home"] == m and v["host"] != m and not v["left"] and not v["move"])

    def push_room(self, m: str) -> int:
        """Room a push to m may use: a home's room for its own services stays theirs."""
        return self.room(m) - self.home_reserve(m)

    def held(self, m: str) -> List[str]:
        """Movable services that keep m from going down: hosted there, in a move to or from it, or a stray copy
        on it. Services the person let go down with it are left out."""
        s = self.state
        out = []
        for name, v in sorted(s.svc.items()):
            if not v["movable"] or name in s.waivers.get(m, []):
                continue
            mv = s.moves.get(v["move"]) if v["move"] else None
            if v["host"] == m or v["stray"] == m or (mv is not None and m in (mv["to"], mv["from"])):
                out.append(name)
        return out

    def open_moves(self) -> List[int]:
        return sorted(mid for mid, mv in self.state.moves.items() if mv["open"])

    def _machines_down(self) -> List[str]:
        return sorted(m for m, p in self.state.phase.items() if p == "down")

    def _target_problem(self, name: str, to: str) -> Optional[str]:
        """Why `to` cannot take the service now, or None."""
        s = self.state
        v = s.svc[name]
        if to not in self.names:
            return f"{to} is not a machine of this run"
        if to == v["host"]:
            return f"{name} already runs on {to}"
        p = s.phase[to]
        if p not in ("pending", "done"):
            return f"{to} is {p}; a service moves only to a machine that is pending or done"
        slot = (s.claims.get(to) or {}).get("slot")
        if p == "pending" and s.approved is not None and slot is not None and self.open_slot() == slot:
            return f"{to}'s own slot is open: it is about to go down"
        if s.waivers.get(to) and p == "pending":
            return f"{to} goes down with its services in its slot"
        if self.capacity(to) == 0:
            return f"{to} runs no movable services (capacity 0)"
        return None

    def targets_for(self, name: str) -> List[str]:
        """Machines that could take the service now (room, phase, not failed there today)."""
        v = self.state.svc[name]
        return [t for t in self.names if self._target_problem(name, t) is None and self.push_room(t) >= v["size"]
                and t not in v["failed_on"]]

    def services_away(self, home: str) -> List[str]:
        s = self.state
        return sorted(n for n, v in s.svc.items() if v["home"] == home and v["movable"] and v["host"] != home
                      and not v["left"])

    def service_checker(self, frm: str, to: str, avoid: Set[str] = frozenset()) -> Optional[str]:
        """Who checks a moved service on `to`: not the machine it left, not the one that took it (the mover),
        nor one that let a check of it time out. The new host's checker first, then config order."""
        s = self.state
        skip = {frm, to} | set(avoid)

        def able(m: str) -> bool:
            return (m not in skip and s.phase[m] != "down" and m not in s.overdue
                    and not (s.phase[m] == "skipped" and s.skipped_down.get(m)))

        first = self.cfg.machine(to).checked_by
        if able(first):
            return first
        return next((m for m in self.names if able(m)), None)

    def services_summary(self) -> Dict[str, Any]:
        s = self.state
        out = {}
        for name, v in s.svc.items():
            mv = s.moves.get(v["move"]) if v["move"] else None
            out[name] = {"home": v["home"], "host": v["host"], "size": v["size"], "movable": v["movable"],
                         "stray": v["stray"], "left": v["left"], "failed_on": list(v["failed_on"]),
                         "move": None if mv is None else {"id": mv["id"], "kind": mv["kind"], "from": mv["from"],
                                                          "to": mv["to"], "moved": mv["moved_id"] is not None}}
        return out

    # ----------------------------------------------------------------- check

    def _service_of(self, msg: Dict[str, Any]) -> Optional[Any]:
        name = msg["data"].get("service")
        return name if name in self.state.svc else None

    def _check_move_service(self, msg: Dict[str, Any]) -> Optional[Any]:
        from .rules import Refusal
        s = self.state
        name, me, to = msg["data"]["service"], msg["from"], msg["data"].get("to")
        v = s.svc[name]
        if s.approved is None:
            return Refusal("not_approved", "services move only after the schedule is approved", msg["re"])
        if v["host"] != me:
            return Refusal("not_host", f"{name} runs on {v['host']}, not on {me}; only its host's owner moves it"
                           + (f" ({v['home']} takes it back with move_back)" if v["home"] == me else ""), msg["re"])
        frm = msg["data"].get("from")
        if frm is not None and frm != v["host"]:
            return Refusal("not_host", f"{name} runs on {v['host']}, not on {frm}", msg["re"])
        if not v["movable"]:
            return Refusal("move_target", f"{name} is not movable: it goes down with {me}", msg["re"])
        if v["stray"]:
            return Refusal("move_open", f"{name}'s failed copy on {v['stray']} is not rolled back yet: post move_back "
                           f"for {name} first", msg["re"])
        if v["move"]:
            mv = s.moves[v["move"]]
            return Refusal("move_open", f"{name} already has a move to {mv['to']} open", msg["re"])
        if self._machines_down():
            return Refusal("moves_open", f"{', '.join(self._machines_down())} is down in its slot; services move "
                           "between slots", msg["re"])
        why = self._target_problem(name, to)
        if why:
            return Refusal("move_target", why, msg["re"])
        if to in v["failed_on"]:
            return Refusal("move_failed", f"{name} failed its check on {to} today; choose another machine", msg["re"])
        if self.push_room(to) < v["size"]:
            kept = self.home_reserve(to)
            return Refusal("capacity", f"{to} has room for {max(self.push_room(to), 0)} of {self.capacity(to)} "
                           f"environments{f' ({kept} kept for its own services coming back)' if kept else ''}; "
                           f"{name} needs {v['size']}", msg["re"], {"room": max(self.push_room(to), 0)})
        guests = [n for n, g in s.svc.items() if g["host"] == me and g["home"] != me and g["movable"]
                  and s.phase[g["home"]] == "done" and not g["left"]]
        if guests:
            return Refusal("guests_first", f"{me} still holds {', '.join(guests)}, whose home is done: it goes home "
                           "(move_back) before you move services out", msg["re"])
        return None

    def _check_move_back(self, msg: Dict[str, Any]) -> Optional[Any]:
        from .rules import Refusal
        s = self.state
        name, me = msg["data"]["service"], msg["from"]
        v = s.svc[name]
        if v["stray"]:  # a rollback of a copy that failed its check: by the owner of the host it never left
            if v["host"] != me:
                return Refusal("not_host", f"{name}'s failed copy on {v['stray']} is rolled back by {v['host']}, "
                               "where it still runs", msg["re"])
            return None
        if v["home"] != me:
            return Refusal("not_host", f"only {v['home']}, {name}'s home, takes it back", msg["re"])
        if v["host"] == me:
            return Refusal("move_target", f"{name} is already at home on {me}", msg["re"])
        if v["move"]:
            mv = s.moves[v["move"]]
            return Refusal("move_open", f"{name} already has a move to {mv['to']} open", msg["re"])
        if self._machines_down():
            return Refusal("moves_open", f"{', '.join(self._machines_down())} is down in its slot; services move "
                           "between slots", msg["re"])
        if s.phase[me] != "done":
            return Refusal("move_target", f"{name} goes back after {me}'s own check passes ({me} is {s.phase[me]})",
                           msg["re"])
        if me in v["failed_on"]:
            return Refusal("move_failed", f"{name} failed its check on {me} today", msg["re"])
        if self.room(me) < v["size"]:
            return Refusal("capacity", f"{me} has room for {max(self.room(me), 0)} of {self.capacity(me)} environments; "
                           f"{name} needs {v['size']}", msg["re"], {"room": self.room(me)})
        return None

    def _check_service_moved(self, msg: Dict[str, Any]) -> Optional[Any]:
        from .rules import Refusal
        s = self.state
        name, me = msg["data"]["service"], msg["from"]
        v = s.svc[name]
        mv = s.moves.get(v["move"]) if v["move"] else None
        if mv is None or mv["to"] != me:
            return Refusal("no_move_pending", f"no move of {name} to {me} is open", msg["re"])
        if mv["moved_id"] is not None:
            return Refusal("no_move_pending", f"{name} on {me} was already reported; its check is asked for",
                           msg["re"])
        return None

    def _check_service_result(self, msg: Dict[str, Any]) -> Optional[Any]:
        from .rules import Refusal
        s = self.state
        name, host, me = msg["data"].get("service"), msg["data"].get("machine"), msg["from"]
        rid, why = self.service_request_for(msg)
        if rid is None:
            if why == "closed":
                return Refusal("stale_check", f"the check of {name} on {host} asked in {msg['re']} is already closed",
                               msg["re"])
            if why == "other":
                return Refusal("not_checker", f"the check of {name} on {host} was asked of "
                               f"{s.service_checks[msg['re']]['checker']}, not of you", msg["re"])
            asked = sorted({r["checker"] for r in s.service_checks.values()
                            if r["open"] and r["service"] == name and r["machine"] == host})
            if asked:
                return Refusal("not_checker", f"the check of {name} on {host} was asked of {', '.join(asked)}", msg["re"])
            return Refusal("no_move_pending", f"no check of {name} on {host} is asked for", msg["re"])
        if self.cfg.rules.checker_must_pass and not msg["data"].get("evidence"):
            return Refusal("no_evidence", "a check result must carry data.evidence", msg["re"])
        return None

    def service_request_for(self, msg: Dict[str, Any]):
        """The service check request a check_result answers: by re, else the sender's newest open one for the
        same service and host."""
        s = self.state
        name, host, re_id = msg["data"].get("service"), msg["data"].get("machine"), msg.get("re")
        if re_id is not None and re_id in s.service_checks:
            r = s.service_checks[re_id]
            if r["service"] == name and r["machine"] == host:
                if r["checker"] != msg["from"]:
                    return None, "other"
                return (re_id, None) if r["open"] else (None, "closed")
        mine = sorted(rid for rid, r in s.service_checks.items()
                      if r["open"] and r["service"] == name and r["machine"] == host and r["checker"] == msg["from"])
        return (mine[-1], None) if mine else (None, "none")

    def _check_services_down(self, m: str, re_id: Optional[int]) -> Optional[Any]:
        """going_down: no machine goes down while it holds a movable service or while any move is open."""
        from .rules import Refusal
        s = self.state
        if not s.svc:
            return None
        held = self.held(m)
        if held:
            moving = [n for n in held if s.svc[n]["move"] or s.svc[n]["stray"]]
            detail = "; ".join(f"{n} " + ("is moving" if n in moving else "runs here") for n in held)
            return Refusal("services_held", f"{m} still holds {detail}. Move each to a machine with room "
                           "(move_service) and wait for its check, or ask the person", re_id, {"services": held})
        busy = [s.moves[i]["service"] for i in self.open_moves()] + [n for n, v in s.svc.items() if v["stray"]]
        if busy:
            return Refusal("moves_open", f"a move of {', '.join(sorted(set(busy)))} is still open; machines go down "
                           "only when no move is in flight", re_id)
        going_home = sorted(n for n, v in s.svc.items() if v["movable"] and v["host"] != v["home"] and not v["left"]
                            and s.phase[v["home"]] == "done")
        if going_home:
            return Refusal("moves_open", f"{', '.join(going_home)} goes home first (its home is done); machines go "
                           "down after that", re_id)
        return None

    # ----------------------------------------------------------------- apply

    def _apply_service(self, msg: Dict[str, Any]) -> None:
        s = self.state
        mid, mtype, data = msg["id"], msg["type"], msg["data"]
        name = data.get("service")
        if mtype == "move_service":
            v = s.svc[name]
            s.moves[mid] = {"id": mid, "service": name, "kind": "push", "from": v["host"], "to": data["to"],
                            "moved_id": None, "check_id": None, "reasks": 0, "open": True, "result": None,
                            "asked_ts": msg["ts"], "by": msg["from"]}
            v["move"] = mid
            self._close_away_expect(v["home"])
            self._expect(msg, "move", {data["to"]}, ("service_moved",), self.cfg.rules.check_within_s, None, loose=False)
        elif mtype == "move_back":
            v = s.svc[name]
            if v["stray"]:  # rollback: the copy is dropped, the service never left its host
                s.moves[mid] = {"id": mid, "service": name, "kind": "rollback", "from": v["stray"], "to": v["host"],
                                "moved_id": None, "check_id": None, "reasks": 0, "open": False, "result": "rolled_back",
                                "asked_ts": msg["ts"], "by": msg["from"]}
                v["stray"] = None
                return
            s.moves[mid] = {"id": mid, "service": name, "kind": "back", "from": v["host"], "to": v["home"],
                            "moved_id": None, "check_id": None, "reasks": 0, "open": True, "result": None,
                            "asked_ts": msg["ts"], "by": msg["from"]}
            v["move"] = mid
            if not self.services_away_unmoving(v["home"]):
                self._close_away_expect(v["home"])
            self._expect(msg, "move", {v["home"]}, ("service_moved",), self.cfg.rules.check_within_s, None, loose=False)
        elif mtype == "service_moved":
            v = s.svc[name]
            mv = s.moves[v["move"]]
            mv["moved_id"] = mid
            self._close(lambda e, k=(mv["id"], "move"): e.key == k)
        elif mtype == "check_request":
            s.service_checks[mid] = {"machine": data["machine"], "service": name, "checker": msg["to"][0] if msg["to"] else "",
                                     "move": data.get("move"), "open": True}
            mv = s.moves.get(data.get("move"))
            if mv is not None:
                # One check at a time: a re-ask replaces the earlier request.
                for rid, r in s.service_checks.items():
                    if rid != mid and r["open"] and r["move"] == mv["id"]:
                        r["open"] = False
                        self._close(lambda e, k=rid: e.key[0] == k)
                mv["check_id"] = mid
        elif mtype == "check_result":
            rid, _ = self.service_request_for(msg)
            req = s.service_checks.get(rid) if rid is not None else None
            if req is None:
                return
            req["open"] = False
            self._close(lambda e, k=rid: e.key[0] == k)
            mv = s.moves.get(req["move"])
            v = s.svc[name]
            if mv is None or not mv["open"]:
                return
            mv["open"] = False
            v["move"] = None
            self._close_helps(name, ("move",), f"{name}'s move was checked")
            if data.get("pass"):
                mv["result"] = "moved"
                v["host"] = mv["to"]
            else:
                mv["result"] = "failed"
                v["failed_on"].append(mv["to"])
                v["stray"] = mv["to"]

    def services_away_unmoving(self, home: str) -> List[str]:
        s = self.state
        return [n for n in self.services_away(home) if not s.svc[n]["move"]]

    def _close_away_expect(self, home: str) -> None:
        self._close(lambda e: e.key[1] == "return" and e.machine == home)

    def _expect_return(self, msg: Dict[str, Any], home: str) -> None:
        """A machine whose check passed takes its services back: expected within check_within_s."""
        if self.services_away_unmoving(home):
            self._close_away_expect(home)
            self._expect(msg, "return", {home}, ("move_back",), self.cfg.rules.check_within_s, home)

    def _cancel_move(self, name: str, why: str) -> None:
        """The person gave up on an open move: it closes; a copy it may have made is stopped (not allowed)."""
        s = self.state
        v = s.svc[name]
        if v["move"]:
            mv = s.moves[v["move"]]
            mv["open"] = False
            mv["result"] = "cancelled"
            for rid, r in s.service_checks.items():
                if r["open"] and r["move"] == mv["id"]:
                    r["open"] = False
                    self._close(lambda e, k=rid: e.key[0] == k)
            self._close(lambda e, k=(mv["id"], "move"): e.key == k)
            v["move"] = None

    # ----------------------------------------------------------------- react

    def _service_check_request(self, mv: Dict[str, Any], re_id: int, avoid: Set[str] = frozenset()) -> Optional[Dict[str, Any]]:
        from .rules import draft
        name = mv["service"]
        checker = self.service_checker(mv["from"], mv["to"], avoid)
        if checker is None:
            return None
        return draft("check_request", [checker],
                     body=f"{name} now runs on {mv['to']} (moved from {mv['from']}). Check it there from outside: "
                          f"check with args {{\"target\": \"{mv['to']}\", \"service\": \"{name}\"}}, then post check_result "
                          f"with data.machine \"{mv['to']}\" and data.service \"{name}\".",
                     re=re_id, data={"machine": mv["to"], "service": name, "kind": "service", "move": mv["id"]},
                     expects={"from": [checker], "types": ["check_result"], "within_s": self.cfg.rules.check_within_s})

    def _react_service(self, msg: Dict[str, Any]) -> List[Dict[str, Any]]:
        from .rules import PERSON, draft
        s = self.state
        out: List[Dict[str, Any]] = []
        mtype, data = msg["type"], msg["data"]
        if mtype == "service_moved":
            v = s.svc[data["service"]]
            mv = s.moves[v["move"]]
            req = self._service_check_request(mv, msg["id"])
            if req is not None:
                out.append(req)
            else:
                out.append(self._move_help(mv, msg["id"], f"Nobody is left to check {mv['service']} on {mv['to']}."))
        if not any(d["type"] == "help" for d in out) and msg["from"] != PERSON:
            # Whenever nothing is moving, a slot holder that no machine can relieve goes to the person.
            slot = self.open_slot()
            holder = s.leases.get(slot) if slot is not None else None
            h = self._held_help(holder, msg["id"], msg.get("ts"))
            if h is not None:
                out.append(h)
        if mtype == "answer":
            info = s.helps.get(msg["re"]) or {}
            if info.get("reason") == "move" and msg["data"].get("decision") == "wait":
                mv = s.moves.get(info.get("move"))
                if mv is not None and mv["open"] and mv["moved_id"] is not None:
                    req = self._service_check_request(mv, msg["id"])
                    if req is not None:
                        out.append(req)
        return out

    def _held_help(self, m: Optional[str], re_id: int, ts: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """The open slot's machine is held by a service that no machine has room for, and nothing is moving:
        the person decides (down: it goes down with the machine; wait; skip the slot)."""
        from .rules import PERSON, draft
        s = self.state
        if m is None or m not in s.phase or s.phase[m] != "pending" or s.approved is None:
            return None
        if self.open_slot() != (s.claims.get(m) or {}).get("slot"):
            return None
        held = self.held(m)
        if not held or any(s.svc[n]["move"] or s.svc[n]["stray"] for n in held) or self.open_moves():
            return None
        returning = [n for n, v in s.svc.items() if v["movable"] and v["host"] != v["home"] and not v["left"]
                     and s.phase[v["home"]] == "done"]
        if returning:
            return None  # a done home takes its services back first, which changes where there is room
        stuck = [n for n in held if not self.targets_for(n)]
        if not stuck or ("services_held", f"{m}:held") in s.open_helps:
            return None
        if ts is not None and ts < s.held_wait.get(m, 0.0):
            return None  # the person said wait
        return draft("help", [PERSON], re=re_id,
                     body=f"{m}'s slot is open, but no machine has room for {', '.join(stuck)}. Answer with data.decision "
                          f"\"down\" ({', '.join(stuck)} go{'es' if len(stuck) == 1 else ''} down with {m} during its slot), "
                          f"\"wait\" (try again later) or \"skip\" ({m} is not patched today).",
                     data={"reason": "services_held", "machine": m, "kind": "held", "services": stuck})

    def _move_help(self, mv: Dict[str, Any], re_id: int, why: str) -> Dict[str, Any]:
        from .rules import PERSON, draft
        return draft("help", [PERSON], re=re_id,
                     body=f"{why} Answer with data.decision \"wait\" (ask again) or \"skip\" (the move of {mv['service']} "
                          f"to {mv['to']} is dropped; it stays on {mv['from']}).",
                     data={"reason": "move", "machine": mv["service"], "kind": "move", "move": mv["id"]})

    def _react_service_timeout(self, msg: Dict[str, Any], info: Dict[str, Any]) -> List[Dict[str, Any]]:
        from .rules import MAX_REASKS, PERSON, draft
        s = self.state
        kind = info.get("kind")
        out: List[Dict[str, Any]] = []
        if kind == "move":
            mv = s.moves.get(info.get("for"))
            if mv is not None and mv["open"] and mv["moved_id"] is None and ("move", f"{mv['service']}:move") not in s.open_helps:
                out.append(self._move_help(mv, msg["id"], f"{mv['to']} has not reported {mv['service']} running "
                                                           f"(service_moved) in time."))
        elif kind == "service_check":
            req = s.service_checks.get(info.get("for"))
            mv = s.moves.get(req["move"]) if req else None
            if mv is not None and mv["open"] and mv["check_id"] == info.get("for"):
                if mv["reasks"] < MAX_REASKS:
                    nxt = self._service_check_request(mv, msg["id"], {req["checker"]})
                    if nxt is not None:
                        return [nxt]
                if ("move", f"{mv['service']}:move") not in s.open_helps:
                    out.append(self._move_help(mv, msg["id"], f"Nobody checked {mv['service']} on {mv['to']} in time."))
        elif kind == "return":
            home = info.get("machine")
            away = self.services_away_unmoving(home) if home else []
            if away and ("services_away", f"{home}:away") not in s.open_helps:
                out.append(draft("help", [PERSON], re=msg["id"],
                                 body=f"{home} is done but has not taken back {', '.join(away)}. Answer with data.decision "
                                      "\"wait\" (more time) or \"skip\" (they stay where they are today).",
                                 data={"reason": "services_away", "machine": home, "kind": "away", "services": away}))
        return out

    def _decide_service(self, msg: Dict[str, Any], info: Dict[str, Any]) -> bool:
        """The person's decision on a service help. True if it was one."""
        s = self.state
        reason, decision = info.get("reason"), msg["data"].get("decision")
        if reason == "services_held":
            m = info["machine"]
            if decision == "down":
                s.waivers[m] = sorted(set(s.waivers.get(m, [])) | set(info.get("services") or []))
                return True
            if decision == "wait":
                s.held_wait[m] = msg["ts"] + self.cfg.rules.overdue_wait_s
                return True
            return False  # skip goes through the usual path (the slot is skipped)
        if reason == "move":
            name = info["machine"]
            if decision == "skip":
                self._cancel_move(name, "the person dropped the move")
            elif decision == "wait":
                mv = s.moves.get(info.get("move"))
                if mv is not None and mv["open"] and mv["moved_id"] is None:
                    self._close(lambda e, k=mv["id"]: e.key == (k, "move"))
                    self._expect({"id": mv["id"], "ts": msg["ts"]}, "move", {mv["to"]}, ("service_moved",),
                                 self.cfg.rules.overdue_wait_s, None, loose=False)
                elif mv is not None and mv["open"]:
                    mv["reasks"] += 1
            return True
        if reason == "services_away":
            home = info["machine"]
            if decision == "skip":
                for n in info.get("services") or []:
                    if n in s.svc and s.svc[n]["host"] != home:
                        s.svc[n]["left"] = True
            else:
                self._expect(msg, "return", {home}, ("move_back",), self.cfg.rules.overdue_wait_s, home)
            return True
        return False

    def _help_current_service(self, info: Dict[str, Any]) -> Optional[bool]:
        s = self.state
        kind = info.get("kind")
        if kind == "held":
            m = info.get("machine")
            return (s.phase.get(m) == "pending" and self.open_slot() == (s.claims.get(m) or {}).get("slot")
                    and bool(self.held(m)))
        if kind == "move":
            v = s.svc.get(info.get("machine"))
            return bool(v and v["move"] and v["move"] == info.get("move"))
        if kind == "away":
            return bool(self.services_away_unmoving(info.get("machine")))
        return None

    def services_settled(self) -> bool:
        """No move or stray copy is open, and every movable service is at home (or the person left it away)."""
        s = self.state
        return not self.open_moves() and all(not v["stray"] and (v["host"] == v["home"] or v["left"] or not v["movable"])
                                             for v in s.svc.values())
