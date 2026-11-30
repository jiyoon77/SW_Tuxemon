# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2014-2026 William Edwards <shadowapex@gmail.com>, Benjamin Bean <superman2k5@gmail.com>
import asyncio
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from functools import partial
from queue import Queue
from threading import Event, get_ident
from unittest.mock import AsyncMock, MagicMock, Mock, PropertyMock, patch
from uuid import uuid4

import pygame
import pytest

from tuxemon.base_client import BaseClient, ClientState
from tuxemon.client import LocalPygameClient
from tuxemon.combat.assistant_client import BattleQuestionResult
from tuxemon.combat.assistant_requests import BattleAssistantRequests
from tuxemon.combat.battle_snapshot import SNAPSHOT_META_KEY
from tuxemon.combat.combat_context import CombatType
from tuxemon.combat.machine import CombatMachine, CombatPhase
from tuxemon.combat.session import CombatSession
from tuxemon.config import TuxemonConfig
from tuxemon.constants import paths
from tuxemon.core.active_effect import ActiveEffectManager
from tuxemon.db import BattleGraphicsModel
from tuxemon.event.actions.quit import QuitAction
from tuxemon.event.eventbus import EventBus
from tuxemon.event.eventmanager import EventManager
from tuxemon.menu.alert import AlertManager
from tuxemon.menu.menu import Menu
from tuxemon.monster.monster import Monster
from tuxemon.monster.stats import IndividualValues
from tuxemon.platform.const import events
from tuxemon.platform.input_device import KeyboardSetup
from tuxemon.platform.platform_pygame.events import PygameEventQueueHandler
from tuxemon.prepare import DisplayContext
from tuxemon.scaling import DefaultScaling
from tuxemon.session import Session, local_session
from tuxemon.state.loader import StateLoader
from tuxemon.state.manager import StateManager
from tuxemon.state.repository import StateRepository
from tuxemon.states.battle_assistant import BattleAssistantState
from tuxemon.states.combat_menus import MainCombatMenuState
from tuxemon.states.combat_state import CombatState
from tuxemon.technique.technique import Technique
from tuxemon.ui.combat_notifier import TextAnimationManager


@pytest.fixture(scope="module")
def repository():
    return StateRepository.from_loader(
        StateLoader("tuxemon.states", paths.LIBDIR)
    )


@pytest.fixture
def combat(repository, tmp_path):
    client = MagicMock()
    client.config = TuxemonConfig(tmp_path / "tuxemon.yaml")
    screen = pygame.Surface((512, 288))
    client.context = DisplayContext(
        screen,
        screen.get_rect(),
        screen.get_size(),
        (32, 32),
        2,
        DefaultScaling(2),
    )
    client.event_bus = EventBus()
    client.alert_manager = AlertManager(client.event_bus)
    client.active_effect_manager = ActiveEffectManager()
    client.command_queue = Queue()
    client.queue_command = partial(LocalPygameClient.queue_command, client)
    client._active_combat = partial(BaseClient._active_combat, client)
    client._battle_speed_events = partial(
        BaseClient._battle_speed_events, client
    )
    queue = PygameEventQueueHandler()
    KeyboardSetup().setup(queue, client.config, screen.get_size())
    client.input_manager.event_queue = queue
    client.input_manager.process_events = queue.process_events
    client.input_manager.update = queue.update_handlers
    manager = StateManager(
        "tuxemon.states",
        client,
        repository,
        on_state_change=partial(BaseClient.on_state_change, client),
    )
    client.state_manager = manager
    client.event_manager = EventManager(client.event_bus, manager)
    client.push_state = manager.push_state
    client.remove_state_by_name = manager.remove_state_by_name
    type(client).current_state = PropertyMock(
        side_effect=lambda: manager.current_state
    )
    type(client).active_states = PropertyMock(
        side_effect=lambda: manager.active_states
    )

    session = CombatSession()
    player = Mock(items=[], monsters=[], is_player=True)
    opponent = Mock(is_player=False)
    opponent.combat.forfeit = True
    player.party.is_fainted = opponent.party.is_fainted = False
    session.set_players([player, opponent])
    session.set_combat_type(CombatType.TRAINER)
    session.next_turn()
    client.combat_session = session

    # Initialize the real menu resources without starting battlefield animations.
    combat = CombatState.__new__(CombatState)
    Menu.__init__(combat, client)
    combat.assistant_requests = BattleAssistantRequests(client.queue_command)
    combat.text_anim = TextAnimationManager()
    combat.create_combat_dialog()
    combat.session = Mock()
    combat.combat_session = session
    combat.machine = CombatMachine(session)
    combat.phase = CombatPhase.DECISION
    combat._decision_queue = deque()
    combat.env = Mock()
    combat.env.get_battle_graphics.return_value.menu = (
        BattleGraphicsModel.model_fields["menu"].default
    )
    manager.push_state(combat)
    yield combat
    combat.assistant_requests.close()


def add_monster(combat, owner, name):
    monster = Mock(name=name)
    monster.name = name
    monster.instance_id = uuid4()
    monster.is_fainted = False
    monster.get_owner.return_value = owner
    monster.is_charging = monster.out_of_range = False
    monster.locked_turns_left = 0
    monster.moves.get_usable_moves.return_value = []
    monster.moves.get_fallback_moves.return_value = []
    combat.combat_session.field_monsters.add_monster(owner, monster)
    return monster


def post_key(key, character="", *, pressed=True):
    event_type = pygame.KEYDOWN if pressed else pygame.KEYUP
    pygame.event.post(
        pygame.event.Event(event_type, key=key, unicode=character)
    )


def dispatch_keyboard(combat, key=None, character="", *, pressed=True):
    if key is not None:
        post_key(key, character, pressed=pressed)
    client = combat.client
    return list(
        client.event_manager.process_events(
            client._battle_speed_events(
                client.input_manager.event_queue.process_events()
            )
        )
    )


