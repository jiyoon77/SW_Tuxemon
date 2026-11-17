# SPDX-License-Identifier: GPL-3.0
# team10: the game itself finds the PvP states and the startup rule.
from __future__ import annotations

import pytest


@pytest.fixture(scope="module")
def client():
    from tuxemon.headless_client import HeadlessClient
    from tuxemon.prepare import headless_init
    from tuxemon.session import local_session
    from tuxemon.user_config import CONFIG

    c = HeadlessClient(CONFIG.copy(), headless_init())
    local_session.set_client(c)
    return c


def test_states_are_discovered(client):
    names = set(client.state_manager.state_repository._state_dict)
    assert {"PvpLobbyState", "PvpRequestState"} <= names
    # core states are still there and not replaced
    assert {"ChoiceState", "MultiplayerMenu", "CombatState"} <= names


def test_startup_rule_listed_and_importable(client):
    from tuxemon.database.runtime import db
    from tuxemon.startup_rules import load_mod_startup_rules

    meta = db.mod_metadata.get_mod_metadata("tuxemon")
    assert "mods.team10.rules.PvpStartupRule" in meta.startup_rules
    rules = load_mod_startup_rules(client, client.config, None)
    assert any(type(r).__name__ == "PvpStartupRule" for r in rules)


def _fake_player():
    from types import SimpleNamespace

    return SimpleNamespace(
        monsters=[],
        items=[],
        mission_controller=SimpleNamespace(get_missions_with_met_prerequisites=lambda: []),
    )


def _manager(client):
    from types import SimpleNamespace

    from tuxemon.world.manager import WorldMenuManager

    manager = WorldMenuManager(client)
    manager.menu_renderer = SimpleNamespace(open_monster_menu=lambda: None, update_menu_from_manager=lambda: None)
    return manager


def test_original_add_item_never_shows(client):
    """Documents the original bug that made rules.py wrap the menu instead."""
    manager = _manager(client)
    manager.add_item("pvp_menu", lambda: None)
    assert [i.key for i in manager.menu_items] == ["pvp_menu"]
    keys = [i.key for i in manager.build_current_menu_items(_fake_player())]
    assert "pvp_menu" not in keys


def test_pvp_item_shown_above_exit_once(client):
    from mods.team10.rules import add_pvp_menu_item

    manager = _manager(client)
    add_pvp_menu_item(manager, lambda: None)
    add_pvp_menu_item(manager, lambda: None)
    keys = [i.key for i in manager.build_current_menu_items(_fake_player())]
    assert keys.count("pvp_menu") == 1
    assert keys.index("pvp_menu") == keys.index("exit") - 1


def test_rule_installs_controller(client, monkeypatch):
    from mods.team10 import rules
    from mods.team10.pvp.game_ui import get_controller
    from tuxemon.network.event_dispatcher import EventDispatcher

    monkeypatch.setattr(EventDispatcher, "handlers", dict(EventDispatcher.handlers))
    rule = rules.PvpStartupRule(client, client.config)
    rule.apply()
    assert get_controller(client) is not None
    assert get_controller(client).net is client.network_manager.client
