# SPDX-License-Identifier: GPL-3.0
# team10: determinism test for PvP "same seed + same actions" (no screen).
"""
Two simulated clients run the same battle (same parties, same seed, same
action script) one after the other, each with a fresh CombatSession, and the
HP/status of every monster is compared after every turn.

The turn loop mirrors CombatState's phases (HOUSEKEEPING -> DECISION ->
ACTION -> POST_ACTION, plus check_party_hp) using the real CombatSession,
Technique and Status code. Only the screen parts (sprites, text, sounds)
are left out.
"""
from __future__ import annotations

import os
import random
from dataclasses import dataclass, field
from typing import Any

import pytest

from mods.team10.pvp.battle_rng import BattleRandom, deal_hit_chances, host_first
from mods.team10.pvp.session import PvpSession, side_monsters

SEEDS = [1, 7, 42, 1234, 99991]
MIN_TURNS = 20
MAX_TURNS = 60
PARTY = ["rockitten", "bigfin", "dandylion", "sclairus", "erythroskyte", "budaye"]
LEVEL = 20


@pytest.fixture(scope="module")
def client():
    from tuxemon.headless_client import HeadlessClient
    from tuxemon.prepare import headless_init
    from tuxemon.session import local_session
    from tuxemon.user_config import CONFIG

    c = HeadlessClient(CONFIG.copy(), headless_init())
    local_session.set_client(c)
    return c


class _Party:
    def __init__(self, monsters):
        self.monsters = monsters

    @property
    def is_fainted(self) -> bool:
        return all(m.is_fainted for m in self.monsters)


@dataclass(eq=False)
class FakeTrainer:
    """Stands in for NPC: only what CombatSession uses in this loop."""

    name: str
    monsters: list
    is_player: bool = True
    party: Any = None

    def __post_init__(self):
        self.party = _Party(self.monsters)


@dataclass
class RunResult:
    turns: list[tuple] = field(default_factory=list)  # snapshot after each turn
    ended_on: int = 0


def make_party_data(seed: int):
    """Host builds the parties once; both clients decode the same data (as PVP_START would)."""
    from tuxemon.monster.monster import Monster, encode_monsters

    random.seed(seed)
    host = [Monster.spawn_base(s, LEVEL) for s in PARTY]
    guest = [Monster.spawn_base(s, LEVEL) for s in reversed(PARTY)]
    return encode_monsters(host), encode_monsters(guest)


def action_script(seed: int, turns: int):
    """Fixed per-turn choices for host and guest, generated outside the game RNG."""
    rng = random.Random(10_000 + seed)
    return [(rng.randrange(1000), rng.randrange(1000)) for _ in range(turns)]


def snapshot(teams):
    return tuple(
        (side, i, m.current_hp, tuple(s.slug for s in m.status.get_statuses()), bool(m.is_fainted))
        for side, team in teams
        for i, m in enumerate(team.monsters)
    )


def run_battle(client, seed, party_data, script, noise_turns=(), sync_from=None, sync_log=None, guest_on_left=False, battle_rng=False) -> RunResult:
    """
    noise_turns: turns on which this client makes one extra global random()
        call (like an animation or other system would) to show what breaks.
    sync_from: host snapshots per turn; when given, this client is the guest
        and applies PVP_SYNC at the end of each turn.
    """
    from tuxemon.combat.combat_context import CombatType
    from tuxemon.combat.session import CombatSession
    from tuxemon.monster.monster import decode_monsters
    from tuxemon.session import local_session as session

    host_data, guest_data = party_data
    host = FakeTrainer("Hana", decode_monsters(host_data))
    guest = FakeTrainer("Gil", decode_monsters(guest_data))
    teams = [("host", host), ("guest", guest)]

    cs = CombatSession()
    client.combat_session = cs
    cs.set_combat_type(CombatType.TRAINER)
    cs.set_battle_format(False)
    # CombatState puts the local player on the left; on the guest's screen
    # that means the order is [guest, host].
    screen_order = [guest, host] if guest_on_left else [host, guest]
    cs.set_players(screen_order)
    for t in screen_order:
        cs.field_monsters.add_monster(t, t.monsters[0])

    pvp = PvpSession(battle_id="det", opponent_cuuid="x", role="guest")
    lookup = {"host": host.monsters, "guest": guest.monsters}

    if battle_rng:
        rng = BattleRandom(seed).install(cs)
    else:
        rng = None
        random.seed(seed)  # PVP_START seed
    result = RunResult()
    try:
        return _turn_loop(cs, session, teams, host, guest, script, noise_turns, sync_from, sync_log, pvp, lookup, result, rng)
    finally:
        if rng is not None:
            rng.uninstall()