@pytest.mark.parametrize(
    "combat_type",
    [
        pytest.param(CombatType.MONSTER, id="wild"),
        pytest.param(CombatType.TRAINER, id="trainer"),
        pytest.param(CombatType.HORDE, id="horde"),
    ],
)
def test_single_ally_opens_one_window_and_returns_to_same_menu(
    combat, combat_type
):
    combat.combat_session.set_combat_type(combat_type)
    client = combat.client
    ally = add_monster(combat, combat.combat_session.left_player, "Rockitten")
    combat._decision_queue.append(ally)
    combat.update_phase()
    menu = client.current_state
    assert isinstance(menu, MainCombatMenuState)

    screen = client.context.screen
    hint = menu.assistant_hint_rect
    before = pygame.image.tobytes(screen.subsurface(hint), "RGB")
    menu.draw(screen)
    assert pygame.image.tobytes(screen.subsurface(hint), "RGB") != before
    menu.on_menu_selection = Mock(wraps=menu.on_menu_selection)
    session = combat.combat_session
    turn = session.turn

    assert not dispatch_keyboard(combat, pygame.K_h, "h")
    assistant = client.current_state
    assert isinstance(assistant, BattleAssistantState)
    assert assistant.combat is combat
    assert assistant.monster is ally
    assert combat.is_assistant_open
    assert not combat.can_open_assistant()
    assistant.process_event = Mock(wraps=assistant.process_event)
    assert not dispatch_keyboard(combat, pygame.K_h, pressed=False)
    assert not dispatch_keyboard(combat, pygame.K_h, "h")
    text_event = assistant.process_event.call_args.args[0]
    assert text_event.button == events.UNICODE
    assert text_event.value == "h"
    assert text_event.pressed
    assert not dispatch_keyboard(combat)
    assert client.active_states == [assistant, menu, combat]
    assert session.turn == turn
    assert not session.action_queue.queue

    assistant.draw(screen)
    assert not dispatch_keyboard(combat, pygame.K_ESCAPE)
    assert client.current_state is menu
    assert not combat.is_assistant_open
    assert combat.can_open_assistant()
    assert not dispatch_keyboard(combat)
    assert client.current_state is menu
    menu.on_menu_selection.assert_not_called()
    assert session.turn == turn
    assert not session.action_queue.queue


def test_last_ally_can_open_until_its_action_is_committed(combat, monkeypatch):
    session = combat.combat_session
    session.set_battle_format(True)
    first = add_monster(combat, session.left_player, "Rockitten")
    last = add_monster(combat, session.left_player, "Pairagrin")
    enemy = add_monster(combat, session.right_player, "Cardiling")
    session.enqueue_action(enemy, None, first)
    technique = Mock(spec=Technique)
    monkeypatch.setattr(Technique, "create", Mock(return_value=technique))

    combat._decision_queue.extend((first, last))
    combat.update_phase()
    first_menu = combat.client.current_state
    assert first_menu.monster is first
    first_menu.forfeit()
    combat.update_phase()
    menu = combat.client.current_state
    assert menu.monster is last
    assert not combat._decision_queue
    assert combat.can_open_assistant()
    menu.resume()
    menu.update(menu.ANIMATION_DURATION)
    forfeit = menu.search_items(menu.forfeit)
    assert forfeit is not None
    menu.change_selection(list(menu.menu_items).index(forfeit), animate=False)

    turn = session.turn
    actions = tuple(session.action_queue.queue)
    assert not dispatch_keyboard(combat, pygame.K_h, "H")
    assistant = combat.client.current_state
    assert assistant.monster is last
    expected_label = assistant.font.render(last.name, True, combat.font_color)
    assert pygame.image.tobytes(assistant.name_label, "RGBA") == (
        pygame.image.tobytes(expected_label, "RGBA")
    )
    assert session.turn == turn
    assert tuple(session.action_queue.queue) == actions

    dispatch_keyboard(combat, pygame.K_h, pressed=False)
    assert not dispatch_keyboard(combat, pygame.K_ESCAPE)
    assert combat.client.current_state is menu
    assert session.turn == turn
    assert tuple(session.action_queue.queue) == actions
    assert not combat._decision_queue

    assert menu.get_selected_item() is forfeit
    assert not dispatch_keyboard(combat, pygame.K_RETURN)
    assert session.action_queue.queue[-1].user is last
    assert combat.phase is CombatPhase.DECISION
    assert (
        combat.machine.determine_next_phase(combat.phase)
        is CombatPhase.PRE_ACTION
    )
    assert not combat.can_open_assistant()
    dispatch_keyboard(combat, pygame.K_h, "h")
    assert combat.client.current_state is combat
    assert len(session.action_queue.queue) == len(actions) + 1
    assert not combat.is_assistant_open


@pytest.mark.parametrize(
    "is_pvp, phase",
    [
        pytest.param(True, CombatPhase.DECISION, id="pvp"),
        pytest.param(False, CombatPhase.ACTION, id="executing_actions"),
    ],
)
def test_hint_and_shortcut_are_disabled(combat, is_pvp, phase):
    combat.combat_session.is_pvp = is_pvp
    combat.phase = phase
    ally = add_monster(combat, combat.combat_session.left_player, "Rockitten")
    combat.show_monster_action_menu(ally)
    menu = combat.client.current_state
    screen = combat.client.context.screen
    hint = menu.assistant_hint_rect
    before = pygame.image.tobytes(screen.subsurface(hint), "RGB")

    menu.draw(screen)
    assert pygame.image.tobytes(screen.subsurface(hint), "RGB") == before
    assert not combat.can_open_assistant()
    menu.resume()
    menu.update(menu.ANIMATION_DURATION)
    assert menu.get_selected_item() is not None
    assert not dispatch_keyboard(combat, pygame.K_h, "h")
    assert combat.client.current_state is menu
    assert not combat.is_assistant_open
    assert not combat.combat_session.action_queue.queue


def test_h_is_text_input_when_another_menu_is_on_top(combat):
    ally = add_monster(combat, combat.combat_session.left_player, "Rockitten")
    combat.show_monster_action_menu(ally)
    client = combat.client
    submenu = client.push_state(Menu(client))

    (event,) = dispatch_keyboard(combat, pygame.K_h, "h")

    assert event.button == events.UNICODE
    assert event.value == "h"
    assert client.current_state is submenu
    assert not combat.is_assistant_open


def test_reopen_with_physical_h_after_escape(combat, double_battle):
    client = combat.client
    menu = client.current_state
    for character in ("h", "ㅗ", ""):
        post_key(pygame.K_h, character)
        if character:
            BaseClient.update_states(client, 1 / 64)
        post_key(pygame.K_h, pressed=False)
        BaseClient.update_states(client, 1 / 64)
        assert isinstance(client.current_state, BattleAssistantState)
        if character != "h":
            tap_key(combat, pygame.K_UP)
            post_text("질문")
            BaseClient.update_states(client, 1 / 64)
            assert client.current_state.question == "질문"
        assert not dispatch_keyboard(combat, pygame.K_ESCAPE)
        dispatch_keyboard(combat, pygame.K_ESCAPE, pressed=False)
        BaseClient.update_states(client, 1 / 64)
        assert client.current_state is menu


