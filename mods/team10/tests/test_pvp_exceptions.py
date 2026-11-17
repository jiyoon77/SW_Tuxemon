# SPDX-License-Identifier: GPL-3.0
# team10: exception handling (section 5) and is_pvp=False regression.
from __future__ import annotations

import random
from types import SimpleNamespace

import pytest

from mods.team10.tests.test_pvp_combat import make_state, start  # noqa: F401  (start is a fixture)
from mods.team10.tests.test_pvp_determinism import action_script, make_party_data, run_battle


# --- join by IP (MultiplayerMenu override) -------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("192.168.0.5", ("192.168.0.5", 40081)),
        (" 127.0.0.1 ", ("127.0.0.1", 40081)),
        ("10.0.0.2-5000", ("10.0.0.2", 5000)),
        ("abc", None),
        ("10.0.0.2-0", None),
        ("10.0.0.2-99999", None),
        ("10.0.0.2-x", None),
    ],
)
def test_parse_address(raw, expected):
    from mods.team10.states.pvp_multiplayer import parse_address

    assert parse_address(raw) == expected


def test_join_by_ip_connects(client):  # noqa: F811
    import mods.team10.states.pvp_multiplayer as mp

    calls, dialogs = [], []
    menu = object.__new__(mp.MultiplayerMenu)
    menu.network = SimpleNamespace(
        client=SimpleNamespace(connect_to_host=lambda h, p: calls.append((h, p))),
        server=SimpleNamespace(server_port=40081),
    )
    menu.client = SimpleNamespace(remove_state_by_name=lambda n: calls.append(("removed", n)))
    orig = mp.open_dialog
    mp.open_dialog = lambda c, t: dialogs.append(t)
    try:
        menu._join_address("192.168.0.7")
        menu._join_address("not an ip")
    finally:
        mp.open_dialog = orig
    assert calls == [("192.168.0.7", 40081), ("removed", "MultiplayerMenu")]
    assert len(dialogs) == 2


def test_multiplayer_menu_override_registered(client):  # noqa: F811
    import mods.team10.states.pvp_multiplayer as mp

    assert client.state_manager.state_repository._state_dict["MultiplayerMenu"] is mp.MultiplayerMenu


# --- save disabled during PvP ----------------------------------------------------------


def test_save_disabled_while_busy(client):  # noqa: F811
    from mods.team10.rules import add_pvp_menu_item
    from mods.team10.tests.test_pvp_wiring import _fake_player, _manager

    busy = {"value": False}
    manager = _manager(client)
    manager.menu_flags.set_enabled("menu_save", True)
    add_pvp_menu_item(manager, lambda: None, lambda: busy["value"])

    def save_enabled():
        return [i.enabled for i in manager.build_current_menu_items(_fake_player()) if i.key == "menu_save"]

    assert save_enabled() == [True]
    busy["value"] = True
    assert save_enabled() == [False]


# --- turn timer ----------------------------------------------------------------------------


@pytest.fixture
def host(client, start):  # noqa: F811
    st = make_state(client, start, "host")
    st.clear_combat_states = lambda: None
    yield st
    st.battle_rng.uninstall()
    st._unpatch_combat_session(st.combat_session)


def test_timeout_picks_first_usable_technique(host):
    host.pvp.start_turn(100.0)
    assert not host.local_decided()
    assert not host.pvp.is_timed_out(129.0)
    assert host.pvp.is_timed_out(130.0)

    host.auto_decide()
    mon = host.parties["host"][0]
    first = [t for t in mon.moves.get_moves() if not t.is_recharging][0]
    (sent,) = host.controller.actions
    assert (sent["kind"], sent["slug"], sent["target"]) == ("tech", first.slug, 1)
    assert host.local_decided()
    assert len(host.alerts) == 1


def test_timeout_without_usable_technique_forfeits(host):
    mon = host.parties["host"][0]
    for tech in mon.moves.get_moves():
        tech.cooldown.remaining = 99  # recharging
    assert all(t.is_recharging for t in mon.moves.get_moves())
    host.auto_decide()
    assert host.controller.actions[-1]["kind"] == "forfeit"


def test_update_triggers_timeout(host, monkeypatch):
    from mods.team10.states.pvp_combat import PvpCombatState
    from tuxemon.states.combat_state import CombatState

    monkeypatch.setattr(CombatState, "update_combat_phase", lambda self: None)
    host.pvp.start_turn(0.0)
    monkeypatch.setattr(PvpCombatState, "now", staticmethod(lambda: 31.0))
    PvpCombatState.update_combat_phase(host)
    assert host.controller.actions and host.controller.actions[0]["kind"] == "tech"


# --- end of battle -----------------------------------------------------------------------------


def test_disconnect_ends_battle_but_normal_end_waits(host, monkeypatch):
    from tuxemon.combat.machine import CombatPhase

    phases = []
    host.transition_phase = phases.append
    host.on_end({"battle_id": "b1", "reason": "win", "winner": "Gil"})
    assert phases == []  # the host gets there itself after the last turn
    host.on_end({"battle_id": "b1", "reason": "disconnect", "winner": "Hana"})
    assert phases == [CombatPhase.END_COMBAT]
    assert host.phase == CombatPhase.END_COMBAT
    assert host.alerts  # "{name} left the battle. You win!"


# --- is_pvp=False: single battles behave as before ---------------------------------------------


def test_combat_context_default_is_not_pvp():
    from tuxemon.combat.combat_context import BattleMode, CombatContext, CombatType

    ctx = CombatContext(session=None, teams=[], combat_type=CombatType.MONSTER, battle_mode=BattleMode.SINGLE)
    assert ctx.is_pvp is False


@pytest.mark.parametrize("combat_type_name", ["MONSTER", "TRAINER"])
def test_single_battle_unchanged_after_pvp_battle(client, combat_type_name):  # noqa: F811
    """Wild and trainer battles give the same result before and after a PvP battle ran."""
    import tuxemon.combat.session as combat_session_module
    import tuxemon.formula as formula
    from tuxemon.combat.combat_context import CombatType
    from tuxemon.combat.session import CombatSession

    combat_type = CombatType[combat_type_name]
    seed = 11
    party = make_party_data(seed)
    script = action_script(seed, 40)

    before = run_battle(client, seed, party, script, combat_type=combat_type)
    run_battle(client, seed, party, script, battle_rng=True)  # a PvP battle in between
    after = run_battle(client, seed, party, script, combat_type=combat_type)

    assert before.turns == after.turns and before.ended_on >= 1
    assert formula.random is random and combat_session_module.random is random
    fresh = CombatSession()
    assert "enqueue_action" not in fresh.__dict__ and "sort" not in fresh.action_queue.__dict__
