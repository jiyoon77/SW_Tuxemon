# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2014-2026 William Edwards <shadowapex@gmail.com>, Benjamin Bean <superman2k5@gmail.com>
import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime
from functools import partial
from pathlib import Path
from sys import executable
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from tuxemon import formula
from tuxemon.combat.assistant_client import BattleAssistantClient
from tuxemon.combat.battle_snapshot import SNAPSHOT_META_KEY
from tuxemon.combat.session import CombatSession
from tuxemon.core.core_effect import TechEffectResult
from tuxemon.db import Modifier
from tuxemon.entity.npc import NPC
from tuxemon.event.actions.modify_money import ModifyMoneyAction
from tuxemon.item.item import Item
from tuxemon.money.controller import MoneyController
from tuxemon.monster.monster import Monster
from tuxemon.session import Session
from tuxemon.states.combat_state import CombatPhase, CombatState
from tuxemon.status.status import Status
from tuxemon.technique.technique import Technique


@pytest.fixture
def battle(battle_assets):
    combat = CombatSession()
    session = Session()
    session.set_client(MagicMock(combat_session=combat, weather_manager=None))
    user = Monster.spawn_base("rockitten", 10)
    target = Monster.spawn_base("rockitten", 10)
    left = MagicMock(spec=NPC, monsters=[user], instance_id=uuid4())
    right = MagicMock(spec=NPC, monsters=[target], instance_id=uuid4())
    left.name, right.name = "Left trainer", "Right trainer"
    left.is_player = right.is_player = False
    left.party = MagicMock(is_fainted=False)
    right.party = MagicMock(is_fainted=False)
    left.bag, right.bag = MagicMock(), MagicMock()
    left.tuxepedia = MagicMock()
    combat.set_players([left, right])
    combat.field_monsters.add_monster(left, user)
    combat.field_monsters.add_monster(right, target)
    combat.next_turn()
    combat.set_tech_hit(user, 0)
    return session, combat, user, target


def use_queued_technique(battle, technique):
    session, combat, user, target = battle
    combat.enqueue_action(user, technique, target)
    action = combat.action_queue.pop()
    result, _ = combat.apply_technique(
        session, action.method, action.user, action.target
    )
    return result


@asynccontextmanager
async def battle_assistant_client(combat, actor):
    pytest.importorskip("mcp")
    from mcp import Client
    from mcp.client.stdio import StdioServerParameters

    server = StdioServerParameters(
        command=executable, args=["-m", "tuxemon.combat.assistant_server"]
    )
    async with Client(server, read_timeout_seconds=10) as client:

        async def call(tool, arguments=None):
            return await client.call_tool(
                tool,
                arguments,
                meta={SNAPSHOT_META_KEY: combat.get_battle_snapshot(actor)},
            )

        yield client, call


async def query_matchup(call, move, target):
    return await call(
        "get_type_matchup",
        {"technique_slug": move.slug, "target_id": str(target.instance_id)},
    )


def test_battle_assistant_game_client_stdio(battle, mcp_server_processes):
    _, combat, user, target = battle
    combat.left_player.is_player = True
    combat.set_battle_format(True)
    other = Monster.spawn_base("rockitten", 10)
    combat.right_player.monsters.append(other)
    combat.field_monsters.add_monster(combat.right_player, other)
    target.types.set_types(["fire"])
    target.current_hp = other.current_hp = 100
    flood = Technique.create("flood")
    user.moves.replace_all_moves([flood])
    target_id = str(target.instance_id)

    def attack():
        hp_before = target.current_hp
        assert use_queued_technique(battle, flood).success
        combat.next_turn()
        flood.recharge()
        return target.current_hp - hp_before

    async def check():
        client = BattleAssistantClient()
        await client.stop_mcp_server()
        try:
            first_hp_change = attack()
            first_snapshot = combat.get_battle_snapshot(user)
            with pytest.raises(
                ValueError, match="Unsupported battle assistant tool"
            ):
                await client.call_tool("list_tools", snapshot=first_snapshot)
            assert not mcp_server_processes
            log_args = {"target_id": target_id}
            first = await asyncio.create_task(
                client.call_tool(
                    "get_battle_log", log_args, snapshot=first_snapshot
                )
            )
            assert not first.is_error
            assert first.structured_content["turn"] == first_snapshot["turn"]
            first_events = first.structured_content["events"]
            assert [
                event["hp_change"]
                for event in first_events
                if event["event_type"] == "damage"
            ] == [first_hp_change]
            assert first_hp_change < 0
            (server_process,) = mcp_server_processes
            assert server_process.returncode is None

            second_hp_change = attack()
            snapshot = combat.get_battle_snapshot(user)
            second = await client.call_tool(
                "get_battle_log", log_args, snapshot=snapshot
            )
            assert not second.is_error
            assert (
                second.structured_content["turn"] == first_snapshot["turn"] + 1
            )
            new_events = second.structured_content["events"][
                len(first_events) :
            ]
            (damage,) = (
                event
                for event in new_events
                if event["event_type"] == "damage"
            )
            assert damage["target_id"] == target_id
            assert damage["hp_change"] == second_hp_change < 0

            matchup = await client.call_tool(
                "get_type_matchup",
                {"technique_slug": flood.slug, "target_id": target_id},
                snapshot=snapshot,
            )
            expected = combat.get_type_matchup(flood, target, user=user)
            assert not matchup.is_error
            assert (
                matchup.structured_content["reference_target_id"] == target_id
            )
            assert matchup.structured_content["type_matchup"] == {
                **expected._asdict(),
                "uses": ["damage_to_effect_targets"],
            }

            rejected = await client.call_tool(
                "get_type_matchup",
                {
                    "technique_slug": flood.slug,
                    "target_id": str(other.instance_id),
                },
                snapshot=snapshot,
            )
            assert rejected.is_error
            assert (
                "Invalid target for the selected technique"
                in rejected.content[0].text
            )
            assert f"Use {target_id} as target_id." in rejected.content[0].text
            assert mcp_server_processes == [server_process]
        finally:
            await client.stop_mcp_server()
        assert server_process.returncode is not None
        await client.stop_mcp_server()
        assert mcp_server_processes == [server_process]

    asyncio.run(asyncio.wait_for(check(), timeout=30))


def test_battle_assistant_game_client_cleans_up_failed_handshake(
    monkeypatch, mcp_server_processes
):
    from mcp.client import client as mcp_client

    class HandshakeError(Exception):
        pass

    async def fail_handshake(session):
        raise HandshakeError("MCP handshake failed")

    async def check():
        client = BattleAssistantClient()
        with monkeypatch.context() as patch:
            patch.setattr(mcp_client, "negotiate_auto", fail_handshake)
            with pytest.raises(Exception) as failure:
                await client.start_mcp_server()
        assert isinstance(
            failure.value, HandshakeError
        ) or failure.group_contains(HandshakeError)
        (failed_process,) = mcp_server_processes
        assert failed_process.returncode is not None
        await client.stop_mcp_server()

        try:
            await client.start_mcp_server()
            assert len(mcp_server_processes) == 2
            assert mcp_server_processes[-1].returncode is None
        finally:
            await client.stop_mcp_server()
        assert mcp_server_processes[-1].returncode is not None

    asyncio.run(asyncio.wait_for(check(), timeout=30))


