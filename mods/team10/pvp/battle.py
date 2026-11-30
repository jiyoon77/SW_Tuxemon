# SPDX-License-Identifier: GPL-3.0
# team10: build the CombatContext for a PvP battle and open PvpCombatState.
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mods.team10.pvp.handlers import PvpController

logger = logging.getLogger(__name__)

# Battle background used when the current map has not set one.
DEFAULT_ENVIRONMENT = "interior"


def abort(client: Any, controller: PvpController, reason_key: str) -> None:
    from mods.team10.pvp.game_ui import GameUI

    session = controller.session
    if session is not None:
        controller.send_end(session.make_end("forfeit", session.opponent_name))
    controller.finish()
    GameUI(client).show_message(reason_key)


def start_pvp_battle(client: Any, controller: PvpController, start: dict[str, Any]) -> None:
    """
    Both clients call this with the same PVP_START payload.

    The battle uses copies decoded from PVP_START for BOTH sides (the local
    side too), so both clients start from identical monsters. The real party
    is not touched: no HP loss, experience or money from a PvP battle.
    """
    from tuxemon.combat.combat_context import BattleMode, CombatContext, CombatType
    from tuxemon.monster.monster import decode_monsters
    from tuxemon.session import local_session

    session = controller.session
    if session is None:
        logger.error("start_pvp_battle called without a PvP session")
        return

    local = local_session.player
    remote = controller.net.registry.get(session.opponent_cuuid, {}).get("sprite") if controller.net else None
    if local is None or remote is None:
        logger.error("PvP start failed: player or opponent NPC missing")
        abort(client, controller, "pvp_start_failed")
        return
    # Maps set the battle background with set_environment; many indoor maps
    # (the starting bedroom too) never do. The environment is only graphics
    # and music, so use a default one for this battle and drop it afterwards.
    environment = client.environment_manager
    temporary_environment = False
    if environment.get_active_environment() is None:
        temporary_environment = environment.load_environment(DEFAULT_ENVIRONMENT)
        if not temporary_environment:
            logger.error("PvP start failed: no combat environment on this map")
            abort(client, controller, "pvp_start_failed")
            return

    host_npc, guest_npc = (local, remote) if session.is_host else (remote, local)
    parties = {
        "host": list(decode_monsters(start["host_party"])),
        "guest": list(decode_monsters(start["guest_party"])),
    }
    # local player first: CombatState draws teams[0] on the near side
    teams = [local, remote]
    context = CombatContext(
        session=local_session,
        teams=teams,
        combat_type=CombatType.TRAINER,
        battle_mode=BattleMode.SINGLE,
        is_pvp=True,
    )
    logger.info(f"PvP battle {session.battle_id} starting as {session.role} (seed={session.seed})")
    client.push_state(
        "PvpCombatState",
        context=context,
        controller=controller,
        host_npc=host_npc,
        guest_npc=guest_npc,
        parties=parties,
        temporary_environment=temporary_environment,
    )
