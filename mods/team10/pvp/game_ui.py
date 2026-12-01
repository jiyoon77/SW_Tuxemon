# SPDX-License-Identifier: GPL-3.0
# team10: connects PvpController to the real game screens.
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from tuxemon.locale.locale import T
from tuxemon.tools import open_dialog

if TYPE_CHECKING:
    from mods.team10.pvp.handlers import PvpController
    from tuxemon.base_client import BaseClient

logger = logging.getLogger(__name__)

CONTROLLER_ATTR = "team10_pvp"


def get_controller(client: Any) -> PvpController | None:
    return getattr(client, CONTROLLER_ATTR, None)


def text(key: str, **params: Any) -> str:
    return T.format(key, params) if params else T.translate(key)


class GameUI:
    def __init__(self, client: BaseClient) -> None:
        self.client = client

    def show_message(self, key: str, **params: Any) -> None:
        open_dialog(self.client, [text(key, **params)])

    def ask_request(self, name: str, on_accept: Callable[[], None], on_decline: Callable[[], None]) -> None:
        dialog = open_dialog(self.client, [text("pvp_request_received", name=name)])
        self.client.push_state(
            "PvpRequestState",
            on_accept=on_accept,
            on_decline=on_decline,
            dialog=dialog,
        )

    def start_battle(self, controller: PvpController, start: dict[str, Any]) -> None:
        from mods.team10.pvp.battle import start_pvp_battle

        start_pvp_battle(self.client, controller, start)


def my_name() -> str:
    from tuxemon.session import local_session

    player = local_session.player
    return str(player.name) if player else ""


def my_party() -> list[dict[str, Any]]:
    """Current party, encoded like a save file (JSON-safe)."""
    from tuxemon.monster.monster import encode_monsters
    from tuxemon.session import local_session

    player = local_session.player
    if not player:
        return []
    alive = [m for m in player.monsters if not m.is_fainted]
    return list(encode_monsters(alive))
