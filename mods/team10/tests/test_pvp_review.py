# SPDX-License-Identifier: GPL-3.0
# team10: PR #20 review (jiyoon77): PvP during another battle, stale
# requests, the host's PVP_END, used items, weather/season bonus.
from __future__ import annotations

from types import SimpleNamespace

from mods.team10.pvp import protocol as p
from mods.team10.pvp.handlers import REQUEST_TIMEOUT_SECONDS
from mods.team10.tests.test_pvp_handlers import make_pair


def _with(controller, *, in_battle=False, clock=None):
    flag = {"in_battle": in_battle}
    controller.in_battle = lambda: flag["in_battle"]
    if clock is not None:
        controller.clock = lambda: clock[0]
    return flag


# --- 1. a PvP battle must not start on top of a running battle ----------------------


def test_request_during_a_battle_is_refused():
    relay, a, b, ua, ub = make_pair()
    _with(a, in_battle=True)
    assert a.request_battle("B") is None
    assert ua.messages == [("pvp_in_battle", {})]
    assert relay.log == []


def test_request_to_a_player_in_a_battle_is_declined():
    relay, a, b, ua, ub = make_pair()
    _with(b, in_battle=True)
    a.request_battle("B")
    assert ub.requests == []  # no prompt
    assert ua.messages[-1][0] == "pvp_declined"


def test_accepting_after_a_battle_started_declines():
    relay, a, b, ua, ub = make_pair()
    flag = _with(b)
    a.request_battle("B")
    flag["in_battle"] = True  # a wild battle began while the prompt was open
    ub.requests[0].accept()
    assert ub.messages == [("pvp_in_battle", {})]
    assert ua.messages[-1][0] == "pvp_declined"
    assert a.session is None and b.session is None and not b.incoming


def test_requester_in_a_battle_cancels_on_the_answer():
    relay, a, b, ua, ub = make_pair()
    flag = _with(a)
    a.request_battle("B")
    flag["in_battle"] = True  # the requester walked into a battle meanwhile
    ub.requests[0].accept()
    assert ua.messages[-1] == ("pvp_in_battle", {})
    assert ub.messages[-1] == ("pvp_start_failed", {})
    assert a.session is None and b.session is None
    assert not a.busy and not b.busy
    assert ua.started == [] and ub.started == []


def test_guest_in_a_battle_at_start_cancels_the_host():
    relay, a, b, ua, ub = make_pair()
    flag = _with(b)
    a.request_battle("B")
    # the guest accepted, then a battle started before PVP_START arrived
    original_send = a.send

    def send(cuuid, interaction, payload):
        if interaction == p.PVP_START:
            flag["in_battle"] = True
        original_send(cuuid, interaction, payload)

    a.send = send
    ub.requests[0].accept()
    assert b.session is None and not b.incoming
    assert ub.messages[-1] == ("pvp_in_battle", {})
    assert relay.log[-1][2] == p.PVP_END
    assert a.session is None  # the host is told and drops the battle


def test_host_battle_screen_closes_on_cancel():
    st = _end_state("host", None)
    st.phase = None
    st._cleaned_up = False
    st.on_end({"battle_id": "b1", "reason": "cancel", "winner": ""})
    assert len(st.closed) == 1  # "The PvP battle could not start."


# --- 5. requests that never get an answer, and two accepted requests ---------------


def test_unanswered_request_expires_and_save_comes_back():
    clock = [100.0]
    relay, a, b, ua, ub = make_pair()
    _with(a, clock=clock)
    a.request_battle("B")
    assert a.busy
    clock[0] += REQUEST_TIMEOUT_SECONDS + 1
    assert not a.busy  # also re-enables SAVE (rules.py uses busy)
    assert relay.log[-1][2] == p.PVP_END  # the other side is told


def test_late_accept_of_an_expired_request_does_not_leave_them_waiting():
    clock = [100.0]
    relay, a, b, ua, ub = make_pair()
    _with(a, clock=clock)
    a.request_battle("B")
    clock[0] += REQUEST_TIMEOUT_SECONDS + 1
    assert not a.busy
    ub.requests[0].accept()  # far too late
    assert not b.incoming and not b.busy
    assert a.session is None and b.session is None


