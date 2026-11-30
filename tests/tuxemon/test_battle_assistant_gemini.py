# SPDX-License-Identifier: GPL-3.0
import asyncio
import json

import pytest

httpx2 = pytest.importorskip("httpx2")

from scripts.check_battle_assistant_gemini import (
    ACTOR_ID,
    DAMAGE_QUESTION,
    MATCHUP_QUESTION,
    OUT_OF_SCOPE_QUESTION,
    TARGET_ID,
    main,
    sample_battle_snapshot,
)
from tuxemon.combat import assistant_client, assistant_gemini
from tuxemon.combat.assistant_client import BattleAssistantClient
from tuxemon.combat.assistant_gemini import GeminiBattleQuestionModel

LOG_ARGS = {
    "start_turn": 1,
    "end_turn": 1,
    "actor_id": ACTOR_ID,
    "target_id": TARGET_ID,
}
MATCHUP_ARGS = {"technique_slug": "flood", "target_id": TARGET_ID}


@pytest.fixture
def gemini_http(monkeypatch):
    monkeypatch.setenv("TUXEMON_LLM_API_KEY", "test-key")

    def install(respond):
        requests = []

        async def send(request):
            assert request.method == "POST"
            assert str(request.url) == (
                "https://generativelanguage.googleapis.com/v1beta/models/"
                "gemini-3.5-flash-lite:generateContent"
            )
            assert request.headers["x-goog-api-key"] == "test-key"
            body = json.loads(request.content)
            requests.append(body)
            return await respond(body)

        def transport(*, retries):
            assert retries == 0
            return httpx2.MockTransport(send)

        monkeypatch.setattr(assistant_gemini, "AsyncHTTPTransport", transport)
        return requests

    return install


def _model_content(*parts):
    return {"role": "model", "parts": list(parts)}


def _reply(content):
    return httpx2.Response(
        200,
        json={"candidates": [{"finishReason": "STOP", "content": content}]},
    )


def _function_call(name, args, call_id):
    return {
        "functionCall": {"name": name, "args": args, "id": call_id},
        "thoughtSignature": f"signature-for-{call_id}",
    }


def _question(body):
    return json.loads(body["contents"][0]["parts"][0]["text"])


def _tool_result(body):
    turn = body["contents"][2]
    assert turn["role"] == "user"
    return turn["parts"][0]["functionResponse"]


@pytest.fixture(scope="module")
def mcp_stdio():
    # MCP binds the subprocess stderr at import, before text capture wraps it.
    pytest.importorskip("mcp")


@pytest.fixture
def ask():
    async def run(client, model, question=DAMAGE_QUESTION, snapshot=None):
        return await client.ask_battle_question(
            question,
            snapshot=sample_battle_snapshot()
            if snapshot is None
            else snapshot,
            selected_technique_slug="flood",
            selected_target_id=TARGET_ID,
            model=model,
        )

    return run