@pytest.mark.parametrize(
    "stage",
    [
        pytest.param("initialize", id="handshake"),
        pytest.param("tools/call", id="tool-query"),
    ],
)
def test_battle_assistant_cancel_during_mcp_then_ask_again(
    stage, battle, monkeypatch, mcp_server_processes
):
    import mcp

    _, combat, user, target = battle
    combat.left_player.is_player = True
    snapshot = combat.get_battle_snapshot(user)
    combat.next_turn()
    followup_snapshot = combat.get_battle_snapshot(user)
    model = SimpleNamespace(
        select_tool=AsyncMock(
            return_value={"name": "get_battle_log", "arguments": {}}
        ),
        answer=AsyncMock(
            side_effect=lambda question, context, tool, result: (
                f"조회 턴 {result['turn']}"
            )
        ),
    )
    sdk_client = mcp.Client
    test_server = Path(__file__).with_name("assistant_stdio_server.py")

    async def check():
        received = asyncio.Event()

        async def on_server_message(params):
            if params.data == stage:
                received.set()

        def connect_test_server(server, **kwargs):
            stage_to_hold = "" if mcp_server_processes else stage
            server = server.model_copy(
                update={"args": [str(test_server), stage_to_hold]}
            )
            return sdk_client(
                server, logging_callback=on_server_message, **kwargs
            )

        monkeypatch.setattr(mcp, "Client", connect_test_server)
        client = BattleAssistantClient()
        ask = partial(
            client.ask_battle_question,
            selected_technique_slug=None,
            selected_target_id=str(target.instance_id),
            model=model,
        )
        try:
            if stage == "tools/call":
                await client.start_mcp_server()
            first = asyncio.create_task(ask("첫 조회", snapshot=snapshot))
            await asyncio.wait_for(received.wait(), timeout=10)
            (first_process,) = mcp_server_processes
            assert first_process.returncode is None and not first.done()
            cancelled_id = client.cancel_pending_request()
            assert cancelled_id is not None
            followup = asyncio.create_task(
                ask("다음 조회", snapshot=followup_snapshot)
            )

            result = await first
            assert (result.request_id, result.status) == (
                cancelled_id,
                "cancelled",
            )
            result = await followup
            assert result.request_id != cancelled_id
            assert (result.status, result.answer) == (
                "empty_log",
                f"조회 턴 {followup_snapshot['turn']}",
            )
            model.answer.assert_awaited_once()
            assert model.answer.await_args.args[0] == "다음 조회"
            if stage == "initialize":
                assert len(mcp_server_processes) == 2
                assert first_process.returncode is not None
            else:
                assert mcp_server_processes == [first_process]
            assert mcp_server_processes[-1].returncode is None
        finally:
            await client.stop_mcp_server()
        assert all(p.returncode is not None for p in mcp_server_processes)

    asyncio.run(asyncio.wait_for(check(), timeout=25))


def test_battle_assistant_questions_stdio(
    battle, mcp_server_processes, monkeypatch
):
    session, combat, user, target = battle
    combat.left_player.is_player = True
    combat.set_players(list(combat.players), session=session)
    combat.set_battle_format(True)
    other = Monster.spawn_base("rockitten", 10)
    combat.right_player.monsters.append(other)
    combat.field_monsters.add_monster(combat.right_player, other)
    assert other.name == target.name
    user.types.set_types(["fire"])
    target.types.set_types(["fire"])
    target.current_hp = other.current_hp = 100
    flood = Technique.create("flood")
    user.moves.replace_all_moves([flood])
    monkeypatch.setattr(session.time, "hemisphere", "northern")
    monkeypatch.setattr(
        session.time, "get_current_time", lambda: datetime(2026, 7, 15)
    )
    assert use_queued_technique(battle, flood).success
    hp_lost = 100 - target.current_hp
    combat.next_turn()
    flood.recharge()
    target_id = str(target.instance_id)
    actor_id = str(user.instance_id)
    damage_question = "지난 턴에 내가 저 상대에게 준 피해는?"
    matchup_question = "이 기술은 저 상대에게 얼마나 효과적이야?"

    class Model:
        async def select_tool(self, question, context, tools):
            assert set(context) == {
                "turn",
                "actor_id",
                "selected_technique_slug",
                "selected_target_id",
                "targets",
                "public_participant_ids",
                "reference_target_ids",
            }
            assert context["actor_id"] == actor_id
            assert context["selected_target_id"] == target_id
            assert context["selected_technique_slug"] == flood.slug
            assert context["reference_target_ids"] == [target_id]
            assert {row["id"] for row in context["targets"]} == {
                actor_id,
                target_id,
                str(other.instance_id),
            }
            assert set(tools) == {"get_battle_log", "get_type_matchup"}
            if question == damage_question:
                previous_turn = context["turn"] - 1
                return {
                    "name": "get_battle_log",
                    "arguments": {
                        "start_turn": previous_turn,
                        "end_turn": previous_turn,
                        "actor_id": context["actor_id"],
                        "target_id": context["selected_target_id"],
                    },
                }
            assert question == matchup_question
            return {
                "name": "get_type_matchup",
                "arguments": {
                    "technique_slug": context["selected_technique_slug"],
                    "target_id": context["selected_target_id"],
                },
            }

        async def answer(self, question, context, tool_call, result):
            if question == damage_question:
                assert tool_call == {
                    "name": "get_battle_log",
                    "arguments": {
                        "start_turn": combat.turn - 1,
                        "end_turn": combat.turn - 1,
                        "actor_id": actor_id,
                        "target_id": target_id,
                    },
                }
                (damage,) = (
                    event
                    for event in result["events"]
                    if event["event_type"] == "damage"
                )
                assert damage["actor_id"] == actor_id
                assert damage["target_id"] == target_id
                assert damage["turn"] == combat.turn - 1
                return f"지난 턴에 {abs(damage['hp_change'])} 피해를 줬어요."
            assert tool_call["arguments"]["technique_slug"] == flood.slug
            assert result["reference_target_id"] == target_id
            assert result["environment"]["applies"] is True
            type_multiplier = result["type_matchup"]["multiplier"]
            environment_multiplier = result["environment"]["multiplier"]
            return (
                f"속성 상성은 {type_multiplier}배, "
                f"현재 환경 보정은 {environment_multiplier}배예요."
            )

    async def check():
        client = BattleAssistantClient()
        model = Model()
        try:

            async def ask(question, adapter=model):
                return await client.ask_battle_question(
                    question,
                    snapshot=combat.get_battle_snapshot(user),
                    selected_technique_slug=flood.slug,
                    selected_target_id=target_id,
                    model=adapter,
                )

            damage = await ask(damage_question)
            assert damage.status == "ok"
            assert hp_lost > 0
            assert damage.answer == f"지난 턴에 {hp_lost} 피해를 줬어요."
            (server_process,) = mcp_server_processes

            class CancellingModel(Model):
                async def answer(self, *args):
                    client.cancel_pending_request()
                    return await super().answer(*args)

            cancelled = await ask(damage_question, CancellingModel())
            assert cancelled.status == "cancelled"
            assert server_process.returncode is None
            matchup = await ask(matchup_question)
            assert matchup.status == "ok"
            expected = combat.get_type_matchup(flood, target, user=user)
            assert expected.multiplier == 2.0
            assert matchup.answer == (
                f"속성 상성은 {expected.multiplier}배, 현재 환경 보정은 1.1배예요."
            )
            assert damage.request_id != matchup.request_id
            assert mcp_server_processes == [server_process]
            assert server_process.returncode is None
        finally:
            await client.stop_mcp_server()
        assert server_process.returncode is not None

    asyncio.run(asyncio.wait_for(check(), timeout=35))


def test_hit_records_damage_before_result(battle):
    _, combat, user, target = battle
    technique = Technique.create("ram")
    hp_before = target.current_hp
    actor_name, target_name = user.name, target.name

    result = use_queued_technique(battle, technique)
    user.name = "Renamed attacker"
    target.name = "Renamed target"

    assert result.success
    damage, technique_result = combat.battle_log
    assert damage.event_type == "damage"
    assert damage.hp_change == target.current_hp - hp_before < 0
    assert technique_result.event_type == "technique_result"
    assert technique_result.hp_change is None
    assert [damage.sequence, technique_result.sequence] == [1, 2]
    for entry in combat.battle_log:
        assert entry.action_id == 1
        assert entry.turn == 1
        assert entry.outcome == "success"
        assert entry.actor_id == user.instance_id
        assert entry.target_id == target.instance_id
        assert entry.actor_name == actor_name
        assert entry.target_name == target_name
        assert entry.technique_slug == technique.slug
        assert entry.technique_name == technique.name
    assert combat.current_action_id is None


def test_miss_records_only_failed_result(battle):
    _, combat, user, target = battle
    technique = Technique.create("ram")
    technique.accuracy = 0.5
    combat.set_tech_hit(user, 1)
    hp_before = target.current_hp

    assert not use_queued_technique(battle, technique).success

    (entry,) = combat.battle_log
    assert entry.event_type == "technique_result"
    assert entry.outcome == "failure"
    assert target.current_hp == hp_before


def test_cancelled_queue_action_has_no_log(battle):
    _, combat, user, target = battle
    technique = Technique.create("ram")
    combat.enqueue_action(user, technique, target)
    (action,) = combat.action_queue.queue
    combat.action_queue.dequeue(action)

    assert combat.action_queue.is_empty()
    assert combat.battle_log == []
    assert technique.attempts == 0


@pytest.mark.parametrize(
    "slug",
    [
        pytest.param("mending", id="direct"),
        pytest.param("healing_herb", id="proportional"),
        pytest.param("solar_synthesis", id="time-of-day"),
    ],
)
def test_healing_technique_records_only_actual_recovery(
    battle, monkeypatch, slug
):
    session, combat, user, _ = battle
    session.client.map_manager.map_inside = False
    monkeypatch.setattr(
        session.time, "get_current_time", lambda: datetime(2026, 10, 15, 12)
    )
    healing_action = (session, combat, user, user)
    hp_before = user.hp - 2
    user.current_hp = hp_before

    assert use_queued_technique(healing_action, Technique.create(slug)).success
    healing, result = combat.battle_log
    assert healing.event_type == "healing"
    assert healing.hp_change == user.current_hp - hp_before == 2
    assert healing.actor_id == healing.target_id == user.instance_id
    assert result.action_id == healing.action_id == 1

    use_queued_technique(healing_action, Technique.create(slug))
    assert user.current_hp == user.hp
    assert [entry.event_type for entry in combat.battle_log] == [
        "healing",
        "technique_result",
        "technique_result",
    ]