def test_assistant_pauses_and_resumes_4x_battle(combat):
    client = combat.client
    client.config.update_attribute("gameplay", "battle_speed", 4)
    ally = add_monster(combat, combat.combat_session.left_player, "Rockitten")
    combat.show_monster_action_menu(ally)
    menu = client.current_state
    turn = combat.combat_session.turn

    frame_dt = 1 / 64
    advance = partial(BaseClient.update_states, client, frame_dt)
    scheduled = Mock()
    combat.task(scheduled, interval=12 * frame_dt)
    phase_update = Mock(wraps=combat.update_combat_phase)
    combat.update_combat_phase = phase_update
    message = Mock()
    combat.text_anim.add_text_animation(lambda: None, duration=8 * frame_dt)
    combat.text_anim.add_text_animation(message)
    area = combat.text_area
    client.alert_manager.alert("ABCD", area, dialog_speed="slow")
    effect_handler = Mock()
    effect_handler.is_finished.return_value = False
    client.active_effect_manager.add_status(
        Mock(effect_handler=effect_handler)
    )

    advance()
    scheduled.assert_not_called()
    phase_update.assert_called()
    effect_handler.update.assert_called_once_with(local_session, frame_dt)
    phase_update.reset_mock()
    effect_handler.update.reset_mock()
    rendered = pygame.image.tobytes(area.image, "RGBA")

    post_key(pygame.K_h, "h")
    advance()
    assistant = client.current_state
    assert isinstance(assistant, BattleAssistantState)
    assert assistant.monster is ally
    callback = Mock()
    client.queue_command(lambda: callback(client.current_state))
    post_key(pygame.K_TAB)
    for _ in range(8):
        advance()

    callback.assert_called_once_with(assistant)
    scheduled.assert_not_called()
    phase_update.assert_not_called()
    message.assert_not_called()
    effect_handler.update.assert_not_called()
    assert pygame.image.tobytes(area.image, "RGBA") == rendered
    assert combat.effective_battle_speed == 4
    assert TuxemonConfig(client.config.config_path).battle_speed == 4

    post_key(pygame.K_TAB, pressed=False)
    advance()
    # Escape is dispatched before Tab when both arrive in the same batch.
    post_key(pygame.K_TAB)
    post_key(pygame.K_ESCAPE)
    advance()
    assert client.current_state is menu
    assert menu.monster is ally
    assert combat.effective_battle_speed == 4
    assert TuxemonConfig(client.config.config_path).battle_speed == 4
    assert combat.combat_session.turn == turn
    assert not combat.combat_session.action_queue.queue
    assert pygame.image.tobytes(area.image, "RGBA") != rendered
    effect_handler.update.assert_called_once_with(local_session, frame_dt)
    scheduled.assert_not_called()
    message.assert_not_called()

    advance()
    scheduled.assert_called_once_with()
    message.assert_called_once_with()


def test_quit_works_while_assistant_is_open(combat, monkeypatch):
    client = combat.client
    ally = add_monster(combat, combat.combat_session.left_player, "Rockitten")
    combat.show_monster_action_menu(ally)
    assert not dispatch_keyboard(combat, pygame.K_h, "h")
    assert combat.is_assistant_open
    monkeypatch.setattr(local_session, "_client", client)
    client.state = ClientState.RUNNING
    client.quit = partial(BaseClient.quit, client)
    client.event_engine.execute_action.side_effect = lambda _: (
        QuitAction().start(local_session)
    )

    pygame.event.post(pygame.event.Event(pygame.QUIT))
    BaseClient.update_states(client, 1 / 64)

    client.event_engine.execute_action.assert_called_once_with("quit")
    assert client.state is ClientState.EXITING


class WaitingLogModel:
    def __init__(self, *, finish_after_cancel=False):
        self.entered = Future()
        self.interrupted = Future()
        self.finished = Future()
        self.finish_after_cancel = finish_after_cancel

    async def select_tool(self, question, context, tools):
        return {"name": "get_battle_log", "arguments": {}}

    async def answer(self, question, context, tool_call, result):
        release = asyncio.Event()
        self.entered.set_result((asyncio.get_running_loop(), release))
        try:
            await asyncio.wait_for(release.wait(), timeout=15)
        except asyncio.CancelledError:
            self.interrupted.set_result(None)
            if not self.finish_after_cancel:
                raise
            await asyncio.wait_for(release.wait(), timeout=15)
        finally:
            self.finished.set_result(None)
        return question


def send_test_question(combat, ally, question, model, on_result):
    return combat.assistant_requests.submit_question(
        question,
        snapshot=combat.combat_session.get_battle_snapshot(ally),
        selected_technique_slug=None,
        selected_target_id=str(ally.instance_id),
        model=model,
        on_result=on_result,
    )


def advance_with_queued_reply(client):
    command = client.command_queue.get(timeout=10)
    client.command_queue.put(command)
    client.command_queue.task_done()
    BaseClient.update_states(client, 1 / 64)


