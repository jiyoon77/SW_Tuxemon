# SPDX-License-Identifier: GPL-3.0
import asyncio
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tuxemon.combat.assistant_client import BattleAssistantClient
from tuxemon.combat.battle_log import BattleLogEntry

ACTOR = "00000000-0000-0000-0000-000000000001"
TARGET = "00000000-0000-0000-0000-000000000002"
FORMER = "00000000-0000-0000-0000-000000000003"
LOG = {"name": "get_battle_log", "arguments": {"target_id": FORMER}}
MATCHUP = {
    "name": "get_type_matchup",
    "arguments": {"technique_slug": "mending", "target_id": ACTOR},
}


@pytest.fixture
def question_client(monkeypatch):
    former_event = asdict(
        BattleLogEntry(
            turn=1,
            action_id=1,
            sequence=1,
            event_type="faint",
            actor_id=None,
            actor_name=None,
            target_id=None,
            target_name="록키튼",
            technique_slug=None,
            technique_name=None,
            outcome="success",
        )
    )
    former_event["target_id"] = FORMER
    snapshot = {
        "turn": 2,
        "actor_id": ACTOR,
        "targets": [
            {"id": ACTOR, "name": "록키튼", "side": "ally", "position": 0},
            {
                "id": TARGET,
                "name": "록키튼",
                "side": "opponent",
                "position": 0,
            },
        ],
        "techniques": [
            {
                "slug": "mending",
                "name": "치유",
                "matchups": {
                    ACTOR: {
                        "multiplier": None,
                        "reason": "no_elemental_damage",
                    }
                },
                "environment_applies": False,
                "multiplier_uses": [],
            }
        ],
        "environment_multiplier": None,
        "battle_log": [former_event],
    }
    client = BattleAssistantClient()
    tool = AsyncMock(
        return_value=SimpleNamespace(
            is_error=False,
            structured_content={"turn": 2, "events": [former_event]},
        )
    )
    monkeypatch.setattr(client, "call_tool", tool)
    model = SimpleNamespace(
        select_tool=AsyncMock(return_value=LOG),
        answer=AsyncMock(return_value="이전 참가자의 전투 기록이 있어요."),
    )

    def ask(question="지난 턴 기록을 보여 줘.", *, selected_target_id=ACTOR):
        return client.ask_battle_question(
            question,
            snapshot=snapshot,
            selected_technique_slug="mending",
            selected_target_id=selected_target_id,
            model=model,
        )

    return SimpleNamespace(
        client=client, tool=tool, model=model, ask=ask, snapshot=snapshot
    )


def test_question_length_checks_before_external_work(question_client):
    case = question_client

    async def check():
        for question in ("", " \t\n", "가" * 501):
            rejected = await case.ask(question)
            assert (rejected.request_id, rejected.status) == (
                None,
                "invalid_question",
            )
        case.model.select_tool.assert_not_called()
        case.tool.assert_not_called()
        accepted = await case.ask("가" * 500)
        assert accepted.status == "ok"
        assert accepted.request_id is not None
        assert case.model.select_tool.call_args.args[0] == "가" * 500
        assert (
            FORMER
            in case.model.select_tool.call_args.args[1][
                "public_participant_ids"
            ]
        )
        case.tool.assert_awaited_once_with(
            "get_battle_log", {"target_id": FORMER}, snapshot=case.snapshot
        )

    asyncio.run(check())


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        pytest.param("list_tools", {}, id="unknown-tool"),
        pytest.param("get_battle_log", None, id="null-arguments"),
        pytest.param(
            "get_battle_log", {"unexpected": "value"}, id="extra-argument"
        ),
        pytest.param("get_battle_log", {"start_turn": True}, id="bool-turn"),
        pytest.param("get_battle_log", {"end_turn": "1"}, id="text-turn"),
        pytest.param("get_battle_log", {"start_turn": -1}, id="negative-turn"),
        pytest.param(
            "get_battle_log",
            {"start_turn": 2, "end_turn": 1},
            id="reversed-turns",
        ),
        pytest.param(
            "get_battle_log", {"target_id": "록키튼"}, id="name-as-id"
        ),
        pytest.param(
            "get_type_matchup",
            {"technique_slug": "mending"},
            id="missing-target",
        ),
        pytest.param(
            "get_type_matchup",
            {"technique_slug": "ram", "target_id": ACTOR},
            id="different-technique",
        ),
        pytest.param(
            "get_type_matchup",
            {"technique_slug": "mending", "target_id": TARGET},
            id="invalid-active-reference",
        ),
        pytest.param(
            "get_type_matchup",
            {"technique_slug": "mending", "target_id": FORMER},
            id="former-reference",
        ),
    ],
)
def test_rejects_invalid_model_tool_calls(question_client, name, arguments):
    case = question_client
    case.model.select_tool.return_value = {
        "name": name,
        "arguments": arguments,
    }
    selected_target_id = (
        arguments.get("target_id", ACTOR)
        if name == "get_type_matchup"
        else ACTOR
    )
    reply = asyncio.run(case.ask(selected_target_id=selected_target_id))
    assert reply.status == "invalid_tool_call"
    assert reply.request_id is not None
    assert case.client.pending_request_id is None
    case.tool.assert_not_called()
    case.model.answer.assert_not_called()


