# SPDX-License-Identifier: GPL-3.0
# team10: one headless game for test_pvp_network.py (not a test itself).
#
#   python -m mods.team10.tests.net_player <host|guest> <port> <seconds> [quit_turn]
#
# Loads a map, hosts or joins over a real websocket, and (host) asks the
# other player for a PvP battle. Every decision is the first usable move at
# once. Prints one JSON object per line for the test to read.
from __future__ import annotations

import json
import os
import sys
import time

os.environ["SDL_VIDEODRIVER"] = "dummy"
os.environ["SDL_AUDIODRIVER"] = "dummy"

MAP = "maple_bedroom.tmx"  # an indoor map with no battle environment


def emit(**data: object) -> None:
    print("@@" + json.dumps(data, ensure_ascii=False), flush=True)


def main() -> None:
    role, port, seconds = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
    quit_turn = int(sys.argv[4]) if len(sys.argv) > 4 else 0

    import pygame

    pygame.init()
    pygame.display.set_mode((640, 360))

    from mods.team10.pvp import game_ui
    from mods.team10.pvp.session import PvpSession
    from mods.team10.rules import PvpStartupRule
    from mods.team10.states.pvp_combat import PvpCombatState
    from tuxemon.entity.npc import NPC
    from tuxemon.headless_client import HeadlessClient
    from tuxemon.monster.monster import Monster
    from tuxemon.platform.const.sizes import PLAYER_NPC
    from tuxemon.prepare import headless_init
    from tuxemon.session import local_session
    from tuxemon.user_config import CONFIG
    import tuxemon.states.multiplayer as multiplayer

    client = HeadlessClient(CONFIG.copy(), headless_init())
    local_session.set_client(client)
    NPC.create_player(local_session, slug=PLAYER_NPC)
    player = local_session.player
    player.name = role.upper()
    player.party.add_monster(Monster.spawn_base("rockitten", 30))
    PvpStartupRule(client, CONFIG).apply()
    client.push_state("WorldState", session=local_session, map_name=MAP)

    # no player at the keyboard: accept requests, decide at once, log texts
    PvpSession.is_timed_out = lambda self, now: True
    game_ui.GameUI.ask_request = lambda self, name, on_accept, on_decline: on_accept()
    game_ui.GameUI.show_message = lambda self, key, **kw: emit(message=key)
    multiplayer.open_dialog = lambda client, text: None
    results: list[str] = []
    track = PvpCombatState.track_battle_results

    def track_battle_results(self, *args, **kwargs):
        text = track(self, *args, **kwargs)
        if text:
            results.append(text)
        return text

    PvpCombatState.track_battle_results = track_battle_results
    alert = PvpCombatState.alert

    def record_alert(self, message):
        emit(alert=message)
        alert(self, message)

    PvpCombatState.alert = record_alert

    def run(duration: float, until=lambda: False) -> None:
        end = time.time() + duration
        while time.time() < end and not until():
            client.update(1 / 30)
            time.sleep(1 / 120)

    run(1)
    # the real game puts the player on the map by teleporting there
    client.npc_manager.place_npc_on_map(player, MAP, 3, 3)
    network = client.network_manager
    network.server.server_port = port
    menu = client.push_state("MultiplayerMenu")
    run(0.3)
    if role == "host":
        menu.host_game()
    else:
        time.sleep(1.5)
        menu._join_address(f"127.0.0.1-{port}")

    controller = game_ui.get_controller(client)
    run(15, until=lambda: bool(controller.players()))
    emit(players=[name for _, name in controller.players()])
    if role == "host" and controller.players():
        run(2)  # let the guest finish setting up
        controller.request_battle(controller.players()[0][0])

    trail = []
    end = time.time() + seconds
    seen_battle = False
    while time.time() < end:
        client.update(1 / 30)
        time.sleep(1 / 120)
        try:
            state = client.get_state_by_name("PvpCombatState")
        except ValueError:
            state = None
        if state is None:
            if seen_battle:
                break
            continue
        seen_battle = True
        hp = [m.current_hp for side in ("host", "guest") for m in state.parties[side]]
        point = [state.pvp.turn, hp]
        if not trail or trail[-1] != point:
            trail.append(point)
        if quit_turn and state.pvp.turn >= quit_turn:
            emit(quit=True, trail=trail)
            os._exit(0)
    run(1)
    emit(
        battle=seen_battle,
        trail=trail,
        results=results,
        on_map=client.npc_manager.get_npc(player.slug) is player,
        can_move=not client.get_state_by_name("WorldState").is_blocked() if hasattr(client.get_state_by_name("WorldState"), "is_blocked") else None,
        top=[state.name for state in client.active_states][:2],
    )
    os._exit(0)


if __name__ == "__main__":
    main()