def test_status_application_stack_block_and_item_removal(battle):
    session, combat, user, target = battle
    target.current_hp -= 3
    use_queued_technique(battle, Technique.create("poison_courtship"))
    poison = target.status.current_status
    assert poison and poison.slug == "poison"
    use_queued_technique(battle, Technique.create("poison_courtship"))
    assert poison.lifecycle.stack_level == 2
    assert target.item_handler.set_item(Item.create("antidote_grapes"))
    use_queued_technique(battle, Technique.create("poison_courtship"))
    assert poison.lifecycle.stack_level == 2

    item = Item.create("cureall")
    assert combat.apply_item(
        session, item, combat.right_player, target
    ).success
    assert target.current_hp == target.hp and not target.status.status_exists()
    applied, _, stacked, _, blocked, _, healing, removed, item_result = (
        combat.battle_log
    )
    assert [
        entry.event_type
        for entry in (applied, stacked, blocked, healing, removed, item_result)
    ] == [
        "status_applied",
        "status_stacked",
        "status_blocked",
        "healing",
        "status_removed",
        "item_result",
    ]
    assert [
        entry.action_id for entry in (applied, stacked, blocked, removed)
    ] == [1, 2, 3, 4]
    assert {
        entry.status_slug for entry in (applied, stacked, blocked, removed)
    } == {"poison"}
    assert (
        blocked.outcome == "failure"
        and blocked.blocked_by == target.held_item.name
    )
    assert stacked.actor_id == user.instance_id
    assert removed.actor_id == combat.right_player.instance_id
    assert {entry.item_slug for entry in (healing, removed, item_result)} == {
        item.slug
    }
    assert {entry.action_id for entry in (healing, removed, item_result)} == {
        4
    }
    assert {entry.target_id for entry in (healing, removed, item_result)} == {
        target.instance_id
    }
    assert healing.hp_change == 3 and item_result.hp_change is None
    assert [entry.sequence for entry in combat.battle_log] == list(
        range(1, 10)
    )


@pytest.mark.parametrize(
    "slug, expected_user, expected_target",
    [
        pytest.param("data_swap", 15, 15, id="average"),
        pytest.param("kiss", 20, 10, id="swap"),
    ],
)
def test_hp_redistribution_records_damage_and_healing(
    battle, slug, expected_user, expected_target
):
    _, combat, user, target = battle
    user.current_hp, target.current_hp = 10, 20

    assert use_queued_technique(battle, Technique.create(slug)).success

    assert (user.current_hp, target.current_hp) == (
        expected_user,
        expected_target,
    )
    *effects, result = combat.battle_log
    assert len(effects) == 2
    assert {
        entry.target_id: (entry.event_type, entry.hp_change)
        for entry in effects
    } == {
        user.instance_id: ("healing", expected_user - 10),
        target.instance_id: ("damage", expected_target - 20),
    }
    assert {entry.actor_id for entry in combat.battle_log} == {
        user.instance_id
    }
    assert {entry.action_id for entry in combat.battle_log} == {
        result.action_id
    }


def test_leech_status_records_both_monsters_actual_hp_change(battle):
    _, combat, user, target = battle
    state = combat_state(battle)
    status = Status.create("lifeleech", target)
    status.set_linked_monster(user)
    target.status.add_status(status)
    user.current_hp = user.hp - 1
    user_before, target_before = user.current_hp, target.current_hp

    CombatState._handle_status(state, status, target)

    damage, healing = combat.battle_log
    assert (damage.event_type, healing.event_type) == (
        "status_damage",
        "healing",
    )
    assert damage.hp_change == target.current_hp - target_before < 0
    assert healing.hp_change == user.current_hp - user_before == 1
    assert (
        damage.target_id == target.instance_id
        and healing.target_id == user.instance_id
    )
    assert damage.actor_id == healing.actor_id == user.instance_id
    assert damage.action_id == healing.action_id == 1


def test_multiattack_reward_uses_calculated_damage(battle, monkeypatch):
    _, combat, user, target = battle
    state = combat_state(battle)
    target.current_hp = 7
    monkeypatch.setattr("tuxemon.combat.session.random.random", lambda: 0)
    monkeypatch.setattr(
        formula, "simple_damage_calculate", lambda *_: (10, 1.0)
    )
    monkeypatch.setattr(
        "tuxemon.core.effects.multiattack.get_environment_multiplier",
        lambda *_: 1.0,
    )

    CombatState._handle_monster_technique(
        state, user, Technique.create("one_two"), target
    )

    assert target.current_hp == 0
    damage, summary = combat.battle_log
    assert damage.hp_change == -7 and damage.hit_count == 2
    assert damage.action_id == summary.action_id
    (reward_damage,) = combat.damage_tracker.get_damages(user, target)
    assert reward_damage.damage == 20


def test_blocked_potion_records_failure_without_healing(battle):
    session, combat, user, _ = battle
    user.status.add_status(Status.create("festering", user))
    user.current_hp -= 3
    hp_before = user.current_hp
    item = Item.create("potion")

    assert not combat.apply_item(
        session, item, combat.left_player, user
    ).success

    (result,) = combat.battle_log
    assert result.event_type == "item_result" and result.outcome == "failure"
    assert result.item_name == item.name and result.hp_change is None
    assert result.target_id == user.instance_id
    assert user.current_hp == hp_before


def test_technique_follow_up_status_is_recorded_in_same_action(battle):
    _, combat, user, _ = battle
    user.status.add_status(Status.create("chargedup", user))

    assert use_queued_technique(battle, Technique.create("ram")).success

    assert user.status.current_status.slug == "exhausted"
    assert user.status.current_status.lifecycle.stack_level == 2
    damage, removed, applied, stacked, result = combat.battle_log
    assert [
        entry.event_type
        for entry in (damage, removed, applied, stacked, result)
    ] == [
        "damage",
        "status_removed",
        "status_applied",
        "status_stacked",
        "technique_result",
    ]
    assert [entry.status_slug for entry in (removed, applied, stacked)] == [
        "chargedup",
        "exhausted",
        "exhausted",
    ]
    assert {entry.action_id for entry in combat.battle_log} == {1}


def combat_state(battle):
    session, combat, _, _ = battle
    state = MagicMock(session=session, combat_session=combat)
    state.text_anim.compute_text_anim_time.return_value = 0.0
    state.animate_monster_faint.side_effect = partial(
        CombatState.animate_monster_faint, state
    )
    state.apply_status_effects.side_effect = partial(
        CombatState.apply_status_effects, state
    )
    state.handle_monster_defeat.side_effect = partial(
        CombatState.handle_monster_defeat, state
    )
    return state


@pytest.mark.parametrize(
    "slug",
    [pytest.param("poison", id="poison"), pytest.param("burn", id="burn")],
)
def test_turn_boundary_damage_and_faint_belong_to_status(battle, slug):
    _, combat, user, target = battle
    state = combat_state(battle)
    status = Status.create(slug, target)
    target.status.add_status(status)
    CombatState._handle_monster_technique(
        state, user, Technique.create("ram"), target
    )
    (reward_damage,) = combat.damage_tracker.get_damages(user, target)
    assert reward_damage.damage > 0
    attack, summary = combat.battle_log
    assert attack.hp_change < 0 and attack.actor_id == user.instance_id
    assert target.current_hp > 0
    target.current_hp = 1
    combat.next_turn()

    CombatState.transition_phase(state, CombatPhase.POST_ACTION)
    action = combat.action_queue.pop()
    assert action.method is status and action.target is target
    CombatState._handle_status(state, action.method, action.target)
    CombatState.check_party_hp(state)
    CombatState.animate_party_status(state)
    CombatState.animate_party_status(state)

    assert target.current_hp == 0
    assert combat.damage_tracker.get_damages(user, target) == []
    tick, faint = combat.battle_log[2:]
    assert (tick.event_type, faint.event_type) == ("status_damage", "faint")
    assert tick.hp_change == -1 and faint.hp_change is None
    assert tick.status_slug == faint.status_slug == slug
    assert tick.actor_id is faint.actor_id is None
    assert tick.technique_slug is faint.technique_slug is None
    assert tick.target_id == faint.target_id == target.instance_id
    assert tick.action_id == faint.action_id != summary.action_id
    assert tick.turn == faint.turn == 2
    assert [entry.sequence for entry in combat.battle_log] == [1, 2, 3, 4]
    assert combat.current_action_id is None


