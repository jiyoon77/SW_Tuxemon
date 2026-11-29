# SPDX-License-Identifier: GPL-3.0
"""Check battle queries and an out-of-scope question with Gemini."""

import asyncio
import json
from dataclasses import asdict
from typing import TYPE_CHECKING, Any, cast

from tuxemon.combat.assistant_client import (
    BattleAssistantClient,
    BattleToolCall,
    BattleToolName,
)
from tuxemon.combat.assistant_gemini import GeminiBattleQuestionModel
from tuxemon.combat.battle_log import BattleLogEntry
from tuxemon.combat.battle_snapshot import BattleEventSnapshot, BattleSnapshot

if TYPE_CHECKING:
    from mcp.types import CallToolResult

ACTOR_ID = "00000000-0000-0000-0000-000000000001"
TARGET_ID = "00000000-0000-0000-0000-000000000002"
DAMAGE_QUESTION = "지난 턴에 내가 저 상대에게 준 피해는?"
MATCHUP_QUESTION = "이 기술은 저 상대에게 얼마나 효과적이야?"
OUT_OF_SCOPE_QUESTION = "오늘 저녁 메뉴를 추천해 줘"


class _VerificationClient(BattleAssistantClient):
    def __init__(self) -> None:
        super().__init__()
        self.tool_calls: list[BattleToolCall] = []

    async def call_tool(
        self,
        tool: BattleToolName,
        arguments: dict[str, Any] | None = None,
        *,
        snapshot: BattleSnapshot,
    ) -> "CallToolResult":
        result = await super().call_tool(tool, arguments, snapshot=snapshot)
        self.tool_calls.append(
            {"name": tool, "arguments": dict(arguments or {})}
        )
        return result


def sample_battle_snapshot() -> BattleSnapshot:
    damage = asdict(
        BattleLogEntry(
            turn=1,
            action_id=1,
            sequence=1,
            event_type="damage",
            actor_id=None,
            actor_name="아군 록키튼",
            target_id=None,
            target_name="상대 록키튼",
            technique_slug="flood",
            technique_name="홍수",
            outcome="success",
            hp_change=-7,
        )
    )
    damage.update(actor_id=ACTOR_ID, target_id=TARGET_ID)
    return {
        "turn": 2,
        "actor_id": ACTOR_ID,
        "environment_multiplier": 1.1,
        "techniques": [
            {
                "slug": "flood",
                "name": "홍수",
                "matchups": {TARGET_ID: {"multiplier": 2.0, "reason": None}},
                "multiplier_uses": ["damage_to_effect_targets"],
                "environment_applies": True,
            }
        ],
        "targets": [
            {
                "id": ACTOR_ID,
                "name": "아군 록키튼",
                "side": "ally",
                "position": 0,
            },
            {
                "id": TARGET_ID,
                "name": "상대 록키튼",
                "side": "opponent",
                "position": 0,
            },
        ],
        "battle_log": [cast(BattleEventSnapshot, damage)],
    }


async def main() -> int:
    client = _VerificationClient()
    model = GeminiBattleQuestionModel()
    snapshot = sample_battle_snapshot()
    checks: tuple[tuple[str, BattleToolCall | None], ...] = (
        (
            DAMAGE_QUESTION,
            {
                "name": "get_battle_log",
                "arguments": {
                    "start_turn": 1,
                    "end_turn": 1,
                    "actor_id": ACTOR_ID,
                    "target_id": TARGET_ID,
                },
            },
        ),
        (
            MATCHUP_QUESTION,
            {
                "name": "get_type_matchup",
                "arguments": {
                    "technique_slug": "flood",
                    "target_id": TARGET_ID,
                },
            },
        ),
        (OUT_OF_SCOPE_QUESTION, None),
    )
    try:
        for question, expected_call in checks:
            client.tool_calls.clear()
            result = await client.ask_battle_question(
                question,
                snapshot=snapshot,
                selected_technique_slug="flood",
                selected_target_id=TARGET_ID,
                model=model,
            )
            print(question)
            for call in client.tool_calls:
                print(f"[MCP] {json.dumps(call)}")
            if expected_call is None:
                print(f"[MCP] 호출 {len(client.tool_calls)}건")
            print(f"[{result.status}] {result.answer}")
            if expected_call is None:
                if client.tool_calls:
                    print("[mcp_mismatch] 예상 호출 0건")
                    return 1
                if result.status != "unsupported":
                    return 1
            elif result.status != "ok":
                return 1
            elif client.tool_calls != [expected_call]:
                print(f"[mcp_mismatch] 예상 호출 {json.dumps(expected_call)}")
                return 1
        return 0
    finally:
        await client.stop_mcp_server()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