def test_second_accept_is_declined():
    relay, a, b, ua, ub = make_pair()
    a.request_battle("B")
    b.incoming["other-battle"] = "C"  # already accepted someone else
    ub.requests[0].accept()
    assert ub.messages[-1] == ("pvp_busy", {})
    assert ua.messages[-1][0] == "pvp_declined"
    assert a.session is None


# --- 3. the guest ends from the host's PVP_END if it can't get there itself ----------


def _end_state(role, end):
    from mods.team10.pvp.session import PvpSession
    from mods.team10.states.pvp_combat import PvpCombatState

    st = object.__new__(PvpCombatState)
    st.pvp = PvpSession(battle_id="b1", opponent_cuuid="x", role=role, my_name="Same", opponent_name="Same")
    st.ended_by_message = end
    st.closed = []
    st._close_with = st.closed.append
    return st


def test_end_from_message_uses_the_side_not_the_name():
    for role, side, expected in (("guest", "guest", "이겼"), ("guest", "host", "졌"), ("host", "host", "이겼")):
        st = _end_state(role, {"reason": "win", "winner": "Same", "winner_side": side})
        st._end_from_message()
        text = st.closed[0]
        assert expected in text or ("won" if expected == "이겼" else "lost") in text.lower(), text


def test_end_from_message_draw():
    st = _end_state("guest", {"reason": "win", "winner": "", "winner_side": ""})
    st._end_from_message()
    assert "무승부" in st.closed[0] or "draw" in st.closed[0].lower()


def test_end_message_with_winner_side_is_valid():
    p.validate(p.PVP_END, {"battle_id": "b", "reason": "win", "winner": "x", "winner_side": "guest"})
    p.validate(p.PVP_END, {"battle_id": "b", "reason": "cancel", "winner": ""})


# --- 4. items used in a PvP battle come back, like HP ------------------------------


def test_used_items_come_back_after_the_battle(client):
    from mods.team10.states.pvp_combat import PvpCombatState
    from tuxemon.entity.bag import BagHandler
    from tuxemon.item.item import Item

    bag = BagHandler(item_boxes=None, owner=None)
    potion, ball = Item.create("potion"), Item.create("tuxeball")
    potion.set_quantity(2)
    ball.set_quantity(1)
    bag._items = [potion, ball]

    st = object.__new__(PvpCombatState)
    st._cleaned_up = False
    st._saved_bags = [(bag, list(bag._items), [item.quantity for item in bag._items])]
    # what the battle did: one potion used, the last ball used up
    bag.remove_item(potion)
    bag.remove_item(ball)
    assert potion.quantity == 1 and ball not in bag._items

    st.client = SimpleNamespace(combat_session=SimpleNamespace(), environment_manager=None)
    st._unpatch_combat_session = lambda cs: None
    st.battle_rng = SimpleNamespace(uninstall=lambda: None)
    st._saved_parties = []
    st.remote_npc = SimpleNamespace()
    st.controller = SimpleNamespace(finish=lambda: None)
    st.pvp = SimpleNamespace(battle_id="b1")
    PvpCombatState.cleanup(st)
    assert bag._items == [potion, ball]
    assert potion.quantity == 2 and ball.quantity == 1


# --- 2. weather/season bonus is the same (none) on both screens --------------------


def test_weather_and_season_bonus_off_during_pvp():
    import tuxemon.core.effects.damage as damage
    from mods.team10.pvp.neutral_environment import NeutralEnvironment
    from tuxemon.combat import environment_bonus

    original = environment_bonus.get_environment_multiplier
    assert damage.get_environment_multiplier is original
    neutral = NeutralEnvironment().install()
    try:
        assert damage.get_environment_multiplier(None, None) == 1.0
    finally:
        neutral.uninstall()
    assert damage.get_environment_multiplier is original