@pytest.mark.usefixtures("mcp_stdio")
@pytest.mark.parametrize(
    ("out_of_scope_part", "status", "exit_code"),
    [
        pytest.param(
            {"text": "UNSUPPORTED"}, "unsupported", 0, id="unsupported"
        ),
        pytest.param(
            {"text": "전투 질문만 답할 수 있어요."},
            "model_error",
            1,
            id="model-error",
        ),
        pytest.param(
            _function_call("get_battle_log", LOG_ARGS, "dinner-id"),
            "ok",
            1,
            id="unexpected-tool",
        ),
    ],
)
def test_gemini_round_trip_stdio_and_live_command(
    gemini_http, capteesys, out_of_scope_part, status, exit_code
):
    snapshot = sample_battle_snapshot()
    damage_call = _model_content(
        {"text": "considering the request", "thought": True},
        _function_call("get_battle_log", LOG_ARGS, "damage-id"),
    )
    matchup_call = _model_content(
        _function_call("get_type_matchup", MATCHUP_ARGS, "matchup-id")
    )
    damage_answer = "지난 턴에 선택한 상대에게 7 피해를 줬어요."
    matchup_answer = "속성 상성은 2.0배, 조회 시점 환경 보정은 1.1배예요."

    async def respond(body):
        question = _question(body)["question"]
        if question == OUT_OF_SCOPE_QUESTION:
            if len(body["contents"]) == 1:
                return _reply(_model_content(out_of_scope_part))
            return _reply(_model_content({"text": "비빔밥을 추천해요."}))
        if len(body["contents"]) == 1:
            return _reply(
                damage_call if question == DAMAGE_QUESTION else matchup_call
            )
        answer = (
            damage_answer if question == DAMAGE_QUESTION else matchup_answer
        )
        return _reply(_model_content({"text": answer}))

    requests = gemini_http(respond)
    assert asyncio.run(main()) == exit_code
    first_damage, second_damage, first_matchup, second_matchup, *dinner = (
        requests
    )
    for first, second, question, model_content in (
        (first_damage, second_damage, DAMAGE_QUESTION, damage_call),
        (first_matchup, second_matchup, MATCHUP_QUESTION, matchup_call),
    ):
        assert _question(first) == {
            "question": question,
            "context": {
                "turn": 2,
                "actor_id": ACTOR_ID,
                "selected_technique_slug": "flood",
                "selected_target_id": TARGET_ID,
                "targets": snapshot["targets"],
                "public_participant_ids": [ACTOR_ID, TARGET_ID],
                "reference_target_ids": [TARGET_ID],
            },
        }
        assert len(first["contents"]) == 1
        assert first["toolConfig"] == {
            "functionCallingConfig": {"mode": "AUTO"}
        }
        assert first["tools"] == second["tools"]
        (tool,) = first["tools"]
        declarations = tool["functionDeclarations"]
        assert {item["name"] for item in declarations} == {
            "get_battle_log",
            "get_type_matchup",
        }
        for declaration in declarations:
            spec = assistant_client._TOOLS[declaration["name"]]
            assert declaration["parametersJsonSchema"] == spec["input_schema"]
            assert declaration["description"] == spec["description"]
        assert second["contents"][:2] == [*first["contents"], model_content]
        assert second["toolConfig"] == {
            "functionCallingConfig": {"mode": "NONE"}
        }

    assert _tool_result(second_damage) == {
        "name": "get_battle_log",
        "id": "damage-id",
        "response": {"turn": 2, "events": snapshot["battle_log"]},
    }
    assert _tool_result(second_matchup) == {
        "name": "get_type_matchup",
        "id": "matchup-id",
        "response": {
            "reference_target_id": TARGET_ID,
            "type_matchup": {
                "multiplier": 2.0,
                "reason": None,
                "uses": ["damage_to_effect_targets"],
            },
            "environment": {
                "applies": True,
                "multiplier": 1.1,
                "reason": None,
            },
        },
    }
    (
        damage,
        damage_mcp,
        damage_reply,
        matchup,
        matchup_mcp,
        matchup_reply,
        *dinner_lines,
    ) = capteesys.readouterr().out.splitlines()
    assert (damage, damage_reply) == (DAMAGE_QUESTION, f"[ok] {damage_answer}")
    assert (matchup, matchup_reply) == (
        MATCHUP_QUESTION,
        f"[ok] {matchup_answer}",
    )
    assert damage_mcp.startswith("[MCP] ")
    assert matchup_mcp.startswith("[MCP] ")
    assert json.loads(damage_mcp.removeprefix("[MCP] ")) == {
        "name": "get_battle_log",
        "arguments": LOG_ARGS,
    }
    assert json.loads(matchup_mcp.removeprefix("[MCP] ")) == {
        "name": "get_type_matchup",
        "arguments": MATCHUP_ARGS,
    }
    assert _question(dinner[0])["question"] == OUT_OF_SCOPE_QUESTION
    assert len(dinner[0]["contents"]) == 1
    assert dinner_lines[0] == OUT_OF_SCOPE_QUESTION
    if "functionCall" in out_of_scope_part:
        _, second_dinner = dinner
        assert _tool_result(second_dinner) == {
            "name": "get_battle_log",
            "id": "dinner-id",
            "response": {"turn": 2, "events": snapshot["battle_log"]},
        }
        assert len(dinner_lines) == 5
        assert dinner_lines[1] == damage_mcp
        assert dinner_lines[2] == "[MCP] 호출 1건"
        assert dinner_lines[3].startswith(f"[{status}] ")
        assert dinner_lines[4] == "[mcp_mismatch] 예상 호출 0건"
    else:
        assert len(dinner) == 1
        assert len(dinner_lines) == 3
        assert dinner_lines[1] == "[MCP] 호출 0건"
        assert dinner_lines[2].startswith(f"[{status}] ")