@pytest.mark.parametrize(
    "exit_path",
    [
        pytest.param("battle-end", id="battle-end"),
        pytest.param("game-exit", id="game-exit"),
    ],
)
def test_background_questions_reuse_connection_and_close_on_exit(
    exit_path, combat, mcp_server_processes, monkeypatch
):
    client = combat.client
    requests = combat.assistant_requests
    ally = add_monster(combat, combat.combat_session.left_player, "Rockitten")
    combat.show_monster_action_menu(ally)
    menu = client.current_state
    assert menu.open_battle_assistant()
    first_window = client.current_state
    assert requests._thread is None
    assert not mcp_server_processes

    game_thread = get_ident()
    delivered = []

    def on_result(request_id, result):
        assert get_ident() == game_thread
        delivered.append((request_id, result))

    first = WaitingLogModel()
    first_id = send_test_question(combat, ally, "첫 질문", first, on_result)
    loop, release = first.entered.result(timeout=10)
    worker = requests._thread
    (server,) = mcp_server_processes
    assert worker.ident != game_thread and worker.is_alive()

    # The real frame path still reads window input while the model waits.
    post_key(pygame.K_DOWN)
    BaseClient.update_states(client, 1 / 64)
    assert first_window.focus.name == "TARGET"
    assert delivered == [] and not first.finished.done()
    loop.call_soon_threadsafe(release.set)
    advance_with_queued_reply(client)
    ((delivered_id, result),) = delivered
    assert delivered_id == first_id and result.request_id is not None
    assert (result.status, result.answer) == ("empty_log", "첫 질문")

    assert not dispatch_keyboard(combat, pygame.K_ESCAPE)
    assert client.current_state is menu
    assert menu.open_battle_assistant()
    assert isinstance(client.current_state, BattleAssistantState)
    assert client.current_state is not first_window
    second = WaitingLogModel()
    second_id = send_test_question(
        combat, ally, "둘째 질문", second, on_result
    )
    second_loop, release = second.entered.result(timeout=10)
    assert second_loop is loop
    assert mcp_server_processes == [server] and server.returncode is None
    loop.call_soon_threadsafe(release.set)
    advance_with_queued_reply(client)
    delivered_id, result = delivered[-1]
    assert delivered_id == second_id and result.request_id is not None
    assert (result.status, result.answer) == ("empty_log", "둘째 질문")

    pending = WaitingLogModel()
    snapshot = combat.combat_session.get_battle_snapshot(ally)
    send_test_question(
        combat, ally, "종료 때 대기 중인 질문", pending, on_result
    )
    pending.entered.result(timeout=10)
    if exit_path == "battle-end":
        client.pop_state = client.state_manager.pop_state
        combat._captured_mon_is_new = False
        combat.end_combat()
        assert not combat.is_assistant_open
        client.state_manager.pop_state(combat)
    else:
        monkeypatch.setattr("tuxemon.base_client.local_session", Mock())
        client.close_battle_assistant_requests = partial(
            BaseClient.close_battle_assistant_requests, client
        )
        client.perform_cleanup = partial(BaseClient.perform_cleanup, client)
        BaseClient.quit(client)
        LocalPygameClient.main(client)
        assert client.state is ClientState.DONE

    assert pending.interrupted.done()
    assert server.returncode is not None
    assert loop.is_closed() and not worker.is_alive()
    while not client.command_queue.empty():
        client.command_queue.get_nowait()()
        client.command_queue.task_done()
    assert len(delivered) == 2
    assert (
        requests.submit_question(
            "종료 후",
            snapshot=snapshot,
            selected_technique_slug=None,
            selected_target_id=str(ally.instance_id),
            on_result=on_result,
            model=pending,
        )
        is None
    )


def test_old_cancel_and_late_answer_cannot_affect_next_question(
    combat, mcp_server_processes
):
    client = combat.client
    requests = combat.assistant_requests
    ally = add_monster(combat, combat.combat_session.left_player, "Rockitten")
    combat.show_monster_action_menu(ally)
    assert client.current_state.open_battle_assistant()
    callback = Mock()
    first = WaitingLogModel(finish_after_cancel=True)
    second = WaitingLogModel()

    first_id = send_test_question(combat, ally, "첫 질문", first, callback)
    loop, release_first = first.entered.result(timeout=10)
    requests.cancel_question(first_id)
    second_id = send_test_question(combat, ally, "둘째 질문", second, callback)
    _, release_second = second.entered.result(timeout=10)
    first.interrupted.result(timeout=10)
    assert not first.finished.done()
    requests.cancel_question(first_id)
    loop.call_soon_threadsafe(release_first.set)
    first.finished.result(timeout=10)
    advance_with_queued_reply(client)
    callback.assert_not_called()

    loop.call_soon_threadsafe(release_second.set)
    advance_with_queued_reply(client)
    (delivered_id, result), _ = callback.call_args
    assert callback.call_count == 1 and delivered_id == second_id
    assert (result.status, result.answer) == ("empty_log", "둘째 질문")
    assert len(mcp_server_processes) == 1


def test_queued_old_reply_and_busy_reply_keep_their_submission_ids(
    combat, monkeypatch
):
    pytest.importorskip("httpx2")
    monkeypatch.delenv("TUXEMON_LLM_API_KEY", raising=False)
    client = combat.client
    requests = combat.assistant_requests
    ally = add_monster(combat, combat.combat_session.left_player, "Rockitten")
    combat.show_monster_action_menu(ally)
    assert client.current_state.open_battle_assistant()
    callback = Mock()
    first_id = send_test_question(combat, ally, "첫 질문", None, callback)
    queued_first = client.command_queue.get(timeout=10)
    waiting = Future()

    async def select_tool(*args):
        release = asyncio.Event()
        waiting.set_result((asyncio.get_running_loop(), release))
        await asyncio.wait_for(release.wait(), timeout=15)
        return None

    model = Mock(select_tool=AsyncMock(side_effect=select_tool))
    second_id = send_test_question(combat, ally, "둘째 질문", model, callback)
    loop, release = waiting.result(timeout=10)
    busy_id = send_test_question(
        combat, ally, "대기 중 추가 질문", model, callback
    )
    requests.cancel_question(first_id)
    queued_first()
    client.command_queue.task_done()
    callback.assert_not_called()

    advance_with_queued_reply(client)
    (delivered_id, result), _ = callback.call_args
    assert (delivered_id, result.request_id, result.status) == (
        busy_id,
        None,
        "busy",
    )
    loop.call_soon_threadsafe(release.set)
    advance_with_queued_reply(client)
    (delivered_id, result), _ = callback.call_args
    assert delivered_id == second_id and result.status == "unsupported"
    assert callback.call_count == 2


def test_submit_and_cancel_before_worker_loop_starts(combat, monkeypatch):
    client = combat.client
    requests = combat.assistant_requests
    ally = add_monster(combat, combat.combat_session.left_player, "Rockitten")
    combat.show_monster_action_menu(ally)
    assert client.current_state.open_battle_assistant()
    release_start = Event()
    run_worker = requests._run_worker

    def wait_to_start():
        assert release_start.wait(timeout=10)
        run_worker()

    monkeypatch.setattr(requests, "_run_worker", wait_to_start)
    model = Mock(select_tool=AsyncMock(return_value=None))
    callback = Mock()
    try:
        first_id = send_test_question(combat, ally, "첫 질문", model, callback)
        requests.cancel_question(first_id)
        second_id = send_test_question(
            combat, ally, "둘째 질문", model, callback
        )
        assert requests._loop is None
    finally:
        release_start.set()

    advance_with_queued_reply(client)
    (delivered_id, result), _ = callback.call_args
    assert delivered_id == second_id and result.status == "unsupported"
    model.select_tool.assert_awaited_once()
    assert model.select_tool.await_args.args[0] == "둘째 질문"