def _turn_loop(cs, session, teams, host, guest, script, noise_turns, sync_from, sync_log, pvp, lookup, result, rng):
    from tuxemon.db import EffectPhase
    from tuxemon.status.status import Status
    from tuxemon.technique.technique import Technique

    choice = rng.rng.choice if rng is not None else random.choice
    # teams is always [host, guest]: decisions and hit rolls go host first.
    teams = [("host", host), ("guest", guest)]

    def do_action(action):
        user, method, target = action.user, action.method, action.target
        if isinstance(method, Technique):
            if user.is_fainted or target not in cs.active_monsters:
                return
            _, status_result = cs.apply_technique(session, method, user, target)
            if status_result and status_result.statuses:
                user.status.apply_status(session, choice(status_result.statuses))
        elif isinstance(method, Status):
            if target.status.has_status(method.slug):
                cs.apply_status(session, method, target, EffectPhase.PERFORM_STATUS)
        # check_party_hp
        for _, t in teams:
            for mon in list(cs.field_monsters.get_monsters(t)):
                st = mon.status.current_status
                if st:
                    st.use(session, EffectPhase.CHECK_PARTY_HP)
                if mon.is_fainted:
                    for queued in list(cs.action_queue.queue):
                        if queued.user is mon or queued.target is mon:
                            cs.action_queue.queue.remove(queued)

    def run_queue():
        while not cs.action_queue.is_empty():
            do_action(cs.action_queue.pop())
            cs.action_queue.sort()

    for turn_index, (host_pick, guest_pick) in enumerate(script):
        if host.party.is_fainted or guest.party.is_fainted:
            break
        turn = turn_index + 1

        # HOUSEKEEPING: next turn, replace fainted monsters with first alive one
        cs.action_queue.set_current_turn(cs.next_turn())
        for _, t in teams:
            for mon in list(cs.field_monsters.get_monsters(t)):
                if mon.is_fainted:
                    cs.field_monsters.remove_monster(t, mon)
            if not cs.field_monsters.get_monsters(t):
                alive = [m for m in t.monsters if not m.is_fainted]
                cs.field_monsters.add_monster(t, alive[0])

        # DECISION (both are human players: host first, then guest)
        cs.check_decisions(session)
        if rng is not None:
            deal_hit_chances(cs, host_first(cs.field_monsters, host, guest))
        else:
            cs.initialize_hit_chances()
        if turn in noise_turns:
            random.random()
        for (_, me), (_, other), pick in ((teams[0], teams[1], host_pick), (teams[1], teams[0], guest_pick)):
            user = cs.field_monsters.get_monsters(me)[0]
            target = cs.field_monsters.get_monsters(other)[0]
            usable = [t for t in user.moves.get_moves() if not t.is_recharging] or user.moves.get_moves()
            cs.enqueue_action(user, usable[pick % len(usable)], target)

        # ACTION
        cs.action_queue.sort()
        run_queue()

        # POST_ACTION
        if cs.action_queue.pending:
            cs.action_queue.autoclean_pending()
            cs.action_queue.from_pending_to_action(cs.turn)
        cs.apply_statuses(session)
        cs.action_queue.sort()
        run_queue()

        if sync_from is not None and turn <= len(sync_from):
            host_snap = sync_from[turn - 1]
            payload = {
                "battle_id": "det",
                "turn": turn,
                "monsters": [
                    {"side": side, "slot": slot, "hp": hp, "status": list(st), "fainted": fainted}
                    for side, slot, hp, st, fainted in host_snap
                ],
            }
            pvp.turn = turn
            mismatches = pvp.apply_sync(payload, lambda side, slot: lookup[side][slot], Status.create)
            if sync_log is not None:
                sync_log.append((turn, mismatches))

        result.turns.append(snapshot(teams))
        result.ended_on = turn

    return result


