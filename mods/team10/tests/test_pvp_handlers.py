# SPDX-License-Identifier: GPL-3.0
# team10: PvP message routing tests (fake network relay, fake UI).
from __future__ import annotations

import json
from itertools import count
from types import SimpleNamespace

import pytest

from mods.team10.pvp import protocol as p
from mods.team10.pvp.handlers import PvpController
from tuxemon.network.networking import EventData

PARTY_A = [{"slug": "rockitten"}]
PARTY_B = [{"slug": "bigfin"}]


class FakeUI:
    def __init__(self):
        self.messages = []
        self.requests = []
        self.started = []

    def show_message(self, key, **params):
        self.messages.append((key, params))

    def ask_request(self, name, on_accept, on_decline):
        self.requests.append(SimpleNamespace(name=name, accept=on_accept, decline=on_decline))

    def start_battle(self, controller, start):
        self.started.append(start)


class Relay:
    """Stands in for the server: JSON round trip, sets cuuid to the sender."""

    def __init__(self):
        self.nets = {}
        self.log = []

    def deliver(self, sender, event):
        wire = json.loads(json.dumps(event))
        data = EventData.from_dict({**wire, "cuuid": sender})
        self.log.append((sender, data.target, data.interaction))
        target = self.nets[data.target]
        target.controller.handle(data.cuuid, data.interaction, data.response)


class FakeNet:
    def __init__(self, relay, cuuid, others):
        self.relay = relay
        self.cuuid = cuuid
        self.event_counter = count(1)
        self.registry = {c: {"sprite": SimpleNamespace(name=n)} for c, n in others.items()}
        self.controller = None
        relay.nets[cuuid] = self

    def send_event(self, event):
        self.relay.deliver(self.cuuid, event)


class Listener:
    def __init__(self):
        self.actions, self.syncs, self.ends = [], [], []

    def on_remote_action(self, a):
        self.actions.append(a)

    def on_sync(self, s):
        self.syncs.append(s)

    def on_end(self, e):
        self.ends.append(e)


def make_pair(party_a=PARTY_A, party_b=PARTY_B):
    relay = Relay()
    na = FakeNet(relay, "A", {"B": "Gil"})
    nb = FakeNet(relay, "B", {"A": "Hana"})
    ua, ub = FakeUI(), FakeUI()
    na.controller = PvpController(na, ua, lambda: "Hana", lambda: party_a, seed_source=lambda: 777)
    nb.controller = PvpController(nb, ub, lambda: "Gil", lambda: party_b, seed_source=lambda: 999)
    return relay, na.controller, nb.controller, ua, ub


def test_players_lists_registry_names():
    _, a, _, _, _ = make_pair()
    assert a.players() == [("B", "Gil")]


def test_request_accept_start_both_sides():
    relay, a, b, ua, ub = make_pair()
    battle_id = a.request_battle("B")
    assert ua.messages == [("pvp_request_sent", {"name": "Gil"})]
    (req,) = ub.requests
    assert req.name == "Hana"

    req.accept()

    assert [i for _, _, i in relay.log] == [p.PVP_REQUEST, p.PVP_ANSWER, p.PVP_START]
    assert a.session.role == "host" and b.session.role == "guest"
    assert a.session.battle_id == b.session.battle_id == battle_id
    assert a.session.seed == b.session.seed == 777  # host's seed wins
    assert ua.started == ub.started
    start = ua.started[0]
    assert start["host_party"] == PARTY_A and start["guest_party"] == PARTY_B
    assert not a.outgoing and not b.incoming


def test_decline_shows_message_and_clears_request():
    relay, a, b, ua, ub = make_pair()
    a.request_battle("B")
    ub.requests[0].decline()
    assert ua.messages[-1] == ("pvp_declined", {"name": "Gil"})
    assert not a.busy and not b.busy and a.session is None
    assert ua.started == []


def test_accept_without_party_becomes_decline():
    relay, a, b, ua, ub = make_pair(party_b=[])
    a.request_battle("B")
    ub.requests[0].accept()
    assert ub.messages == [("pvp_no_party", {})]
    assert ua.messages[-1][0] == "pvp_declined"
    assert a.session is None


def test_busy_player_auto_declines_and_cannot_request():
    relay, a, b, ua, ub = make_pair()
    b.outgoing["other"] = "C"
    a.request_battle("B")
    assert ub.requests == []
    assert ua.messages[-1][0] == "pvp_declined"
    assert b.request_battle("A") is None
    assert ub.messages[-1] == ("pvp_busy", {})


