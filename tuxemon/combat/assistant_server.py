# SPDX-License-Identifier: GPL-3.0
"""Run with `python -m tuxemon.combat.assistant_server` over MCP stdio.

The game-side client attaches a fresh CombatSession.get_battle_snapshot(actor)
to every tool call under SNAPSHOT_META_KEY in request metadata.
"""

from typing import Annotated
from uuid import UUID

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field, TypeAdapter, ValidationError

from tuxemon.combat.battle_snapshot import (
    SNAPSHOT_META_KEY,
    BattleEventSnapshot,
    BattleSnapshot,
    TechniqueMatchupResult,
)

_snapshot_adapter = TypeAdapter(BattleSnapshot)
_server = MCPServer("Tuxemon Battle Assistant")

Turn = Annotated[int, Field(ge=0, strict=True)]


def _get_snapshot(ctx: Context) -> BattleSnapshot:
    meta = ctx.request_context.meta or {}
    if SNAPSHOT_META_KEY not in meta:
        raise ValueError("No battle snapshot supplied by the game client.")
    try:
        return _snapshot_adapter.validate_python(
            meta[SNAPSHOT_META_KEY], strict=True
        )
    except ValidationError:
        raise ValueError(
            "Invalid battle snapshot supplied by the game client."
        ) from None


@_server.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_battle_log(
    ctx: Context,
    start_turn: Turn | None = None,
    end_turn: Turn | None = None,
    actor_id: UUID | None = None,
    target_id: UUID | None = None,
) -> dict[str, int | list[BattleEventSnapshot]]:
    """Return public battle events in order. Turn bounds are inclusive.

    Omit all filters for the current battle's full public log. Use the same
    start and end turn to query one turn. Negative hp_change is HP lost.
    """
    snapshot = _get_snapshot(ctx)
    events = snapshot["battle_log"]
    if (
        start_turn is not None
        and end_turn is not None
        and start_turn > end_turn
    ):
        raise ValueError("start_turn must be less than or equal to end_turn.")

    actor = str(actor_id) if actor_id is not None else None
    target = str(target_id) if target_id is not None else None
    if actor is not None or target is not None:
        public_ids = {row["id"] for row in snapshot["targets"]}
        public_ids.update(
            participant_id
            for event in events
            for participant_id in (event["actor_id"], event["target_id"])
            if participant_id is not None
        )
        if (actor is not None and actor not in public_ids) or (
            target is not None and target not in public_ids
        ):
            raise ValueError("Unknown public battle participant ID.")

    return {
        "turn": snapshot["turn"],
        "events": [
            event
            for event in events
            if (start_turn is None or event["turn"] >= start_turn)
            and (end_turn is None or event["turn"] <= end_turn)
            and (actor is None or event["actor_id"] == actor)
            and (target is None or event["target_id"] == target)
        ],
    }


@_server.tool(annotations=ToolAnnotations(read_only_hint=True))
def get_type_matchup(
    ctx: Context, technique_slug: str, target_id: UUID
) -> TechniqueMatchupResult:
    """Return the selected technique's type matchup and environment effect.

    Select an available move and its action-menu reference target. Splash
    calculates damage once against reference_target_id for all recipients.
    Type matchup uses identify what the multiplier scales. The environment
    value is the acting ally's weather and season multiplier at battle start.
    """
    snapshot = _get_snapshot(ctx)
    target = str(target_id)
    if not any(row["id"] == target for row in snapshot["targets"]):
        raise ValueError("Unknown active target ID.")
    for technique in snapshot["techniques"]:
        if technique["slug"] == technique_slug:
            matchups = technique["matchups"]
            if target not in matchups:
                message = "Invalid target for the selected technique."
                if len(matchups) == 1:
                    message += f" Use {next(iter(matchups))} as target_id."
                raise ToolError(message)
            applies = technique["environment_applies"]
            multiplier = (
                snapshot["battle_start_environment_multiplier"]
                if applies
                else None
            )
            reason = None
            if not applies:
                reason = "technique_does_not_use_environment"
            elif multiplier is None:
                reason = "battle_start_environment_unavailable"
            return {
                "reference_target_id": target,
                "type_matchup": {
                    **matchups[target],
                    "uses": technique["multiplier_uses"],
                },
                "environment": {
                    "applies": applies,
                    "multiplier": multiplier,
                    "reason": reason,
                },
            }
    raise ValueError("Unknown technique for the acting ally.")


if __name__ == "__main__":
    _server.run(transport="stdio")
