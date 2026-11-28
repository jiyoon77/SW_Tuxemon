# SPDX-License-Identifier: GPL-3.0
# Copyright (c) 2014-2026 William Edwards <shadowapex@gmail.com>, Benjamin Bean <superman2k5@gmail.com>
from __future__ import annotations

import logging
import random
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, replace
from typing import TYPE_CHECKING, Any, Literal, NamedTuple, cast
from uuid import UUID

from tuxemon import formula
from tuxemon.combat.action_queue import ActionQueue, EnqueuedAction
from tuxemon.combat.battle_log import (
    BattleEventType,
    BattleLogEntry,
    StatusEventType,
)
from tuxemon.combat.battle_snapshot import (
    BattleEventSnapshot,
    BattleSnapshot,
    BattleTargetSnapshot,
    MultiplierUse,
)
from tuxemon.combat.combat_context import CombatType
from tuxemon.combat.damage_tracker import DamageTracker
from tuxemon.combat.environment_bonus import get_environment_multiplier
from tuxemon.combat.field_monsters import FieldMonsters
from tuxemon.combat.reward_system import (
    HordeRewardCalculator,
    RewardCalculator,
    TrainerRewardCalculator,
    WildRewardCalculator,
)
from tuxemon.combat.utils import battlefield
from tuxemon.database.rules import range_map
from tuxemon.db import EffectPhase, ItemCategory, TargetType
from tuxemon.event import get_event_bus
from tuxemon.item.item import Item
from tuxemon.locale.locale import T
from tuxemon.monster.monster import Monster
from tuxemon.session import Session, local_session
from tuxemon.status.status import Status
from tuxemon.technique.technique import Technique
from tuxemon.ui.combat_swap import SwapTracker

if TYPE_CHECKING:
    from tuxemon.core.core_effect import (
        ItemEffectResult,
        StatusEffectResult,
        TechEffectResult,
    )
    from tuxemon.entity.npc import NPC

logger = logging.getLogger(__name__)


# Effects that use the weather and season multiplier during damage calculation.
_ENVIRONMENT_DAMAGE_EFFECTS = ("damage", "splash", "multiattack")


def _multiplier_uses(technique: Technique) -> list[MultiplierUse]:
    """Identify the effects that use the elemental damage formula."""
    if technique.range not in range_map:
        return []
    uses: list[MultiplierUse] = []
    if any(
        technique.has_effect(effect)
        for effect in (*_ENVIRONMENT_DAMAGE_EFFECTS, "step_damage")
    ):
        uses.append("damage_to_effect_targets")
    if technique.has_effect("money"):
        uses.extend(("money_on_hit", "user_damage_on_miss"))
    return uses


class TypeMatchup(NamedTuple):
    multiplier: float | None
    reason: Literal["no_elemental_damage"] | None = None


