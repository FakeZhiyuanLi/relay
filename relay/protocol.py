"""Message envelope, types and validation for the relay channel.

Validation here is about shape only (fields, types, sizes). Whether a well-formed message is allowed is
decided by relay.rules.
"""

from __future__ import annotations

import json
import re as _re
import time
from typing import Any, Dict, Iterable, List, Optional

AGENT_TYPES = (
    "survey",
    "propose",
    "object",
    "agree",
    "evidence",
    "going_down",
    "back",
    "check_result",
    "rollback",
    "help",
    "note",
    "move_service",
    "move_back",
    "service_moved",
)
# resumed: the hub serves the run again after it was not running for a minute or more (data.gap_s); every open
# deadline moves later by exactly gap_s.
CHANNEL_TYPES = ("check_request", "refused", "timeout", "approve_request", "help", "resumed")
PERSON_TYPES = ("approved", "answer", "stop")
ALL_TYPES = tuple(dict.fromkeys(AGENT_TYPES + CHANNEL_TYPES + PERSON_TYPES))

CHANNEL = "channel"
PERSON = "person"
APP = "app"  # the approval app: reads as the console does, and approves and answers for the person
ALL = "all"

BODY_MAX = 2048
DATA_MAX = 4096
WHY_MAX = 1024
REASONING_MAX = 16384
WITHIN_MIN_S = 5
WITHIN_MAX_S = 86400
MAX_DEPTH = 8

_HHMM = _re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class InvalidMessage(ValueError):
    """A message is malformed. The text says what is wrong, for the sender to fix."""


def utc_iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _depth(value: Any, level: int = 0) -> int:
    if level > MAX_DEPTH:
        return level
    if isinstance(value, dict):
        return max([_depth(v, level + 1) for v in value.values()] or [level + 1])
    if isinstance(value, list):
        return max([_depth(v, level + 1) for v in value] or [level + 1])
    return level


def _size(name: str, value: Any) -> int:
    if _depth(value) > MAX_DEPTH:
        raise InvalidMessage(f"{name} is nested deeper than {MAX_DEPTH} levels")
    try:
        return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    except (UnicodeEncodeError, ValueError, TypeError) as e:
        raise InvalidMessage(f"{name} is not valid JSON text: {type(e).__name__}") from None


def _text(name: str, value: Any, limit: int) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise InvalidMessage(f"{name} must be a string")
    try:
        n = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise InvalidMessage(f"{name} is not valid Unicode text") from None
    if n > limit:
        raise InvalidMessage(f"{name} is longer than {limit} bytes")
    return value


def _nonempty_dict(value: Any) -> bool:
    return isinstance(value, dict) and len(value) > 0


def _int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def normalize(raw: Any, sender: str, participants: Iterable[str], placement_data: bool = False) -> Dict[str, Any]:
    """Check a submitted message and return it in canonical form, without id, run and at.

    `sender` comes from the caller's token. `participants` are the machine names of the run. `placement_data`
    (runs in options mode, `Rules.placement_data`) checks the shapes of a note's forecast, offer and plan and of a
    propose's placement; otherwise those keys are free, as they were before the placement milestone.
    Raises InvalidMessage on any problem of shape.
    """
    if not isinstance(raw, dict):
        raise InvalidMessage("a message must be a JSON object")
    known = {"to", "type", "re", "body", "data", "why", "expects", "reasoning", "from", "id", "run", "at"}
    extra = sorted(set(raw) - known)
    if extra:
        raise InvalidMessage("unknown fields: " + ", ".join(repr(x)[:40] for x in extra[:5]))
    if "from" in raw and raw["from"] not in (None, sender):
        raise InvalidMessage(f"from must be your own name ({sender}) or left out")

    machines = list(participants)
    mtype = raw.get("type")
    if mtype not in ALL_TYPES:
        raise InvalidMessage("type must be one of: " + ", ".join(ALL_TYPES))

    to = raw.get("to", [ALL])
    if isinstance(to, str):
        to = [to]
    if not isinstance(to, list) or not to or len(to) > 16 or not all(isinstance(t, str) for t in to):
        raise InvalidMessage("to must be a non-empty list of names")
    allowed_to = set(machines) | {PERSON, ALL}
    bad = [t for t in to if t not in allowed_to]
    if bad:
        raise InvalidMessage("unknown recipients: " + ", ".join(repr(b)[:40] for b in bad[:5]))
    to = sorted(set(to))

    re_id = raw.get("re")
    if re_id is not None and (not _int(re_id) or re_id < 1):
        raise InvalidMessage("re must be a message id")

    body = _text("body", raw.get("body"), BODY_MAX)
    why = _text("why", raw.get("why"), WHY_MAX)
    reasoning = _text("reasoning", raw.get("reasoning"), REASONING_MAX)

    data = raw.get("data", {})
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise InvalidMessage("data must be an object")
    if _size("data", data) > DATA_MAX:
        raise InvalidMessage(f"data is larger than {DATA_MAX} bytes")

    expects = raw.get("expects")
    if expects is not None:
        expects = _expects(expects, machines)

    _check_data(mtype, data, len(machines), machines, placement_data)

    return {
        "from": sender,
        "to": to,
        "type": mtype,
        "re": re_id,
        "body": body,
        "data": data,
        "why": why,
        "expects": expects,
        "reasoning": reasoning,
    }