def test_unsolicited_answer_and_start_ignored():
    relay, a, b, ua, ub = make_pair()
    a.handle("B", p.PVP_ANSWER, {"battle_id": "nope", "accept": True, "party": PARTY_B})
    b.handle("A", p.PVP_START, {"battle_id": "nope", "seed": 1, "host_party": PARTY_A, "guest_party": PARTY_B})
    assert a.session is None and b.session is None
    assert ua.started == ub.started == []


def start_battle_pair():
    relay, a, b, ua, ub = make_pair()
    a.request_battle("B")
    ub.requests[0].accept()
    la, lb = Listener(), Listener()
    a.listener, b.listener = la, lb
    return relay, a, b, la, lb


def test_actions_reach_opponent_session_and_listener():
    _, a, b, la, lb = start_battle_pair()
    sent = a.send_action("tech", "ram", 0)
    assert lb.actions == [sent]
    assert b.session.peek_remote_action(1) == sent
    # duplicate for the same turn is not passed on again
    a.send(a.session.opponent_cuuid, p.PVP_ACTION, sent)
    assert len(lb.actions) == 1


def test_messages_from_non_opponent_or_other_battle_ignored():
    _, a, b, la, lb = start_battle_pair()
    action = {"battle_id": b.session.battle_id, "turn": 1, "kind": "tech", "slug": "ram", "target": 0}
    b.handle("C", p.PVP_ACTION, action)
    b.handle("A", p.PVP_ACTION, {**action, "battle_id": "other"})
    assert lb.actions == []


def test_sync_only_from_host_to_guest():
    _, a, b, la, lb = start_battle_pair()
    sync = {"battle_id": a.session.battle_id, "turn": 1, "monsters": []}
    a.send_sync(sync)
    assert lb.syncs == [sync]
    b.send_sync(sync)  # guest never sends
    a.handle("B", p.PVP_SYNC, sync)  # and host ignores one
    assert la.syncs == []


def test_end_reaches_listener():
    _, a, b, la, lb = start_battle_pair()
    end = a.session.make_end("win", "Hana")
    a.send_end(end)
    assert lb.ends == [end]
    assert b.session.finished


def test_disconnect_during_battle_gives_win_to_remaining():
    _, a, b, la, lb = start_battle_pair()
    a.on_disconnect("B")
    assert la.ends == [{"battle_id": a.session.battle_id, "reason": "disconnect", "winner": "Hana"}]


def test_disconnect_clears_pending_requests():
    relay, a, b, ua, ub = make_pair()
    a.request_battle("B")
    a.on_disconnect("B")
    assert not a.busy


def test_non_pvp_and_bad_messages():
    _, a, _, _, _ = make_pair()
    assert a.handle("B", "DUEL", None) is False
    assert a.handle("B", p.PVP_REQUEST, {"battle_id": ""}) is True  # dropped, not passed on
    assert a.handle(None, p.PVP_REQUEST, {"battle_id": "x"}) is True


def test_dispatcher_wrapping_routes_pvp_and_keeps_original(monkeypatch):
    from mods.team10 import rules
    from mods.team10.pvp.game_ui import CONTROLLER_ATTR
    from tuxemon.network.event_dispatcher import EventDispatcher
    from tuxemon.network.networking import EventType

    calls = []
    handlers = {
        EventType.CLIENT_INTERACTION: lambda d, e: calls.append(("orig", e.interaction)),
        EventType.CLIENT_DISCONNECTED: lambda d, e: calls.append(("orig-dc", e.cuuid)),
    }
    monkeypatch.setattr(EventDispatcher, "handlers", handlers)
    rules.install_network_handlers()
    rules.install_network_handlers()  # second call must not wrap twice

    seen = []
    controller = SimpleNamespace(
        handle=lambda s, i, r: seen.append(i) or p.is_pvp_message(i),
        on_disconnect=lambda c: seen.append(("dc", c)),
    )
    dispatcher = SimpleNamespace(game=SimpleNamespace(**{CONTROLLER_ATTR: controller}))
    ev = lambda i: SimpleNamespace(cuuid="B", interaction=i, response={"battle_id": "x"})

    handlers[EventType.CLIENT_INTERACTION](dispatcher, ev(p.PVP_REQUEST))
    handlers[EventType.CLIENT_INTERACTION](dispatcher, ev("DUEL"))
    handlers[EventType.CLIENT_DISCONNECTED](dispatcher, ev(None))

    assert calls == [("orig", "DUEL"), ("orig-dc", "B")]
    assert seen == [p.PVP_REQUEST, "DUEL", ("dc", "B")]
