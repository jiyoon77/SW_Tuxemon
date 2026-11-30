# SPDX-License-Identifier: GPL-3.0
# team10: no weather/season damage bonus during a PvP battle.
"""
The weather and season bonus (combat/environment_bonus.py) is computed from
each player's own game: the date and hemisphere setting give the season,
and every client rolls its own weather. In a PvP battle the two screens
would deal different damage for the same move, so for the battle the bonus
is 1.0 everywhere it is used, the same way BattleRandom swaps `random`.
"""
from __future__ import annotations

import logging
import sys
from typing import Any

from tuxemon.combat import environment_bonus

logger = logging.getLogger(__name__)

ATTRIBUTE = "get_environment_multiplier"


def no_bonus(*args: Any, **kwargs: Any) -> float:
    return 1.0


class NeutralEnvironment:
    def __init__(self) -> None:
        self._patched: list[Any] = []
        self.installed = False

    def install(self) -> NeutralEnvironment:
        if self.installed:
            return self
        from mods.team10.pvp.battle_rng import _import_effect_modules

        _import_effect_modules()  # effects that use it may not be loaded yet
        original = environment_bonus.get_environment_multiplier
        for name, module in list(sys.modules.items()):
            if module is None or not name.startswith("tuxemon."):
                continue
            if getattr(module, ATTRIBUTE, None) is original:
                setattr(module, ATTRIBUTE, no_bonus)
                self._patched.append(module)
        self._original = original
        self.installed = True
        logger.debug(f"PvP: weather/season bonus off in {len(self._patched)} modules")
        return self

    def uninstall(self) -> None:
        if not self.installed:
            return
        for module in self._patched:
            if getattr(module, ATTRIBUTE, None) is no_bonus:
                setattr(module, ATTRIBUTE, self._original)
        self._patched.clear()
        self.installed = False