def test_diehard_recovery_prevents_faint_and_clears_previous_cause(battle):
    _, combat, user, target = battle
    state = combat_state(battle)
    target.status.add_status(Status.create("diehard", target))
    target.current_hp = 2

    use_queued_technique(battle, Technique.create("ram"))
    assert target.current_hp == 0
    CombatState.check_party_hp(state)
    CombatState.animate_party_status(state)
    assert target.current_hp == 1
    assert [entry.event_type for entry in combat.battle_log] == [
        "damage",
        "technique_result",
        "healing",
        "status_removed",
    ]
    assert combat.battle_log[2].hp_change == 1

    use_queued_technique(battle, Technique.create("ram"))
    CombatState.check_party_hp(state)
    CombatState.animate_party_status(state)
    second_damage, result, faint = combat.battle_log[-3:]
    assert second_damage.hp_change == -1
    assert faint.event_type == "faint"
    assert faint.action_id == result.action_id == second_damage.action_id
    assert faint.actor_id == user.instance_id


@pytest.mark.parametrize(
    "success",
    [pytest.param(True, id="caught"), pytest.param(False, id="escaped")],
)
def test_capture_has_one_result_before_animation_callback(
    battle, monkeypatch, success
):
    session, combat, _, target = battle
    state = combat_state(battle)
    trainer = combat.left_player
    session.set_player(trainer)
    target.set_owner(combat.right_player)
    target.wild = True
    monkeypatch.setattr(formula, "shake_check", lambda *_: 100)
    monkeypatch.setattr(
        formula.random, "randint", lambda *_: 0 if success else 101
    )
    item = Item.create("tuxeball")

    result = combat.apply_item(session, item, trainer, target)

    assert target.wild is not success
    assert result.success is success
    capture, item_result = combat.battle_log
    assert (capture.event_type, item_result.event_type) == (
        "capture_result",
        "item_result",
    )
    assert (
        capture.outcome
        == item_result.outcome
        == ("success" if success else "failure")
    )
    assert capture.num_shakes == result.num_shakes
    assert capture.item_slug == item_result.item_slug == item.slug
    assert capture.actor_id == item_result.actor_id == trainer.instance_id
    assert capture.target_id == item_result.target_id == target.instance_id
    assert capture.action_id == item_result.action_id == 1
    assert trainer.party.add_monster.call_count == int(success)
    reset = combat.reset

    def check_then_reset():
        assert combat.battle_log == [capture, item_result]
        reset()

    monkeypatch.setattr(combat, "reset", check_then_reset)
    CombatState._on_capture_finished(state, target, success)
    assert combat.battle_log == ([] if success else [capture, item_result])


@pytest.mark.parametrize(
    "hazard",
    [
        pytest.param(False, id="regular"),
        pytest.param(True, id="fainted-outgoing"),
    ],
)
def test_swap_logs_after_replacement_joins_field(battle, hazard):
    session, combat, user, _ = battle
    if hazard:
        user.current_hp = 1
        user.status.add_status(Status.create("harpooned", user))
    state = combat_state(battle)
    player = combat.left_player
    user.set_owner(player)
    incoming = Monster.spawn_base("rockitten", 10)
    player.monsters.append(incoming)
    callbacks = []
    state.task.side_effect = lambda callback, **_: callbacks.append(callback)

    def publish(event, **kwargs):
        if event == "monster_swapped_out":
            CombatState.remove_monster_from_play(state, kwargs["monster"])
        elif event == "monster_swapped_in":
            CombatState._on_monster_swapped_in(state, **kwargs)

    session.client.event_bus.publish.side_effect = publish
    combat.enqueue_action(user, Technique.create("swap"), incoming)
    action = combat.action_queue.pop()
    result, _ = combat.apply_technique(
        session, action.method, action.user, action.target
    )

    assert result.success and combat.battle_log == []
    assert incoming not in combat.active_monsters
    callbacks[-1]()
    assert (
        incoming in combat.active_monsters
        and user not in combat.active_monsters
    )
    swap, *effects = combat.battle_log
    assert swap.event_type == "swap"
    assert (
        swap.actor_id == user.instance_id
        and swap.target_id == incoming.instance_id
    )
    assert swap.action_id == swap.sequence == 1
    if hazard:
        damage, faint = effects
        assert (damage.event_type, faint.event_type) == (
            "status_damage",
            "faint",
        )
        assert damage.hp_change == -1 and user.current_hp == 0
        assert damage.status_slug == faint.status_slug == "harpooned"
        assert damage.target_id == faint.target_id == user.instance_id
        assert damage.action_id == faint.action_id == swap.action_id
        CombatState.animate_party_status(state)
        assert combat.battle_log == [swap, damage, faint]
    else:
        assert effects == []


def test_forced_replacement_records_trainer_and_incoming_monster(battle):
    session, combat, _, _ = battle
    state = combat_state(battle)
    player = combat.right_player
    incoming = Monster.spawn_base("rockitten", 10)
    player.monsters.append(incoming)
    state.ai_manager.choose_replacement_monster.return_value = incoming
    player.party.alive = player.monsters
    combat.field_monsters.remove_monster(player, player.monsters[0])

    CombatState._on_monster_needed(state, player)
    assert combat.battle_log == []

    combat.field_monsters.remove_monster(player, incoming)
    combat.field_monsters.remove_monster(player, player.monsters[0])
    combat.next_turn()
    CombatState._on_monster_needed(state, player, ask=True)

    (replacement,) = combat.battle_log
    assert replacement.event_type == "replacement" and replacement.turn == 2
    assert replacement.actor_id == player.instance_id
    assert replacement.target_id == incoming.instance_id
    assert combat.field_monsters.get_monsters(player) == [incoming]


def test_spread_damage_uses_ids_and_actual_hp_loss(battle, monkeypatch):
    session, combat, user, target = battle
    monkeypatch.setattr(session.time, "hemisphere", "northern")
    monkeypatch.setattr(
        session.time, "get_current_time", lambda: datetime(2026, 10, 15, 12)
    )
    other_target = Monster.spawn_base("rockitten", 10)
    assert target.name == other_target.name
    assert target.instance_id != other_target.instance_id
    combat.set_battle_format(True)
    combat.right_player.monsters.append(other_target)
    combat.field_monsters.add_monster(combat.right_player, other_target)
    target.current_hp = 7
    other_target.current_hp = 23
    technique = Technique.create("ram")
    technique.target["enemy_monster"] = False
    technique.target["enemy_team"] = True
    monkeypatch.setattr(
        formula, "simple_damage_calculate", lambda *_: (27, 1.0)
    )

    result = use_queued_technique(battle, technique)

    first, second, technique_result = combat.battle_log
    assert [first.event_type, second.event_type] == ["damage", "damage"]
    assert {entry.target_name for entry in (first, second)} == {target.name}
    assert {entry.target_id: entry.hp_change for entry in (first, second)} == {
        target.instance_id: -7,
        other_target.instance_id: -21,
    }
    assert target.current_hp == 0
    assert other_target.current_hp == 2
    assert technique_result.event_type == "technique_result"
    assert {entry.action_id for entry in combat.battle_log} == {1}
    assert [entry.sequence for entry in combat.battle_log] == [1, 2, 3]
    assert result.damage == 21
    (reward_damage,) = combat.damage_tracker.get_damages(user, other_target)
    assert reward_damage.damage == 21


@pytest.mark.parametrize(
    "roll, expected_damage",
    [pytest.param(0, 24, id="full-hit"), pytest.param(1, 3, id="partial-hit")],
)
def test_flow_records_actual_splash_per_target(
    battle, monkeypatch, roll, expected_damage
):
    _, combat, user, target = battle
    other = Monster.spawn_base("rockitten", 10)
    combat.set_battle_format(True)
    combat.right_player.monsters.append(other)
    combat.field_monsters.add_monster(combat.right_player, other)
    technique = Technique.create("flow")
    technique.target["enemy_monster"] = False
    technique.target["enemy_team"] = True
    combat.set_tech_hit(user, roll)
    target.current_hp = 2
    other_before = other.current_hp
    monkeypatch.setattr(
        formula, "simple_damage_calculate", lambda *_: (32, 1.0)
    )
    monkeypatch.setattr(
        "tuxemon.core.effects.splash.get_environment_multiplier",
        lambda *_: 1.0,
    )

    result = use_queued_technique(battle, technique)

    assert result.success and result.damage == expected_damage
    assert ("combat_splash_partial" in result.extras) == bool(roll)
    *damage, summary = combat.battle_log
    assert len(damage) == 2
    assert {entry.target_id: entry.hp_change for entry in damage} == {
        target.instance_id: target.current_hp - 2,
        other.instance_id: other.current_hp - other_before,
    }
    assert target.current_hp == 0
    assert other.current_hp == other_before - expected_damage
    assert summary.event_type == "technique_result"
    assert {entry.action_id for entry in combat.battle_log} == {1}
    (reward_damage,) = combat.damage_tracker.get_damages(user, other)
    assert reward_damage.damage == expected_damage