@pytest.mark.usefixtures("mcp_stdio")
def test_gemini_verification_rejects_missing_actor_filter(gemini_http, capsys):
    args = {
        name: value for name, value in LOG_ARGS.items() if name != "actor_id"
    }

    async def respond(body):
        if len(body["contents"]) == 1:
            return _reply(
                _model_content(_function_call("get_battle_log", args, "id"))
            )
        assert _tool_result(body)["response"]["events"]
        return _reply(_model_content({"text": "지난 턴에 7 피해를 줬어요."}))

    requests = gemini_http(respond)
    assert asyncio.run(main()) == 1
    assert len(requests) == 2
    question, call, _, mismatch = capsys.readouterr().out.splitlines()
    assert question == DAMAGE_QUESTION
    assert json.loads(call.removeprefix("[MCP] ")) == {
        "name": "get_battle_log",
        "arguments": args,
    }
    assert mismatch.startswith("[mcp_mismatch]")


@pytest.mark.parametrize(
    "key", [pytest.param(None, id="unset"), pytest.param(" \t", id="blank")]
)
def test_gemini_missing_key_before_http(gemini_http, ask, monkeypatch, key):
    async def respond(_):
        pytest.fail("missing key reached the HTTP transport")

    requests = gemini_http(respond)
    if key is None:
        monkeypatch.delenv("TUXEMON_LLM_API_KEY")
    else:
        monkeypatch.setenv("TUXEMON_LLM_API_KEY", key)
    result = asyncio.run(
        ask(BattleAssistantClient(), GeminiBattleQuestionModel())
    )
    assert result.status == "model_key_missing"
    assert "TUXEMON_LLM_API_KEY" in result.answer
    assert requests == []


@pytest.mark.parametrize(
    "phase", [pytest.param(1, id="selection"), pytest.param(2, id="answer")]
)
def test_gemini_service_error_is_not_retried(gemini_http, ask, phase):
    if phase == 2:
        pytest.importorskip("mcp")

    async def respond(body):
        if len(requests) < phase:
            return _reply(
                _model_content(
                    _function_call("get_battle_log", LOG_ARGS, "id")
                )
            )
        return httpx2.Response(503, text="upstream detail")

    requests = gemini_http(respond)

    async def check():
        client = BattleAssistantClient()
        try:
            return await ask(client, GeminiBattleQuestionModel())
        finally:
            await client.stop_mcp_server()

    result = asyncio.run(check())
    assert result.status == "model_service_error"
    assert result.answer == "Gemini 서비스 호출에 실패했어요."
    assert len(requests) == phase


