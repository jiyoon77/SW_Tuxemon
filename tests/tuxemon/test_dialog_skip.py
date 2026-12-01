# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2014-2026 William Edwards <shadowapex@gmail.com>, Benjamin Bean <superman2k5@gmail.com>
"""team10: Esc in a dialog skips the rest of the conversation."""

from unittest.mock import MagicMock, patch

import pytest

from tuxemon.db import BoundingBox, EventObject, ParameterizableRule
from tuxemon.event.actions.translated_dialog import TranslatedDialogAction
from tuxemon.event.eventaction import ActionManager
from tuxemon.event.eventbehavior import BehaviorManager
from tuxemon.event.eventengine import EventEngine
from tuxemon.event.running import ConditionEvaluator, RunningEvent
from tuxemon.menu.controller import MenuState
from tuxemon.platform.const import buttons
from tuxemon.platform.events import PlayerInput
from tuxemon.session import local_session
from tuxemon.states.dialog_state import DialogState


def make_engine() -> EventEngine:
    return EventEngine(
        local_session,
        MagicMock(spec=ActionManager),
        MagicMock(spec=ConditionEvaluator),
        MagicMock(spec=BehaviorManager),
    )


def running_event(event_id: int, kinds: list[str], index: int) -> RunningEvent:
    event = EventObject(
        id=event_id,
        name="",
        priority=0,
        box=BoundingBox(x=0, y=0, width=1, height=1),
        acts=[],
    )
    acts = [ParameterizableRule(type=kind, parameters=[]) for kind in kinds]
    running = RunningEvent(event, acts)
    running.action_index = index
    return running


# ---------------------------------------------------------------- engine


def test_skip_applies_only_to_the_event_running_now():
    engine = make_engine()
    engine.skip_dialogs(5)
    assert not engine.dialog_skipped()  # no event is stepping
    engine.current_event_id = 5
    assert engine.dialog_skipped()
    engine.current_event_id = 6
    assert not engine.dialog_skipped()


def test_skip_ends_with_the_event():
    engine = make_engine()
    running = MagicMock()
    running.is_running.return_value = True
    running.step.return_value = False
    engine.running_events[5] = running
    engine.skip_dialogs(5)
    engine.update_running_events(0.1)
    assert 5 not in engine.running_events
    engine.current_event_id = 5
    assert not engine.dialog_skipped()


def test_skip_is_cleared_on_map_change():
    engine = make_engine()
    engine.skip_dialogs(5)
    engine.reset()
    engine.current_event_id = 5
    assert not engine.dialog_skipped()


def test_next_action_type_looks_after_the_current_action():
    engine = make_engine()
    engine.running_events[3] = running_event(
        3, ["translated_dialog", "translated_dialog_choice"], 0
    )
    assert engine.next_action_type() is None  # no event is stepping
    engine.current_event_id = 3
    assert engine.next_action_type() == "translated_dialog_choice"
    engine.running_events[3].action_index = 1
    assert engine.next_action_type() is None


# ---------------------------------------------------------------- action


def dialog_session(skipped: bool, next_type: str | None):
    session = MagicMock()
    engine = session.client.event_engine
    engine.dialog_skipped.return_value = skipped
    engine.next_action_type.return_value = next_type
    return session, engine


def test_skipped_dialog_does_not_open():
    session, engine = dialog_session(True, "set_variable")
    action = TranslatedDialogAction(raw_parameters="hello")
    with patch(
        "tuxemon.event.actions.translated_dialog.open_dialog"
    ) as open_dialog:
        action.start(session)
    open_dialog.assert_not_called()
    assert action.done
    engine.stop_skipping_dialogs.assert_not_called()


@pytest.mark.parametrize(
    "choice",
    [
        pytest.param("translated_dialog_choice", id="dialog_choice"),
        pytest.param("choice_item", id="choice_item"),
        pytest.param("choice_monster", id="choice_monster"),
        pytest.param("choice_npc", id="choice_npc"),
    ],
)
def test_question_before_a_choice_is_shown_and_ends_the_skip(choice):
    session, engine = dialog_session(True, choice)
    action = TranslatedDialogAction(raw_parameters="hello")
    with (
        patch("tuxemon.event.actions.translated_dialog.open_dialog") as opened,
        patch("tuxemon.event.actions.translated_dialog.TextFormatter"),
        patch("tuxemon.event.actions.translated_dialog.style_cache"),
        patch("tuxemon.event.actions.translated_dialog.string_to_colorlike"),
    ):
        action.start(session)
    opened.assert_called_once()
    engine.stop_skipping_dialogs.assert_called_once()
    assert not action.done


# ---------------------------------------------------------------- dialog


def make_dialog(event_id: int | None = 7) -> DialogState:
    dialog = DialogState.__new__(DialogState)
    dialog.client = MagicMock()
    dialog.client.current_state = dialog
    dialog.state_controller = MagicMock()
    dialog.state_controller.state = MenuState.NORMAL
    dialog.state_controller.is_interactive.return_value = True
    dialog.auto_close = True
    dialog.text_queue = ["page 2", "page 3"]
    dialog.advance_buttons = [buttons.A]
    # DialogState.dialog is the client's alert manager
    dialog.client.alert_manager.is_dialog_complete.return_value = False
    dialog.dialog_box = MagicMock()
    dialog._event_id = event_id
    dialog.close_dialog = MagicMock()
    return dialog


def press(dialog: DialogState, button: int):
    return dialog.process_event(PlayerInput(button, 1, hold_time=1))


@pytest.mark.parametrize(
    "button",
    [pytest.param(buttons.BACK, id="esc"), pytest.param(buttons.B, id="b")],
)
def test_esc_closes_the_dialog_and_skips_its_event(button):
    dialog = make_dialog()
    assert press(dialog, button) is None
    dialog.client.event_engine.skip_dialogs.assert_called_once_with(7)
    dialog.dialog.dump_remaining_text.assert_called_once()
    assert dialog.text_queue == []
    dialog.close_dialog.assert_called_once()


def test_esc_outside_an_event_only_closes_the_dialog():
    dialog = make_dialog(event_id=None)
    press(dialog, buttons.BACK)
    dialog.client.event_engine.skip_dialogs.assert_not_called()
    dialog.close_dialog.assert_called_once()


def test_esc_is_ignored_when_the_dialog_is_not_on_top():
    dialog = make_dialog()
    dialog.client.current_state = MagicMock()
    press(dialog, buttons.BACK)
    dialog.close_dialog.assert_not_called()


def test_dialog_that_does_not_close_itself_is_not_skipped():
    dialog = make_dialog()
    dialog.auto_close = False
    press(dialog, buttons.BACK)
    dialog.close_dialog.assert_not_called()


def test_esc_while_opening_is_ignored():
    dialog = make_dialog()
    dialog.state_controller.state = MenuState.OPENING
    press(dialog, buttons.BACK)
    dialog.close_dialog.assert_not_called()


def test_a_still_advances_instead_of_skipping():
    dialog = make_dialog()
    press(dialog, buttons.A)
    dialog.dialog.dump_remaining_text.assert_called_once()
    dialog.close_dialog.assert_not_called()
    dialog.client.event_engine.skip_dialogs.assert_not_called()
