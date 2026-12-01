# SPDX-License-Identifier: GPL-3.0
# team10: unit tests for the PvP message layer (no network).
from __future__ import annotations

import json
import re
from itertools import count
from pathlib import Path

import pytest

from mods.team10.pvp import protocol as p
from tuxemon.network.networking import EventData, EventType

REPO = Path(__file__).resolve().parents[3]


class FakeClient:
    def __init__(self) -> None:
        self.event_counter = count(start=1)
        self.sent: list[dict] = []

    def send_event(self, event: dict) -> None:
        self.sent.append(event)


VALID = {
    p.PVP_REQUEST: {"battle_id": "b1"},
    p.PVP_ANSWER: {"battle_id": "b1", "accept": True, "party": [{"slug": "rockitten"}]},
    p.PVP_START: {"battle_id": "b1", "seed": 42, "host_party": [], "guest_party": []},
    p.PVP_ACTION: {"battle_id": "b1", "turn": 1, "kind": "tech", "slug": "ram", "target": 0},
    p.PVP_SYNC: {
        "battle_id": "b1",
        "turn": 1,
        "monsters": [{"side": "host", "slot": 0, "hp": 10, "status": ["poison"], "fainted": False}],
    },
    p.PVP_END: {"battle_id": "b1", "reason": "win", "winner": "Alice"},
}


@pytest.mark.parametrize("interaction", sorted(VALID))
def test_round_trip_through_event_data(interaction: str) -> None:
    client = FakeClient()
    p.send(client, "cuuid-target", interaction, VALID[interaction])

    (raw,) = client.sent
    # what the server does: json -> EventData.from_dict -> relay
    wire = json.loads(json.dumps(raw))
    event = EventData.from_dict(wire)
    assert event.type is EventType.CLIENT_INTERACTION
    assert event.interaction == interaction
    assert event.target == "cuuid-target"
    assert event.char_dict is None
    assert p.validate(event.interaction, event.response) == VALID[interaction]


def test_event_numbers_increase() -> None:
    client = FakeClient()
    p.send(client, "t", p.PVP_REQUEST, VALID[p.PVP_REQUEST])
    p.send(client, "t", p.PVP_REQUEST, VALID[p.PVP_REQUEST])
    assert [e["event_number"] for e in client.sent] == [1, 2]


BAD = [
    ("NOT_PVP", {"battle_id": "b1"}),
    (p.PVP_REQUEST, "not a dict"),
    (p.PVP_REQUEST, {}),
    (p.PVP_REQUEST, {"battle_id": ""}),
    (p.PVP_ANSWER, {"battle_id": "b1", "accept": "yes"}),
    (p.PVP_ANSWER, {"battle_id": "b1", "accept": True}),  # acceptance without party
    (p.PVP_ANSWER, {"battle_id": "b1", "accept": True, "party": []}),
    (p.PVP_START, {"battle_id": "b1", "seed": "42", "host_party": [], "guest_party": []}),
    (p.PVP_START, {"battle_id": "b1", "seed": True, "host_party": [], "guest_party": []}),
    (p.PVP_ACTION, {**VALID[p.PVP_ACTION], "kind": "dance"}),
    (p.PVP_ACTION, {**VALID[p.PVP_ACTION], "turn": 0}),
    (p.PVP_ACTION, {**VALID[p.PVP_ACTION], "target": -1}),
    (p.PVP_SYNC, {**VALID[p.PVP_SYNC], "monsters": [{"side": "left", "slot": 0, "hp": 1, "status": [], "fainted": False}]}),
    (p.PVP_SYNC, {**VALID[p.PVP_SYNC], "monsters": [{"side": "host", "slot": 0, "hp": 1}]}),
    (p.PVP_END, {**VALID[p.PVP_END], "reason": "bored"}),
]


@pytest.mark.parametrize("interaction,payload", BAD)
def test_bad_messages_rejected(interaction, payload) -> None:
    with pytest.raises(p.ProtocolError):
        p.validate(interaction, payload)
    assert p.parse(interaction, payload) is None


def test_send_refuses_bad_payload() -> None:
    client = FakeClient()
    with pytest.raises(p.ProtocolError):
        p.send(client, "t", p.PVP_ACTION, {"battle_id": "b1"})
    assert client.sent == []


def _po_keys(path: Path) -> set[str]:
    return set(re.findall(r'^msgid "([^"]+)"', path.read_text(encoding="utf-8"), re.M))


def test_all_pvp_translation_keys_exist_in_en_us() -> None:
    used: set[str] = set()
    for src in (REPO / "mods" / "team10").rglob("*.py"):
        if "tests" in src.parts:
            continue
        used |= set(re.findall(r"""["'](pvp_[a-z0-9_]+)["']""", src.read_text(encoding="utf-8")))
    known = _po_keys(REPO / "mods/tuxemon/l18n/en_US/LC_MESSAGES/base.po")
    assert sorted(used - known) == []