@pytest.mark.parametrize(
    ("parts", "status", "message"),
    [
        pytest.param(
            [{"text": "UNSUPPORTED"}],
            "unsupported",
            "조회 도구",
            id="unsupported",
        ),
        pytest.param(
            [{"text": "피해를 줬어요."}],
            "model_error",
            "응답 형식",
            id="unrequested-text",
        ),
        pytest.param(
            [_function_call("get_battle_log", [], "id")],
            "model_error",
            "응답 형식",
            id="malformed-arguments",
        ),
        pytest.param(
            [{"functionCall": {"name": "get_battle_log", "args": LOG_ARGS}}],
            "model_error",
            "응답 형식",
            id="missing-thought-signature",
        ),
        pytest.param(
            [
                _function_call("get_battle_log", LOG_ARGS, "a"),
                _function_call("get_type_matchup", MATCHUP_ARGS, "b"),
            ],
            "model_error",
            "두 건 이상",
            id="multiple-calls",
        ),
        pytest.param(
            [
                _function_call(
                    "get_type_matchup",
                    {**MATCHUP_ARGS, "target_id": ACTOR_ID},
                    "id",
                )
            ],
            "invalid_tool_call",
            "조회 조건",
            id="unselected-target",
        ),
    ],
)
def test_gemini_invalid_selection(gemini_http, ask, parts, status, message):
    async def respond(_):
        return _reply(_model_content(*parts))

    requests = gemini_http(respond)
    result = asyncio.run(
        ask(BattleAssistantClient(), GeminiBattleQuestionModel())
    )
    assert result.status == status
    assert message in result.answer
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("question", "name", "args", "status", "answer"),
    [
        pytest.param(
            DAMAGE_QUESTION,
            "get_battle_log",
            LOG_ARGS,
            "empty_log",
            "지난 턴에 선택한 상대에게 준 피해 기록이 없어요.",
            id="empty-log",
        ),
        pytest.param(
            MATCHUP_QUESTION,
            "get_type_matchup",
            MATCHUP_ARGS,
            "no_type_matchup",
            "속성 피해가 없는 기술이라 상성 배율이 적용되지 않아요.",
            id="inapplicable-multiplier",
        ),
        pytest.param(
            DAMAGE_QUESTION,
            "get_battle_log",
            LOG_ARGS,
            "model_error",
            None,
            id="malformed-answer",
        ),
    ],
)
def test_gemini_tool_result_status(
    gemini_http, ask, question, name, args, status, answer
):
    pytest.importorskip("mcp")
    snapshot = sample_battle_snapshot()
    snapshot["battle_log"].clear()
    technique = snapshot["techniques"][0]
    technique["matchups"][TARGET_ID] = {
        "multiplier": None,
        "reason": "no_elemental_damage",
    }
    technique["environment_applies"] = False

    async def respond(body):
        if len(body["contents"]) == 1:
            return _reply(
                _model_content(
                    {
                        "functionCall": {"name": name, "args": args},
                        "thoughtSignature": "signature-without-call-id",
                    }
                )
            )
        if answer is None:
            return httpx2.Response(200, content=b"invalid JSON")
        return _reply(_model_content({"text": answer}))

    requests = gemini_http(respond)

    async def check():
        client = BattleAssistantClient()
        try:
            return await ask(
                client, GeminiBattleQuestionModel(), question, snapshot
            )
        finally:
            await client.stop_mcp_server()

    result = asyncio.run(check())
    assert result.status == status
    assert result.answer == (answer or "Gemini 응답 형식을 확인할 수 없어요.")
    _, second = requests
    response = _tool_result(second)
    assert response["name"] == name
    assert "id" not in response
    if name == "get_battle_log":
        assert response["response"]["events"] == []
    else:
        assert (
            response["response"]["type_matchup"]["reason"]
            == "no_elemental_damage"
        )
        assert (
            response["response"]["environment"]["reason"]
            == "technique_does_not_use_environment"
        )


