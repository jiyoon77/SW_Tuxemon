# SPDX-License-Identifier: GPL-3.0
# team10: PvpCombatState logic with real CombatSession/monsters (no screen).
"""
A host and a guest PvpCombatState are built without their screen parts
(object.__new__ + the attributes the PvP methods use). Each has its own
CombatSession, so an action the host makes can be sent through the PvP
code and replayed on the guest, and the two compared.
"""
from __future__ import annotations

import random
from collections import deque
from types import SimpleNamespace

import pytest

from mods.team10.pvp.battle_rng import BattleRandom
from mods.team10.pvp.remote_ai import RemoteAIManager
from mods.team10.pvp.session import PvpSession

PARTY = ["rockitten", "bigfin", "dandylion"]




@pytest.fixture(scope="module")
def start(client):
    from tuxemon.monster.monster import Monster, encode_monsters

    random.seed(3)
    host = [Monster.spawn_base(s, 15) for s in PARTY]
    guest = [Monster.spawn_base(s, 15) for s in reversed(PARTY)]
    return {"battle_id": "b1", "seed": 77, "host_party": encode_monsters(host), "guest_party": encode_monsters(guest)}


class _Party:
    def __init__(self, monsters):
        self.monsters = monsters

    @property
    def is_fainted(self):
        return all(m.is_fainted for m in self.monsters)


class Trainer:
    def __init__(self, name, monsters):
        self.name = name
        self.monsters = monsters
        self.is_player = True
        self.party = _Party(monsters)


class FakeController:
    def __init__(self):
        self.actions, self.syncs, self.finished = [], [], False
        self.session = None

    def send_action(self, kind, slug, target):
        a = self.session.make_action(kind, slug, target)
        self.actions.append(a)
        return a

    def send_sync(self, sync):
        self.syncs.append(sync)

    def finish(self):
        self.finished = True


def make_state(client, start, role):
    from mods.team10.states.pvp_combat import PvpCombatState
    from tuxemon.combat.combat_context import CombatType
    from tuxemon.combat.machine import CombatPhase
    from tuxemon.combat.session import CombatSession
    from tuxemon.monster.monster import decode_monsters

    st = object.__new__(PvpCombatState)
    parties = {"host": list(decode_monsters(start["host_party"])), "guest": list(decode_monsters(start["guest_party"]))}
    host_npc, guest_npc = Trainer("Hana", parties["host"]), Trainer("Gil", parties["guest"])
    st.pvp = PvpSession(
        battle_id="b1", opponent_cuuid="x", role=role,
        my_name="Hana" if role == "host" else "Gil",
        opponent_name="Gil" if role == "host" else "Hana", seed=start["seed"],
    )
    st.controller = FakeController()
    st.controller.session = st.pvp
    st.host_npc, st.guest_npc, st.parties = host_npc, guest_npc, parties
    st.local_npc = host_npc if role == "host" else guest_npc
    st.remote_npc = guest_npc if role == "host" else host_npc
    st._applying_remote = False
    st._decision_queue = deque()
    st._pending_syncs = {}
    st._closed_turn = 0
    st._cleaned_up = False
    st._end_sent = False
    st.ended_by_message = None
    st.alerts = []
    st.alert = st.alerts.append

    cs = CombatSession()
    cs.set_combat_type(CombatType.TRAINER)
    cs.set_battle_format(False)
    screen = [st.local_npc, st.remote_npc]  # local on the left, like the real state
    cs.set_players(screen)
    for t in screen:
        cs.field_monsters.add_monster(t, t.monsters[0])
    st.combat_session = cs
    st.client = SimpleNamespace(combat_session=cs)
    st.battle_rng = BattleRandom(start["seed"]).install(cs)
    st._patch_combat_session(cs)
    st.ai_manager = RemoteAIManager(cs, st.pvp.peek_remote_action, st._apply_remote_action)
    st.phase = CombatPhase.DECISION
    return st


@pytest.fixture
def pair(client, start):
    host, guest = make_state(client, start, "host"), make_state(client, start, "guest")
    yield host, guest
    for st in (host, guest):
        st.battle_rng.uninstall()
        st._unpatch_combat_session(st.combat_session)


def where(st, mon):
    """(side, slot) of a monster object in this client's parties."""
    for side in ("host", "guest"):
        if mon in st.parties[side]:
            return side, st.parties[side].index(mon)
    return None


def queued(st):
    return [(where(st, a.user) or getattr(a.user, "name", None), a.method.slug, where(st, a.target)) for a in st.combat_session.action_queue.queue]


def replay(host, guest):
    """Deliver everything the host sent to the guest the way the network would."""
    for action in host.controller.actions:
        assert guest.pvp.store_remote_action(action)
    guest.ai_manager.process_ai_turn(guest.combat_session.field_monsters.get_monsters(guest.remote_npc)[0], guest.remote_npc)