def _expects(value: Any, machines: List[str]) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise InvalidMessage("expects must be an object")
    _size("expects", value)
    senders = value.get("from")
    types = value.get("types")
    within = value.get("within_s")
    if not isinstance(senders, list) or not senders or not all(isinstance(s, str) for s in senders):
        raise InvalidMessage("expects.from must be a non-empty list of names")
    bad = [s for s in senders if s not in set(machines) | {PERSON}]
    if bad:
        raise InvalidMessage("expects.from has unknown names: " + ", ".join(bad))
    if not isinstance(types, list) or not types or not all(t in ALL_TYPES for t in types):
        raise InvalidMessage("expects.types must be a non-empty list of message types")
    if not _int(within) or not (WITHIN_MIN_S <= within <= WITHIN_MAX_S):
        raise InvalidMessage(f"expects.within_s must be an integer from {WITHIN_MIN_S} to {WITHIN_MAX_S}")
    extra = sorted(set(value) - {"from", "types", "within_s"})
    if extra:
        raise InvalidMessage("unknown fields in expects: " + ", ".join(extra))
    return {"from": sorted(set(senders)), "types": sorted(set(types)), "within_s": within}


SURVEY_GUESTS_MAX = 20  # the runtime keeps at most this many guest names (relay-priv's running_guests strings)
SURVEY_TEXT_MAX = 300  # one guest name, unknown-guest reason or error text in a survey


def _str_list(value: Any, limit: int) -> bool:
    return (isinstance(value, list) and len(value) <= limit
            and all(isinstance(x, str) and len(x) <= SURVEY_TEXT_MAX for x in value))


def _check_survey(data: Dict[str, Any]) -> None:
    """The shapes of the survey keys the agent runtime fills from its list_updates (rules.SURVEY_FACT_KEYS). The
    runtime moves a model's own values under these keys to data.reported first, so a bad shape here is a bug."""
    if "updates" in data and data["updates"] is not None and (not _int(data["updates"]) or data["updates"] < 0):
        raise InvalidMessage("data.updates must be the number of pending updates (an integer, 0 or more)")
    if "system_pending" in data and data["system_pending"] is not None and (
            not _int(data["system_pending"]) or data["system_pending"] < 0):
        raise InvalidMessage("data.system_pending must be the number of pending system updates (an integer, 0 or "
                             "more) or null")
    for k in ("reboot_required", "restart_expected", "dry_run"):
        if k in data and data[k] is not None and not isinstance(data[k], bool):
            raise InvalidMessage(f"data.{k} must be true or false")
    for k in ("guests", "guests_unknown"):
        if k in data and not _str_list(data[k], SURVEY_GUESTS_MAX):
            raise InvalidMessage(f"data.{k} must be a list of at most {SURVEY_GUESTS_MAX} texts")
    for k in ("manager", "list_error", "priv_error"):
        if k in data and data[k] is not None and (not isinstance(data[k], str) or len(data[k]) > SURVEY_TEXT_MAX):
            raise InvalidMessage(f"data.{k} must be text")
    if "priv" in data and data["priv"] is not None and not isinstance(data["priv"], dict):
        raise InvalidMessage("data.priv must be an object")


# Placement data (docs/PLACEMENT-DESIGN.md): what an agent may share in a note, and a non-binding placement plan.
# Shapes only; the channel's rules never read them. Only runs in options mode reserve these keys (`placement_data`
# of normalize): in a guided run, as before, a note's forecast, offer and plan and a propose's placement are free.
DOWN = "down"  # a placement: the service goes down with its home in its slot (a planned down)
PLACEMENT_MAX = 32  # services in one placement or forecast
POINTS_MAX = 200  # points in one forecast line
OFFER_KEYS = ("room", "cpu", "own_load", "cpu_free", "runtimes")
RUNTIMES_MAX = 16


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and value == value and abs(value) != float("inf")


