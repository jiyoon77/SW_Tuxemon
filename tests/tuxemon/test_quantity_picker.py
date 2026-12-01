# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2014-2026 William Edwards <shadowapex@gmail.com>, Benjamin Bean <superman2k5@gmail.com>
"""team10: the quantity picker closes itself and keeps input from the shop menu under it."""

from unittest.mock import MagicMock

import pytest

from tuxemon.platform.const import buttons, intentions
from tuxemon.platform.events import PlayerInput
from tuxemon.states.quantity import QuantityPickerState


def make_picker() -> QuantityPickerState:
    picker = QuantityPickerState.__new__(QuantityPickerState)
    picker.client = MagicMock()
    shop_menu = MagicMock()
    picker.client.active_states = [picker, shop_menu]
    picker.callback = MagicMock()
    picker.current_value = 2
    return picker


def press(picker: QuantityPickerState, button: int):
    return picker.process_event(PlayerInput(button, 1, hold_time=1))


@pytest.mark.parametrize(
    "button",
    [
        pytest.param(buttons.B, id="b"),
        pytest.param(buttons.BACK, id="esc"),
        pytest.param(intentions.MENU_CANCEL, id="menu_cancel"),
    ],
)
def test_cancel_buttons_close_only_the_picker(button):
    picker = make_picker()
    assert press(picker, button) is None
    picker.client.pop_state.assert_called_once_with(picker)
    picker.callback.assert_not_called()


def test_confirm_buys_then_closes_the_picker_itself():
    picker = make_picker()
    # The callback may push another state; the picker must still close itself.
    picker.callback.side_effect = lambda value: (
        picker.client.active_states.insert(0, MagicMock())
    )
    assert press(picker, buttons.A) is None
    picker.callback.assert_called_once_with(2)
    picker.client.pop_state.assert_called_once_with(picker)


@pytest.mark.parametrize(
    "button",
    [
        pytest.param(buttons.UP, id="up"),
        pytest.param(buttons.DOWN, id="down"),
        pytest.param(buttons.START, id="start"),
        pytest.param(buttons.BATTLE_SPEED, id="tab"),
    ],
)
def test_other_input_never_reaches_the_menu_below(button):
    picker = make_picker()
    assert press(picker, button) is None
    picker.client.pop_state.assert_not_called()


def test_release_events_are_kept_too():
    picker = make_picker()
    assert picker.process_event(PlayerInput(buttons.BACK, 0)) is None
    picker.client.pop_state.assert_not_called()


def test_close_twice_pops_once():
    picker = make_picker()
    press(picker, buttons.BACK)
    picker.client.active_states.remove(picker)
    press(picker, buttons.BACK)
    picker.client.pop_state.assert_called_once_with(picker)