@pytest.mark.parametrize(
    "per_hit, rolls, expected_hits",
    [
        pytest.param(0, [0, 0], 2, id="zero-damage"),
        pytest.param(10, [0, 0], 2, id="overkill"),
        pytest.param(4, [0, 1], 1, id="second-hit-misses"),
    ],
)
def test_multiattack_records_hit_count_and_actual_total(
    battle, monkeypatch, per_hit, rolls, expected_hits
):
    _, combat, user, target = battle
    technique = Technique.create("one_two")
    target.current_hp = 7
    hit_rolls = iter(rolls)
    monkeypatch.setattr(
        "tuxemon.combat.session.random.random", lambda: next(hit_rolls)
    )
    monkeypatch.setattr(
        formula, "simple_damage_calculate", lambda *_: (per_hit, 1.0)
    )
    monkeypatch.setattr(
        "tuxemon.core.effects.multiattack.get_environment_multiplier",
        lambda *_: 1.0,
    )

    result = use_queued_technique(battle, technique)

    calculated_damage = per_hit * expected_hits
    actual = min(7, calculated_damage)
    assert result.success and result.damage == calculated_damage
    damage, summary = combat.battle_log
    assert damage.event_type == "damage" and damage.hit_count == expected_hits
    assert damage.hp_change == target.current_hp - 7 == -actual
    assert damage.action_id == summary.action_id == 1
    assert damage.actor_id == user.instance_id
    assert damage.target_id == summary.target_id == target.instance_id
    assert damage.sequence < summary.sequence


def test_tooth_for_tooth_records_self_and_enemy_damage(battle):
    _, combat, user, target = battle
    user.current_hp, target.current_hp = 5, 7

    result = use_queued_technique(battle, Technique.create("tooth_for_tooth"))

    assert result.success
    recoil, enemy_damage, summary = combat.battle_log
    assert recoil.event_type == enemy_damage.event_type == "damage"
    assert recoil.actor_id == recoil.target_id == user.instance_id
    assert enemy_damage.actor_id == user.instance_id
    assert enemy_damage.target_id == target.instance_id
    assert recoil.hp_change == user.current_hp - 5 == -5
    assert enemy_damage.hp_change == target.current_hp - 7 == -7
    assert recoil.action_id == enemy_damage.action_id == summary.action_id == 1
    (reward_damage,) = combat.damage_tracker.get_damages(user, user)
    assert reward_damage.damage == target.hp // 2


def test_full_battle_log_preserves_damage_and_healing_order(battle):
    session, combat, _, target = battle
    hp_before = target.current_hp
    assert use_queued_technique(battle, Technique.create("ram")).success
    hp_after_damage = target.current_hp

    combat.next_turn()
    combat.set_tech_hit(target, 0)
    healing_action = (session, combat, target, target)
    assert use_queued_technique(
        healing_action, Technique.create("mending")
    ).success

    entries = combat.get_battle_log()
    assert entries == tuple(combat.battle_log)
    assert [entry.event_type for entry in entries] == [
        "damage",
        "technique_result",
        "healing",
        "technique_result",
    ]
    assert [entry.sequence for entry in entries] == [1, 2, 3, 4]
    assert entries[0].hp_change == hp_after_damage - hp_before < 0
    assert entries[2].hp_change == target.current_hp - hp_after_damage > 0


def test_type_matchup_reads_current_types_without_changing_battle(battle):
    _, combat, user, target = battle
    assert use_queued_technique(battle, Technique.create("ram")).success
    flow = Technique.create("flow")
    mending = Technique.create("mending")
    proportional = Technique.create("tooth_for_tooth")
    combat.enqueue_action(user, Technique.create("ram"), target)
    hp_before = user.current_hp, target.current_hp
    turn = combat.turn
    queued_actions = list(combat.action_queue.queue)
    log = tuple(combat.battle_log)

    assert combat.get_type_matchup(flow, target, user=user) == (1.0, None)
    target.types.set_types(["fire"])
    _, expected = formula.simple_damage_calculate(flow, user, target)
    for _ in range(2):
        matchup = combat.get_type_matchup(flow, target, user=user)
        assert matchup.multiplier == expected == 2.0
        assert matchup.reason is None
        assert combat.get_type_matchup(mending, user, user=user) == (
            None,
            "no_elemental_damage",
        )
        assert combat.get_type_matchup(proportional, target, user=user) == (
            None,
            "no_elemental_damage",
        )

    flow.types.set_types(["fire"])
    _, expected = formula.simple_damage_calculate(flow, user, target)
    assert combat.get_type_matchup(flow, target, user=user) == (expected, None)
    assert expected == 0.5

    flow.power = 0.0
    assert combat.get_type_matchup(flow, target, user=user) == (0.5, None)

    assert (user.current_hp, target.current_hp) == hp_before
    assert combat.turn == turn
    assert combat.action_queue.queue == queued_actions
    assert tuple(combat.battle_log) == log
    assert flow.attempts == mending.attempts == proportional.attempts == 0


@pytest.mark.parametrize(
    ("slug", "user_type", "target_type", "previous_target_type", "expected"),
    [
        pytest.param(
            "inner_power", "fire", "wood", None, 2.0, id="inner-power"
        ),
        pytest.param(
            "external_power", "water", "fire", None, 2.0, id="external-power"
        ),
        pytest.param(
            "power_theft", "earth", "fire", None, 0.5, id="power-theft"
        ),
        pytest.param(
            "power_theft", "earth", "wood", "fire", 0.5, id="power-theft-reuse"
        ),
    ],
)
@pytest.mark.parametrize(
    "via_stdio",
    [pytest.param(False, id="session"), pytest.param(True, id="stdio")],
)
def test_type_matchup_matches_damage_after_move_type(
    battle,
    slug,
    user_type,
    target_type,
    previous_target_type,
    expected,
    via_stdio,
):
    session, combat, user, target = battle
    user.types.set_types([user_type])
    target.types.set_types([target_type])
    technique = Technique.create(slug)
    combat.left_player.is_player = True
    user.moves.replace_all_moves([technique])

    if previous_target_type is not None:
        previous_target = Monster.spawn_base("rockitten", 10)
        previous_target.types.set_types([previous_target_type])
        combat.set_battle_format(True)
        combat.right_player.monsters.append(previous_target)
        combat.field_monsters.add_monster(combat.right_player, previous_target)
        first_use = (session, combat, user, previous_target)
        assert use_queued_technique(first_use, technique).success
        assert technique.types.get_type_slugs() == [previous_target_type]
        combat.next_turn()
        technique.recharge()

    types_before = technique.types.get_type_slugs()
    attempts_before = technique.attempts
    hp_before = user.current_hp, target.current_hp
    turn = combat.turn
    log = combat.get_battle_log()
    combat.enqueue_action(user, technique, target)
    queued_actions = list(combat.action_queue.queue)

    matchup = combat.get_type_matchup(technique, target, user=user)
    if via_stdio:

        async def query():
            async with battle_assistant_client(combat, user) as (_, call):
                result = await query_matchup(call, technique, target)
                assert not result.is_error
                assert result.structured_content["type_matchup"] == {
                    **matchup._asdict(),
                    "uses": ["damage_to_effect_targets"],
                }

        asyncio.run(query())

    assert technique.types.get_type_slugs() == types_before
    assert technique.attempts == attempts_before
    assert (user.current_hp, target.current_hp) == hp_before
    assert combat.turn == turn
    assert combat.get_battle_log() == log
    assert combat.action_queue.queue == queued_actions

    action = combat.action_queue.pop()
    actual, _ = combat.apply_technique(
        session, action.method, action.user, action.target
    )
    assert actual.success
    assert matchup == (actual.element_multiplier, None)
    assert actual.element_multiplier == expected


