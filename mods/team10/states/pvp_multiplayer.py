# SPDX-License-Identifier: GPL-3.0
# team10: MultiplayerMenu with a working "join by IP".
"""
The core MultiplayerMenu.join_by_ip() opens InputMenu without a callback,
so the typed address is dropped and a second player cannot connect.

A mod state with the same class name replaces the core one (mod states are
registered after core states), so this fixes it without editing the
original file.
"""
from __future__ import annotations

import ipaddress
import logging
from typing import TYPE_CHECKING, Any, ClassVar

from mods.team10.pvp.game_ui import text
from tuxemon.locale.locale import T
from tuxemon.states import multiplayer as core
from tuxemon.tools import open_dialog

if TYPE_CHECKING:
    from tuxemon.base_client import BaseClient

logger = logging.getLogger(__name__)

DEFAULT_PORT = 40081


def parse_address(raw: str, default_port: int = DEFAULT_PORT) -> tuple[str, int] | None:
    """'192.168.0.5' or '192.168.0.5-40081' (the input menu has no ':')."""
    raw = raw.strip()
    host, _, port_text = raw.partition("-")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return None
    if not port_text:
        return host, default_port
    if not port_text.isdigit() or not (0 < int(port_text) < 65536):
        return None
    return host, int(port_text)


class MultiplayerMenu(core.MultiplayerMenu):
    name: ClassVar[str] = "MultiplayerMenu"

    def __init__(self, client: BaseClient, **kwargs: Any) -> None:
        super().__init__(client=client, **kwargs)

    def join_by_ip(self) -> None:
        self.client.push_state(
            "InputMenu",
            prompt=T.translate("multiplayer_join_prompt"),
            callback=self._join_address,
        )

    def _join_address(self, raw: str) -> None:
        net = self.network.client
        server = self.network.server
        default_port = server.server_port if server else DEFAULT_PORT
        address = parse_address(raw, default_port)
        if address is None or net is None:
            open_dialog(self.client, [text("pvp_bad_address")])
            return
        host, port = address
        logger.info(f"Joining multiplayer game at {host}:{port}")
        net.connect_to_host(host, port)
        self.client.remove_state_by_name("MultiplayerMenu")
        open_dialog(self.client, [text("pvp_joining", address=f"{host}:{port}")])
