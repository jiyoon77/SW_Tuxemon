# SPDX-License-Identifier: GPL-3.0
# team10: stands in for AIManager; the "AI" is the other player over the network.
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)


class RemoteAIManager:
    """
    Same interface as tuxemon.ai.manager.AIManager, used by CombatState:
    process_ai_turn, remove_ai, clear_ai, choose_replacement_monster.

    Instead of deciding, it waits for the opponent's PVP_ACTION for the
    current turn and enqueues it. Until it arrives the monster has no action,
    so CombatMachine stays in DECISION by itself.
    """

    def __init__(
        self,
        combat_session: Any,
        peek_action: Callable[[], dict[str, Any] | None],
        apply_action: Callable[[dict[str, Any]], bool],
    ) -> None:
        self.combat_session = combat_session
        self.peek_action = peek_action
        self.apply_action = apply_action
        self.waiting: dict[Any, Any] = {}  # monster -> trainer

    @property
    def is_waiting(self) -> bool:
        return bool(self.waiting)

    def process_ai_turn(self, monster: Any, character: Any) -> None:
        self.waiting[monster] = character
        self.try_enqueue()

    def try_enqueue(self) -> bool:
        """Enqueue the opponent's action if we are waiting and it has arrived."""
        if not self.waiting:
            return False
        action = self.peek_action()
        if action is None:
            return False
        if not self.apply_action(action):
            return False
        self.waiting.clear()
        return True

    def remove_ai(self, monster: Any) -> None:
        self.waiting.pop(monster, None)

    def clear_ai(self) -> None:
        self.waiting.clear()

    def choose_replacement_monster(self, character: Any) -> Any | None:
        """Both clients must pick the same one: the first monster on the bench."""
        bench = self.combat_session.get_bench(character)
        return bench[0] if bench else None