def test_previous_turn_log_matches_hp_loss_for_each_target(battle):
    session, combat, user, target = battle
    other_target = Monster.spawn_base("rockitten", 10)
    assert target.name == other_target.name
    combat.set_battle_format(True)
    combat.right_player.monsters.append(other_target)
    combat.field_monsters.add_monster(combat.right_player, other_target)

    target.current_hp = 1
    targets = (target, other_target)
    hp_before = [monster.current_hp for monster in targets]
    spread = Technique.create("ram")
    spread.target["enemy_monster"] = False
    spread.target["enemy_team"] = True
    assert use_queued_technique(battle, spread).success
    hp_after = [monster.current_hp for monster in targets]
    assert target.current_hp == 0

    combat.next_turn()
    combat.set_tech_hit(other_target, 0)
    counterattack = (session, combat, other_target, user)
    assert use_queued_technique(counterattack, Technique.create("ram")).success
    combat.enqueue_action(user, Technique.create("ram"), other_target)
    hp_at_query = [monster.current_hp for monster in (user, *targets)]
    turn = combat.turn
    queued_actions = list(combat.action_queue.queue)
    log = tuple(combat.battle_log)

    for _ in range(2):
        for monster, before, after in zip(targets, hp_before, hp_after):
            entries = combat.get_battle_log(
                start_turn=turn - 1,
                end_turn=turn - 1,
                actor_id=user.instance_id,
                target_id=monster.instance_id,
            )
            (damage,) = (
                entry for entry in entries if entry.event_type == "damage"
            )
            assert damage.target_id == monster.instance_id
            assert damage.hp_change == after - before < 0

    assert combat.get_battle_log() == log
    assert combat.get_battle_log(start_turn=1, end_turn=2) == log
    assert [entry.turn for entry in log] == [1, 1, 1, 2, 2]
    assert combat.get_battle_log(actor_id=other_target.instance_id) == log[-2:]
    assert (
        combat.get_battle_log(start_turn=2, target_id=target.instance_id) == ()
    )
    assert combat.get_battle_log(end_turn=0) == ()
    assert [monster.current_hp for monster in (user, *targets)] == hp_at_query
    assert combat.turn == turn
    assert combat.action_queue.queue == queued_actions
    assert tuple(combat.battle_log) == log


def test_previous_turn_log_reads_flow_damage_by_target_id(battle):
    _, combat, user, target = battle
    other = Monster.spawn_base("rockitten", 10)
    assert target.name == other.name
    assert target.instance_id != other.instance_id
    combat.set_battle_format(True)
    combat.right_player.monsters.append(other)
    combat.field_monsters.add_monster(combat.right_player, other)

    target.current_hp = 1
    targets = (target, other)
    hp_before = [monster.current_hp for monster in targets]
    flow = Technique.create("flow")
    flow.target["enemy_monster"] = False
    flow.target["enemy_team"] = True
    assert use_queued_technique(battle, flow).success
    hp_after = [monster.current_hp for monster in targets]

    combat.next_turn()
    previous_turn = combat.turn - 1
    for monster, before, after in zip(targets, hp_before, hp_after):
        entries = combat.get_battle_log(
            start_turn=previous_turn,
            end_turn=previous_turn,
            actor_id=user.instance_id,
            target_id=monster.instance_id,
        )
        (damage,) = (
            entry for entry in entries if entry.event_type == "damage"
        )
        assert damage.technique_slug == "flow"
        assert damage.hp_change == after - before < 0


def test_battle_snapshot_serializes_same_named_targets_without_changing_battle(
    battle,
):
    _, combat, user, target = battle
    combat.left_player.is_player = True
    combat.set_battle_format(True)
    other = Monster.spawn_base("rockitten", 10)
    other.types.set_types(["fire"])
    reserve = Monster.spawn_base("rockitten", 10)
    combat.right_player.monsters.extend([other, reserve])
    combat.field_monsters.add_monster(combat.right_player, other)
    flow = Technique.create("flow")
    flow.target["enemy_monster"] = False
    flow.target["enemy_team"] = True
    mending = Technique.create("mending")
    user.moves.replace_all_moves([flow, mending])

    hp_before = {
        str(mon.instance_id): mon.current_hp for mon in (target, other)
    }
    assert use_queued_technique(battle, flow).success
    combat.next_turn()
    flow.recharge()
    expected_snapshot = combat.get_battle_snapshot(user)

    reserved_move = Technique.create("one_two")
    combat.enqueue_action(target, reserved_move, user)
    combat.action_queue.schedule_action_in_turns(
        combat.action_queue.queue[0], 1
    )
    monsters = (user, target, other, reserve)
    hp_at_query = [mon.current_hp for mon in monsters]
    turn = combat.turn
    queue = [replace(action) for action in combat.action_queue.queue]
    pending = [
        (turn, replace(action)) for turn, action in combat.action_queue.pending
    ]
    log = combat.get_battle_log()

    snapshot = combat.get_battle_snapshot(user)
    payload = json.loads(json.dumps(snapshot, allow_nan=False))

    assert payload == snapshot == expected_snapshot
    assert payload["turn"] == turn == 2
    assert payload["actor_id"] == str(user.instance_id)
    assert payload["targets"] == [
        {
            "id": str(mon.instance_id),
            "name": mon.name,
            "side": side,
            "position": position,
        }
        for mon, side, position in (
            (user, "ally", 0),
            (target, "opponent", 0),
            (other, "opponent", 1),
        )
    ]
    assert target.name == other.name
    techniques = payload["techniques"]
    assert [technique["slug"] for technique in techniques] == [
        "flow",
        "mending",
    ]
    for (technique, mon), serialized in zip(
        ((flow, target), (mending, user)), techniques
    ):
        assert serialized["name"] == technique.name
        assert serialized["matchups"] == {
            str(mon.instance_id): combat.get_type_matchup(
                technique, mon, user=user
            )._asdict()
        }
    damage = {
        event["target_id"]: event["hp_change"]
        for event in payload["battle_log"]
        if event["event_type"] == "damage"
        and event["turn"] == turn - 1
        and event["actor_id"] == payload["actor_id"]
        and event["technique_slug"] == flow.slug
    }
    assert damage == {
        str(mon.instance_id): mon.current_hp - hp_before[str(mon.instance_id)]
        for mon in (target, other)
    }

    snapshot["battle_log"][0]["hp_change"] = 0
    snapshot["techniques"][0]["matchups"].clear()
    snapshot["targets"].clear()
    assert combat.get_battle_snapshot(user) == payload
    assert [mon.current_hp for mon in monsters] == hp_at_query
    assert combat.turn == turn
    assert combat.action_queue.queue == queue
    assert combat.action_queue.pending == pending
    assert combat.get_battle_log() == log


def test_battle_snapshot_keeps_public_history_after_faint_and_swap(battle):
    session, combat, user, target = battle
    combat.left_player.is_player = True
    opponent = combat.right_player
    reserves = [Monster.spawn_base("rockitten", 10) for _ in range(2)]
    hidden, incoming = reserves
    opponent.monsters.extend(reserves)
    hidden.current_hp = target.current_hp = 1
    incoming.current_hp = 100
    ram = Technique.create("ram")
    ram.target["enemy_monster"] = False
    ram.target["enemy_trainer"] = True
    assert use_queued_technique(battle, ram).success
    assert hidden.is_fainted and target.is_fainted
    combat.record_faint(target)
    assert incoming.current_hp < 100
    assert {entry.target_id for entry in combat.get_battle_log()} == {
        target.instance_id,
        hidden.instance_id,
        incoming.instance_id,
    }
    combat.field_monsters.remove_monster(opponent, target)
    combat.next_turn()

    snapshot = combat.get_battle_snapshot(user)
    raw_log = combat.get_battle_log()
    assert len(raw_log) > len(snapshot["battle_log"])
    assert [event["sequence"] for event in snapshot["battle_log"]] == [1, 2, 3]
    assert [entry["event_type"] for entry in snapshot["battle_log"]] == [
        "damage",
        "technique_result",
        "faint",
    ]
    assert {entry["target_id"] for entry in snapshot["battle_log"]} == {
        str(target.instance_id)
    }

    combat.add_monster_into_play(session, opponent, incoming)
    replacement = Monster.spawn_base("rockitten", 10)
    opponent.monsters.append(replacement)
    combat.field_monsters.remove_monster(opponent, incoming)
    combat.add_monster_into_play(session, opponent, replacement, incoming)

    updated = combat.get_battle_snapshot(user)
    assert [row["id"] for row in updated["targets"]] == [
        str(user.instance_id),
        str(replacement.instance_id),
    ]
    assert updated["battle_log"][:3] == snapshot["battle_log"]
    assert [event["sequence"] for event in updated["battle_log"]] == [
        1,
        2,
        3,
        4,
        5,
    ]
    assert combat.get_battle_log()[: len(raw_log)] == raw_log
    reveal, swap = updated["battle_log"][3:]
    assert reveal["event_type"] == "replacement"
    assert reveal["target_id"] == swap["actor_id"] == str(incoming.instance_id)
    assert swap["event_type"] == "swap"
    assert swap["target_id"] == str(replacement.instance_id)

    players = list(combat.players)
    combat.reset()
    combat.set_players(players)
    combat.add_monster_into_play(session, combat.left_player, user)
    combat.add_monster_into_play(session, opponent, replacement)
    assert combat.get_battle_snapshot(user)["battle_log"] == []
    combat.next_turn()
    combat.set_tech_hit(user, 0)
    assert use_queued_technique(
        (session, combat, user, replacement), Technique.create("ram")
    ).success
    assert [
        entry["sequence"]
        for entry in combat.get_battle_snapshot(user)["battle_log"]
    ] == [1, 2]