def test_technique_round_trip(pair):
    host, guest = pair
    mon = host.parties["host"][0]
    tech = mon.moves.get_moves()[0]
    host.combat_session.enqueue_action(mon, tech, host.parties["guest"][0])

    assert [(a["kind"], a["slug"], a["target"]) for a in host.controller.actions] == [("tech", tech.slug, 1)]
    replay(host, guest)
    assert queued(guest) == queued(host) == [(("host", 0), tech.slug, ("guest", 0))]
    assert not guest.ai_manager.is_waiting
    assert guest.controller.actions == []  # the replayed action is not sent back


@pytest.mark.parametrize("kind", ["swap", "item", "forfeit"])
def test_swap_item_forfeit_round_trip(pair, kind):
    from tuxemon.item.item import Item
    from tuxemon.technique.technique import Technique

    host, guest = pair
    mon = host.parties["host"][0]
    cs = host.combat_session
    if kind == "swap":
        cs.enqueue_action(mon, Technique.create("swap"), host.parties["host"][2])
        expected = (("host", 0), "swap", ("host", 2))
    elif kind == "item":
        cs.enqueue_action(host.local_npc, Item.create("potion"), host.parties["host"][1])
        expected = ("Hana", "potion", ("host", 1))
    else:
        cs.enqueue_action(mon, Technique.create("menu_forfeit"), host.parties["guest"][0])
        expected = (("host", 0), "menu_forfeit", ("guest", 0))

    assert host.controller.actions[-1]["kind"] == kind
    replay(host, guest)
    assert queued(guest) == queued(host) == [expected]


def test_capture_item_refused(pair):
    from tuxemon.item.item import Item

    host, _ = pair
    host.combat_session.enqueue_action(host.local_npc, Item.create("tuxeball"), host.parties["guest"][0])
    assert host.combat_session.action_queue.queue == []
    assert host.controller.actions == []
    assert len(host.alerts) == 1
    assert list(host._decision_queue) == [host.parties["host"][0]]


def test_only_decisions_are_sent(pair):
    from tuxemon.combat.machine import CombatPhase

    host, _ = pair
    host.phase = CombatPhase.ACTION
    mon = host.parties["host"][0]
    host.combat_session.enqueue_action(mon, mon.moves.get_moves()[0], host.parties["guest"][0])
    assert host.controller.actions == []


def test_guest_waits_for_action_then_enqueues(pair):
    host, guest = pair
    remote_mon = guest.combat_session.field_monsters.get_monsters(guest.remote_npc)[0]
    guest.ai_manager.process_ai_turn(remote_mon, guest.remote_npc)
    assert guest.ai_manager.is_waiting and guest.combat_session.action_queue.queue == []

    mon = host.parties["host"][0]
    host.combat_session.enqueue_action(mon, mon.moves.get_moves()[1], host.parties["guest"][0])
    guest.pvp.store_remote_action(host.controller.actions[0])
    guest.on_remote_action(host.controller.actions[0])
    assert not guest.ai_manager.is_waiting
    assert len(guest.combat_session.action_queue.queue) == 1


def test_turn_close_sync(pair):
    host, guest = pair
    # make the guest's view differ
    guest.parties["guest"][0].current_hp -= 5

    assert guest._close_turn() is False  # no PVP_SYNC yet
    assert host._close_turn() is True
    (sync,) = host.controller.syncs
    assert host.pvp.turn == 2

    guest.on_sync(sync)
    assert guest._close_turn() is True
    assert guest.pvp.turn == 2
    assert guest.parties["guest"][0].current_hp == host.parties["guest"][0].current_hp
    assert guest._close_turn() is False  # turn 2 waits for its own PVP_SYNC


def test_result_texts(pair):
    from tuxemon.db import OutputBattle

    from mods.team10.pvp.game_ui import text

    host, guest = pair
    # compare with the translated text so the test passes in any game language
    won = text("pvp_you_won", name=host.pvp.opponent_name)
    lost = text("pvp_you_lost", name=guest.pvp.opponent_name)
    assert won != lost
    assert host.track_battle_results(OutputBattle.WON, [host.local_npc]) == won
    assert guest.track_battle_results(OutputBattle.WON, [guest.remote_npc]) == lost
    assert host.track_battle_results(OutputBattle.LOST, [host.local_npc]) == ""
    assert host.award_experience_and_money(host.parties["host"][0]) is None


def test_cleanup_restores_everything(client, start):
    import tuxemon.formula as formula

    st = make_state(client, start, "host")
    npc = SimpleNamespace(party=SimpleNamespace(_monsters="battle copies"))
    st._saved_parties = [(npc, [])]  # the real (here: empty) party to put back
    st._cleaned_up = False
    assert formula.random is st.battle_rng.rng
    st.cleanup()
    st.cleanup()  # second call is a no-op
    assert formula.random is random
    assert "enqueue_action" not in st.combat_session.__dict__
    assert npc.party._monsters == []
    assert st.controller.finished
