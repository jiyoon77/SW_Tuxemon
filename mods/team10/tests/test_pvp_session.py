# SPDX-License-Identifier: GPL-3.0
# team10: unit tests for PvpSession (no network, fake monsters).
from __future__ import annotations

from types import SimpleNamespace

import pytest

from mods.team10.pvp.session import PvpSession, side_monsters


class FakeStatusHandler:
    def __init__(self, slugs=()):
        self.status = [SimpleNamespace(slug=s) for s in slugs]

    def get_statuses(self):
        return self.status


class FakeMonster:
    def __init__(self, hp, statuses=()):
        self.current_hp = hp
        self.status = FakeStatusHandler(statuses)

    @property
    def is_fainted(self):
        return self.current_hp <= 0


def make_status(slug, _monster):
    return SimpleNamespace(slug=slug)


def host(**kw):
    return PvpSession(battle_id="b1", opponent_cuuid="guest-c", role="host", my_name="Hana", opponent_name="Gil", **kw)


def guest(**kw):
    return PvpSession(battle_id="b1", opponent_cuuid="host-c", role="guest", my_name="Gil", opponent_name="Hana", **kw)


def action(turn=1, battle_id="b1", slug="ram"):
    return {"battle_id": battle_id, "turn": turn, "kind": "tech", "slug": slug, "target": 0}


def test_role_validation_and_sides():
    assert host().opponent_side == "guest"
    assert guest().my_side == "guest"
    with pytest.raises(ValueError):
        PvpSession(battle_id="b", opponent_cuuid="c", role="spectator")


def test_turn_increment_clears_old_turn():
    s = host()
    assert s.store_remote_action(action(turn=1))
    assert s.next_turn() == 2
    assert s.peek_remote_action(1) is None
    assert s.make_action("tech", "ram", 0)["turn"] == 2


def test_store_and_pop_remote_action():
    s = guest()
    assert s.store_remote_action(action(turn=1))
    assert s.peek_remote_action()["slug"] == "ram"
    assert s.pop_remote_action()["slug"] == "ram"
    assert s.pop_remote_action() is None


def test_action_for_future_turn_is_kept():
    s = guest()
    assert s.store_remote_action(action(turn=2))
    assert s.pop_remote_action() is None
    s.next_turn()
    assert s.pop_remote_action()["turn"] == 2


def test_duplicate_action_keeps_first():
    s = host()
    assert s.store_remote_action(action(slug="ram"))
    assert not s.store_remote_action(action(slug="tip"))
    assert s.pop_remote_action()["slug"] == "ram"


def test_other_battle_id_and_past_turn_ignored():
    s = host()
    assert not s.store_remote_action(action(battle_id="other"))
    s.next_turn()
    assert not s.store_remote_action(action(turn=1))
    assert not s.store_remote_action({"battle_id": "b1", "turn": 2})  # invalid
    assert s.remote_actions == {}


def test_timeout_and_default_action():
    s = host(turn_timeout=30.0)
    assert not s.is_timed_out(100.0)  # timer not started
    s.start_turn(100.0)
    assert not s.is_timed_out(129.9)
    assert s.is_timed_out(130.0)
    a = s.default_action(["ram", "tip"], target=1)
    assert (a["kind"], a["slug"], a["target"], a["turn"]) == ("tech", "ram", 1, 1)
    assert s.default_action([])["kind"] == "forfeit"


def test_disconnect_gives_win_to_remaining_player():
    s = host()
    assert s.on_disconnect("someone-else") is None
    end = s.on_disconnect("guest-c")
    assert end == {"battle_id": "b1", "reason": "disconnect", "winner": "Hana"}
    assert s.finished
    assert s.on_disconnect("guest-c") is None  # only once


def test_timeout_forfeit_gives_win_to_opponent():
    assert guest().on_timeout_forfeit()["winner"] == "Hana"


def test_make_sync_then_apply_sync_makes_values_equal():
    h, g = host(), guest()
    host_view = {
        "host": [FakeMonster(30, ["poison"]), FakeMonster(0, ["faint"])],
        "guest": [FakeMonster(12)],
    }
    guest_view = {
        "host": [FakeMonster(25), FakeMonster(3)],
        "guest": [FakeMonster(12)],
    }
    sync = h.make_sync(side_monsters("host", host_view["host"]) + side_monsters("guest", host_view["guest"]))

    mismatches = g.apply_sync(sync, lambda side, slot: guest_view[side][slot], make_status)
    assert {(m.side, m.slot, m.field) for m in mismatches} == {
        ("host", 0, "hp"),
        ("host", 0, "status"),
        ("host", 1, "hp"),
        ("host", 1, "status"),
        ("host", 1, "fainted"),
    }
    for side in ("host", "guest"):
        for hm, gm in zip(host_view[side], guest_view[side]):
            assert gm.current_hp == hm.current_hp
            assert [x.slug for x in gm.status.status] == [x.slug for x in hm.status.status]
            assert gm.is_fainted == hm.is_fainted

    # Applying the same snapshot again finds nothing to fix.
    assert g.apply_sync(sync, lambda side, slot: guest_view[side][slot], make_status) == []


def test_apply_sync_rejects_other_battle_and_bad_payload():
    g = guest()
    other = {"battle_id": "zzz", "turn": 1, "monsters": []}
    assert g.apply_sync(other, lambda *_: None, make_status) is None
    assert g.apply_sync({"battle_id": "b1"}, lambda *_: None, make_status) is None