def test_battle_without_questions_closes_without_starting_worker(combat):
    requests = combat.assistant_requests
    combat.client.state_manager.pop_state(combat)
    requests.close()
    assert requests._thread is None


def test_overlapping_closes_wait_for_same_worker(combat, monkeypatch):
    requests = combat.assistant_requests
    ally = add_monster(combat, combat.combat_session.left_player, "Rockitten")
    stopping = Future()
    second_closing = Event()

    async def stop_server():
        release = asyncio.Event()
        stopping.set_result((asyncio.get_running_loop(), release))
        await asyncio.wait_for(release.wait(), timeout=10)

    stop = AsyncMock(side_effect=stop_server)
    monkeypatch.setattr(requests._client, "stop_mcp_server", stop)
    model = Mock(select_tool=AsyncMock(return_value=None))
    send_test_question(combat, ally, "질문", model, Mock())

    def close_again():
        second_closing.set()
        requests.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(requests.close)
        loop, release = stopping.result(timeout=10)
        second = executor.submit(close_again)
        try:
            assert second_closing.wait(timeout=5)
            assert not first.done() and not second.done()
        finally:
            loop.call_soon_threadsafe(release.set)
        first.result(timeout=10)
        second.result(timeout=10)
    stop.assert_awaited_once()
    assert loop.is_closed() and not requests._thread.is_alive()


def tap_key(combat, key):
    assert not dispatch_keyboard(combat, key)
    assert not dispatch_keyboard(combat, key, pressed=False)


def post_text(text, *, editing=False):
    if editing:
        event = pygame.event.Event(
            pygame.TEXTEDITING, text=text, start=len(text), length=0
        )
    else:
        event = pygame.event.Event(pygame.TEXTINPUT, text=text)
    pygame.event.post(event)


@pytest.fixture
def double_battle(combat):
    session = combat.combat_session
    session.set_battle_format(True)
    ally = add_monster(combat, session.left_player, "Rockitten")
    first = add_monster(combat, session.right_player, "Cardiling")
    second = add_monster(combat, session.right_player, "Cardiling")
    technique = Mock(spec=Technique, slug="flow", range="melee")
    technique.name = "물줄기"
    technique.target = {"enemy_monster": True, "own_monster": False}
    technique.targets_enemy.return_value = True
    technique.behaviors = Mock(bypasses_selection=False)
    technique.has_effect.return_value = False
    technique.get_target_error.side_effect = lambda _, actor, target: (
        "out of range" if target is first else None
    )
    ally.moves.get_usable_moves.return_value = [technique]
    session.enqueue_action(first, None, ally)
    combat.show_monster_action_menu(ally)
    return ally, first, second


@pytest.fixture
def request_stub(combat, monkeypatch):
    requests = combat.assistant_requests
    monkeypatch.setattr(requests, "submit_question", Mock())
    monkeypatch.setattr(requests, "cancel_question", Mock())
    return requests


def open_question(combat, question):
    assert not dispatch_keyboard(combat, pygame.K_h, "h")
    dispatch_keyboard(combat, pygame.K_h, pressed=False)
    assistant = combat.client.current_state
    assert isinstance(assistant, BattleAssistantState)
    tap_key(combat, pygame.K_UP)
    post_text(question)
    assert not dispatch_keyboard(combat)
    return assistant


def deliver_ui_result(combat, submission, submission_id, result):
    client = combat.client
    client.queue_command(
        partial(submission.kwargs["on_result"], submission_id, result)
    )
    BaseClient.update_states(client, 1 / 64)


def rendered_text(assistant):
    with patch.object(assistant, "_render", wraps=assistant._render) as render:
        assistant.draw(assistant.client.context.screen)
    return [call.args[0] for call in render.call_args_list]


def test_question_selection_uses_snapshot_and_matchups(
    combat, double_battle, request_stub
):
    ally, first, second = double_battle
    session = combat.combat_session
    before = (session.turn, tuple(session.action_queue.queue))
    session.get_battle_snapshot = Mock(wraps=session.get_battle_snapshot)
    first_id, second_id = uuid4(), uuid4()
    submit = request_stub.submit_question
    submit.side_effect = [first_id, second_id]
    assert not dispatch_keyboard(combat, pygame.K_h, "h")
    assistant = combat.client.current_state
    session.get_battle_snapshot.assert_called_once_with(ally)
    assert assistant.selected_technique is None
    assert assistant.selected_target["id"] == str(first.instance_id)
    assert (
        assistant.target_label(assistant.selected_target)
        == "상대 1 · Cardiling"
    )

    post_text("무시")
    assert not dispatch_keyboard(combat)
    assert assistant.question == ""

    screen = combat.client.context.screen
    focus_pixel = assistant.rows[1].topleft
    assistant.draw(screen)
    highlighted = screen.get_at(focus_pixel)

    tap_key(combat, pygame.K_DOWN)
    assistant.draw(screen)
    assert screen.get_at(focus_pixel) != highlighted
    assert screen.get_at(assistant.rows[2].topleft) == highlighted
    tap_key(combat, pygame.K_RIGHT)
    assert assistant.selected_target["id"] == str(second.instance_id)
    assert (
        assistant.target_label(assistant.selected_target)
        == "상대 2 · Cardiling"
    )

    tap_key(combat, pygame.K_DOWN)
    post_text("지난 턴에 준 피해는?")
    assert not dispatch_keyboard(combat)
    second.name = "새 이름"
    tap_key(combat, pygame.K_RETURN)
    tap_key(combat, pygame.K_RETURN)
    assert submit.call_count == 1
    assert session.get_battle_snapshot.call_count == 2
    sent = submit.call_args
    assert sent.args == ("지난 턴에 준 피해는?",)
    assert sent.kwargs["selected_technique_slug"] is None
    assert sent.kwargs["selected_target_id"] == str(second.instance_id)
    snapshot = sent.kwargs["snapshot"]
    assert snapshot is not assistant.snapshot
    assert snapshot["actor_id"] == str(ally.instance_id)
    assert snapshot["targets"][-1]["name"] == "새 이름"
    assert assistant.selected_target["name"] == "Cardiling"
    assert "답변을 기다리는 중…" in rendered_text(assistant)

    deliver_ui_result(
        combat,
        sent,
        first_id,
        BattleQuestionResult(uuid4(), "ok", "피해는 4예요."),
    )
    assert "피해는 4예요." in rendered_text(assistant)
    assert "답변을 기다리는 중…" not in rendered_text(assistant)

    tap_key(combat, pygame.K_UP)
    tap_key(combat, pygame.K_LEFT)
    assert assistant.selected_target["id"] == str(first.instance_id)
    tap_key(combat, pygame.K_UP)
    tap_key(combat, pygame.K_RIGHT)
    assert assistant.selected_technique["name"] == "물줄기"
    assert [target["id"] for target in assistant.target_choices] == [
        str(second.instance_id)
    ]
    assert assistant.selected_target["id"] == str(second.instance_id)
    tap_key(combat, pygame.K_UP)
    tap_key(combat, pygame.K_RETURN)
    assert submit.call_count == 2
    assert session.get_battle_snapshot.call_count == 3
    sent = submit.call_args
    assert sent.kwargs["selected_technique_slug"] == "flow"
    assert sent.kwargs["selected_target_id"] == str(second.instance_id)
    assert (session.turn, tuple(session.action_queue.queue)) == before