def test_matchup_requires_selected_target_among_valid_references(
    question_client,
):
    case = question_client
    snapshot = case.snapshot
    technique = snapshot["techniques"][0]
    technique["slug"] = "ram"
    technique["matchups"] = {
        ACTOR: {"multiplier": 1.0, "reason": None},
        TARGET: {"multiplier": 2.0, "reason": None},
    }
    content = {
        "reference_target_id": ACTOR,
        "type_matchup": {
            **technique["matchups"][ACTOR],
            "uses": ["damage_to_effect_targets"],
        },
        "environment": {
            "applies": False,
            "multiplier": None,
            "reason": "technique_does_not_use_environment",
        },
    }
    case.tool.return_value.structured_content = content
    case.model.answer.return_value = "선택한 대상에게 1.0배예요."
    question = "이 기술은 저 상대에게 얼마나 효과적이야?"

    async def ask(model_target_id):
        case.model.select_tool.return_value = {
            "name": "get_type_matchup",
            "arguments": {
                "technique_slug": "ram",
                "target_id": model_target_id,
            },
        }
        return await case.client.ask_battle_question(
            question,
            snapshot=snapshot,
            selected_technique_slug="ram",
            selected_target_id=ACTOR,
            model=case.model,
        )

    async def check():
        rejected = await ask(TARGET)
        context = case.model.select_tool.call_args.args[1]
        assert context["reference_target_ids"] == [ACTOR, TARGET]
        assert rejected.status == "invalid_tool_call"
        case.tool.assert_not_called()
        case.model.answer.assert_not_called()

        accepted = await ask(ACTOR)
        assert accepted.status == "ok"
        assert accepted.answer == case.model.answer.return_value
        case.tool.assert_awaited_once_with(
            "get_type_matchup",
            {"technique_slug": "ram", "target_id": ACTOR},
            snapshot=snapshot,
        )
        case.model.answer.assert_awaited_once_with(
            question, context, case.model.select_tool.return_value, content
        )

    asyncio.run(check())


def test_question_distinguishes_empty_no_matchup_and_unsupported(
    question_client,
):
    case = question_client
    empty = {"turn": 2, "events": []}
    no_matchup = {
        "reference_target_id": ACTOR,
        "type_matchup": {
            "multiplier": None,
            "reason": "no_elemental_damage",
            "uses": [],
        },
        "environment": {
            "applies": False,
            "multiplier": None,
            "reason": "technique_does_not_use_environment",
        },
    }

    async def answer(question, context, tool_call, content):
        if tool_call["name"] == "get_battle_log" and content == empty:
            return "해당하는 전투 기록이 없어요."
        assert content == no_matchup
        return "이 기술에는 속성 상성 배율이 적용되지 않아요."

    case.model.answer.side_effect = answer
    case.model.select_tool.side_effect = [LOG, MATCHUP, None]
    case.tool.side_effect = [
        SimpleNamespace(is_error=False, structured_content=empty),
        SimpleNamespace(is_error=False, structured_content=no_matchup),
    ]

    async def check():
        empty_reply = await case.ask()
        matchup_reply = await case.ask()
        unsupported = await case.ask("오늘 저녁 메뉴를 추천해 줘.")
        assert (empty_reply.status, empty_reply.answer) == (
            "empty_log",
            "해당하는 전투 기록이 없어요.",
        )
        assert (matchup_reply.status, matchup_reply.answer) == (
            "no_type_matchup",
            "이 기술에는 속성 상성 배율이 적용되지 않아요.",
        )
        assert (unsupported.status, unsupported.answer) == (
            "unsupported",
            "이 질문은 전투 조회 도구로 확인할 수 없어요.",
        )
        assert case.tool.await_count == case.model.answer.await_count == 2

    asyncio.run(check())


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param(stage, id=stage)
        for stage in ("select_tool", "answer", "transport", "is_error")
    ],
)
def test_question_can_recover_after_model_or_mcp_failure(
    question_client, failure
):
    case = question_client
    if failure in ("select_tool", "answer"):
        model_call = getattr(case.model, failure)
        model_call.side_effect = [
            RuntimeError("model failed"),
            model_call.return_value,
        ]
        status = "model_error"
    else:
        invalid = SimpleNamespace(
            is_error=True,
            structured_content=case.tool.return_value.structured_content,
        )
        case.tool.side_effect = [
            RuntimeError("transport failed")
            if failure == "transport"
            else invalid,
            case.tool.return_value,
        ]
        status = "mcp_error"

    async def check():
        failed = await case.ask()
        assert failed.status == status
        assert "오류" in failed.answer
        assert case.model.select_tool.await_count == 1
        assert case.tool.await_count == (0 if failure == "select_tool" else 1)
        assert case.model.answer.await_count == (
            1 if failure == "answer" else 0
        )
        assert case.client.pending_request_id is None
        retry = await case.ask()
        assert retry.status == "ok"
        assert retry.request_id != failed.request_id

    asyncio.run(check())


