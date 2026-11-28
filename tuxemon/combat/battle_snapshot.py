# SPDX-License-Identifier: GPL-3.0
"""JSON data shared by the combat session and the local assistant server."""

from typing import Literal

from typing_extensions import TypedDict

from tuxemon.combat.battle_log import BattleEventType

SNAPSHOT_META_KEY = "tuxemon.org/battle-snapshot"


class BattleEventSnapshot(TypedDict):
    turn: int
    action_id: int
    sequence: int
    event_type: BattleEventType
    actor_id: str | None
    actor_name: str | None
    target_id: str | None
    target_name: str | None
    technique_slug: str | None
    technique_name: str | None
    outcome: Literal["success", "failure"]
    hp_change: int | None
    hit_count: int | None
    item_slug: str | None
    item_name: str | None
    status_slug: str | None
    status_name: str | None
    blocked_by: str | None
    blocked_reason: str | None
    num_shakes: int | None


class BattleTargetSnapshot(TypedDict):
    id: str
    name: str
    side: Literal["ally", "opponent"]
    position: int


MultiplierUse = Literal[
    "damage_to_effect_targets", "money_on_hit", "user_damage_on_miss"
]


class ElementMatchup(TypedDict):
    multiplier: float | None
    reason: str | None


class MatchupResult(ElementMatchup):
    uses: list[MultiplierUse]


class EnvironmentResult(ElementMatchup):
    applies: bool


class TechniqueMatchupResult(TypedDict):
    reference_target_id: str
    type_matchup: MatchupResult
    environment: EnvironmentResult


class BattleTechniqueSnapshot(TypedDict):
    slug: str
    name: str
    matchups: dict[str, ElementMatchup]
    multiplier_uses: list[MultiplierUse]
    environment_applies: bool


class BattleSnapshot(TypedDict):
    turn: int
    actor_id: str
    battle_start_environment_multiplier: float | None
    techniques: list[BattleTechniqueSnapshot]
    targets: list[BattleTargetSnapshot]
    battle_log: list[BattleEventSnapshot]