def test_question_window_queries_live_battle_values_over_stdio(
    combat, battle_assets, mcp_server_processes, mocker, record_property
):
    from mcp import Client

    client = combat.client
    session = Session()
    session.set_client(client)
    client.weather_manager.current_weather = None
    session.time.hemisphere = "northern"
    mocker.patch.object(
        session.time, "get_current_time", return_value=datetime(2026, 7, 15)
    )
    battle = combat.combat_session
    battle.set_players(list(battle.players), session=session)
    battle.set_battle_format(True)
    mocker.patch("tuxemon.monster.monster.randomize_ivs", IndividualValues)
    ally, first, second = (
        Monster.spawn_base("rockitten", 10) for _ in range(3)
    )
    battle.left_player.monsters = [ally]
    battle.right_player.monsters = [first, second]
    ally.set_owner(battle.left_player)
    battle.field_monsters.add_monster(battle.left_player, ally)
    for opponent in (first, second):
        opponent.current_hp = 100
        battle.field_monsters.add_monster(battle.right_player, opponent)
    assert first.name == second.name
    ally.types.set_types(["fire"])
    first.types.set_types(["water"])
    second.types.set_types(["fire"])
    move = Technique.create("bubbles")
    ally.moves.replace_all_moves([move])

    attack_turn = battle.turn
    battle.set_tech_hit(ally, 0)
    battle.enqueue_action(ally, move, second)
    action = battle.action_queue.pop()
    before = second.current_hp
    result, _ = battle.apply_technique(
        session, action.method, action.user, action.target
    )
    after = second.current_hp
    assert result.success and before > after > 0
    assert first.current_hp == 100

    battle.next_turn()
    move.recharge()
    combat._decision_queue.append(ally)
    combat.update_phase()
    assert client.current_state.monster is ally
    snapshot = mocker.spy(battle, "get_battle_snapshot")
    call_tool = mocker.spy(Client, "call_tool")

    def select_tool(question, context, _tools):
        target = {"target_id": context["selected_target_id"]}
        if question == "지난 턴에 준 피해는?":
            turn = context["turn"] - 1
            return {
                "name": "get_battle_log",
                "arguments": {
                    **target,
                    "actor_id": context["actor_id"],
                    "start_turn": turn,
                    "end_turn": turn,
                },
            }
        return {
            "name": "get_type_matchup",
            "arguments": {
                **target,
                "technique_slug": context["selected_technique_slug"],
            },
        }

    model = Mock(
        select_tool=AsyncMock(side_effect=select_tool),
        answer=AsyncMock(return_value="조회 완료"),
    )
    mocker.patch(
        "tuxemon.combat.assistant_gemini.GeminiBattleQuestionModel",
        return_value=model,
    )
    first_id, second_id, actor_id = (
        str(monster.instance_id) for monster in (first, second, ally)
    )

    def ask(question, tool, arguments):
        assert not dispatch_keyboard(combat, pygame.K_h, "h")
        assert not dispatch_keyboard(combat, pygame.K_h, pressed=False)
        assistant = client.current_state
        assert isinstance(assistant, BattleAssistantState)
        tap_key(combat, pygame.K_RIGHT)
        assert assistant.selected_technique["slug"] == "bubbles"
        assert [target["id"] for target in assistant.target_choices] == [
            first_id,
            second_id,
        ]
        tap_key(combat, pygame.K_DOWN)
        tap_key(combat, pygame.K_RIGHT)
        assert assistant.selected_target["id"] == second_id
        tap_key(combat, pygame.K_DOWN)
        post_text(question)
        assert not dispatch_keyboard(combat)
        tap_key(combat, pygame.K_RETURN)
        advance_with_queued_reply(client)
        assert "조회 완료" in rendered_text(assistant)
        snapshot.assert_called_with(ally)
        sent_snapshot = snapshot.spy_return
        assert sent_snapshot is not assistant.snapshot
        assert (sent_snapshot["actor_id"], sent_snapshot["turn"]) == (
            actor_id,
            attack_turn + 1,
        )
        sent_tool = call_tool.await_args
        assert sent_tool.args[1:] == (tool, arguments)
        assert sent_tool.kwargs["meta"][SNAPSHOT_META_KEY] is sent_snapshot
        context = model.select_tool.await_args.args[1]
        assert (
            context["actor_id"],
            context["selected_technique_slug"],
            context["selected_target_id"],
        ) == (actor_id, "bubbles", second_id)
        reply = model.answer.await_args.args[-1]
        tap_key(combat, pygame.K_ESCAPE)
        return reply

    log = ask(
        "지난 턴에 준 피해는?",
        "get_battle_log",
        {
            "actor_id": actor_id,
            "target_id": second_id,
            "start_turn": attack_turn,
            "end_turn": attack_turn,
        },
    )
    (damage,) = (
        event for event in log["events"] if event["event_type"] == "damage"
    )
    assert (
        damage["actor_id"],
        damage["target_id"],
        damage["turn"],
        damage["technique_slug"],
    ) == (actor_id, second_id, attack_turn, "bubbles")
    assert -damage["hp_change"] == before - after
    record_property(
        "hp_before_after_and_mcp_change", (before, after, damage["hp_change"])
    )

    # The first opponent resists water. Only the second is weak to it.
    matchup = ask(
        "이 기술은 얼마나 효과적이야?",
        "get_type_matchup",
        {"technique_slug": "bubbles", "target_id": second_id},
    )
    assert matchup == {
        "reference_target_id": second_id,
        "type_matchup": {
            "multiplier": 2.0,
            "reason": None,
            "uses": ["damage_to_effect_targets"],
        },
        "environment": {"applies": True, "multiplier": 1.1, "reason": None},
    }
    assert snapshot.call_count == 4
    assert call_tool.await_count == 2
    assert len(mcp_server_processes) == 1