def first_diff(a: RunResult, b: RunResult):
    for i, (x, y) in enumerate(zip(a.turns, b.turns)):
        if x != y:
            return i + 1, [(p, q) for p, q in zip(x, y) if p != q]
    if len(a.turns) != len(b.turns):
        return min(len(a.turns), len(b.turns)) + 1, "battle length differs"
    return None


@pytest.mark.parametrize("seed", SEEDS)
def test_same_seed_same_actions_give_same_result(client, seed):
    party = make_party_data(seed)
    script = action_script(seed, MAX_TURNS)

    host_run = run_battle(client, seed, party, script)
    guest_run = run_battle(client, seed, party, script)

    print(f"seed={seed} turns={host_run.ended_on}")
    assert host_run.ended_on >= MIN_TURNS, f"battle ended after {host_run.ended_on} turns"
    assert first_diff(host_run, guest_run) is None, first_diff(host_run, guest_run)


@pytest.mark.parametrize("seed", SEEDS)
def test_extra_random_call_desyncs_and_sync_repairs(client, seed):
    """One stray random() on the guest is enough to split results; per-turn SYNC fixes the values."""
    party = make_party_data(seed)
    script = action_script(seed, MAX_TURNS)
    noise = {3}

    host_run = run_battle(client, seed, party, script)
    drifted = run_battle(client, seed, party, script, noise_turns=noise)
    diff = first_diff(host_run, drifted)
    print(f"seed={seed} first difference without sync: {diff}")

    sync_log: list = []
    synced = run_battle(client, seed, party, script, noise_turns=noise, sync_from=host_run.turns, sync_log=sync_log)
    fixed = [(t, len(m)) for t, m in sync_log if m]
    print(f"seed={seed} turns corrected by SYNC: {fixed}")
    # After each SYNC the guest starts the next turn with the host's values.
    assert synced.turns == host_run.turns


@pytest.mark.parametrize("seed", SEEDS)
def test_guest_screen_order_changes_rng_use(client, seed):
    """
    Records what happens if the guest builds the battle with itself on the
    left (CombatState's normal layout): random values are handed out in
    field order, so the order must be fixed (host first) on both clients.
    """
    party = make_party_data(seed)
    script = action_script(seed, MAX_TURNS)
    host_run = run_battle(client, seed, party, script)
    flipped = run_battle(client, seed, party, script, guest_on_left=True)
    print(f"seed={seed} guest-on-left first difference: {first_diff(host_run, flipped)}")


# --- battle RNG (mods/team10/pvp/battle_rng.py) -------------------------------


@pytest.mark.parametrize("seed", SEEDS)
def test_battle_rng_ignores_outside_random_calls(client, seed):
    """With the battle RNG, stray global random() calls and the guest's screen order no longer matter."""
    party = make_party_data(seed)
    script = action_script(seed, MAX_TURNS)

    host_run = run_battle(client, seed, party, script, battle_rng=True)
    guest_run = run_battle(
        client, seed, party, script, battle_rng=True,
        noise_turns=set(range(1, MAX_TURNS + 1)), guest_on_left=True,
    )
    print(f"seed={seed} battle-rng turns={host_run.ended_on} diff={first_diff(host_run, guest_run)}")
    assert host_run.ended_on >= MIN_TURNS
    assert first_diff(host_run, guest_run) is None


def test_battle_rng_restores_global_random(client):
    import tuxemon.combat.session as combat_session_module
    import tuxemon.formula as formula
    from tuxemon.combat.session import CombatSession

    cs = CombatSession()
    queue_cls_enqueue = type(cs.action_queue).enqueue
    with BattleRandom(5).install(cs) as br:
        assert formula.random is br.rng
        assert combat_session_module.random is br.rng
        assert "tuxemon.monster.sprite" not in br.patched_module_names
        assert "enqueue" in cs.action_queue.__dict__
    assert formula.random is random
    assert combat_session_module.random is random
    assert "enqueue" not in cs.action_queue.__dict__
    assert type(cs.action_queue).enqueue is queue_cls_enqueue
