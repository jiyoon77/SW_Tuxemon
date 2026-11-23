# SPDX-License-Identifier: GPL-3.0
# team10: reproduction tests for bugs found in the original code while
# building PvP. Each test failed before its fix.
from __future__ import annotations

from types import SimpleNamespace


# --- 1. WorldMenuManager.add_item() items never show (fix(menu)) ---------------------


def _fake_player():
    return SimpleNamespace(
        monsters=[],
        items=[],
        mission_controller=SimpleNamespace(get_missions_with_met_prerequisites=lambda: []),
    )


def _world_menu_manager(client):
    from tuxemon.world.manager import WorldMenuManager

    manager = WorldMenuManager(client)
    manager.menu_renderer = SimpleNamespace(open_monster_menu=lambda: None, update_menu_from_manager=lambda: None)
    return manager


def test_add_item_shows_in_world_menu(client):
    manager = _world_menu_manager(client)
    manager.add_item("pvp_menu", lambda: None)
    keys = [i.key for i in manager.build_current_menu_items(_fake_player())]
    assert keys.count("pvp_menu") == 1


def test_add_item_still_skips_duplicate_of_built_in_item(client):
    manager = _world_menu_manager(client)
    manager.add_item("menu_options", lambda: None)  # same label as the built-in OPTIONS item
    keys = [i.key for i in manager.build_current_menu_items(_fake_player())]
    assert keys.count("menu_options") == 1


# --- 2. Server listens from the start: is_connected() always True (fix(network)) ------


def test_new_game_is_not_hosting_or_connected(client):
    from tuxemon.network.manager import NetworkManager

    manager = NetworkManager(client)
    manager.initialize()
    try:
        assert manager.is_host() is False
        assert manager.is_connected() is False
    finally:
        manager.shutdown()


def _menu_with_fake_network(listening: bool):
    from tuxemon.states.multiplayer import MultiplayerMenu

    calls = []
    server = SimpleNamespace(
        listening=listening,
        server_port=40081,
        server=SimpleNamespace(start_listening=lambda port: calls.append(("listen", port))),
    )
    net_client = SimpleNamespace(connect_to_host=lambda host, port: calls.append(("connect", host, port)))
    menu = object.__new__(MultiplayerMenu)
    menu.network = SimpleNamespace(server=server, client=net_client)
    menu.client = SimpleNamespace(pop_state=lambda state=None: calls.append(("pop",)))
    return menu, server, calls


def test_host_game_starts_server_and_connects_own_client(monkeypatch):
    import tuxemon.states.multiplayer as mp

    monkeypatch.setattr(mp, "open_dialog", lambda client, text: None)
    menu, server, calls = _menu_with_fake_network(listening=False)
    mp.MultiplayerMenu.host_game(menu)
    assert ("listen", 40081) in calls
    assert ("connect", "127.0.0.1", 40081) in calls
    assert server.listening is True
