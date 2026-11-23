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