def _check_points(name: str, value: Any, what: str) -> None:
    """[["HH:MM", value], ...]: values by UTC time, read as straight lines between the points."""
    if (not isinstance(value, list) or not 1 <= len(value) <= POINTS_MAX
            or not all(isinstance(p, list) and len(p) == 2 and isinstance(p[0], str) and _HHMM.match(p[0])
                       and _number(p[1]) and p[1] >= 0 for p in value)):
        raise InvalidMessage(f'{name} must be a list of ["HH:MM", {what}] points (UTC; {what} 0 or more; '
                             f"at most {POINTS_MAX})")


def _check_names(name: str, value: Any, what: str) -> None:
    if not isinstance(value, dict) or not value or len(value) > PLACEMENT_MAX:
        raise InvalidMessage(f"{name} must be an object of 1 to {PLACEMENT_MAX} {what}")
    if not all(isinstance(k, str) and k for k in value):
        raise InvalidMessage(f"{name} must be keyed by service names")


def _check_placement(name: str, value: Any, machines: Iterable[str]) -> None:
    """{service: machine or "down"}: where each service goes while its home is patched (not binding)."""
    _check_names(name, value, "services")
    allowed = set(machines) | {DOWN}
    bad = sorted(k for k, v in value.items() if not isinstance(v, str) or v not in allowed)
    if bad:
        raise InvalidMessage(f'{name} maps each service to a machine of this run or "down" ({", ".join(bad[:5])})')


def _check_forecast(value: Any) -> None:
    """{service: points} or {service: {"users": points, "load_per_100": n}}: users of each service by UTC time."""
    _check_names("data.forecast", value, "services")
    for svc, f in value.items():
        if isinstance(f, dict):
            extra = sorted(set(f) - {"users", "load_per_100"})
            if extra:
                raise InvalidMessage(f"data.forecast.{svc} takes users and load_per_100 only")
            if "load_per_100" in f and (not _number(f["load_per_100"]) or f["load_per_100"] < 0):
                raise InvalidMessage(f"data.forecast.{svc}.load_per_100 must be a number, 0 or more")
            _check_points(f"data.forecast.{svc}.users", f.get("users"), "users")
        else:
            _check_points(f"data.forecast.{svc}", f, "users")


def _check_offer(value: Any) -> None:
    """What a machine can give: free environments (room), cpu units, its own load by time (cpu units), free cpu by
    time span, the service kinds it runs."""
    if not isinstance(value, dict) or not value:
        raise InvalidMessage("data.offer must be a non-empty object: " + ", ".join(OFFER_KEYS))
    extra = sorted(set(value) - set(OFFER_KEYS))
    if extra:
        raise InvalidMessage("data.offer takes only " + ", ".join(OFFER_KEYS) + f" (not {', '.join(extra[:5])})")
    if "room" in value and (not _int(value["room"]) or value["room"] < 0):
        raise InvalidMessage("data.offer.room must be the number of free environments (an integer, 0 or more)")
    if "cpu" in value and (not _number(value["cpu"]) or value["cpu"] <= 0):
        raise InvalidMessage("data.offer.cpu must be the machine's cpu units (a number above 0)")
    if "own_load" in value:
        _check_points("data.offer.own_load", value["own_load"], "cpu units")
    if "cpu_free" in value:
        spans = value["cpu_free"]
        if (not isinstance(spans, list) or len(spans) > POINTS_MAX
                or not all(isinstance(x, list) and len(x) == 3 and all(isinstance(t, str) and _HHMM.match(t) for t in x[:2])
                           and _number(x[2]) and x[2] >= 0 for x in spans)):
            raise InvalidMessage('data.offer.cpu_free must be a list of ["HH:MM", "HH:MM", cpu units] spans (UTC)')
    if "runtimes" in value:
        rts = value["runtimes"]
        if (not isinstance(rts, list) or len(rts) > RUNTIMES_MAX or len(set(map(str, rts))) != len(rts)
                or not all(isinstance(r, str) and r and len(r) <= 64 for r in rts)):
            raise InvalidMessage(f"data.offer.runtimes must be a list of at most {RUNTIMES_MAX} distinct names")


def _check_note_shapes(data: Dict[str, Any], machines: Iterable[str]) -> None:
    """A note's optional placement data: forecast, offer and plan. A note without them is free, as before."""
    if "forecast" in data:
        _check_forecast(data["forecast"])
    if "offer" in data:
        _check_offer(data["offer"])
    if "plan" in data:
        _check_placement("data.plan", data["plan"], machines)


