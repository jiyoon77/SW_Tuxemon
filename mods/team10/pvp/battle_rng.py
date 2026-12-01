# SPDX-License-Identifier: GPL-3.0
# team10: a seeded random source used only by battle logic during a PvP battle.
"""
Battle code calls the module-level ``random`` (shared with animations,
rumble, weather, ...). Any extra call on one client shifts every later
roll, so two clients with the same seed drift apart.

BattleRandom points the ``random`` name of the battle-logic modules to a
private ``random.Random(seed)`` for the length of one PvP battle, and puts
the original back afterwards. No original file is edited.
"""
from __future__ import annotations

import importlib
import logging
import pkgutil
import random
import sys
from collections.abc import Iterable, Sequence
from typing import Any

logger = logging.getLogger(__name__)

# Modules whose rolls decide battle results.
BATTLE_PACKAGES = (
    "tuxemon.combat",
    "tuxemon.core.effects",
    "tuxemon.monster",
    "tuxemon.item",
    "tuxemon.technique",
    "tuxemon.status",
)
BATTLE_MODULES = ("tuxemon.formula", "tuxemon.states.combat_state", "tuxemon.taste")
# Visual-only users of random inside those packages.
EXCLUDED_MODULES = frozenset({"tuxemon.monster.sprite"})


def _is_battle_module(name: str) -> bool:
    if name in EXCLUDED_MODULES:
        return False
    if name in BATTLE_MODULES:
        return True
    return any(name == p or name.startswith(p + ".") for p in BATTLE_PACKAGES)


def _import_effect_modules() -> None:
    """Effect modules may be loaded lazily; load them now so they get patched too."""
    try:
        pkg = importlib.import_module("tuxemon.core.effects")
    except ImportError:
        return
    for info in pkgutil.iter_modules(pkg.__path__, pkg.__name__ + "."):
        try:
            importlib.import_module(info.name)
        except Exception as e:  # an effect that fails to import is not ours to fix
            logger.debug(f"Could not import {info.name}: {e}")


class BattleRandom:
    def __init__(self, seed: int) -> None:
        self.seed = seed
        self.rng = random.Random(seed)
        self._patched_modules: list[Any] = []
        self._patched_queue: Any = None
        self.installed = False

    def install(self, combat_session: Any) -> BattleRandom:
        if self.installed:
            return self
        _import_effect_modules()
        for name, module in list(sys.modules.items()):
            if module is None or not _is_battle_module(name):
                continue
            if getattr(module, "random", None) is random:
                module.random = self.rng
                self._patched_modules.append(module)

        # EnqueuedAction.sub_priority uses default_factory=random.random, which
        # was bound when the class was created. Replace it with a value that
        # depends only on what the action is, not on when it was enqueued:
        # each client enqueues in its own screen order.
        queue = combat_session.action_queue
        orig_enqueue, orig_add_pending = queue.enqueue, queue.add_pending

        def enqueue(action: Any, turn: int) -> None:
            action.sub_priority = self.tie_break(action, turn)
            orig_enqueue(action, turn)

        def add_pending(action: Any, turn: int) -> None:
            action.sub_priority = self.tie_break(action, turn)
            orig_add_pending(action, turn)

        # SortManager gives every status action (user=None) the key (0, 0, 0.0),
        # so they keep enqueue order, which is the screen order of
        # apply_statuses(). Add sub_priority as the last key to fix the order.
        from tuxemon.combat.sort_manager import SortManager

        def sort() -> None:
            def key(action: Any) -> tuple[Any, ...]:
                k = SortManager.get_action_sort_key(action)
                return (-k.primary_order, k.speed, k.tie_breaker, action.sub_priority)

            queue._action_queue.sort(key=key)

        queue.enqueue, queue.add_pending, queue.sort = enqueue, add_pending, sort
        self._patched_queue = queue
        self.installed = True
        logger.debug(f"Battle RNG installed (seed={self.seed}, modules={len(self._patched_modules)})")
        return self

    def tie_break(self, action: Any, turn: int) -> float:
        """Order-independent sub_priority: same action, same value on both clients."""
        def monster_id(obj: Any) -> str:
            # Monsters come from the shared PVP_START data: same instance_id
            # on both clients. Statuses/techniques created during the battle
            # get a fresh uuid4 on each client, so methods use their slug.
            iid = getattr(obj, "instance_id", None)
            return iid.hex if iid is not None else ""

        method = getattr(action.method, "slug", "") or ""
        key = f"{self.seed}:{turn}:{monster_id(action.user)}:{method}:{monster_id(action.target)}"
        # random.Random(str) seeds from a SHA-512 of the string: stable across runs and PCs.
        return random.Random(key).random()

    def uninstall(self) -> None:
        if not self.installed:
            return
        for module in self._patched_modules:
            if getattr(module, "random", None) is self.rng:
                module.random = random
        self._patched_modules.clear()
        if self._patched_queue is not None:
            # remove the instance overrides so the class methods are used again
            for attr in ("enqueue", "add_pending", "sort"):
                self._patched_queue.__dict__.pop(attr, None)
            self._patched_queue = None
        self.installed = False
        logger.debug("Battle RNG removed")

    def __enter__(self) -> BattleRandom:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.uninstall()

    @property
    def patched_module_names(self) -> list[str]:
        return [m.__name__ for m in self._patched_modules]


def deal_hit_chances(combat_session: Any, monsters_host_first: Iterable[Any]) -> None:
    """
    Replacement for CombatSession.initialize_hit_chances() in PvP: hands out
    the hit rolls in a fixed order (host's monsters first), whatever side of
    the screen each client draws them on.
    """
    for monster in monsters_host_first:
        combat_session.set_tech_hit(monster)


def host_first(field_monsters: Any, host: Any, guest: Any) -> Sequence[Any]:
    return [*field_monsters.get_monsters(host), *field_monsters.get_monsters(guest)]
