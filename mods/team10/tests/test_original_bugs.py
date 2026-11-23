# SPDX-License-Identifier: GPL-3.0
# team10: reproduction tests for bugs found in the original code while
# building PvP. Each test failed before its fix.
from __future__ import annotations

from types import SimpleNamespace

import pytest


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


# --- 4. A menu whose items are all disabled crashes when it opens (fix(menu)) ----------


def test_menu_with_only_disabled_items_opens(client):
    """MultiplayerSelect with no servers found shows one disabled item."""
    client.network_manager.client.server_list = []
    state = client.push_state("MultiplayerSelect")
    try:
        assert all(not item.enabled for item in state.menu_items)
        state.resume()  # what the state manager calls before the first update
        state.update_border()  # the other path (Menu.fit_border)
    finally:
        client.pop_state(state)


# --- 3. MultiplayerMenu.join_by_ip() drops the typed address (fix(network)) ------------


def test_join_by_ip_passes_a_callback(monkeypatch):
    import tuxemon.states.multiplayer as mp

    pushed = {}
    menu, _, _ = _menu_with_fake_network(listening=False)
    menu.client = SimpleNamespace(push_state=lambda name, **kw: pushed.update(name=name, **kw))
    mp.MultiplayerMenu.join_by_ip(menu)
    assert pushed["name"] == "InputMenu"
    assert callable(pushed.get("callback"))


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("192.168.0.5", ("connect", "192.168.0.5", 40081)),
        (" 127.0.0.1 ", ("connect", "127.0.0.1", 40081)),
        ("10.0.0.2-5000", ("connect", "10.0.0.2", 5000)),
        ("abc", None),
        ("10.0.0.2-0", None),
        ("10.0.0.2-99999", None),
        ("10.0.0.2-x", None),
    ],
)
def test_join_by_ip_connects_to_typed_address(monkeypatch, raw, expected):
    import tuxemon.states.multiplayer as mp

    dialogs = []
    monkeypatch.setattr(mp, "open_dialog", lambda client, text: dialogs.append(text))
    menu, _, calls = _menu_with_fake_network(listening=False)
    captured = {}
    menu.client = SimpleNamespace(
        push_state=lambda name, **kw: captured.update(kw),
        remove_state_by_name=lambda name: None,
    )
    mp.MultiplayerMenu.join_by_ip(menu)
    captured["callback"](raw)
    connects = [c for c in calls if c[0] == "connect"]
    assert connects == ([expected] if expected else [])
    assert len(dialogs) == 1  # "connecting..." or "bad address"
