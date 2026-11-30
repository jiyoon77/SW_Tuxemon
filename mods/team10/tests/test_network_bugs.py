# SPDX-License-Identifier: GPL-3.0
# team10: original multiplayer bugs found when two real games connected.
# test_pvp_network.py covers the whole path; these pin each fix down fast.
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from tuxemon.db import Direction
from tuxemon.entity.entity import EntityState
from tuxemon.network.client import ConnectionManager, player_char_dict
from tuxemon.network.networking import CharData, EventData, EventType
from tuxemon.network.server import ClientRegistry, EventRouter


def _player(state=EntityState.IDLE):
    return SimpleNamespace(
        tile_pos=(3, 4), name="혜민", facing=Direction.DOWN, mover=SimpleNamespace(state=state)
    )


# --- joining crashed with KeyError: 'down' (client.populate_player) -------------------


def test_player_char_dict_is_valid_chardata():
    data = player_char_dict(_player())
    char = CharData.from_dict(data)  # used to raise KeyError: 'down'
    assert char.tile_pos == (3, 4)
    assert char.name == "혜민"
    assert char.facing == Direction.DOWN
    assert char.running is False


def test_player_char_dict_running():
    assert player_char_dict(_player(EntityState.RUNNING))["running"] is True


def test_push_self_event_survives_the_round_trip():
    event = {"type": "PUSH_SELF", "event_number": 1, "map_name": "m.tmx", "char_dict": player_char_dict(_player())}
    assert EventData.from_dict(EventData.from_dict(event).to_dict()).char_dict.facing == Direction.DOWN


# --- the server dropped the registration and every keep-alive ping --------------------


def _router():
    calls = []
    registry: dict = {}
    router = EventRouter(registry, lambda: 0)
    router.register_handler(EventType.PUSH_SELF, lambda c, e: (calls.append(("push", c)), registry.setdefault(c, {})))
    router.register_handler(EventType.PING, lambda c, e: calls.append(("ping", c)))
    return router, registry, calls


def test_new_client_can_register():
    router, registry, calls = _router()
    router.route_event("new", EventData(type=EventType.PUSH_SELF, event_number=1))
    assert calls == [("push", "new")]  # used to be "CUUID not found in registry"


def test_unknown_client_other_events_still_dropped():
    router, registry, calls = _router()
    router.route_event("stranger", EventData(type=EventType.PING, event_number=0))
    assert calls == []


def test_every_ping_reaches_the_handler():
    router, registry, calls = _router()
    registry["c"] = {}
    ping = EventData.from_dict({"type": "PING"})  # the client sends no event_number
    for _ in range(3):
        router.route_event("c", ping)
    assert calls == [("ping", "c")] * 3


# --- a fresh ping counted as a day old (timedelta.seconds) ----------------------------


def test_ping_newer_than_the_server_tick_is_not_a_timeout():
    registry = ClientRegistry(timeout=15, grace_period=60)
    registry.register_client("c")
    now = datetime.now()
    registry.registry["c"]["ping_timestamp"] = now + timedelta(milliseconds=50)
    assert registry.check_timeouts(now) == []
    assert registry.registry["c"].get("is_away", False) is False


def test_silent_client_still_times_out():
    registry = ClientRegistry(timeout=15, grace_period=60)
    registry.register_client("c")
    now = datetime.now()
    registry.registry["c"]["ping_timestamp"] = now - timedelta(seconds=20)
    registry.check_timeouts(now)
    assert registry.registry["c"]["is_away"] is True


def test_away_client_that_pings_again_is_back():
    registry = ClientRegistry(timeout=15, grace_period=60)
    registry.register_client("c")
    now = datetime.now()
    registry.registry["c"].update(is_away=True, ping_timestamp=now - timedelta(seconds=1))
    assert registry.check_timeouts(now) == []
    assert registry.registry["c"]["is_away"] is False


# --- the host never joined its own server ---------------------------------------------


def _connection(hosting: bool):
    started = []
    server = SimpleNamespace(server_port=40081)
    network = SimpleNamespace(server=server, is_host=lambda: hosting)
    client = SimpleNamespace(
        game=SimpleNamespace(network_manager=network),
        client=SimpleNamespace(start_connection=lambda ip, port: started.append((ip, port))),
    )
    return ConnectionManager(client), started


def test_host_joins_its_own_server():
    manager, started = _connection(hosting=True)
    manager.connect_to_host("127.0.0.1", 40081)
    assert started == [("127.0.0.1", 40081)]


def test_host_does_not_join_another_server():
    manager, started = _connection(hosting=True)
    manager.connect_to_host("192.168.0.5", 40081)
    assert started == []


def test_guest_joins_any_server():
    manager, started = _connection(hosting=False)
    manager.connect_to_host("192.168.0.5", 40081)
    assert started == [("192.168.0.5", 40081)]