class CombatSession:
    def __init__(self) -> None:
        self.event_bus = get_event_bus()
        self.is_pvp: bool = False
        self._turn: int = 0
        self._prize: int = 0
        self._is_double: bool = False
        self._players: list[NPC] = []
        self._battle_start_environment: dict[UUID, float] = {}
        self._session = local_session
        self._combat_type: CombatType | None = None
        self._random_tech_hit: dict[Monster, float] = {}
        self._combat_variables: dict[str, Any] = {}
        self.field_monsters = FieldMonsters()
        self.swap_tracker = SwapTracker()
        self.menu_visibility_map: dict[str, bool] = {}
        self.damage_tracker = DamageTracker()
        self.action_queue = ActionQueue()
        self.battle_log: list[BattleLogEntry] = []
        self._private_battle_events: set[int] = set()
        self.current_action_id: int | None = None
        self._action_count = 0
        self._action_actor: NPC | Monster | None = None
        self._action_source: Technique | Item | Status | None = None
        self._leaving_monster: Monster | None = None
        self._faint_causes: dict[UUID, BattleLogEntry] = {}

    # Players management
    @property
    def players(self) -> list[NPC]:
        return self._players

    @property
    def left_player(self) -> NPC:
        return self._players[0]

    @property
    def right_player(self) -> NPC:
        return self._players[1]

    @property
    def count_players(self) -> int:
        return len(self._players)

    def set_players(
        self, players: list[NPC], *, session: Session | None = None
    ) -> None:
        """Register the teams and capture each ally's bonus at battle start."""
        if len(players) != 2:
            raise ValueError("CombatSession requires exactly two players.")
        self._players = players
        self._session = session if session is not None else local_session
        self._battle_start_environment.clear()
        if session is not None and not self.is_pvp:
            self._battle_start_environment = {
                monster.instance_id: get_environment_multiplier(
                    session, monster
                )
                for player in self.human_players
                for monster in player.monsters
            }

    def remove_player(self, player: NPC) -> None:
        if player not in self._players:
            return
        logger.debug(f"Remove {player.name} players")
        self._players.remove(player)

    def reset_players(self) -> None:
        logger.debug("Reset players")
        self._players.clear()
        self._battle_start_environment.clear()
        self._session = local_session

    # Player operations
    @property
    def active_players(self) -> Iterable[NPC]:
        """All trainers still active in the battle."""
        for player in self.players:
            if not player.party.is_fainted:
                yield player

    @property
    def human_players(self) -> Iterable[NPC]:
        """Players controlled by humans."""
        for player in self.players:
            if player.is_player:
                yield player

    @property
    def ai_players(self) -> Iterable[NPC]:
        """Players controlled by AI."""
        yield from set(self.active_players) - set(self.human_players)

    @property
    def active_monsters(self) -> Sequence[Monster]:
        """All non-fainted monsters currently in play."""
        return self.field_monsters.active_monsters

    @property
    def monsters_in_play_right(self) -> Sequence[Monster]:
        """Active monsters on the right side of the battlefield."""
        return self.field_monsters.get_monsters(self.left_player)

    @property
    def monsters_in_play_left(self) -> Sequence[Monster]:
        """Active monsters on the left side of the battlefield."""
        return self.field_monsters.get_monsters(self.right_player)

    @property
    def all_monsters_right(self) -> Sequence[Monster]:
        """All non-fainted monsters belonging to the right-side player."""
        return [m for m in self.left_player.monsters if not m.is_fainted]

    @property
    def all_monsters_left(self) -> Sequence[Monster]:
        """All non-fainted monsters belonging to the left-side player."""
        return [m for m in self.right_player.monsters if not m.is_fainted]

    @property
    def defeated_players(self) -> Sequence[NPC]:
        """All trainers who have lost (party fully fainted)."""
        return [p for p in self.players if p.party.is_fainted]

    @property
    def remaining_players(self) -> Sequence[NPC]:
        """Alias for non-defeated players. WIP: subject to future team logic."""
        return [p for p in self.players if not p.party.is_fainted]

    def get_bench(self, player: NPC) -> Sequence[Monster]:
        """Returns non-fainted, off-field monsters for the given player."""
        monsters_in_play = self.field_monsters.get_monsters(player)
        all_monsters = [m for m in player.monsters if not m.is_fainted]
        return [m for m in all_monsters if m not in monsters_in_play]

    def get_opponent_monsters(self, monster: Monster) -> Sequence[Monster]:
        """Returns all active enemy monsters on the opponent's field."""
        if monster in self.monsters_in_play_right:
            return self.monsters_in_play_left
        return self.monsters_in_play_right

    def get_own_monsters(self, monster: Monster) -> Sequence[Monster]:
        """Returns active allies on the same team."""
        if monster in self.monsters_in_play_right:
            return self.monsters_in_play_right
        return self.monsters_in_play_left

    def get_technique_target_choices(
        self, technique: Technique, user: Monster
    ) -> Sequence[Monster]:
        """Return the reference targets offered by the action menu."""
        opponents = self.get_opponent_monsters(user)
        if len(opponents) <= 1 or not technique.targets_enemy():
            return [user] if technique.target["own_monster"] else opponents[:1]
        if technique.behaviors.bypasses_selection:
            if technique.target["enemy_monster"]:
                return opponents[:1]
            return [user]
        if technique.target["own_monster"]:
            return self.active_monsters
        return opponents

    def get_party(self, monster: Monster) -> Sequence[Monster]:
        """Returns all non-fainted monsters in the party that owns this monster."""
        if monster in self.monsters_in_play_right:
            return self.all_monsters_right
        return self.all_monsters_left

    def get_targets_from_map(
        self, target_type: str, user: Monster, target: Monster
    ) -> list[Monster]:
        """
        Get the targets from the target map.

        Parameters:
            target_type: The type of target (e.g. "own_monster", etc.)
            user: The Monster object that used the technique.
            target: The Monster object being targeted by the technique.
        Returns:
            A list of Monster objects.
        """
        target_map = {
            "enemy_monster": [target],
            "enemy_team": self.get_own_monsters(target),
            "enemy_trainer": self.get_party(target),
            "own_monster": [user],
            "own_team": self.get_own_monsters(user),
            "own_trainer": self.get_party(user),
        }

        return list(target_map.get(target_type, []))

    def get_targets(
        self, tech: Technique, user: Monster, target: Monster
    ) -> list[Monster]:
        """
        Get the targets.

        Parameters:
            tech: The Technique object that is being applied.
            user: The Monster object that used the technique.
            target: The Monster object being targeted by the technique.

        Returns:
            A list of Monster objects.
        """
        targets: set[Monster] = set()
        for target_type in list(TargetType):
            if tech.target[target_type]:
                targets.update(
                    self.get_targets_from_map(target_type, user, target)
                )

        if not targets:
            logger.error(f"{tech.name} has all its targets set to False")

        return list(targets)

    def get_target_monsters(
        self, targets: list[str], user: Monster, target: Monster
    ) -> list[Monster]:
        """
        Retrieves a list of monsters based on the provided targets and combat state.

        Parameters:
            targets: A list of targets to retrieve monsters for (own_monster, etc.).
            user: The monster initiating the combat.
            target: The target monster in the combat.

        Returns:
            A list of monsters matching the provided targets.

        Raises:
            ValueError: If an objective is not a valid TargetType.
        """
        monsters = []
        for objective in targets:
            if objective not in list(TargetType):
                raise ValueError(f"{objective} isn't among {list(TargetType)}")
            monsters.extend(self.get_targets_from_map(objective, user, target))
        return monsters

    # Turn management
    @property
    def turn(self) -> int:
        return self._turn

    def next_turn(self) -> int:
        self._turn += 1
        logger.debug(f"Next turn: {self._turn}")
        return self._turn

    def reset_turn(self) -> None:
        logger.debug("Turn reset to 0")
        self._turn = 0

    # Battle format
    @property
    def is_double(self) -> bool:
        return self._is_double

    def set_battle_format(self, is_double: bool) -> None:
        self._is_double = is_double
        logger.debug(
            f"Battle format set to {'Double' if is_double else 'Single'}"
        )

    # Combat Type

    @property
    def combat_type(self) -> CombatType:
        if self._combat_type is None:
            raise ValueError("Combat type has not been set.")
        return self._combat_type

    def set_combat_type(self, combat_type: CombatType) -> None:
        self._combat_type = combat_type

    def reset_combat_type(self) -> None:
        self._combat_type = None

    def get_calculator(self, combat_type: CombatType) -> RewardCalculator:
        """Return the appropriate RewardCalculator based on combat type."""
        if combat_type is CombatType.TRAINER:
            return TrainerRewardCalculator(self.damage_tracker)
        elif combat_type is CombatType.MONSTER:
            return WildRewardCalculator(self.damage_tracker)
        elif combat_type is CombatType.HORDE:
            return HordeRewardCalculator(self.damage_tracker)
        else:
            raise ValueError(f"Unknown combat type: {combat_type}")

    @property
    def is_trainer_battle(self) -> bool:
        return self.combat_type is CombatType.TRAINER

    @property
    def is_monster_battle(self) -> bool:
        return self.combat_type is CombatType.MONSTER

    @property
    def is_horde_battle(self) -> bool:
        return self.combat_type is CombatType.HORDE

    def get_start_message(self) -> str:
        """Determines and returns the appropriate alert message for combat start."""
        if self.combat_type is CombatType.TRAINER:
            params = {"name": self.right_player.name}
            return T.format("combat_trainer_appeared", params)
        elif self.combat_type is CombatType.MONSTER:
            params = {"name": self.right_player.monsters[0].name}
            return T.format("combat_wild_appeared", params)
        elif self.combat_type is CombatType.HORDE:
            horde = self.right_player.party.party_size
            return f"{T.translate('combat_horde_appeared')} ({horde})"
        else:
            raise ValueError(f"Unexpected combat_type: {self.combat_type}")

    def get_message_swap(self, character: NPC, monster: Monster) -> str:
        """Determines and returns the appropriate alert message for combat start."""
        params = {"target": monster.name}
        if self.combat_type in (CombatType.TRAINER, CombatType.MONSTER):
            params["user"] = character.name
            return T.format("combat_swap", params)
        elif self.combat_type is CombatType.HORDE:
            return T.format("combat_horde_swap", params)
        else:
            raise ValueError(f"Unexpected combat_type: {self.combat_type}")

    # Prize management
    @property
    def prize(self) -> int:
        return self._prize

    def add_prize(self, amount: int) -> None:
        self._prize += amount
        logger.debug(f"Prize increased by {amount}, total: {self._prize}")

    def reset_prize(self) -> None:
        logger.debug("Prize reset to 0")
        self._prize = 0

    # Random tech hit
    #
    # Accuracy is rolled once per monster per round: initialize_hit_chances()
    # stores a single random value per monster, and get_tech_hit() only reads
    # that cached value (it does not re-roll). This means every effect of a
    # technique that compares `tech.accuracy >= get_tech_hit(user)` shares the
    # same hit/miss result, so the accuracy check is effectively performed once
    # per technique even when it has both damage and healing effects. The only
    # deliberate exception is multiattack, which calls set_tech_hit() to re-roll
    # for each of its repeated hits.
    def set_tech_hit(
        self, monster: Monster, value: float | None = None
    ) -> None:
        if value is None:
            value = random.random()
        self._random_tech_hit[monster] = value
        logger.debug(f"Tech hit set for {monster}: {value}")

    def get_tech_hit(self, monster: Monster) -> float:
        value = self._random_tech_hit.get(monster, 0.0)
        logger.debug(f"Tech hit retrieved for {monster}: {value}")
        return value

    def clear_tech_hits(self) -> None:
        logger.debug("Cleared all tech hits")
        self._random_tech_hit.clear()

    # Combat variables
    def set_variable(self, key: str, value: Any) -> None:
        self._combat_variables[key] = value
        logger.debug(f"Variable set: {key} = {value}")

    def get_variable(self, key: str) -> Any | None:
        value = self._combat_variables.get(key)
        logger.debug(f"Variable retrieved: {key} = {value}")
        return value

    def clear_variables(self) -> None:
        logger.debug("Cleared all combat variables")
        self._combat_variables.clear()

    def enqueue_action(
        self,
        user: NPC | Monster | None,
        technique: Item | Technique | Status | None,
        target: Monster,
    ) -> None:
        """
        Add some technique or status to the action queue.

        Parameters:
            user: The user of the technique.
            technique: The technique used.
            target: The target of the action.
        """
        action = EnqueuedAction(user, technique, target)
        self.action_queue.enqueue(action, self.turn)

    def enqueue_damage(
        self, attacker: Monster, defender: Monster, damage: int
    ) -> None:
        """
        Add damages to damage map.

        Parameters:
            attacker: Monster.
            defender: Monster.
            damage: Quantity of damage.
        """
        self.damage_tracker.log_damage(attacker, defender, damage, self.turn)

    def get_max_positions(self, player: NPC) -> int:
        """
        Calculates the maximum number of positions for a player based on
        their party size and battle mode.
        """
        if len(player.party.alive) == 1:
            return 1
        return 2 if self.is_double else 1

    def get_available_positions(self, player: NPC) -> int:
        """
        Returns the number of available positions for a player on the battlefield.
        """
        max_positions = self.get_max_positions(player)
        on_the_field = len(self.field_monsters.get_monsters(player))
        return max_positions - on_the_field

    def update_tuxepedia(self, player: NPC, monster: Monster) -> None:
        """
        Updates the tuxepedia for human players when a monster is encountered.

        Parameters:
            player: The player who encountered the monster.
            monster: The monster that was encountered.
        """
        for other_player in self.players:
            if other_player.is_player and other_player != player:
                var = self.get_variable(monster.slug)
                if var is None:
                    other_player.tuxepedia.register_seen(monster.slug)
                    self.set_variable(monster.slug, True)

    def initialize_hit_chances(self) -> None:
        """Initializes random hit chance values for all active monsters."""
        for monster in self.active_monsters:
            self.set_tech_hit(monster)

    def skips_decision(self, monster: Monster) -> bool:
        """
        Whether the monster sits out the decision phase this round.

        Charging, locked and disappeared monsters don't choose an action: the
        effect that put them in that state already scheduled one on the
        pending queue. A monster that used foresight is deliberately not
        included, because it picks a new action even though it has another
        one coming.
        """
        return (
            monster.is_charging
            or monster.locked_turns_left > 0
            or monster.out_of_range
        )

    def restore_stranded_monsters(self) -> None:
        """
        Charging, locked and disappeared monsters skip the decision phase
        because the effect that put them in that state scheduled their action
        on the pending queue. If that action is dropped (its target fainted,
        or the turn it was due for has passed), the monster would neither act
        nor ever be asked to choose, so its state is cleared and it takes part
        in the next decision phase.
        """
        for monster in self.active_monsters:
            if self.action_queue.has_pending_for(monster):
                continue
            if monster.out_of_range:
                logger.debug(f"{monster.name} has no way back, restoring it")
                monster.out_of_range = False
                self.event_bus.publish("monster_appeared", user=monster)
            if monster.is_charging:
                logger.debug(f"{monster.name} lost its charged move")
                monster.is_charging = False
                monster.charged_technique = None
            if monster.locked_turns_left > 0:
                logger.debug(f"{monster.name} lost its locked move")
                monster.locked_turns_left = 0
                monster.locked_move = None

    def check_decisions(self, session: Session) -> None:
        for player in list(self.active_players):
            monsters = self.field_monsters.get_monsters(player)
            for monster in monsters:
                held_item = monster.held_item
                if held_item:
                    if held_item.effect_defs:
                        with self._battle_action(monster, held_item):
                            self._use_item(session, held_item, player, monster)
                    else:
                        held_item.use(session, player, monster)
                status = monster.status.current_status
                if status:
                    self.apply_status(
                        session, status, monster, EffectPhase.ON_DECISION
                    )

    def apply_statuses(self, session: Session) -> None:
        """
        Applies and updates status effects for all active monsters.
        """
        for monster in self.active_monsters:
            for status in monster.status.get_statuses():
                if len(self.remaining_players) > 1:
                    if status.validate_monster(session, monster):
                        status.tick_turn()
                        self.enqueue_action(None, status, monster)

    def track_enemy_monsters(self, session: Session) -> None:
        """
        Records properties of enemy monsters that participated in battle.
        """
        for player in self.remaining_players:
            monsters = self.field_monsters.get_monsters(player)
            if monsters and not player.is_player:
                for mon in monsters:
                    battlefield(session, mon)

    def fill_battlefield_positions(self, ask: bool = False) -> None:
        """
        Emits events for each player who needs to fill battlefield positions.

        Parameters:
            ask: If True, human players will be prompted to choose a monster.
        """
        # Opponents (AI players) are filled before the human player so their
        # monsters are sent out and call first when the staggered releases play.
        ordered_players = sorted(
            self.active_players, key=lambda p: p.is_player
        )
        for player in ordered_players:
            max_positions = self.get_max_positions(player)

            # Handle sprite positioning for double battles
            if max_positions == 1 and self.is_double:
                on_the_field = self.field_monsters.get_monsters(player)
                if on_the_field:
                    monster = on_the_field[0]
                    self.event_bus.publish(
                        "update_sprite_position",
                        player=player,
                        monster=monster,
                    )

            positions_available = self.get_available_positions(player)
            if positions_available:
                self.event_bus.publish(
                    "monster_needed", player=player, ask=ask
                )

            on_the_field = self.field_monsters.get_monsters(player)
            for monster in on_the_field:
                self.update_tuxepedia(player, monster)

    def add_monster_into_play(
        self,
        session: Session,
        player: NPC,
        monster: Monster,
        removed: Monster | None = None,
    ) -> None:
        is_replacement = removed is None and self.turn > 1
        action = (
            self._battle_action(removed or player, leaving=removed)
            if removed or is_replacement
            else nullcontext()
        )
        with action:
            self.field_monsters.add_monster(player, monster)
            if removed:
                self.record_battle_event("swap", monster)
            elif is_replacement:
                self.record_battle_event("replacement", monster)

            for mon in self.active_monsters:
                mon.status.remove_bonded_statuses(session)

            phase = EffectPhase.SWAP_MONSTER
            entry_status = monster.status.current_status
            if entry_status:
                if self.current_action_id is None:
                    self.apply_status(session, entry_status, monster, phase)
                else:
                    entry_status.use(session, phase)

            if removed:
                exit_status = removed.status.current_status
                if exit_status:
                    exit_status.use(session, phase)

        self.event_bus.publish(
            "monster_added", player=player, monster=monster, removed=removed
        )

    def pre_checking(
        self,
        session: Session,
        monster: Monster,
        technique: Technique,
        target: Monster,
    ) -> Technique:
        """
        Pre checking allows to check if there are statuses
        or other conditions that change the chosen technique.
        """
        logger.debug(f"[PreCheck Start] {monster.name} using {technique.slug}")
        status = monster.status.current_status
        if status:
            result_status = self.apply_status(
                session, status, monster, EffectPhase.PRE_CHECKING
            )
            if result_status.techniques:
                technique = random.choice(result_status.techniques)

        if monster.plague.is_infected() and any(
            technique.target.get(target_type, False)
            for target_type in ["enemy_monster", "enemy_team", "enemy_trainer"]
        ):
            slug = monster.plague.get_most_severe_plague_slug()
            if slug:
                alt_technique = Technique.create(slug)
                result = alt_technique.use(session, monster, target)
                if result.success:
                    logger.debug(
                        f"[Plague Override] {monster.name} switches to {alt_technique.slug}"
                    )
                    technique = alt_technique
        logger.debug(f"[PreCheck End] {monster.name} using {technique.slug}")
        return technique

    @contextmanager
    def _battle_action(
        self,
        actor: NPC | Monster | None,
        source: Technique | Item | Status | None = None,
        *,
        leaving: Monster | None = None,
    ) -> Iterator[None]:
        previous = (
            self.current_action_id,
            self._action_actor,
            self._action_source,
            self._leaving_monster,
        )
        self._action_count += 1
        self.current_action_id = self._action_count
        self._action_actor, self._action_source = actor, source
        self._leaving_monster = leaving
        try:
            yield
        finally:
            (
                self.current_action_id,
                self._action_actor,
                self._action_source,
                self._leaving_monster,
            ) = previous

    def get_battle_log(
        self,
        *,
        start_turn: int | None = None,
        end_turn: int | None = None,
        actor_id: UUID | None = None,
        target_id: UUID | None = None,
    ) -> tuple[BattleLogEntry, ...]:
        """Return recorded events in order as a read-only snapshot.

        Turn bounds are inclusive. Set both to the same turn to query it
        alone, or omit both for the entire current battle.
        """
        return tuple(
            entry
            for entry in self.battle_log
            if (start_turn is None or entry.turn >= start_turn)
            and (end_turn is None or entry.turn <= end_turn)
            and (actor_id is None or entry.actor_id == actor_id)
            and (target_id is None or entry.target_id == target_id)
        )

    @staticmethod
    def get_type_matchup(
        technique: Technique, target: Monster, *, user: Monster
    ) -> TypeMatchup:
        """Read the selected target's type multiplier before weather and season.

        The multiplier describes the elemental part of the formula if the
        technique reaches it. Resolve move_type effects without changing the
        technique. Effects such as healing and proportional damage do not use
        that formula and return a reason in place of a multiplier.
        """
        if not _multiplier_uses(technique):
            return TypeMatchup(None, "no_elemental_damage")

        target_types = target.types.current
        attack_types = technique.types.current
        if technique.has_effect_param("move_type", "own_monster"):
            attack_types = user.types.current
        elif technique.has_effect_param("move_type", "enemy_monster"):
            attack_types = target_types

        return TypeMatchup(
            formula.simple_damage_multiplier(attack_types, target_types)
        )

    def get_battle_snapshot(self, actor: Monster) -> BattleSnapshot:
        """Copy the public battle state for the ally choosing an action.

        Call from the action menu with its current monster. Positions are
        zero-based indices within each side's field roster. The actor ID
        identifies its row in targets, and matchups are keyed by target ID.
        Each call returns fresh JSON-compatible containers. Public sequence
        numbers are assigned across the whole visible log before any query.
        """
        if (
            self.is_pvp
            or actor.is_fainted
            or not any(
                actor in self.field_monsters.get_monsters(player)
                for player in self.human_players
            )
        ):
            raise ValueError(
                "A snapshot requires an active single-player ally."
            )

        targets: list[BattleTargetSnapshot] = []
        for player in self.players:
            for position, monster in enumerate(
                self.field_monsters.get_monsters(player)
            ):
                if monster.is_fainted:
                    continue
                target_id = str(monster.instance_id)
                targets.append(
                    {
                        "id": target_id,
                        "name": monster.name,
                        "side": "ally" if player.is_player else "opponent",
                        "position": position,
                    }
                )

        battle_log: list[BattleEventSnapshot] = []
        for entry in self.get_battle_log():
            if entry.sequence in self._private_battle_events:
                continue
            event = asdict(entry)
            event["sequence"] = len(battle_log) + 1
            for key in ("actor_id", "target_id"):
                if event[key] is not None:
                    event[key] = str(event[key])
            battle_log.append(cast(BattleEventSnapshot, event))

        selectable_moves = (
            actor.moves.get_usable_moves(
                self._session, self.get_opponent_monsters(actor)
            )
            or actor.moves.get_fallback_moves()
        )
        return {
            "turn": self.turn,
            "actor_id": str(actor.instance_id),
            "battle_start_environment_multiplier": self._battle_start_environment.get(
                actor.instance_id
            ),
            "techniques": [
                {
                    "slug": technique.slug,
                    "name": technique.name,
                    "multiplier_uses": _multiplier_uses(technique),
                    "environment_applies": any(
                        technique.has_effect(effect)
                        for effect in _ENVIRONMENT_DAMAGE_EFFECTS
                    ),
                    "matchups": {
                        str(target.instance_id): self.get_type_matchup(
                            technique, target, user=actor
                        )._asdict()
                        for target in self.get_technique_target_choices(
                            technique, actor
                        )
                        if not target.is_fainted
                        and technique.get_target_error(
                            self._session, actor, target
                        )
                        is None
                    },
                }
                for technique in selectable_moves
            ],
            "targets": targets,
            "battle_log": battle_log,
        }

    def record_battle_event(
        self,
        event_type: BattleEventType,
        target: Monster | None,
        *,
        outcome: Literal["success", "failure"] = "success",
        actor: NPC | Monster | None = None,
        technique: Technique | None = None,
        status: Status | None = None,
        hp_change: int | None = None,
        hit_count: int | None = None,
        blocked_by: str | None = None,
        blocked_reason: str | None = None,
        num_shakes: int | None = None,
    ) -> None:
        action_id = self.current_action_id
        if action_id is None:
            return

        actor = actor if actor is not None else self._action_actor
        source = self._action_source
        if isinstance(source, Technique) and technique is None:
            technique = source
        if isinstance(source, Status) and status is None:
            status = source
        item = source if isinstance(source, Item) else None
        entry = BattleLogEntry(
            turn=self.turn,
            action_id=action_id,
            sequence=len(self.battle_log) + 1,
            event_type=event_type,
            actor_id=actor.instance_id if actor is not None else None,
            actor_name=actor.name if actor is not None else None,
            target_id=target.instance_id if target is not None else None,
            target_name=target.name if target is not None else None,
            technique_slug=technique.slug if technique is not None else None,
            technique_name=technique.name if technique is not None else None,
            item_slug=item.slug if item is not None else None,
            item_name=item.name if item is not None else None,
            status_slug=status.slug if status is not None else None,
            status_name=status.name if status is not None else None,
            outcome=outcome,
            hp_change=hp_change,
            hit_count=hit_count,
            blocked_by=blocked_by,
            blocked_reason=blocked_reason,
            num_shakes=num_shakes,
        )
        self.battle_log.append(entry)
        # Party-wide effects can record events about opponents on the bench.
        # A monster leaving via a visible swap still participates in that action.
        if any(
            isinstance(monster, Monster)
            and monster is not self._leaving_monster
            and monster not in self.active_monsters
            and not any(
                monster in player.monsters for player in self.human_players
            )
            for monster in (actor, target)
        ):
            self._private_battle_events.add(entry.sequence)
        if target is not None and hp_change:
            if hp_change < 0 and target.is_fainted:
                self._faint_causes[target.instance_id] = entry
                # Party-wide effects and swap hazards can hit off-field
                # monsters, which never run the battlefield HP check.
                if target not in self.active_monsters:
                    self.record_faint(target)
            elif hp_change > 0 and not target.is_fainted:
                self._faint_causes.pop(target.instance_id, None)

    def record_hp_change(
        self,
        target: Monster,
        hp_before: int,
        *,
        actor: Monster | None = None,
        technique: Technique | None = None,
        status: Status | None = None,
        hit_count: int | None = None,
    ) -> None:
        hp_change = target.current_hp - hp_before
        if not hp_change and hit_count is None:
            return
        event_type: BattleEventType = "damage"
        if hp_change > 0:
            event_type = "healing"
        elif status is not None:
            event_type = "status_damage"
        self.record_battle_event(
            event_type,
            target,
            actor=actor,
            technique=technique,
            status=status,
            hp_change=hp_change,
            hit_count=hit_count,
        )

    def record_status_change(
        self,
        event_type: StatusEventType,
        status: Status,
        *,
        blocked_by: str | None = None,
        blocked_reason: str | None = None,
    ) -> None:
        if status.slug != "faint":
            self.record_battle_event(
                event_type,
                status.host,
                outcome="failure"
                if event_type == "status_blocked"
                else "success",
                status=status,
                blocked_by=blocked_by,
                blocked_reason=blocked_reason,
            )

    def record_faint(self, monster: Monster) -> None:
        # The HP check may run a survival effect before fainting is confirmed.
        cause = self._faint_causes.pop(monster.instance_id, None)
        if cause is None:
            with self._battle_action(None):
                self.record_battle_event("faint", monster)
        else:
            sequence = len(self.battle_log) + 1
            if cause.sequence in self._private_battle_events:
                self._private_battle_events.add(sequence)
            self.battle_log.append(
                replace(
                    cause,
                    turn=self.turn,
                    sequence=sequence,
                    event_type="faint",
                    hp_change=None,
                    hit_count=None,
                )
            )

    def apply_technique(
        self, session: Session, tech: Technique, user: Monster, target: Monster
    ) -> tuple[TechEffectResult, StatusEffectResult | None]:
        pre_status = user.status.current_status
        action = (
            nullcontext()
            if tech.slug in {"swap", "menu_run", "menu_forfeit"}
            else self._battle_action(user, tech)
        )
        with action:
            result = tech.use(session, user, target)
            logger.debug(
                f"{user.name} used {tech.slug} on {target.name} > success={result.success}"
            )

            status_result = None
            status = user.status.current_status
            # Only run PERFORM_TECH for a status the user had before the move.
            if status and status is pre_status:
                status_result = status.use(session, EffectPhase.PERFORM_TECH)
                if status_result.statuses:
                    chosen = random.choice(status_result.statuses)
                    user.status.apply_status(session, chosen)
                    get_event_bus().publish("status_applied")
                    # Preserve the combat handler's second roll and application
                    # to keep existing behavior. Log both under this action.
                    user.status.apply_status(
                        session, random.choice(status_result.statuses)
                    )

            self.record_battle_event(
                "technique_result",
                target,
                outcome="success" if result.success else "failure",
            )
        return result, status_result

    def apply_item(
        self,
        session: Session,
        item: Item,
        user: NPC,
        target: Monster | None,
    ) -> ItemEffectResult:
        with self._battle_action(user, item):
            result = self._use_item(session, item, user, target)
            if target:
                status = target.status.current_status
                if result.success and status:
                    status.use(session, EffectPhase.PERFORM_ITEM)
        return result

    def _use_item(
        self, session: Session, item: Item, user: NPC, target: Monster | None
    ) -> ItemEffectResult:
        result = item.use(session, user, target)
        outcome: Literal["success", "failure"] = (
            "success" if result.success else "failure"
        )
        if target is not None and item.category == ItemCategory.CAPTURE:
            self.record_battle_event(
                "capture_result",
                target,
                outcome=outcome,
                num_shakes=result.num_shakes,
            )
        self.record_battle_event("item_result", target, outcome=outcome)
        logger.debug(
            f"{user.name} used {item.slug} on {target.name if target else 'None'} > success={result.success}"
        )
        return result

    def apply_status(
        self,
        session: Session,
        status: Status,
        target: Monster,
        phase: EffectPhase,
    ) -> StatusEffectResult:
        with self._battle_action(None, status):
            result = status.use(session, phase)
        logger.debug(
            f"{status.slug} applied to {target.name} during {phase.name}"
        )
        return result

    def reset(self) -> None:
        logger.debug("Resetting CombatSession")
        self.is_pvp = False
        self.reset_turn()
        self.reset_prize()
        self.clear_tech_hits()
        self.clear_variables()
        self.reset_players()
        self.set_battle_format(False)
        self.reset_combat_type()
        self.menu_visibility_map.clear()
        self.damage_tracker.clear_damage()
        self.battle_log.clear()
        self._private_battle_events.clear()
        self.current_action_id = None
        self._action_count = 0
        self._action_actor = None
        self._action_source = None
        self._leaving_monster = None
        self._faint_causes.clear()
        self.action_queue.clear_queue()
        self.action_queue.clear_history()
        self.action_queue.clear_pending()
        self.field_monsters.clear_all()
        self.swap_tracker.clear()
