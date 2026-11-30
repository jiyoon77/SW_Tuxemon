# SPDX-License-Identifier: GPL-3.0
# team10: PvP message definitions on top of the existing CLIENT_INTERACTION event.
"""
PvP messages reuse ``EventType.CLIENT_INTERACTION``: the ``interaction``
field carries the message kind (``PVP_*``) and ``response`` carries a dict
payload. No new network event types are introduced.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Any

logger = logging.getLogger(__name__)

PVP_REQUEST = "PVP_REQUEST"
PVP_ANSWER = "PVP_ANSWER"
PVP_START = "PVP_START"
PVP_ACTION = "PVP_ACTION"
PVP_SYNC = "PVP_SYNC"
PVP_END = "PVP_END"

ALL_MESSAGES = frozenset(
    {PVP_REQUEST, PVP_ANSWER, PVP_START, PVP_ACTION, PVP_SYNC, PVP_END}
)

ACTION_KINDS = frozenset({"tech", "item", "swap", "forfeit"})
# cancel: the battle could not start (e.g. the other player is in a battle)
END_REASONS = frozenset({"win", "forfeit", "timeout", "disconnect", "cancel"})
SIDES = frozenset({"host", "guest"})

ROLE_HOST = "host"
ROLE_GUEST = "guest"


class ProtocolError(ValueError):
    """Raised when a PvP payload does not match its message definition."""


def is_pvp_message(interaction: str | None) -> bool:
    return interaction in ALL_MESSAGES


def _is_int(value: Any) -> bool:
    # bool is a subclass of int; it is never a valid number here.
    return isinstance(value, int) and not isinstance(value, bool)


def _require(payload: Mapping[str, Any], key: str, check: Callable[[Any], bool], what: str) -> None:
    if key not in payload:
        raise ProtocolError(f"missing field '{key}'")
    if not check(payload[key]):
        raise ProtocolError(f"field '{key}' must be {what}")


def _check_sync_monster(entry: Any) -> bool:
    if not isinstance(entry, Mapping):
        return False
    return (
        entry.get("side") in SIDES
        and _is_int(entry.get("slot"))
        and entry["slot"] >= 0
        and _is_int(entry.get("hp"))
        and isinstance(entry.get("status"), list)
        and all(isinstance(s, str) for s in entry["status"])
        and isinstance(entry.get("fainted"), bool)
    )


def validate(interaction: str | None, payload: Any) -> dict[str, Any]:
    """
    Check a PvP payload against its message definition.

    Returns a plain-dict copy of the payload, or raises ProtocolError.
    """
    if not is_pvp_message(interaction):
        raise ProtocolError(f"unknown PvP message '{interaction}'")
    if not isinstance(payload, Mapping):
        raise ProtocolError("payload must be a dict")

    _require(payload, "battle_id", lambda v: isinstance(v, str) and v != "", "a non-empty string")

    if interaction == PVP_ANSWER:
        _require(payload, "accept", lambda v: isinstance(v, bool), "a bool")
        # team10 design change: the host needs the guest's party for
        # PVP_START, so an acceptance carries it.
        if payload["accept"]:
            _require(payload, "party", lambda v: isinstance(v, list) and len(v) > 0, "a non-empty list")
    elif interaction == PVP_START:
        _require(payload, "seed", _is_int, "an int")
        _require(payload, "host_party", lambda v: isinstance(v, list), "a list")
        _require(payload, "guest_party", lambda v: isinstance(v, list), "a list")
    elif interaction == PVP_ACTION:
        _require(payload, "turn", lambda v: _is_int(v) and v >= 1, "an int >= 1")
        _require(payload, "kind", lambda v: v in ACTION_KINDS, f"one of {sorted(ACTION_KINDS)}")
        _require(payload, "slug", lambda v: isinstance(v, str), "a string")
        _require(payload, "target", lambda v: _is_int(v) and v >= 0, "an int >= 0")
    elif interaction == PVP_SYNC:
        _require(payload, "turn", lambda v: _is_int(v) and v >= 1, "an int >= 1")
        _require(
            payload,
            "monsters",
            lambda v: isinstance(v, list) and all(_check_sync_monster(m) for m in v),
            "a list of {side, slot, hp, status, fainted}",
        )
    elif interaction == PVP_END:
        _require(payload, "reason", lambda v: v in END_REASONS, f"one of {sorted(END_REASONS)}")
        _require(payload, "winner", lambda v: isinstance(v, str), "a string")
        # optional: "host" / "guest" / "" (draw); names can be the same
        if "winner_side" in payload and payload["winner_side"] not in SIDES | {""}:
            raise ProtocolError("field 'winner_side' must be host, guest or empty")

    return dict(payload)


def parse(interaction: str | None, payload: Any) -> dict[str, Any] | None:
    """Like validate(), but logs and returns None for a bad message."""
    try:
        return validate(interaction, payload)
    except ProtocolError as e:
        logger.warning(f"Rejected PvP message {interaction}: {e}")
        return None


def build_event(
    event_number: int, target_cuuid: str, interaction: str, payload: Mapping[str, Any]
) -> dict[str, Any]:
    """
    Build the CLIENT_INTERACTION event dict for a PvP message.

    char_dict is left out on purpose: client.player_interact() sends a
    partial char_dict that CharData.from_dict cannot parse, and the server
    accepts None (it only logs a warning).
    """
    body = validate(interaction, payload)
    return {
        "type": "CLIENT_INTERACTION",
        "event_number": event_number,
        "cuuid": None,
        "interaction": interaction,
        "map_name": None,
        "char_dict": None,
        "kb_key": None,
        "target": target_cuuid,
        "response": body,
    }


def send(client: Any, target_cuuid: str, interaction: str, payload: Mapping[str, Any]) -> None:
    """
    Send a PvP message to one client through the server relay.

    ``client`` is a TuxemonClient (needs ``event_counter`` and ``send_event``).
    """
    event = build_event(next(client.event_counter), target_cuuid, interaction, payload)
    client.send_event(event)
    logger.debug(f"Sent {interaction} to {target_cuuid}: {event['response']}")