@pytest.mark.parametrize(
    ("status", "message"),
    [
        pytest.param(
            "model_key_missing",
            "Gemini를 사용하려면 TUXEMON_LLM_API_KEY 환경변수를 설정해 주세요.",
            id="key",
        ),
        pytest.param(
            "model_service_error",
            "Gemini 서비스 호출에 실패했어요.",
            id="service",
        ),
        pytest.param(
            "mcp_error", "전투 정보를 조회하는 중 오류가 발생했어요.", id="mcp"
        ),
        pytest.param("timeout", "답변 대기 시간이 초과됐어요.", id="timeout"),
    ],
)
def test_error_without_result_request_id_shows_and_allows_retry(
    status, message, combat, double_battle, request_stub
):
    submission_id = uuid4()
    submit = request_stub.submit_question
    submit.side_effect = [submission_id, uuid4()]
    assistant = open_question(combat, "피해는?")
    tap_key(combat, pygame.K_RETURN)
    deliver_ui_result(
        combat,
        submit.call_args,
        submission_id,
        BattleQuestionResult(None, status, message),
    )
    drawn = rendered_text(assistant)
    assert message in " ".join(drawn)
    assert "답변을 기다리는 중…" not in drawn

    post_text(" 기술 상성도 알려 줘.")
    assert not dispatch_keyboard(combat)
    tap_key(combat, pygame.K_RETURN)
    assert submit.call_count == 2
    assert submit.call_args.args == ("피해는? 기술 상성도 알려 줘.",)
    drawn = rendered_text(assistant)
    assert "답변을 기다리는 중…" in drawn
    assert message not in " ".join(drawn)


def test_rejected_submission_leaves_no_waiting_state(
    combat, double_battle, request_stub
):
    submit = request_stub.submit_question
    submit.side_effect = [None, uuid4()]
    assistant = open_question(combat, "피해는?")
    tap_key(combat, pygame.K_RETURN)
    drawn = rendered_text(assistant)
    assert "질문을 보내지 못했어요." in drawn
    assert "답변을 기다리는 중…" not in drawn
    tap_key(combat, pygame.K_RETURN)
    assert submit.call_count == 2


@pytest.mark.parametrize(
    "close_with_escape",
    [pytest.param(True, id="escape"), pytest.param(False, id="remove")],
)
def test_late_answer_cannot_affect_reopened_question_window(
    combat, double_battle, request_stub, close_with_escape
):
    client = combat.client
    menu = client.current_state
    first_id, second_id = uuid4(), uuid4()
    submit = request_stub.submit_question
    submit.side_effect = [first_id, second_id]
    first = open_question(combat, "첫 질문")
    tap_key(combat, pygame.K_RETURN)
    first_call = submit.call_args

    def check_invalidated(submission_id):
        assert first._submission_id is None
        assert submission_id == first_id

    request_stub.cancel_question.side_effect = check_invalidated
    if close_with_escape:
        assert not dispatch_keyboard(combat, pygame.K_ESCAPE)
        dispatch_keyboard(combat, pygame.K_ESCAPE, pressed=False)
    else:
        client.state_manager.remove_state_by_name(first.name)
    assert client.current_state is menu
    request_stub.cancel_question.assert_called_once_with(first_id)

    second = open_question(combat, "둘째 질문")
    tap_key(combat, pygame.K_RETURN)
    second_call = submit.call_args
    first_result = BattleQuestionResult(None, "ok", "이전 답변")
    deliver_ui_result(combat, first_call, first_id, first_result)
    deliver_ui_result(combat, second_call, first_id, first_result)
    drawn = rendered_text(second)
    assert "답변을 기다리는 중…" in drawn
    assert "이전 답변" not in drawn

    deliver_ui_result(
        combat,
        second_call,
        second_id,
        BattleQuestionResult(None, "ok", "현재 답변"),
    )
    deliver_ui_result(combat, first_call, first_id, first_result)
    drawn = rendered_text(second)
    assert "현재 답변" in drawn
    assert "이전 답변" not in drawn
    assert "답변을 기다리는 중…" not in drawn


def test_long_answer_can_be_read_to_the_end(
    combat, double_battle, request_stub
):
    submission_id = uuid4()
    request_stub.submit_question.return_value = submission_id
    assistant = open_question(combat, "상성을 알려 줘.")
    assert assistant._lines_per_page >= 3
    tap_key(combat, pygame.K_RETURN)
    answer = "물" * 300 + "\n마지막 줄"
    deliver_ui_result(
        combat,
        request_stub.submit_question.call_args,
        submission_id,
        BattleQuestionResult(uuid4(), "ok", answer),
    )
    assert "마지막 줄" not in rendered_text(assistant)
    tap_key(combat, pygame.K_DOWN)
    pages = []
    for _ in range(assistant._last_answer_page + 1):
        drawn = rendered_text(assistant)
        pages.extend(line for line in drawn if line and set(line) == {"물"})
        if "마지막 줄" in drawn:
            break
        tap_key(combat, pygame.K_RIGHT)

    assert "".join(pages) == "물" * 300
    assert all(
        assistant.font.size(line)[0] <= assistant.input_rect.width
        for line in pages
    )
    assert "마지막 줄" in drawn
    tap_key(combat, pygame.K_LEFT)
    assert "마지막 줄" not in rendered_text(assistant)


