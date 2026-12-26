"""Services that move to another machine during their home's slot, so they stay up (rules for the referee).

A movable service (for example an Incus or Podman environment) runs on its `host`. Before the host goes down
for its slot, its owner moves the service elsewhere: `move_service` (the owner of the host asks a machine with
room to take it), the target's agent starts a copy and posts `service_moved`, and a third agent checks the
service there. Only a passing check moves `host`; the old copy keeps serving until then. After its own check
passes, the home takes its services back with `move_back`. A copy that fails its check is rolled back with
`move_back` before anything is patched. A host whose slot is open may also ask the person to let some of its
services go down with it for the slot although a machine has room for them (a planned down: its own help with
data.reason "services_held"); the person decides as on the channel's services_held Help.

Every state that is not settled has a deadline or a Help for the person, so a day never stops in silence: an
open move (its report, its check), a failed copy (its rollback), a service waiting to go home (its return), a
service that cannot go home (the person decides), and a slot no machine has room to relieve (the person
decides).

The referee mixes these rules in (class Referee(ServiceRules)). Every state change here, like everywhere in the
referee, comes from a logged message, so a replay reaches the same state.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Set, Tuple

from .protocol import InvalidMessage

SERVICE_TYPES = ("move_service", "move_back", "service_moved")
# Helps about services: the person's decisions for each.
SERVICE_HELPS = {"services_held": ("down", "wait", "skip"), "move": ("wait", "skip"), "services_away": ("wait", "skip")}
SERVICE_RULES = {"services_held", "moves_open", "capacity", "not_host", "move_target", "move_open", "move_failed", "move_early",
                 "guests_first", "no_move_pending", "planned_down"}
# Rules other agents' messages can change (a refusal may come from a race in a concurrent round).
SERVICE_RACE_RULES = {"services_held", "moves_open", "capacity", "move_target", "move_open", "guests_first", "move_early",
                      "no_move_pending", "planned_down"}
# Deadlines of service states: timeout kinds handled here.
SERVICE_TIMEOUTS = ("move", "service_check", "svc_recheck", "return", "stray", "held", "away", "held_move")
# A slot's deadline waits for moving services this many times; after that the person gets the usual slot Help.
MAX_SLOT_HOLDS = 3


def init_service_state(state: Any, cfg: Any) -> None:
    state.svc = {s.name: {"home": s.home, "host": s.home, "size": s.size, "movable": s.movable, "move": None,
                          "stray": None, "failed_on": [], "declined": [], "left": False} for s in cfg.services}
    state.moves: Dict[int, Dict[str, Any]] = {}  # move id (the move_service or move_back message) -> record
    state.service_checks: Dict[int, Dict[str, Any]] = {}  # check_request id -> {machine, service, checker, move, open}
    state.waivers: Dict[str, List[str]] = {}  # machine -> services the person let go down with it in its slot
    state.held_wait: Dict[str, float] = {}  # machine -> until when the person asked to wait (no new Help)
    state.away_wait: Dict[str, float] = {}  # home -> until when the person asked to wait about services it cannot take back
    state.slot_holds: Dict[str, int] = {}  # machine -> how often its slot deadline waited for services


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
        """Room kept for m's own services that will come back (no move of them open yet)."""
        return sum(self.state.svc[n]["size"] for n in self.returning() if self.state.svc[n]["home"] == m)

    def push_room(self, m: str) -> int:
        """Room a push to m may use: a home's room for its own services coming back stays theirs."""
        return self.room(m) - self.home_reserve(m)

    def room_for(self, name: str, to: str) -> int:
        """Room on `to` for this service. A service going home may use all of its home's free room: what the home
        keeps for its returning services is kept for any of them, whichever moves first."""
        if to == self.state.svc[name]["home"] and name in self.returning():
            return self.room(to)
        return self.push_room(to)

    def held(self, m: str) -> List[str]:
        """Movable services that keep m from going down: hosted there, in a move to or from it, or a failed copy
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

    def not_again(self, name: str) -> List[str]:
        """Machines this service does not move to again today: it failed its check there, or the person dropped a
        move of it there."""
        v = self.state.svc[name]
        return v["failed_on"] + v["declined"]

    def moves_closed(self) -> Optional[str]:
        """Why no service may move now (for everyone), or None: the rules _check_move_service and _check_move_back
        apply to every move (a rollback of a failed copy is never closed)."""
        s = self.state
        if s.approved is None:
            return "not approved yet"
        down = self._machines_down()
        if down:
            return f"{', '.join(down)} is down in its slot"
        return None

    def _own_slot_open(self, m: str) -> bool:
        s = self.state
        slot = (s.claims.get(m) or {}).get("slot")
        return s.approved is not None and slot is not None and self.open_slot() == slot

    def move_targets(self, name: str) -> List[str]:
        """Machines a move_service of this service from its host would be accepted to now (a dry run)."""
        v = self.state.svc[name]
        if not v["movable"]:
            return []
        out = []
        agreed = next((x.move_to for x in self.cfg.services if x.name == name), "")
        if agreed == "down" and v["host"] == v["home"]:
            return []  # the agreed plan lets it go down with its home: the channel asks the person
        for t in self.names:
            if t == v["host"]:
                continue
            probe = {"from": v["host"], "type": "move_service", "re": None, "data": {"service": name, "to": t}, "probe": True}
            if self._check_move_service(probe) is None:
                out.append(t)
        return out

    def open_moves(self) -> List[int]:
        return sorted(mid for mid, mv in self.state.moves.items() if mv["open"])

    def _machines_down(self) -> List[str]:
        return sorted(m for m, p in self.state.phase.items() if p == "down")

    def _home_released_up(self, home: str) -> bool:
        """The home is done, or the person skipped it while it was up: it runs and can take its service back."""
        s = self.state
        return s.phase[home] == "done" or (s.phase[home] == "skipped" and not s.skipped_down.get(home))

    def _away(self, name: str) -> bool:
        v = self.state.svc[name]
        return v["movable"] and v["host"] != v["home"] and not v["left"] and not v["move"] and not v["stray"]

    def _home_open(self, n: str) -> bool:
        """The service is away and its home is released, up, and not ruled out for it today."""
        v = self.state.svc[n]
        return self._away(n) and self._home_released_up(v["home"]) and v["home"] not in self.not_again(n)

    def returning(self) -> List[str]:
        """Services away whose home is released and has free room for them now: they go home before anything
        else."""
        s = self.state
        return sorted(n for n, v in s.svc.items() if self._home_open(n) and self.room(v["home"]) >= v["size"])

    def waiting_for_room(self) -> List[str]:
        """Services away whose home is released but full (guests run there): they wait. While their host is pending,
        its slot decides (they move, or the person lets them go down with it); once nothing moves or goes home
        and their host is released, the person decides (stuck_away)."""
        s = self.state
        return sorted(n for n, v in s.svc.items() if self._home_open(n) and self.room(v["home"]) < v["size"])

    def stuck_away(self) -> List[str]:
        """Services away whose home is released but cannot take them back (it failed there, it is down or lost, or
        it stays full while nothing moves and their host has no slot left): only the person can decide (leave
        them where they are)."""
        s = self.state
        out = [n for n, v in s.svc.items() if self._away(n)
               and (s.phase[v["home"]] in ("done", "skipped"))
               and (v["home"] in self.not_again(n) or not self._home_released_up(v["home"]))]
        full = [n for n in self.waiting_for_room() if s.phase[s.svc[n]["host"]] in ("done", "skipped")]
        if full and not self.service_blockers():
            out += full
        return sorted(out)

    def service_blockers(self) -> List[str]:
        """What keeps every machine from going down now (moves_open), in words."""
        s = self.state
        out = [f"{s.moves[i]['service']} is moving to {s.moves[i]['to']}" for i in self.open_moves()]
        out += [f"{n}'s failed copy on {v['stray']} is not rolled back" for n, v in sorted(s.svc.items()) if v["stray"]]
        out += [f"{n} goes home to {s.svc[n]['home']} first" for n in self.returning()]
        return out

    def _target_problem(self, name: str, to: str) -> Optional[str]:
        """Why `to` cannot take the service now, or None."""
        s = self.state
        v = s.svc[name]
        if to not in self.names:
            return f"{to} is not a machine of this run"
        if to == v["host"]:
            return f"{name} already runs on {to}"
        p = s.phase[to]
        home_back = to == v["home"] and self._home_released_up(to)
        if p not in ("pending", "done") and not home_back:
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
        return [t for t in self.names if self._target_problem(name, t) is None and self.room_for(name, t) >= v["size"]
                and t not in self.not_again(name)]

    def hosted(self, m: str) -> List[str]:
        return sorted(n for n, v in self.state.svc.items() if v["host"] == m and v["movable"])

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
        ret, stuck, waiting = set(self.returning()), set(self.stuck_away()), set(self.waiting_for_room())
        out = {}
        for name, v in s.svc.items():
            mv = s.moves.get(v["move"]) if v["move"] else None
            out[name] = {"home": v["home"], "host": v["host"], "size": v["size"], "movable": v["movable"],
                         "stray": v["stray"], "left": v["left"], "failed_on": self.not_again(name),
                         "returning": name in ret, "stuck": name in stuck, "waiting_for_room": name in waiting,
                         "move": None if mv is None else {"id": mv["id"], "kind": mv["kind"], "from": mv["from"],
                                                          "to": mv["to"], "moved": mv["moved_id"] is not None,
                                                          # Options mode: when service_moved is due, after the copies
                                                          # queued before it on the taker (Round 2 step 2).
                                                          **(self.move_due(mv) if self.cfg.rules.placement_data else {})},
                         **self._service_traits(name)}
        return out

    def _service_traits(self, name: str) -> Dict[str, Any]:
        """The config's public traits of a service (kind, depends_on, colocate), only those that are set, so a
        config without them shows exactly what it showed before."""
        sc = next((x for x in self.cfg.services if x.name == name), None)
        if sc is None:
            return {}
        out: Dict[str, Any] = {}
        if sc.kind:
            out["kind"] = sc.kind
        if sc.depends_on:
            out["depends_on"] = list(sc.depends_on)
        if sc.colocate:
            out["colocate"] = True
        if sc.move_to:
            out["move_to"] = sc.move_to
        return out

    # ----------------------------------------------------------------- check

    def _service_of(self, msg: Dict[str, Any]) -> Optional[Any]:
        name = msg["data"].get("service")
        return name if name in self.state.svc else None

    def _check_move_service(self, msg: Dict[str, Any]) -> Optional[Any]:
        from .rules import START_GRACE_S, Refusal, _hhmm
        s = self.state
        name, me, to = msg["data"]["service"], msg["from"], msg["data"].get("to")
        v = s.svc[name]
        if s.approved is None:
            return Refusal("not_approved", "services move only after the schedule is approved", msg["re"])
        if v["host"] != me:
            if v["home"] == me:
                if self._home_released_up(me):
                    r = self._check_move_back({"from": me, "type": "move_back", "re": None, "data": {"service": name}})
                    when = "now: post move_back" if r is None else f"when it may ({r.reason})"
                else:
                    when = f"only after your own check passes (you are {s.phase[me]})"
                return Refusal("not_host", f"{name} runs on {v['host']}; {v['host']} sends it with move_service, and "
                               f"you take it back with move_back {when}", msg["re"])
            return Refusal("not_host", f"{name} runs on {v['host']}, not on {me}; only its host's owner moves it",
                           msg["re"])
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
        if name in self.returning() and to != v["home"]:
            return Refusal("move_target", f"{name} goes home to {v['home']} first ({v['home']} takes it back with "
                           "move_back)", msg["re"])
        if self.released(me) and to != v["home"]:
            return Refusal("move_target", f"{name} stays on {me} ({s.phase[me]}) until {v['home']} takes it back: "
                           "services move only to free a machine for its slot", msg["re"])
        going_home = to == v["home"] and self._home_released_up(to)
        if s.phase.get(me) == "pending" and not going_home and not self._own_slot_open(me):
            mine = (s.claims.get(me) or {}).get("slot")
            return Refusal("move_early", f"{me} moves services out when its own slot opens (open slot "
                           f"{self.open_slot()}, yours {mine}); a guest goes home once its home is done",
                           msg["re"])
        start, now = self.start_at(me), getattr(self, "_now", None)
        if (s.phase.get(me) == "pending" and not going_home and not msg.get("probe") and start is not None and now is not None
                and now < start - START_GRACE_S):
            # Its agreed start counts for the whole slot, so also for the moves that come before going_down.
            return Refusal("move_early", f"{me}'s slot starts at {_hhmm(start)} UTC as agreed: its services leave from then on, not before; it is {_hhmm(now)} UTC",
                           msg["re"])
        why = self._target_problem(name, to)
        if why:
            return Refusal("move_target", why, msg["re"])
        agreed = next((x.move_to for x in self.cfg.services if x.name == name), "")
        if agreed and agreed not in ("down", to) and to != v["home"] and agreed not in v["failed_on"] + v["declined"]:
            return Refusal("move_target", f"the agreed plan sends {name} to {agreed}", msg["re"])
        if to in v["failed_on"]:
            return Refusal("move_failed", f"{name} failed its check on {to} today; choose another machine", msg["re"])
        if to in v["declined"]:
            return Refusal("move_failed", f"the person dropped a move of {name} to {to} today; choose another machine",
                           msg["re"])
        if self.room_for(name, to) < v["size"]:
            kept = self.home_reserve(to)
            return Refusal("capacity", f"{to} has room for {max(self.room_for(name, to), 0)} of {self.capacity(to)} "
                           f"environments{f' ({kept} kept for its own services coming back)' if kept else ''}; "
                           f"{name} needs {v['size']}", msg["re"], {"room": max(self.room_for(name, to), 0)})
        guests = [n for n in self.returning() if s.svc[n]["host"] == me and n != name]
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
            if v["host"] == me:
                probe = {"from": me, "type": "move_service", "re": None, "data": {"service": name, "to": v["home"]}}
                r = self._check_move_service(probe)
                tail = (f"send it home with move_service (data.service \"{name}\", data.to \"{v['home']}\")" if r is None
                        else f"it cannot go home now ({r.reason})")
                return Refusal("not_host", f"move_back is only for {v['home']}, {name}'s home; you host it: {tail}",
                               msg["re"])
            return Refusal("not_host", f"only {v['home']}, {name}'s home, takes it back", msg["re"])
        if v["host"] == me:
            return Refusal("move_target", f"{name} is already at home on {me}", msg["re"])
        if v["move"]:
            mv = s.moves[v["move"]]
            return Refusal("move_open", f"{name} already has a move to {mv['to']} open", msg["re"])
        if self._machines_down():
            return Refusal("moves_open", f"{', '.join(self._machines_down())} is down in its slot; services move "
                           "between slots", msg["re"])
        if not self._home_released_up(me):
            return Refusal("move_target", f"{name} goes back after {me}'s own check passes ({me} is {s.phase[me]}); "
                           f"a passing check of {name} does not count", msg["re"])
        if me in self.not_again(name):
            return Refusal("move_failed", f"{name} does not move to {me} again today (its check failed there, or the "
                           "person dropped that move)", msg["re"])
        if self.room_for(name, me) < v["size"]:
            return Refusal("capacity", f"{me} has room for {max(self.room_for(name, me), 0)} of {self.capacity(me)} "
                           f"environments; {name} needs {v['size']}", msg["re"], {"room": max(self.room_for(name, me), 0)})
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
        name, host = msg["data"].get("service"), msg["data"].get("machine")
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
        """going_down: no machine goes down while it holds a movable service, while any move or failed copy is
        open, or while a released home's service waits to go home."""
        from .rules import Refusal
        s = self.state
        if not s.svc:
            return None
        held = self.held(m)
        if held:
            moving = [n for n in held if s.svc[n]["move"] or s.svc[n]["stray"]]
            detail = ", ".join(f"{n} ({'moving' if n in moving else 'runs here'})" for n in held)
            return Refusal("services_held", f"{m} still holds {detail}. Move each with move_service to a machine in "
                           "your_targets and wait for its check; if no machine can take one, the channel asks the person",
                           re_id, {"services": held})
        blockers = self.service_blockers()
        if blockers:
            return Refusal("moves_open", "; ".join(blockers) + ". Machines go down only when no service is moving",
                           re_id)
        return None

    # ----------------------------------------------------------------- planned downs

    def is_planned_down(self, msg: Dict[str, Any]) -> bool:
        """A host's own help with data.reason "services_held": it asks the person to let the services it names
        go down with its machine in its slot, even though a machine may have room for them (a planned down).
        Only one that names its services (a non-empty list of names): a help logged before planned downs existed,
        with that reason and no such list, replays as the agent's ordinary help it was."""
        data = msg.get("data") if isinstance(msg.get("data"), dict) else {}
        names = data.get("services")
        return (msg.get("type") == "help" and msg.get("from") in self.names and data.get("reason") == "services_held"
                and isinstance(names, list) and bool(names) and all(isinstance(n, str) for n in names))

    def _check_planned_down(self, msg: Dict[str, Any]) -> Optional[Any]:
        """A planned down is asked by the host whose own slot is open, about services it hosts that are not moving,
        while the person is not deciding about its services already."""
        from .rules import Refusal, _hhmm
        s = self.state
        me, names = msg["from"], msg["data"]["services"]
        if not s.svc:
            return Refusal("sender", "this run has no services to move")
        unknown = [n for n in names if n not in s.svc]
        if unknown:
            raise InvalidMessage(f"data.services names no service of this run: {', '.join(unknown)} "
                                 f"({', '.join(sorted(s.svc))})")
        if s.phase[me] != "pending" or not self._own_slot_open(me):
            mine = (s.claims.get(me) or {}).get("slot")
            return Refusal("planned_down", f"{me} asks to let its services go down when its own slot is open "
                           f"(open slot {self.open_slot()}, yours {mine}; {me} is {s.phase[me]})", msg["re"])
        hid = s.open_helps.get(("services_held", f"{me}:held"))
        if hid is not None:
            return Refusal("help_open", f"the person is already deciding about {me}'s services (help {hid})", hid)
        bad = []
        for n in names:
            v = s.svc[n]
            if v["host"] != me:
                bad.append(f"{n} runs on {v['host']}, not on {me}")
            elif not v["movable"]:
                bad.append(f"{n} is not movable: it goes down with {me} anyway")
            elif v["move"] or v["stray"]:
                bad.append(f"{n} has a move or a failed copy open")
            elif n in s.waivers.get(me, []):
                bad.append(f"the person already let {n} go down with {me}")
        if bad:
            return Refusal("planned_down", "; ".join(bad), msg["re"])
        until = s.held_wait.get(me, 0.0)
        if self._now is not None and self._now < until:
            return Refusal("planned_down", f"the person asked to wait about {me}'s services until {_hhmm(until)} UTC",
                           msg["re"])
        return None

    def _still_planned(self, m: str, names: List[str]) -> List[str]:
        """The services of a planned down that still run on m and are not moving (not let go down yet)."""
        s = self.state
        return [n for n in names if n in s.svc and s.svc[n]["host"] == m and not s.svc[n]["move"]
                and not s.svc[n]["stray"] and n not in s.waivers.get(m, [])]

    def _copy_s(self, name: str) -> float:
        """A service's copy time from the config (copy_minutes; 0 for a stateless one): the referee knows no copy
        factor, so a remote taker's copy takes longer than this."""
        sc = next((x for x in self.cfg.services if x.name == name), None)
        return float(sc.copy_minutes * 60) if sc is not None and sc.data == "local" else 0.0

    def _queued_on(self, to: str, before: Optional[int]) -> List[Dict[str, Any]]:
        """Options mode: the open moves to `to` whose copy is not reported yet (service_moved), asked before message
        `before` (all of them when None), oldest first: the copies queued on that taker."""
        return [mv for mid, mv in sorted(self.state.moves.items())
                if mv["open"] and mv["to"] == to and mv["moved_id"] is None and mv["kind"] in ("push", "back")
                and (before is None or mid < before)]

    def move_due(self, mv: Dict[str, Any]) -> Dict[str, Any]:
        """Options mode: when an open move's service_moved is due (its deadline), and the copies queued before it on
        the taker. Facts of the move, the same for every agent; nothing about other machines."""
        e = self.state.expectations.get((mv["id"], "move"))
        due = (time.strftime("%H:%M:%S UTC", time.gmtime(e.deadline))
               if e is not None and not e.closed and mv["moved_id"] is None else None)
        return {"due": due, "queued_after": [q["service"] for q in self._queued_on(mv["to"], mv["id"])]}

    def asked_down(self, m: str) -> List[str]:
        """The services an open planned down of m names: the person is deciding whether they go down with m, so
        the channel does not tell m to move them meanwhile."""
        s = self.state
        hid = s.open_helps.get(("services_held", f"{m}:held"))
        info = s.helps.get(hid) or {} if hid is not None else {}
        return list(info.get("services") or []) if info.get("planned") else []

    def planned_down_subject(self, msg: Dict[str, Any]) -> Dict[str, Any]:
        """What a planned down is about: the same subject as the channel's services_held Help for that machine
        (so one is open at a time and the person's decisions are the same), marked planned."""
        m = msg["from"]
        return {"reason": "services_held", "subject": f"{m}:held", "machine": m, "kind": "held", "timeout": None,
                "blocked": False, "services": list(msg["data"]["services"]), "move": None, "planned": True}

    def may_reboot_skipped(self, m: str) -> bool:
        """A machine the person skipped while it was up may reboot only if it holds no movable service."""
        return not self.held(m)

    # ----------------------------------------------------------------- apply

    def _apply_service(self, msg: Dict[str, Any]) -> None:
        s = self.state
        mid, mtype, data = msg["id"], msg["type"], msg["data"]
        name = data.get("service")
        if mtype in ("move_service", "move_back") and s.svc[name]["stray"] and mtype == "move_back":
            v = s.svc[name]  # rollback: the copy is dropped, the service never left its host
            s.moves[mid] = {"id": mid, "service": name, "kind": "rollback", "from": v["stray"], "to": v["host"],
                            "moved_id": None, "check_id": None, "reasks": 0, "open": False, "result": "rolled_back",
                            "asked_ts": msg["ts"], "by": msg["from"]}
            v["stray"] = None
            self._close(lambda e: e.key[1] == "stray" and e.machine == name)
            self._close_helps(name, ("stray",), f"{name}'s copy was rolled back")
        elif mtype in ("move_service", "move_back"):
            v = s.svc[name]
            to = data["to"] if mtype == "move_service" else v["home"]
            s.moves[mid] = {"id": mid, "service": name, "kind": "push" if mtype == "move_service" else "back",
                            "from": v["host"], "to": to, "moved_id": None, "check_id": None, "reasks": 0, "open": True,
                            "result": None, "asked_ts": msg["ts"], "by": msg["from"]}
            v["move"] = mid
            self._moot_away_helps(v["home"])
            within = self.cfg.rules.check_within_s
            if self.cfg.rules.placement_data:
                # Options mode (Round 2 step 2): the taker copies one service at a time, so the copies already
                # queued on it come first: their copy minutes (the config's) are added to this move's deadline.
                within += sum(self._copy_s(q["service"]) for q in self._queued_on(to, mid))
            self._expect(msg, "move", {to}, ("service_moved",), within, name, loose=False)
        elif mtype == "service_moved":
            v = s.svc[name]
            mv = s.moves[v["move"]]
            mv["moved_id"] = mid
            self._close(lambda e, k=mv["id"]: e.key == (k, "move"))
            if self.cfg.rules.placement_data:
                # The taker has finished this copy: each move still queued on it gets check_within_s from now at
                # least (exact whatever its copy factor, which the referee does not know).
                for q in self._queued_on(mv["to"], None):
                    for e in s.expectations.values():
                        if not e.closed and e.key == (q["id"], "move") and e.deadline < msg["ts"] + self.cfg.rules.check_within_s:
                            e.deadline = msg["ts"] + self.cfg.rules.check_within_s
                            e.anchor = msg["ts"]
            self._close_helps(name, ("move",), f"{mv['to']} reported {name} running")
        elif mtype == "check_request":
            s.service_checks[mid] = {"machine": data["machine"], "service": name, "checker": msg["to"][0] if msg["to"] else "",
                                     "move": data.get("move"), "open": True}
            mv = s.moves.get(data.get("move"))
            if mv is not None:
                # One check at a time: a re-ask replaces the earlier request, and counts.
                for rid, r in s.service_checks.items():
                    if rid != mid and r["open"] and r["move"] == mv["id"]:
                        r["open"] = False
                        self._close(lambda e, k=rid: e.key[0] == k)
                if mv["check_id"] is not None:
                    mv["reasks"] += 1
                mv["check_id"] = mid
                self._close(lambda e, k=mv["id"]: e.key == (k, "svc_recheck"))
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
            self._close(lambda e, k=mv["id"]: e.key[0] == k)
            self._close_helps(name, ("move",), f"{name}'s move was checked")
            if data.get("pass"):
                mv["result"] = "moved"
                v["host"] = mv["to"]
                if v["host"] == v["home"]:
                    v["left"] = False  # home after all: the person's "leave it" no longer applies
            else:
                mv["result"] = "failed"
                v["failed_on"].append(mv["to"])
                v["stray"] = mv["to"]
                # The rollback is expected from the owner of the host the service never left.
                self._expect(msg, "stray", {v["host"]}, ("move_back",), self.cfg.rules.back_within_s, name, loose=False)

    def _moot_away_helps(self, home: str) -> None:
        """A services_away Help whose services no longer wait (one is moving, or all are home) is moot."""
        s = self.state
        hid = s.open_helps.get(("services_away", f"{home}:away"))
        if hid is not None and not self._help_current_service(s.helps.get(hid) or {}):
            s.moot_helps[s.open_helps.pop(("services_away", f"{home}:away"))] = "its services are moving or home"

    def _sync_service_deadlines(self, msg: Dict[str, Any]) -> None:
        """After every message: a released home with services to take back has a return deadline; one with none
        has no deadline. Called at the end of apply."""
        s = self.state
        if not s.svc:
            return
        homes = {s.svc[n]["home"] for n in self.returning()}
        asked = {h for h in homes if ("services_away", f"{h}:away") in s.open_helps}
        homes -= asked  # the person is deciding about them: no new deadline until then
        for e in s.expectations.values():
            if not e.closed and e.key[1] == "return" and e.machine not in homes:
                e.closed = True
        have = {e.machine for e in s.expectations.values() if not e.closed and e.key[1] == "return"}
        for home in sorted(homes - have):
            self._expect(msg, "return", {home}, ("move_back",), self.cfg.rules.check_within_s, home, loose=False)
        # The open slot's machine could move a service out now but has not: a deadline that wakes it (a timeout
        # addressed to it that names the step), never a Help: the person is asked only when no machine has room.
        idle, begin = self._idle_holder(msg["ts"])
        for e in s.expectations.values():
            if not e.closed and e.key[1] == "held_move" and e.machine != idle:
                e.closed = True
        if idle and not any(not e.closed and e.key[1] == "held_move" for e in s.expectations.values()):
            # From the agreed start, if it is still to come: the wake comes check_within_s after the slot may begin.
            within = int(begin - msg["ts"]) + self.cfg.rules.check_within_s
            self._expect(msg, "held_move", {idle}, ("move_service",), within, idle, loose=False)

    def _idle_holder(self, ts: float) -> Tuple[Optional[str], float]:
        """The open slot's pending machine, if nothing moves, no lost or skipped machine keeps it from going down,
        and a service it hosts could move out now (a dry run accepts it); with when its slot may begin (its
        agreed start less the grace, or now)."""
        from .rules import START_GRACE_S
        s = self.state
        slot = self.open_slot() if s.approved is not None else None
        m = s.leases.get(slot) if slot is not None else None
        if m is None or s.phase.get(m) != "pending" or self.service_blockers() or self.blocked_by(m):
            return None, ts
        start = self.start_at(m)
        begin = max(ts, start - START_GRACE_S) if start is not None else ts
        if not self._could_move_out(m):
            return None, ts
        return m, begin

    def _could_move_out(self, m: str) -> List[str]:
        """The services m hosts that could move out now, less those its open planned down names (the person is
        deciding about them)."""
        s, asked = self.state, set(self.asked_down(m))
        return [n for n in self.held(m) if s.svc[n]["host"] == m and n not in asked and self.move_targets(n)]

    def service_timeout_draft(self, e: Any) -> Optional[Tuple[List[str], str]]:
        """Recipients and text of a service deadline's timeout, when they differ from the generic ones."""
        if e.key[1] != "held_move":
            return None
        m = e.machine
        if self.cfg.rules.service_guidance == "options":
            # Options mode names no machine and no service order: the host chooses (your_targets) the machine and
            # the order (a list here would be in name order, and the order can change the cost), or plans a
            # service down. The agent's view lists the services in its seeded rotation.
            return [m], (f"{m}'s slot is open and no service is moving: move each service in "
                         "your_slot_waits_for_services out with move_service (the order is yours to choose; "
                         "your_targets lists the machines that may take each) or ask the person to let it go down "
                         "with your machine, then post going_down.")
        steps = [f"{n} to one of {', '.join(self.move_targets(n))}" for n in self._could_move_out(m)]
        return [m], (f"{m}'s slot is open and no service is moving: move each service out with move_service "
                     f"({'; '.join(steps) or 'see service_todo'}), then post going_down.")

    def _cancel_move(self, name: str, why: str) -> None:
        """The person gave up on an open move: it closes; a copy it may have made is stopped (not allowed)."""
        s = self.state
        v = s.svc[name]
        if v["move"]:
            mv = s.moves[v["move"]]
            mv["open"] = False
            mv["result"] = "cancelled"
            if mv["to"] not in v["declined"]:
                v["declined"].append(mv["to"])  # not that machine again today: the person said so
            for rid, r in s.service_checks.items():
                if r["open"] and r["move"] == mv["id"]:
                    r["open"] = False
                    self._close(lambda e, k=rid: e.key[0] == k)
            self._close(lambda e, k=mv["id"]: e.key[0] == k)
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

    def _ask_check(self, mv: Dict[str, Any], re_id: int, avoid: Set[str] = frozenset()) -> Dict[str, Any]:
        """A check of the moved copy, or a Help when nobody is left to check it."""
        req = self._service_check_request(mv, re_id, avoid)
        if req is not None:
            return req
        return self._move_help(mv, re_id, f"Nobody is left to check {mv['service']} on {mv['to']}.")

    def _react_service(self, msg: Dict[str, Any], asked: bool = False) -> List[Dict[str, Any]]:
        from .rules import PERSON
        s = self.state
        out: List[Dict[str, Any]] = []
        mtype, data = msg["type"], msg["data"]
        if mtype == "service_moved":
            v = s.svc[data["service"]]
            out.append(self._ask_check(s.moves[v["move"]], msg["id"]))
        if mtype == "answer":
            info = s.helps.get(msg["re"]) or {}
            if info.get("reason") == "move" and msg["data"].get("decision") == "wait":
                mv = s.moves.get(info.get("move"))
                live = {e.key[0] for e in s.expectations.values() if not e.closed and e.key[1] == "expects"}
                if mv is not None and mv["open"] and mv["moved_id"] is not None and not any(
                        r["open"] and rid in live for rid, r in s.service_checks.items() if r["move"] == mv["id"]):
                    req = self._service_check_request(mv, msg["id"])
                    if req is not None:
                        out.append(req)
        if not asked and not any(d["type"] == "help" for d in out):
            # Whenever nothing is moving, a slot holder that no machine can relieve goes to the person, and so do
            # services that cannot go home (unless the person said wait about them).
            slot = self.open_slot()
            holder = s.leases.get(slot) if slot is not None else None
            h = self._held_help(holder, msg["id"], msg.get("ts"))
            if h is not None:
                out.append(h)
            h = self._stuck_help(msg["id"], msg.get("ts"))
            if h is not None:
                out.append(h)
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
        if not held or self.service_blockers():
            return None  # something is moving or going home: that changes where there is room
        stuck = [n for n in held if not self.targets_for(n)]
        if not stuck or ("services_held", f"{m}:held") in s.open_helps:
            return None
        if ts is not None and ts < s.held_wait.get(m, 0.0):
            return None  # the person said wait
        return draft("help", [PERSON], re=re_id,
                     body=f"{m}'s slot is open, but no machine can take {self._why_stuck(stuck)}. Answer with data.decision "
                          f"\"down\" ({', '.join(stuck)} go{'es' if len(stuck) == 1 else ''} down with {m} during its slot), "
                          f"\"wait\" (try again later) or \"skip\" ({m} is not patched today).",
                     data={"reason": "services_held", "machine": m, "kind": "held", "services": stuck})

    def _why_stuck(self, names: List[str]) -> str:
        """Each service with why no machine can take it: no room, or a machine ruled out for it today."""
        s = self.state
        parts = []
        for n in names:
            out = self.not_again(n)
            failed = [t for t in out if t in s.svc[n]["failed_on"]]
            why = []
            if failed:
                why.append(f"its copy failed its check on {', '.join(failed)} today")
            dropped = [t for t in out if t not in failed]
            if dropped:
                why.append(f"the person dropped its move to {', '.join(dropped)}")
            parts.append(f"{n} ({'; '.join(why)}; no other machine has room)" if why else f"{n} (no machine has room)")
        return ", ".join(parts)

    def _stuck_help(self, re_id: int, ts: Optional[float] = None) -> Optional[Dict[str, Any]]:
        """Services whose home cannot take them back: the person leaves them where they are (or waits)."""
        from .rules import PERSON, draft
        s = self.state
        by_home: Dict[str, List[str]] = {}
        for n in self.stuck_away():
            by_home.setdefault(s.svc[n]["home"], []).append(n)
        for home, names in sorted(by_home.items()):
            if ("services_away", f"{home}:away") in s.open_helps:
                continue
            if ts is not None and ts < s.away_wait.get(home, 0.0):
                continue
            where = ", ".join(f"{n} on {s.svc[n]['host']}" for n in names)
            full = [n for n in names if n in self.waiting_for_room()]
            why = (f" ({home} is full: {', '.join(g for g in self.hosted(home) if s.svc[g]['home'] != home)} "
                   "run there and cannot move)" if full else "")
            return draft("help", [PERSON], re=re_id,
                         body=f"{home} cannot take back {where} today{why}. Answer with data.decision \"skip\" (they "
                              "stay where they run today) or \"wait\" (ask again later).",
                         data={"reason": "services_away", "machine": home, "kind": "away", "services": names})
        return None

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
        elif kind in ("service_check", "svc_recheck"):
            req = s.service_checks.get(info.get("for")) if kind == "service_check" else None
            mv = s.moves.get(req["move"]) if req else s.moves.get(info.get("for"))
            if mv is not None and mv["open"] and (kind == "svc_recheck" or mv["check_id"] == info.get("for")):
                if mv["reasks"] < MAX_REASKS:
                    nxt = self._service_check_request(mv, msg["id"], {req["checker"]} if req else set())
                    if nxt is not None:
                        return [nxt]
                if ("move", f"{mv['service']}:move") not in s.open_helps:
                    out.append(self._move_help(mv, msg["id"], f"Nobody checked {mv['service']} on {mv['to']} in time."))
        elif kind == "stray":
            name = info.get("machine")
            v = s.svc.get(name)
            if v and v["stray"] and ("move", f"{name}:stray") not in s.open_helps:
                out.append(draft("help", [PERSON], re=msg["id"],
                                 body=f"{name}'s copy on {v['stray']} failed its check and {v['host']} has not rolled it "
                                      "back (move_back). Answer with data.decision \"skip\" (the channel drops the copy) "
                                      "or \"wait\".",
                                 data={"reason": "move", "machine": name, "kind": "stray"}))
        elif kind == "return":
            home = info.get("machine")
            away = [n for n in self.returning() if s.svc[n]["home"] == home]
            if away and ("services_away", f"{home}:away") not in s.open_helps:
                out.append(draft("help", [PERSON], re=msg["id"],
                                 body=f"{home} has not taken back {', '.join(away)}. Answer with data.decision \"wait\" "
                                      "(more time) or \"skip\" (they stay where they are today).",
                                 data={"reason": "services_away", "machine": home, "kind": "away", "services": away}))
        elif kind == "held":
            h = self._held_help(info.get("machine"), msg["id"], msg["ts"])
            if h is not None:
                out.append(h)
        elif kind == "away":
            h = self._stuck_help(msg["id"], msg["ts"])
            if h is not None:
                out.append(h)
        return out

    def _decide_service(self, msg: Dict[str, Any], info: Dict[str, Any]) -> bool:
        """The person's decision on a service help. True if it was one."""
        s = self.state
        reason, decision, kind = info.get("reason"), msg["data"].get("decision"), info.get("kind")
        if reason == "services_held":
            m = info["machine"]
            if decision == "down":
                names = info.get("services") or []
                if info.get("planned"):  # only those still on the machine (the host may have moved one meanwhile)
                    names = self._still_planned(m, names)
                s.waivers[m] = sorted(set(s.waivers.get(m, [])) | set(names))
                return True
            if decision == "wait":
                s.held_wait[m] = msg["ts"] + self.cfg.rules.overdue_wait_s
                self._expect(msg, "held", {m}, ("going_down",), self.cfg.rules.overdue_wait_s, m, loose=False)
                return True
            return False  # skip goes through the usual path (the slot is skipped)
        if reason == "move" and kind == "stray":
            name = info["machine"]
            if decision == "skip":
                s.svc[name]["stray"] = None
                self._close(lambda e: e.key[1] == "stray" and e.machine == name)
            else:
                self._expect(msg, "stray", {s.svc[name]["host"]}, ("move_back",), self.cfg.rules.overdue_wait_s, name,
                             loose=False)
            return True
        if reason == "move":
            name = info["machine"]
            mv = s.moves.get(info.get("move"))
            if decision == "skip":
                self._cancel_move(name, "the person dropped the move")
            elif mv is not None and mv["open"] and mv["moved_id"] is None:
                self._close(lambda e, k=mv["id"]: e.key == (k, "move"))
                self._expect({"id": mv["id"], "ts": msg["ts"]}, "move", {mv["to"]}, ("service_moved",),
                             self.cfg.rules.overdue_wait_s, name, loose=False)
            elif mv is not None and mv["open"]:
                mv["reasks"] = 0  # the person wants it asked again; react asks, or retries after a wait
                if self.service_checker(mv["from"], mv["to"]) is None:
                    self._expect({"id": mv["id"], "ts": msg["ts"]}, "svc_recheck", {mv["to"]}, ("check_result",),
                                 self.cfg.rules.overdue_wait_s, name, loose=False)
            return True
        if reason == "services_away":
            if decision == "skip":
                for n in info.get("services") or []:
                    if n in s.svc and s.svc[n]["host"] != s.svc[n]["home"]:
                        s.svc[n]["left"] = True
            elif any(n in self.stuck_away() for n in info.get("services") or []):
                home = info["machine"]
                s.away_wait[home] = msg["ts"] + self.cfg.rules.overdue_wait_s
                self._expect(msg, "away", {home}, ("move_back",), self.cfg.rules.overdue_wait_s, home, loose=False)
            else:
                home = info["machine"]
                self._close(lambda e: e.key[1] == "return" and e.machine == home)
                self._expect(msg, "return", {home}, ("move_back",), self.cfg.rules.overdue_wait_s, home, loose=False)
            return True
        return False

    def _help_current_service(self, info: Dict[str, Any]) -> Optional[bool]:
        s = self.state
        kind = info.get("kind")
        if kind == "held":
            m = info.get("machine")
            # A planned down applies while one of the services it names still runs on the machine, not moving.
            held = self._still_planned(m, info["services"]) if info.get("planned") else self.held(m)
            return (s.phase.get(m) == "pending" and self.open_slot() == (s.claims.get(m) or {}).get("slot")
                    and bool(held))
        if kind == "move":
            v = s.svc.get(info.get("machine"))
            return bool(v and v["move"] and v["move"] == info.get("move"))
        if kind == "stray":
            v = s.svc.get(info.get("machine"))
            return bool(v and v["stray"])
        if kind == "away":
            return any(n in s.svc and s.svc[n]["host"] != s.svc[n]["home"] and not s.svc[n]["left"]
                       and not s.svc[n]["move"] for n in info.get("services") or [])
        return None

    def services_blocking_slot(self, m: str) -> bool:
        """The slot holder waits for services (anything moving or going home, or the person's decision on its own
        services): its slot deadline waits too, as for a job window."""
        s = self.state
        if s.slot_holds.get(m, 0) >= MAX_SLOT_HOLDS:
            return False
        return bool(s.svc) and (bool(self.service_blockers()) or ("services_held", f"{m}:held") in s.open_helps
                                 or s.held_wait.get(m, 0.0) > s.last_ts)

    def services_settled(self) -> bool:
        """No move or failed copy is open, and every movable service is at home (or the person left it away)."""
        s = self.state
        return not self.open_moves() and all(not v["stray"] and (v["host"] == v["home"] or v["left"] or not v["movable"])
                                             for v in s.svc.values())
