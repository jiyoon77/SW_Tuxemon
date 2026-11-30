# SPDX-License-Identifier: GPL-3.0
# team10: startup rule that plugs PvP into the game.
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, ClassVar

from tuxemon.startup_rules import StartupRule

if TYPE_CHECKING:
    from tuxemon.client import LocalPygameClient
    from tuxemon.config import TuxemonConfig

logger = logging.getLogger(__name__)

PVP_MENU_KEY = "pvp_menu"
SAVE_MENU_KEY = "menu_save"
PLAYER_JOINED_KEY = "pvp_player_joined"
BATTLE_STATES = frozenset({"CombatState", "PvpCombatState"})
_WRAPPED_FLAG = "_team10_pvp_wrapped"


def install_network_handlers() -> None:
    """
    Put PvP in front of the existing CLIENT_INTERACTION handler (other
    interactions still go to the original) and tell PvP about disconnects.
    """
    from mods.team10.pvp.game_ui import get_controller
    from tuxemon.network.event_dispatcher import EventDispatcher
    from tuxemon.network.networking import EventType

    handlers = EventDispatcher.handlers
    original_interaction = handlers.get(EventType.CLIENT_INTERACTION)
    if getattr(original_interaction, _WRAPPED_FLAG, False):
        return
    original_disconnect = handlers.get(EventType.CLIENT_DISCONNECTED)
    original_push_self = handlers.get(EventType.PUSH_SELF)

    def interaction(dispatcher: Any, event_data: Any) -> None:
        controller = get_controller(dispatcher.game)
        if controller and controller.handle(event_data.cuuid, event_data.interaction, event_data.response):
            return
        if original_interaction:
            original_interaction(dispatcher, event_data)

    def disconnected(dispatcher: Any, event_data: Any) -> None:
        if original_disconnect:
            original_disconnect(dispatcher, event_data)
        controller = get_controller(dispatcher.game)
        if controller and event_data.cuuid:
            controller.on_disconnect(event_data.cuuid)

    def push_self(dispatcher: Any, event_data: Any) -> None:
        """A player joined: tell this player how to start a PvP battle."""
        is_new = event_data.cuuid not in dispatcher.client.registry
        if original_push_self:
            original_push_self(dispatcher, event_data)
        controller = get_controller(dispatcher.game)
        if is_new and controller and event_data.cuuid in dispatcher.client.registry:
            controller.ui.show_message(PLAYER_JOINED_KEY, name=controller.name_of(event_data.cuuid))

    setattr(interaction, _WRAPPED_FLAG, True)
    handlers[EventType.CLIENT_INTERACTION] = interaction
    handlers[EventType.CLIENT_DISCONNECTED] = disconnected
    handlers[EventType.PUSH_SELF] = push_self


def add_pvp_menu_item(menu_manager: Any, callback: Any, pvp_busy: Callable[[], bool] = lambda: False) -> None:
    """
    Show the PvP button in the ESC menu, just above EXIT, and disable SAVE
    while a PvP request or battle is in progress. Safe to call repeatedly.
    """
    if menu_manager.__dict__.get(_WRAPPED_FLAG):
        return
    from tuxemon.locale.locale import T
    from tuxemon.world.manager import MenuItem

    original_build = menu_manager.build_current_menu_items

    def build_current_menu_items(player: Any) -> list[Any]:
        items = list(original_build(player))
        if pvp_busy():
            items = [
                MenuItem(i.key, i.label, i.callback, enabled=False) if i.key == SAVE_MENU_KEY else i
                for i in items
            ]
        if any(item.key == PVP_MENU_KEY for item in items):
            return items
        pvp_item = MenuItem(PVP_MENU_KEY, T.translate(PVP_MENU_KEY).upper(), callback)
        exit_at = next((i for i, item in enumerate(items) if item.key == "exit"), len(items))
        items.insert(exit_at, pvp_item)
        return items

    menu_manager.build_current_menu_items = build_current_menu_items
    menu_manager.__dict__[_WRAPPED_FLAG] = True


class PvpStartupRule(StartupRule):
    name: ClassVar[str] = "PvpStartupRule"

    def __init__(
        self,
        client: LocalPygameClient,
        config: TuxemonConfig,
        load_slot: int | None = None,
    ):
        self.client = client
        self.config = config
        self.load_slot = load_slot

    def should_apply(self) -> bool:
        return True

    def apply(self) -> None:
        from mods.team10.pvp.game_ui import CONTROLLER_ATTR, GameUI, my_name, my_party
        from mods.team10.pvp.handlers import PvpController

        controller = PvpController(
            net=self.client.network_manager.client,
            ui=GameUI(self.client),
            my_name=my_name,
            my_party=my_party,
            in_battle=self._in_battle,
        )
        setattr(self.client, CONTROLLER_ATTR, controller)
        install_network_handlers()
        self.client.state_manager.register_global_event("on_state_change", self._add_menu_item)
        logger.info("team10 PvP installed")

    def _add_menu_item(self, *args: Any, **kwargs: Any) -> None:
        """
        Each WorldState has its own menu manager; add the PvP button to it.

        This wraps the manager's build_current_menu_items() instead of using
        WorldMenuManager.add_item(), to put the button just above EXIT and
        to disable SAVE while a PvP request or battle is in progress.
        """
        try:
            world = self.client.get_state_by_name("WorldState")
        except ValueError:
            return
        add_pvp_menu_item(world.menu_manager, self._open_lobby, self._pvp_busy)

    def _in_battle(self) -> bool:
        """A battle screen (wild, trainer or PvP) is open."""
        return bool(BATTLE_STATES & set(self.client.active_state_names))

    def _pvp_busy(self) -> bool:
        from mods.team10.pvp.game_ui import get_controller

        controller = get_controller(self.client)
        return bool(controller and controller.busy)

    def _open_lobby(self) -> None:
        from mods.team10.pvp.game_ui import GameUI, get_controller

        controller = get_controller(self.client)
        if controller is None or controller.net is None or not self.client.network_manager.is_connected():
            GameUI(self.client).show_message("pvp_not_connected")
            return
        if not controller.players():
            GameUI(self.client).show_message("pvp_no_players")
            return
        self.client.push_state("PvpLobbyState")