@pytest.mark.parametrize(
    "commit_first",
    [pytest.param(False, id="key-first"), pytest.param(True, id="ime-first")],
)
def test_ime_enter_only_commits_then_next_enter_submits(
    combat, double_battle, commit_first
):
    _, first, _ = double_battle
    client = combat.client
    client.config.update_attribute("gameplay", "battle_speed", 4)
    menu = client.current_state
    assert not dispatch_keyboard(combat, pygame.K_h, "h")
    dispatch_keyboard(combat, pygame.K_h, pressed=False)
    assistant = client.current_state
    assistant.submit_question = Mock()
    tap_key(combat, pygame.K_UP)
    tap_key(combat, pygame.K_TAB)
    assert combat.effective_battle_speed == 4
    assert TuxemonConfig(client.config.config_path).battle_speed == 4

    post_key(pygame.K_h, "h")
    post_text("h")
    post_key(pygame.K_h, pressed=False)
    post_key(pygame.K_h, "ㅗ")
    post_text("ㅗ", editing=True)
    assert not dispatch_keyboard(combat)
    assert assistant.question == "h"
    assert assistant.composition == "ㅗ"
    assistant.draw(combat.client.context.screen)

    if not commit_first:
        post_key(pygame.K_RETURN)
        assert not dispatch_keyboard(combat)
        assistant.submit_question.assert_not_called()
    post_text("", editing=True)
    post_text("ㅗ")
    post_key(pygame.K_RETURN)
    assert not dispatch_keyboard(combat)
    assert assistant.question == "hㅗ"
    assert assistant.composition == ""
    assistant.submit_question.assert_not_called()

    post_key(pygame.K_RETURN, pressed=False)
    post_key(pygame.K_RETURN)
    assert not dispatch_keyboard(combat)
    assert not dispatch_keyboard(combat)
    assistant.submit_question.assert_called_once_with(
        "hㅗ", None, str(first.instance_id)
    )

    post_key(pygame.K_h, "h")
    post_text("h")
    post_key(pygame.K_ESCAPE)
    assert not dispatch_keyboard(combat)
    assert combat.client.current_state is menu
    assert not combat.is_assistant_open
    dispatch_keyboard(combat, pygame.K_ESCAPE, pressed=False)
    dispatch_keyboard(combat, pygame.K_h, pressed=False)
    assert not dispatch_keyboard(combat, pygame.K_h, "h")
    assert combat.is_assistant_open


def test_question_requires_text_and_limits_input(combat, double_battle):
    _, first, _ = double_battle
    assert not dispatch_keyboard(combat, pygame.K_h, "h")
    assistant = combat.client.current_state
    assistant.submit_question = Mock()
    tap_key(combat, pygame.K_UP)
    tap_key(combat, pygame.K_RETURN)
    post_text("   ")
    assert not dispatch_keyboard(combat)
    tap_key(combat, pygame.K_RETURN)
    assistant.submit_question.assert_not_called()

    for _ in range(3):
        tap_key(combat, pygame.K_BACKSPACE)
    post_text("가" * 499)
    post_text("나다")
    assert not dispatch_keyboard(combat)
    tap_key(combat, pygame.K_RETURN)
    assistant.submit_question.assert_called_once_with(
        "가" * 499 + "나", None, str(first.instance_id)
    )


@pytest.mark.parametrize(
    "order",
    [
        pytest.param("result-before-enter", id="result-before-enter"),
        pytest.param("result-after-release", id="result-after-release"),
        pytest.param("ime-only-release", id="ime-only-release"),
    ],
)
def test_ime_confirmation_across_frames(combat, double_battle, order):
    _, first, _ = double_battle
    assert not dispatch_keyboard(combat, pygame.K_h, "h")
    assistant = combat.client.current_state
    assistant.submit_question = Mock()
    tap_key(combat, pygame.K_UP)
    post_text("한", editing=True)
    assert not dispatch_keyboard(combat)

    if order == "result-after-release":
        tap_key(combat, pygame.K_RETURN)

    post_text("", editing=True)
    assert not dispatch_keyboard(combat)
    post_text("한")
    assert not dispatch_keyboard(combat)
    assert assistant.question == "한"

    if order == "result-before-enter":
        tap_key(combat, pygame.K_TAB)
        assert not dispatch_keyboard(combat, pygame.K_RETURN)
        assert not dispatch_keyboard(combat, pygame.K_RETURN)
        assert not dispatch_keyboard(combat, pygame.K_RETURN, pressed=False)
    elif order == "ime-only-release":
        pygame.event.post(
            pygame.event.Event(pygame.SYSWMEVENT, msg=0x0291, wparam=0x0D)
        )
        assert not dispatch_keyboard(combat)

    assistant.submit_question.assert_not_called()
    tap_key(combat, pygame.K_RETURN)
    assistant.submit_question.assert_called_once_with(
        "한", None, str(first.instance_id)
    )


@pytest.mark.parametrize(
    "suffix",
    [pytest.param("?", id="punctuation"), pytest.param(" ", id="space")],
)
@pytest.mark.parametrize(
    "commit_in_next_frame",
    [
        pytest.param(False, id="same-frame"),
        pytest.param(True, id="next-frame"),
    ],
)
def test_ime_submit_after_punctuation_or_space(
    combat, double_battle, suffix, commit_in_next_frame
):
    _, first, _ = double_battle
    assert not dispatch_keyboard(combat, pygame.K_h, "h")
    assistant = combat.client.current_state
    assistant.submit_question = Mock()
    tap_key(combat, pygame.K_UP)
    post_text("얼마")
    post_text("야", editing=True)
    assert not dispatch_keyboard(combat)

    post_text("", editing=True)
    if commit_in_next_frame:
        assert not dispatch_keyboard(combat)
    post_text("야")
    post_text(suffix)
    assert not dispatch_keyboard(combat)
    assert assistant.question == "얼마야" + suffix
    assistant.submit_question.assert_not_called()

    tap_key(combat, pygame.K_RETURN)
    assistant.submit_question.assert_called_once_with(
        ("얼마야" + suffix).strip(), None, str(first.instance_id)
    )


def test_backspace_cancels_composition_without_consuming_next_enter(
    combat, double_battle
):
    _, first, _ = double_battle
    assert not dispatch_keyboard(combat, pygame.K_h, "h")
    assistant = combat.client.current_state
    assistant.submit_question = Mock()
    tap_key(combat, pygame.K_UP)
    post_text("피해")
    post_text("한", editing=True)
    assert not dispatch_keyboard(combat)

    assert not dispatch_keyboard(combat, pygame.K_BACKSPACE)
    post_text("", editing=True)
    assert not dispatch_keyboard(combat)
    assert not dispatch_keyboard(combat, pygame.K_BACKSPACE, pressed=False)

    tap_key(combat, pygame.K_RETURN)
    assistant.submit_question.assert_called_once_with(
        "피해", None, str(first.instance_id)
    )