def test_next_question_reopens_a_closed_mcp_connection(
    question_client, monkeypatch
):
    pytest.importorskip("mcp")
    from mcp import MCPError
    from mcp.types import CONNECTION_CLOSED

    case = question_client
    closed = AsyncMock(side_effect=MCPError(CONNECTION_CLOSED, "closed"))
    healthy = AsyncMock(return_value=case.tool.return_value)
    connections = iter((closed, healthy))

    async def run_server(started):
        started.set_result(SimpleNamespace(call_tool=next(connections)))
        await case.client._stop_requested.wait()

    monkeypatch.setattr(case.client, "_run_server", run_server)
    monkeypatch.setattr(
        case.client,
        "call_tool",
        BattleAssistantClient.call_tool.__get__(case.client),
    )

    async def check():
        try:
            failed = await case.ask()
            assert failed.status == "mcp_error"
            closed.assert_awaited_once()
            healthy.assert_not_awaited()
            next_reply = await case.ask()
            assert next_reply.status == "ok"
            closed.assert_awaited_once()
            healthy.assert_awaited_once()
        finally:
            await case.client.stop_mcp_server()

    asyncio.run(check())


def test_question_deadline_is_shared_across_all_phases(
    question_client, monkeypatch
):
    case = question_client

    async def check():
        loop = asyncio.get_running_loop()
        clock = loop.time
        elapsed = 0
        monkeypatch.setattr(loop, "time", lambda: clock() + elapsed)

        async def choose(*args):
            nonlocal elapsed
            elapsed += 11
            return LOG

        async def call(*args, **kwargs):
            nonlocal elapsed
            elapsed += 11
            return case.tool.return_value

        async def answer(*args):
            nonlocal elapsed
            elapsed += 9
            await asyncio.Event().wait()

        case.model.select_tool.side_effect = choose
        case.tool.side_effect = call
        case.model.answer.side_effect = answer
        result = await case.ask()
        assert result.status == "timeout"
        assert result.request_id is not None
        assert "시간" in result.answer
        assert case.model.select_tool.await_count == 1
        assert case.tool.await_count == 1
        assert case.model.answer.await_count == 1
        assert case.client.pending_request_id is None

        case.model.answer.side_effect = None
        next_result = await case.ask()
        assert next_result.status == "ok"
        assert next_result.request_id != result.request_id

    asyncio.run(check())


def test_cancelling_old_question_cannot_replace_new_question(question_client):
    case = question_client

    async def check():
        a_started, b_started = asyncio.Event(), asyncio.Event()
        a_cancelled, a_returned = asyncio.Event(), asyncio.Event()
        release_a, release_b = asyncio.Event(), asyncio.Event()

        async def answer(question, *args):
            if question == "첫 질문":
                a_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    a_cancelled.set()
                    await release_a.wait()
                    a_returned.set()
                    return "첫 질문의 늦은 답변"
            b_started.set()
            await release_b.wait()
            return "둘째 질문의 답변"

        case.model.answer.side_effect = answer
        request_a = asyncio.create_task(case.ask("첫 질문"))
        await a_started.wait()
        a_id = case.client.pending_request_id
        busy = await case.ask("대기 중인 질문")
        assert (busy.status, busy.request_id) == ("busy", None)
        assert case.client.pending_request_id == a_id
        assert case.client.cancel_pending_request() == a_id
        request_b = asyncio.create_task(case.ask("둘째 질문"))
        await b_started.wait()
        b_id = case.client.pending_request_id
        assert b_id is not None and b_id != a_id
        cancelled = await request_a
        assert (cancelled.status, cancelled.request_id) == ("cancelled", a_id)
        await a_cancelled.wait()
        release_a.set()
        await a_returned.wait()
        assert case.client.pending_request_id == b_id
        assert not request_b.done()
        release_b.set()
        reply = await request_b
        assert (reply.request_id, reply.status, reply.answer) == (
            b_id,
            "ok",
            "둘째 질문의 답변",
        )
        assert case.client.pending_request_id is None
        assert case.model.select_tool.await_count == case.tool.await_count == 2

    asyncio.run(asyncio.wait_for(check(), timeout=3))
