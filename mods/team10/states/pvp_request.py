# SPDX-License-Identifier: GPL-3.0
# team10: accept / decline popup for an incoming PvP request.
from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar

from tuxemon.locale.locale import T
from tuxemon.states.choice_state import ChoiceState
from tuxemon.ui.menu_options import ChoiceOption, MenuOptions

if TYPE_CHECKING:
    from tuxemon.base_client import BaseClient
    from tuxemon.state.state import State


class PvpRequestState(ChoiceState):
    """Shown on top of the "{name} wants to battle you!" dialog."""

    name: ClassVar[str] = "PvpRequestState"

    def __init__(
        self,
        client: BaseClient,
        on_accept: Callable[[], None],
        on_decline: Callable[[], None],
        dialog: State | None = None,
        **kwargs: Any,
    ) -> None:
        self._dialog = dialog
        menu = MenuOptions(
            [
                ChoiceOption("pvp_accept", T.translate("pvp_accept").upper(), lambda: self._choose(on_accept)),
                ChoiceOption("pvp_decline", T.translate("pvp_decline").upper(), lambda: self._choose(on_decline)),
            ]
        )
        super().__init__(client=client, menu=menu, escape_key_exits=False, **kwargs)

    def _choose(self, callback: Callable[[], None]) -> None:
        self.client.pop_state(self)
        if self._dialog is not None and self._dialog in self.client.active_states:
            self.client.pop_state(self._dialog)
        callback()