def test_battle_snapshot_rejects_ineligible_actors(battle):
    _, combat, user, target = battle
    combat.left_player.is_player = True
    reserve = Monster.spawn_base("rockitten", 10)
    combat.left_player.monsters.append(reserve)
    for actor in (target, reserve):
        with pytest.raises(ValueError, match="active single-player ally"):
            combat.get_battle_snapshot(actor)
    user.current_hp = 0
    with pytest.raises(ValueError, match="active single-player ally"):
        combat.get_battle_snapshot(user)
    user.current_hp = 1
    combat.is_pvp = True
    with pytest.raises(ValueError, match="active single-player ally"):
        combat.get_battle_snapshot(user)


def test_battle_assistant_stdio(battle):
    session, combat, user, target = battle
    combat.left_player.is_player = True
    combat.set_battle_format(True)
    other = Monster.spawn_base("rockitten", 10)
    other.types.set_types(["fire"])
    hidden = Monster.spawn_base("rockitten", 10)
    combat.right_player.monsters.extend([other, hidden])
    combat.field_monsters.add_monster(combat.right_player, other)
    flow = Technique.create("flow")
    flow.target["enemy_monster"] = False
    flow.target["enemy_trainer"] = True
    mending = Technique.create("mending")
    proportional = Technique.create("tooth_for_tooth")
    gold_digger = Technique.create("gold_digger")
    user.moves.replace_all_moves([flow, mending, proportional, gold_digger])
    assert target.name == other.name
    targets = (target, other)
    for monster in (*targets, hidden):
        monster.current_hp = 100

    assert use_queued_technique(battle, flow).success
    assert hidden.current_hp < 100
    hp_changes = [monster.current_hp - 100 for monster in targets]
    combat.next_turn()
    flow.recharge()
    combat.enqueue_action(other, Technique.create("one_two"), user)
    combat.action_queue.schedule_action_in_turns(combat.action_queue.pop(), 2)
    previous_turn = combat.turn - 1
    raw_log = combat.get_battle_log()
    hidden_id = str(hidden.instance_id)

    async def check_tools():
        async with battle_assistant_client(combat, user) as (client, call):
            tools = {
                tool.name: tool for tool in (await client.list_tools()).tools
            }
            assert set(tools) == {"get_battle_log", "get_type_matchup"}
            assert all(
                tool.annotations.read_only_hint for tool in tools.values()
            )
            assert set(tools["get_battle_log"].input_schema["properties"]) == {
                "start_turn",
                "end_turn",
                "actor_id",
                "target_id",
            }

            async def check_matchup(
                move, monster, *, environment_applies, uses
            ):
                matchup = await query_matchup(call, move, monster)
                assert not matchup.is_error
                assert matchup.structured_content == {
                    "reference_target_id": str(monster.instance_id),
                    "type_matchup": {
                        **combat.get_type_matchup(
                            move, monster, user=user
                        )._asdict(),
                        "uses": uses,
                    },
                    "environment": {
                        "applies": environment_applies,
                        "multiplier": None,
                        "reason": (
                            "environment_unavailable"
                            if environment_applies
                            else "technique_does_not_use_environment"
                        ),
                    },
                }
                return matchup.structured_content["type_matchup"]

            full = await call("get_battle_log")
            assert not full.is_error
            assert full.structured_content["turn"] == combat.turn
            events = full.structured_content["events"]
            assert [event["sequence"] for event in events] == [1, 2, 3]
            assert hidden_id not in json.dumps(events)
            assert "one_two" not in json.dumps(events)
            for monster, hp_change in zip(targets, hp_changes):
                target_id = str(monster.instance_id)
                filtered = await call(
                    "get_battle_log",
                    {
                        "start_turn": previous_turn,
                        "end_turn": previous_turn,
                        "actor_id": str(user.instance_id),
                        "target_id": target_id,
                    },
                )
                assert not filtered.is_error
                selected = filtered.structured_content["events"]
                assert selected == [
                    event
                    for event in events
                    if event["target_id"] == target_id
                ]
                (damage,) = (
                    event
                    for event in selected
                    if event["event_type"] == "damage"
                )
                assert damage["technique_slug"] == flow.slug
                assert damage["hp_change"] == hp_change < 0

            initial_matchup = await check_matchup(
                flow,
                target,
                environment_applies=True,
                uses=["damage_to_effect_targets"],
            )
            assert initial_matchup["multiplier"] == 1.0
            target.types.set_types(["fire"])
            updated_matchup = await check_matchup(
                flow,
                target,
                environment_applies=True,
                uses=["damage_to_effect_targets"],
            )
            assert updated_matchup["multiplier"] == 2.0
            assert (await query_matchup(call, flow, other)).is_error

            for move, monster in (
                (mending, user),
                (proportional, target),
                (proportional, other),
            ):
                matchup = await check_matchup(
                    move, monster, environment_applies=False, uses=[]
                )
                assert matchup == {
                    "multiplier": None,
                    "reason": "no_elemental_damage",
                    "uses": [],
                }

            gold_matchup = await check_matchup(
                gold_digger,
                target,
                environment_applies=False,
                uses=["money_on_hit", "user_damage_on_miss"],
            )
            assert isinstance(gold_matchup["multiplier"], (int, float))

            assert (await client.call_tool("get_battle_log")).is_error
            assert (
                await call("get_battle_log", {"target_id": hidden_id})
            ).is_error
            assert (
                await call("get_battle_log", {"start_turn": 2, "end_turn": 1})
            ).is_error
            assert (
                await call(
                    "get_type_matchup",
                    {"technique_slug": flow.slug, "target_id": hidden_id},
                )
            ).is_error
            assert (
                await call(
                    "get_type_matchup",
                    {
                        "technique_slug": "ram",
                        "target_id": str(target.instance_id),
                    },
                )
            ).is_error
            assert combat.get_battle_log() == raw_log

            target.current_hp = 0
            combat.record_faint(target)
            combat.field_monsters.remove_monster(combat.right_player, target)
            combat.add_monster_into_play(
                session, combat.right_player, hidden, target
            )
            assert use_queued_technique(
                (session, combat, user, other), flow
            ).success
            combat.next_turn()
            refreshed = await call("get_battle_log")
            assert refreshed.structured_content["turn"] == 3
            assert (
                refreshed.structured_content["events"][: len(events)] == events
            )
            assert refreshed.structured_content["events"][-1]["turn"] == 2
            former_target_id = str(target.instance_id)
            former_target = await call(
                "get_battle_log", {"target_id": former_target_id}
            )
            assert not former_target.is_error
            past_events = former_target.structured_content["events"]
            assert past_events[-1]["event_type"] == "faint"
            assert past_events[:-1] == [
                event
                for event in events
                if event["target_id"] == former_target_id
            ]
            swaps = await call(
                "get_battle_log", {"actor_id": former_target_id}
            )
            assert (
                swaps.structured_content["events"][-1]["event_type"] == "swap"
            )
            assert (
                await call(
                    "get_type_matchup",
                    {
                        "technique_slug": flow.slug,
                        "target_id": former_target_id,
                    },
                )
            ).is_error
            old_turn = await call(
                "get_battle_log", {"end_turn": previous_turn}
            )
            assert old_turn.structured_content["events"] == events

            players = list(combat.players)
            combat.reset()
            combat.set_players(players)
            combat.field_monsters.add_monster(combat.left_player, user)
            combat.field_monsters.add_monster(combat.right_player, other)
            reset = await call("get_battle_log")
            assert reset.structured_content == {"turn": 0, "events": []}

    asyncio.run(asyncio.wait_for(check_tools(), timeout=30))