def test_gemini_cancelled_selection_cannot_replace_next_tool_turn(
    gemini_http, ask
):
    pytest.importorskip("mcp")

    async def check():
        first_started = asyncio.Event()
        first_cancelled = asyncio.Event()
        release_first = asyncio.Event()
        first_returned = asyncio.Event()
        next_model_content = _model_content(
            _function_call("get_type_matchup", MATCHUP_ARGS, "new")
        )

        async def respond(body):
            if _question(body)["question"] == DAMAGE_QUESTION:
                assert len(body["contents"]) == 1
                first_started.set()
                try:
                    await release_first.wait()
                except asyncio.CancelledError:
                    first_cancelled.set()
                    await release_first.wait()
                first_returned.set()
                return _reply(
                    _model_content(
                        _function_call("get_battle_log", LOG_ARGS, "old")
                    )
                )
            if len(body["contents"]) == 1:
                release_first.set()
                return _reply(next_model_content)
            assert first_returned.is_set()
            assert body["contents"][1] == next_model_content
            assert _tool_result(body)["id"] == "new"
            assert _tool_result(body)["name"] == "get_type_matchup"
            return _reply(
                _model_content({"text": "선택 대상의 속성 상성은 2.0배예요."})
            )

        requests = gemini_http(respond)
        client = BattleAssistantClient()
        model = GeminiBattleQuestionModel()
        try:
            first = asyncio.create_task(ask(client, model))
            await first_started.wait()
            first_id = client.cancel_pending_request()
            result = await first
            assert (
                result.request_id == first_id and result.status == "cancelled"
            )
            await first_cancelled.wait()

            followup = await ask(client, model, MATCHUP_QUESTION)
            assert followup.request_id != first_id
            assert followup.status == "ok"
            assert followup.answer == "선택 대상의 속성 상성은 2.0배예요."
            assert len(requests) == 3
            assert client.pending_request_id is None
        finally:
            release_first.set()
            await client.stop_mcp_server()

    asyncio.run(asyncio.wait_for(check(), timeout=15))


def test_gemini_http_is_cancelled_at_question_deadline(
    gemini_http, ask, monkeypatch
):
    monkeypatch.setattr(assistant_client, "_QUESTION_TIMEOUT_SECONDS", 0.1)

    async def check():
        cancelled = asyncio.Event()

        async def respond(_):
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        requests = gemini_http(respond)
        result = await ask(
            BattleAssistantClient(), GeminiBattleQuestionModel()
        )
        assert result.status == "timeout"
        await asyncio.wait_for(cancelled.wait(), timeout=1)
        assert len(requests) == 1

    asyncio.run(check())


@pytest.mark.usefixtures("mcp_stdio")
def test_gemini_cancel_during_second_post_then_ask_again(gemini_http, ask):
    async def check():
        answering, interrupted = asyncio.Event(), asyncio.Event()

        async def respond(body):
            question = _question(body)["question"]
            if len(body["contents"]) == 1:
                return _reply(
                    _model_content(
                        _function_call("get_battle_log", LOG_ARGS, question)
                    )
                )
            assert _tool_result(body)["id"] == question
            if question == DAMAGE_QUESTION:
                answering.set()
                try:
                    await asyncio.Future()
                finally:
                    interrupted.set()
            return _reply(_model_content({"text": "다음 질문의 답변이에요."}))

        requests = gemini_http(respond)
        client = BattleAssistantClient()
        model = GeminiBattleQuestionModel()
        try:
            first = asyncio.create_task(ask(client, model))
            await answering.wait()
            cancelled_id = client.cancel_pending_request()
            followup = asyncio.create_task(ask(client, model, "다시 알려 줘."))

            result = await first
            assert (result.request_id, result.status) == (
                cancelled_id,
                "cancelled",
            )
            await interrupted.wait()
            result = await followup
            assert result.request_id != cancelled_id
            assert result.status == "ok"
            assert result.answer == "다음 질문의 답변이에요."
            assert len(requests) == 4
        finally:
            await client.stop_mcp_server()

    asyncio.run(asyncio.wait_for(check(), timeout=15))
