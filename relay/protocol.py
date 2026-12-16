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
CHANNEL_TYPES = ("check_request", "refused", "timeout", "approve_request", "help")
PERSON_TYPES = ("approved", "answer", "stop")
ALL_TYPES = tuple(dict.fromkeys(AGENT_TYPES + CHANNEL_TYPES + PERSON_TYPES))

CHANNEL = "channel"
PERSON = "person"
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


def normalize(raw: Any, sender: str, participants: Iterable[str]) -> Dict[str, Any]:
    """Check a submitted message and return it in canonical form, without id, run and at.

    `sender` comes from the caller's token. `participants` are the machine names of the run.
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

    _check_data(mtype, data, len(machines))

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


def _check_data(mtype: str, data: Dict[str, Any], machine_count: int) -> None:
    if mtype == "propose":
        slot = data.get("slot")
        if not _int(slot) or not (1 <= slot <= machine_count):
            raise InvalidMessage(f"propose needs data.slot, an integer from 1 to {machine_count}")
        start = data.get("start")
        if start is not None and (not isinstance(start, str) or not _HHMM.match(start)):
            raise InvalidMessage("data.start must be HH:MM (UTC)")
        minutes = data.get("minutes")
        if minutes is not None and (not _int(minutes) or not (1 <= minutes <= 1440)):
            raise InvalidMessage("data.minutes must be an integer from 1 to 1440")
    elif mtype in ("agree", "approved"):
        if not _int(data.get("version")) or data["version"] < 1:
            raise InvalidMessage(f"{mtype} needs data.version, the schedule version")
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
    elif mtype == "note":
        minutes = data.get("minutes")
        if minutes is not None and (not _int(minutes) or not (1 <= minutes <= 1440)):
            raise InvalidMessage("data.minutes must be an integer from 1 to 1440")
    elif mtype == "answer":
        if data.get("decision") not in (None, "wait", "skip", "down"):
            raise InvalidMessage('data.decision must be "wait", "skip" or "down"')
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
    if who in (PERSON, "console"):
        return True
    return msg["from"] == who or ALL in msg["to"] or who in msg["to"]


def maybe_int(value: Optional[str]) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except ValueError:
        return None