def test_stdio_flood_uses_one_reference_target_for_both_opponents(battle):
    _, combat, user, first = battle
    combat.left_player.is_player = True
    combat.set_battle_format(True)
    second = Monster.spawn_base("rockitten", 10)
    combat.right_player.monsters.append(second)
    combat.field_monsters.add_monster(combat.right_player, second)
    first.types.set_types(["fire"])
    first.current_hp = second.current_hp = 100
    flood = Technique.create("flood")
    user.moves.replace_all_moves([flood])

    async def check():
        async with battle_assistant_client(combat, user) as (_, call):
            reference = await query_matchup(call, flood, first)
            rejected = await query_matchup(call, flood, second)
            assert not reference.is_error
            assert rejected.is_error
            first_id = str(first.instance_id)
            assert (
                reference.structured_content["reference_target_id"] == first_id
            )
            assert first_id in rejected.content[0].text
            return reference.structured_content["type_matchup"]["multiplier"]

    multiplier = asyncio.run(check())
    result = use_queued_technique(battle, flood)
    assert result.element_multiplier == multiplier == 2.0
    assert first.current_hp == second.current_hp == 100 - result.damage < 100


def test_stdio_rejects_invalid_technique_targets(battle):
    _, combat, user, awake = battle
    combat.left_player.is_player = True
    combat.set_battle_format(True)
    asleep = Monster.spawn_base("rockitten", 10)
    asleep.status.add_status(Status.create("noddingoff", asleep))
    combat.right_player.monsters.append(asleep)
    combat.field_monsters.add_monster(combat.right_player, asleep)
    ram, dreamwalk = Technique.create("ram"), Technique.create("dreamwalk")
    user.moves.replace_all_moves([ram, dreamwalk])

    async def check():
        async with battle_assistant_client(combat, user) as (_, call):
            for move, valid, invalid in (
                (ram, awake, user),
                (dreamwalk, asleep, awake),
            ):
                result = await query_matchup(call, move, valid)
                assert not result.is_error
                assert result.structured_content["type_matchup"][
                    "multiplier"
                ] == (
                    combat.get_type_matchup(move, valid, user=user).multiplier
                )
                rejected = await query_matchup(call, move, invalid)
                assert rejected.is_error
                assert (
                    "Invalid target for the selected technique"
                    in rejected.content[0].text
                )

    asyncio.run(check())


def test_stdio_selectable_moves_during_recharge(battle):
    _, combat, user, target = battle
    combat.left_player.is_player = True
    flow, mending = Technique.create("flow"), Technique.create("mending")
    user.moves.replace_all_moves([flow, mending])
    flow.cooldown.trigger()
    struggle = Technique.create("struggle")

    async def check():
        async with battle_assistant_client(combat, user) as (_, call):
            assert not (await query_matchup(call, mending, user)).is_error
            assert (await query_matchup(call, flow, target)).is_error
            assert (await query_matchup(call, struggle, target)).is_error
            user.moves.replace_all_moves([flow])
            assert not (await query_matchup(call, struggle, target)).is_error
            assert (await query_matchup(call, flow, target)).is_error
            assert flow.is_recharging
            flow.recharge()
            assert not (await query_matchup(call, flow, target)).is_error
            assert (await query_matchup(call, struggle, target)).is_error

    asyncio.run(check())


def test_stdio_environment_uses_current_conditions_and_type(
    battle, monkeypatch
):
    session, combat, user, target = battle
    players = list(combat.players)
    players[0].is_player = True
    user.types.set_types(["earth"])
    ram = Technique.create("ram")
    user.moves.replace_all_moves([ram])
    monkeypatch.setattr(session.time, "hemisphere", "northern")
    monkeypatch.setattr(
        session.time, "get_current_time", lambda: datetime(2026, 7, 15)
    )
    monkeypatch.setattr(
        formula, "simple_damage_calculate", lambda *_: (20, 1.0)
    )

    combat.set_players(players, session=session)

    async def check():
        async with battle_assistant_client(combat, user) as (_, call):

            async def check_bonus(expected):
                assert (
                    combat.get_battle_snapshot(user)["environment_multiplier"]
                    == expected
                )
                response = await query_matchup(call, ram, target)
                assert response.structured_content["environment"] == {
                    "applies": True,
                    "multiplier": expected,
                    "reason": None,
                }

            await check_bonus(1.0)
            assert combat.apply_item(
                session, Item.create("fire_berry"), players[0], user
            ).success
            assert user.has_type("fire")
            await check_bonus(1.1)

            target.current_hp = 100
            assert use_queued_technique(battle, ram).success
            assert target.current_hp == 78
            ram.recharge()

            monkeypatch.setattr(
                session.time, "get_current_time", lambda: datetime(2026, 9, 22)
            )
            await check_bonus(1.0)

            session.client.weather_manager = MagicMock()
            session.client.weather_manager.current_weather.modifiers = [
                Modifier(attribute="type", values=["fire"], multiplier=1.2)
            ]
            await check_bonus(1.2)
            assert use_queued_technique(battle, ram).success
            assert target.current_hp == 54

    asyncio.run(check())


def test_stdio_gold_digger_explains_hit_and_miss(battle):
    session, combat, user, target = battle
    player = combat.left_player
    session.set_player(player)
    user.set_owner(player)
    player.money_controller = MoneyController(player)
    wallet = player.money_controller.money_manager
    session.client.get_npc.return_value = player
    execute = session.client.event_engine.execute_action

    def modify_money(name, arguments, immediate):
        assert name == "modify_money" and immediate
        ModifyMoneyAction(*arguments).start(session)

    execute.side_effect = modify_money
    move = Technique.create("gold_digger")
    user.moves.replace_all_moves([move])
    amount, multiplier = formula.simple_damage_calculate(move, user, target)
    assert amount > 0
    target_hp, user_hp = target.current_hp, user.current_hp

    async def check():
        async with battle_assistant_client(combat, user) as (_, call):
            for roll in (0, 1):
                combat.set_tech_hit(user, roll)
                response = await query_matchup(call, move, target)
                assert response.structured_content["type_matchup"] == {
                    "multiplier": multiplier,
                    "reason": None,
                    "uses": ["money_on_hit", "user_damage_on_miss"],
                }
                assert use_queued_technique(battle, move).success == (
                    roll == 0
                )
                assert target.current_hp == target_hp
                assert wallet.get_money() == amount
                assert user.current_hp == (
                    user_hp if roll == 0 else max(0, user_hp - amount)
                )
                move.recharge()
            execute.assert_called_once_with(
                "modify_money", ["player", amount], True
            )

    asyncio.run(check())


def test_zero_hp_change_has_no_damage_event(battle, monkeypatch):
    _, combat, _, _ = battle
    monkeypatch.setattr(
        formula, "simple_damage_calculate", lambda *_: (0, 1.0)
    )

    assert not use_queued_technique(battle, Technique.create("ram")).success

    (entry,) = combat.battle_log
    assert entry.event_type == "technique_result"


def test_action_ids_and_sequences_restart_after_reset(battle):
    _, combat, user, _ = battle
    technique = Technique.create("ram")
    technique.accuracy = 0.5
    combat.set_tech_hit(user, 1)
    use_queued_technique(battle, technique)
    combat.next_turn()
    use_queued_technique(battle, technique)

    assert [entry.action_id for entry in combat.battle_log] == [1, 2]
    assert [entry.sequence for entry in combat.battle_log] == [1, 2]
    assert [entry.turn for entry in combat.battle_log] == [1, 2]

    combat.reset()

    assert combat.battle_log == []
    assert combat.current_action_id is None
    combat.next_turn()
    combat.set_tech_hit(user, 1)
    use_queued_technique(battle, technique)

    (entry,) = combat.battle_log
    assert (entry.turn, entry.action_id, entry.sequence) == (1, 1, 1)


def test_exception_clears_action_id_and_direct_damage_stays_unlogged(
    battle, monkeypatch
):
    session, combat, user, target = battle
    broken_technique = Technique.create("ram")

    def fail(*args):
        assert combat.current_action_id is not None
        raise RuntimeError("technique failed")

    monkeypatch.setattr(broken_technique, "use", fail)
    with pytest.raises(RuntimeError, match="technique failed"):
        use_queued_technique(battle, broken_technique)

    assert combat.current_action_id is None
    assert combat.battle_log == []
    assert Technique.create("ram").use(session, user, target).success
    assert combat.battle_log == []


@pytest.mark.parametrize(
    "slug",
    [
        pytest.param("swap", id="swap"),
        pytest.param("menu_run", id="run"),
        pytest.param("menu_forfeit", id="forfeit"),
    ],
)
def test_combat_menu_actions_are_excluded(battle, monkeypatch, slug):
    _, combat, _, _ = battle
    technique = Technique.create(slug)

    def use(*args):
        assert combat.current_action_id is None
        return TechEffectResult(name=technique.name, success=True)

    monkeypatch.setattr(technique, "use", use)

    assert use_queued_technique(battle, technique).success
    assert combat.battle_log == []