def _check_data(mtype: str, data: Dict[str, Any], machine_count: int, machines: Iterable[str] = (),
                placement_data: bool = False) -> None:
    if mtype == "propose":
        slot = data.get("slot")
        if not _int(slot) or not (1 <= slot <= machine_count):
            raise InvalidMessage(f"propose needs data.slot, an integer from 1 to {machine_count}")
        start = data.get("start")
        if start is not None and placement_data:
            # Options mode: no agreed start. A start after a service's peak would beat every plan the plan space
            # (relay.planner) measures, at no cost but a longer day (docs/PLACEMENT-DESIGN.md, "Review fixes").
            raise InvalidMessage("data.start is not taken in this run: a slot opens when the earlier slots pass "
                                 "(leave start out)")
        if start is not None and (not isinstance(start, str) or not _HHMM.match(start)):
            raise InvalidMessage("data.start must be HH:MM (UTC)")
        minutes = data.get("minutes")
        if minutes is not None and (not _int(minutes) or not (1 <= minutes <= 1440)):
            raise InvalidMessage("data.minutes must be an integer from 1 to 1440")
        if placement_data and "placement" in data:
            _check_placement("data.placement", data["placement"], machines)
    elif mtype in ("agree", "approved"):
        if not _int(data.get("version")) or data["version"] < 1:
            raise InvalidMessage(f"{mtype} needs data.version, the schedule version")
        if mtype == "approved" and "allow_reboot" in data:
            allow, names = data["allow_reboot"], set(machines)
            if (not isinstance(allow, list) or not all(isinstance(m, str) for m in allow)
                    or len(set(allow)) != len(allow) or any(m not in names for m in allow)):
                raise InvalidMessage("data.allow_reboot must be a list of distinct machine names")
    elif mtype == "check_result":
        if not isinstance(data.get("machine"), str):
            raise InvalidMessage("check_result needs data.machine")
        if not isinstance(data.get("pass"), bool):
            raise InvalidMessage("check_result needs data.pass, true or false")
        if "evidence" in data and not isinstance(data["evidence"], dict):
            raise InvalidMessage("data.evidence must be an object")
    elif mtype in ("going_down", "back", "rollback"):
        machine = data.get("machine")
        if machine is not None and not isinstance(machine, str):
            raise InvalidMessage("data.machine must be a name")
    elif mtype in ("object", "evidence"):
        if "evidence" in data and not isinstance(data["evidence"], dict):
            raise InvalidMessage("data.evidence must be an object")
        if "rule" in data and not isinstance(data["rule"], str):
            raise InvalidMessage("data.rule must be text")
        if "version" in data and (not _int(data["version"]) or data["version"] < 1):
            raise InvalidMessage("data.version must be a schedule version")
    elif mtype == "survey":
        _check_survey(data)
    elif mtype == "note":
        minutes = data.get("minutes")
        if minutes is not None and (not _int(minutes) or not (1 <= minutes <= 1440)):
            raise InvalidMessage("data.minutes must be an integer from 1 to 1440")
        if placement_data:
            _check_note_shapes(data, machines)
    elif mtype == "help":
        if data.get("reason") == "services_held":  # a planned down (from a host) or the channel's own
            names = data.get("services")
            if (not isinstance(names, list) or not names or len(names) > 16 or len(set(map(str, names))) != len(names)
                    or not all(isinstance(n, str) and n for n in names)):
                raise InvalidMessage('a help with data.reason "services_held" needs data.services, a list of the '
                                     "distinct services to let go down")
    elif mtype == "answer":
        if data.get("decision") not in (None, "wait", "skip", "down", "confirmed"):
            raise InvalidMessage('data.decision must be "wait", "skip", "down" or "confirmed"')
        if data.get("allow_reboot") is not None and not isinstance(data["allow_reboot"], bool):
            raise InvalidMessage("data.allow_reboot must be true or false")
    elif mtype in ("move_service", "move_back", "service_moved"):
        if not isinstance(data.get("service"), str) or not data["service"]:
            raise InvalidMessage(f"{mtype} needs data.service, the service's name")
        if mtype == "move_service" and not isinstance(data.get("to"), str):
            raise InvalidMessage("move_service needs data.to, the machine that takes the service "
                                 "(the envelope's to only lists who reads the message)")
        for k in ("from", "on"):
            if k in data and not isinstance(data[k], str):
                raise InvalidMessage(f"data.{k} must be a machine name")


def has_evidence(data: Dict[str, Any]) -> bool:
    return _nonempty_dict(data.get("evidence"))


def public_view(msg: Dict[str, Any], with_reasoning: bool = False) -> Dict[str, Any]:
    """A logged message as callers see it."""
    out = {k: msg[k] for k in ("id", "run", "at", "from", "to", "type", "re", "body", "data", "why", "expects")}
    if with_reasoning and msg.get("reasoning"):
        out["reasoning"] = msg["reasoning"]
    return out


def visible_to(msg: Dict[str, Any], who: str) -> bool:
    if who in (PERSON, "console", APP):
        return True
    return msg["from"] == who or ALL in msg["to"] or who in msg["to"]


def maybe_int(value: Optional[str]) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except ValueError:
        return None
