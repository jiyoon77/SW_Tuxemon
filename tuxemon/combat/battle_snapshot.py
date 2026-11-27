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


class BattleTechniqueSnapshot(TypedDict):
    slug: str
    name: str
    matchups: dict[str, dict[str, float | str | None]]
    environment_applies: bool


class BattleSnapshot(TypedDict):
    turn: int
    actor_id: str
    techniques: list[BattleTechniqueSnapshot]
    targets: list[BattleTargetSnapshot]
    battle_log: list[BattleEventSnapshot]
