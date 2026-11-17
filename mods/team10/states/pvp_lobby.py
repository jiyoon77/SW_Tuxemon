# SPDX-License-Identifier: GPL-3.0
# team10: list of connected players; picking one sends PVP_REQUEST.
from __future__ import annotations

from collections.abc import Generator
from functools import partial
from typing import TYPE_CHECKING, Any, ClassVar

from mods.team10.pvp.game_ui import get_controller, text
from tuxemon.menu.interface import MenuItem
from tuxemon.menu.menu import PopUpMenu

if TYPE_CHECKING:
    from tuxemon.base_client import BaseClient


class PvpLobbyState(PopUpMenu[Any]):
    name: ClassVar[str] = "PvpLobbyState"
    shrink_to_items = True

    def __init__(self, client: BaseClient, **kwargs: Any) -> None:
        super().__init__(client=client, **kwargs)
        # players can join or leave while the list is open
        self.task(self.reload_items, interval=1, times=-1)

    def initialize_items(self) -> Generator[MenuItem[Any], None, None]:
        controller = get_controller(self.client)
        players = controller.players() if controller else []
        if not players:
            # Everyone left while the list was open. Keep one enabled item:
            # a menu with only disabled items has no sprites and crashes
            # Menu.resume() (calc_bounding_rect on an empty group).
            yield MenuItem(self.shadow_text(text("pvp_no_players")), None, None, self._close)
            return
        for cuuid, name in players:
            yield MenuItem(self.shadow_text(name), None, None, partial(self._pick, cuuid))

    def _close(self) -> None:
        self.client.pop_state(self)

    def _pick(self, cuuid: str) -> None:
        controller = get_controller(self.client)
        self.client.pop_state(self)
        if controller:
            controller.request_battle(cuuid)
