# SPDX-License-Identifier: GPL-3.0
"""Game-side stdio connection for a single battle."""

from __future__ import annotations

import asyncio
import sys
from contextlib import suppress
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypedDict, cast
from uuid import UUID, uuid4

from tuxemon.combat.battle_snapshot import (
    SNAPSHOT_META_KEY,
    BattleSnapshot,
    BattleTargetSnapshot,
)

if TYPE_CHECKING:
    from mcp import Client
    from mcp.types import CallToolResult

_QUESTION_TIMEOUT_SECONDS = 30
_MAX_QUESTION_LENGTH = 500
# Name of the server executable in the frozen Windows build
# (see extra_executables in buildconfig/build_config.yaml).
_FROZEN_SERVER_NAME = "tuxemon_assistant_server"


def _server_command() -> tuple[str, list[str]]:
    """Return the command and arguments that start the MCP server."""
    if getattr(sys, "frozen", False):
        # A frozen build has no Python interpreter to run "-m" with:
        # sys.executable is the game itself. The server is built as its own
        # executable next to it.
        game = Path(sys.executable)
        server = game.with_name(_FROZEN_SERVER_NAME + game.suffix)
        return str(server), []
    return sys.executable, ["-m", "tuxemon.combat.assistant_server"]


BattleToolName = Literal["get_battle_log", "get_type_matchup"]
_ModelErrorStatus = Literal[
    "model_error", "model_key_missing", "model_service_error"
]
BattleQuestionStatus = Literal[
    "ok",
    "empty_log",
    "no_type_matchup",
    "unsupported",
    "invalid_question",
    "invalid_tool_call",
    "busy",
    "cancelled",
    "timeout",
    _ModelErrorStatus,
    "mcp_error",
]

_QuestionReply = tuple[BattleQuestionStatus, str]

_TOOLS: dict[BattleToolName, dict[str, Any]] = {
    "get_battle_log": {
        "description": (
            "Get public battle events. Turn bounds are inclusive. For the "
            "previous turn, set both bounds to the current turn minus one. "
            "Negative hp_change is HP lost."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "start_turn": {"type": ["integer", "null"], "minimum": 0},
                "end_turn": {"type": ["integer", "null"], "minimum": 0},
                "actor_id": {"type": ["string", "null"], "format": "uuid"},
                "target_id": {"type": ["string", "null"], "format": "uuid"},
            },
        },
    },
    "get_type_matchup": {
        "description": (
            "Get the selected technique's type matchup and current "
            "environment modifier. The selected target ID must be a valid "
            "reference target for the technique."
        ),
        "input_schema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "technique_slug": {"type": "string"},
                "target_id": {"type": "string", "format": "uuid"},
            },
            "required": ["technique_slug", "target_id"],
        },
    },
}


class BattleQuestionContext(TypedDict):
    turn: int
    actor_id: str
    selected_technique_slug: str | None
    selected_target_id: str | None
    targets: list[BattleTargetSnapshot]
    public_participant_ids: list[str]
    reference_target_ids: list[str]


class BattleToolCall(TypedDict):
    name: str
    arguments: dict[str, Any]


class BattleQuestionModelError(Exception):
    """An adapter failure with a user-facing message safe to display."""

    def __init__(self, status: _ModelErrorStatus, message: str) -> None:
        super().__init__(message)
        self.status = status


class BattleQuestionModel(Protocol):
    """Async adapter for one tool selection and one grounded Korean answer."""

    async def select_tool(
        self,
        question: str,
        context: BattleQuestionContext,
        tools: dict[str, Any],
    ) -> BattleToolCall | None:
        """Select one tool call, or return None for unsupported questions."""
        ...

    async def answer(
        self,
        question: str,
        context: BattleQuestionContext,
        tool_call: BattleToolCall,
        result: dict[str, Any],
    ) -> str:
        """Explain the result in Korean, with distinct type and environment effects."""
        ...


@dataclass(frozen=True)
class BattleQuestionResult:
    request_id: UUID | None
    status: BattleQuestionStatus
    answer: str


@dataclass(frozen=True)
class _PendingQuestion:
    request_id: UUID
    deadline: float
    cancelled: asyncio.Future[None]

    def is_active(self) -> bool:
        return (
            not self.cancelled.done()
            and asyncio.get_running_loop().time() < self.deadline
        )


def _valid_log_arguments(
    arguments: dict[str, Any], public_ids: set[str]
) -> bool:
    start = arguments.get("start_turn")
    end = arguments.get("end_turn")
    if any(
        turn is not None and (type(turn) is not int or turn < 0)
        for turn in (start, end)
    ):
        return False
    if start is not None and end is not None and start > end:
        return False
    return all(
        value is None or (isinstance(value, str) and value in public_ids)
        for value in (arguments.get("actor_id"), arguments.get("target_id"))
    )


class BattleAssistantClient:
    """Reuse a local MCP connection until the battle owner closes it."""

    def __init__(self) -> None:
        self._client: Client | None = None
        self._server_task: asyncio.Task[None] | None = None
        self._stop_requested = asyncio.Event()
        self._lifecycle_lock = asyncio.Lock()
        self._pending_question: _PendingQuestion | None = None
        self._question_workers: set[asyncio.Task[_QuestionReply]] = set()

    @property
    def pending_request_id(self) -> UUID | None:
        """Identify the question currently occupying this battle's slot."""
        pending = self._pending_question
        return pending.request_id if pending is not None else None

    def cancel_pending_request(self) -> UUID | None:
        """Release the slot on the client's event loop and discard the reply."""
        pending = self._pending_question
        if pending is None:
            return None
        self._pending_question = None
        pending.cancelled.set_result(None)
        return pending.request_id

    async def ask_battle_question(
        self,
        question: str,
        *,
        snapshot: BattleSnapshot,
        selected_technique_slug: str | None,
        selected_target_id: str | None,
        model: BattleQuestionModel,
    ) -> BattleQuestionResult:
        """Run one question within a single deadline on the battle's loop."""
        if self._pending_question is not None:
            return BattleQuestionResult(
                None, "busy", "이미 질문을 처리 중이에요."
            )
        if not question.strip() or len(question) > _MAX_QUESTION_LENGTH:
            return BattleQuestionResult(
                None,
                "invalid_question",
                "질문을 1자 이상 500자 이하로 입력해 주세요.",
            )

        loop = asyncio.get_running_loop()
        pending = _PendingQuestion(
            uuid4(),
            loop.time() + _QUESTION_TIMEOUT_SECONDS,
            loop.create_future(),
        )
        self._pending_question = pending
        worker = asyncio.create_task(
            self._answer_question(
                pending,
                question,
                snapshot,
                selected_technique_slug,
                selected_target_id,
                model,
            )
        )
        self._question_workers.add(worker)
        worker.add_done_callback(self._question_finished)
        try:
            # Waiting on both lets cancellation return even if an adapter
            # takes longer to acknowledge Task.cancel().
            done, _ = await asyncio.wait(
                (worker, pending.cancelled),
                timeout=pending.deadline - loop.time(),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if pending.cancelled.done() or worker.cancelled():
                return BattleQuestionResult(
                    pending.request_id, "cancelled", "질문을 취소했어요."
                )
            if worker in done and pending.is_active():
                status, answer = worker.result()
                return BattleQuestionResult(pending.request_id, status, answer)
            return BattleQuestionResult(
                pending.request_id, "timeout", "답변 대기 시간이 초과됐어요."
            )
        finally:
            if self._pending_question is pending:
                self._pending_question = None
            if not worker.done():
                if not pending.cancelled.done():
                    pending.cancelled.set_result(None)
                worker.cancel()

    def _question_finished(self, worker: asyncio.Task[_QuestionReply]) -> None:
        self._question_workers.discard(worker)
        if not worker.cancelled():
            worker.exception()

    async def _answer_question(
        self,
        pending: _PendingQuestion,
        question: str,
        snapshot: BattleSnapshot,
        selected_technique_slug: str | None,
        selected_target_id: str | None,
        model: BattleQuestionModel,
    ) -> _QuestionReply:
        active_ids = {target["id"] for target in snapshot["targets"]}
        public_ids = active_ids | {
            participant_id
            for event in snapshot["battle_log"]
            for participant_id in (event["actor_id"], event["target_id"])
            if participant_id is not None
        }
        reference_ids = {
            target_id
            for technique in snapshot["techniques"]
            if technique["slug"] == selected_technique_slug
            for target_id in technique["matchups"]
            if target_id in active_ids
        }
        context: BattleQuestionContext = {
            "turn": snapshot["turn"],
            "actor_id": snapshot["actor_id"],
            "selected_technique_slug": selected_technique_slug,
            "selected_target_id": selected_target_id,
            "targets": [target.copy() for target in snapshot["targets"]],
            "public_participant_ids": sorted(public_ids),
            "reference_target_ids": sorted(reference_ids),
        }
        if not pending.is_active():
            return "cancelled", ""
        try:
            selection = await model.select_tool(
                question, context, deepcopy(_TOOLS)
            )
        except BattleQuestionModelError as error:
            return error.status, str(error)
        except Exception:
            return "model_error", "질문을 해석하는 중 오류가 발생했어요."
        if not pending.is_active():
            return "cancelled", ""
        if selection is None:
            return (
                "unsupported",
                "이 질문은 전투 조회 도구로 확인할 수 없어요.",
            )

        invalid_call: _QuestionReply = (
            "invalid_tool_call",
            "질문에 맞는 전투 조회 조건을 확인할 수 없어요.",
        )
        if not isinstance(selection, dict) or set(selection) != {
            "name",
            "arguments",
        }:
            return invalid_call
        name, arguments = selection["name"], selection["arguments"]
        if name not in (
            "get_battle_log",
            "get_type_matchup",
        ) or not isinstance(arguments, dict):
            return invalid_call
        tool = cast(BattleToolName, name)
        if (
            arguments.keys()
            - _TOOLS[tool]["input_schema"]["properties"].keys()
        ):
            return invalid_call
        if tool == "get_battle_log":
            if not _valid_log_arguments(arguments, public_ids):
                return invalid_call
        elif (
            not isinstance(arguments.get("technique_slug"), str)
            or arguments["technique_slug"] != selected_technique_slug
            or not isinstance(arguments.get("target_id"), str)
            or arguments["target_id"] != selected_target_id
            or arguments["target_id"] not in reference_ids
        ):
            return invalid_call

        if not pending.is_active():
            return "cancelled", ""
        tool_args = arguments.copy()
        mcp_error: _QuestionReply = (
            "mcp_error",
            "전투 정보를 조회하는 중 오류가 발생했어요.",
        )
        try:
            response = await self.call_tool(tool, tool_args, snapshot=snapshot)
        except Exception:
            return mcp_error
        if not pending.is_active():
            return "cancelled", ""
        if response.is_error or response.structured_content is None:
            return mcp_error

        content = response.structured_content
        status: BattleQuestionStatus = "ok"
        if tool == "get_battle_log" and content.get("events") == []:
            status = "empty_log"
        if (
            tool == "get_type_matchup"
            and content.get("type_matchup", {}).get("reason")
            == "no_elemental_damage"
        ):
            status = "no_type_matchup"
        try:
            answer = await model.answer(
                question,
                context,
                {"name": tool, "arguments": tool_args},
                content,
            )
        except BattleQuestionModelError as error:
            return error.status, str(error)
        except Exception:
            return "model_error", "답변을 만드는 중 오류가 발생했어요."
        if not isinstance(answer, str) or not answer.strip():
            return "model_error", "모델이 답변을 제공하지 않았어요."
        return status, answer

    async def _run_server(self, started: asyncio.Future[Client]) -> None:
        try:
            from mcp import Client
            from mcp.client.stdio import StdioServerParameters

            command, args = _server_command()
            server = StdioServerParameters(command=command, args=args)
            # The SDK's task groups must be entered and exited by one task.
            async with Client(server, read_timeout_seconds=10) as client:
                started.set_result(client)
                await self._stop_requested.wait()
        except BaseException as error:
            if started.done():
                raise
            started.set_exception(error)

    async def start_mcp_server(self) -> None:
        """Start the server and wait for the MCP handshake, if needed."""
        async with self._lifecycle_lock:
            if self._client is not None:
                return

            self._stop_requested.clear()
            started = asyncio.get_running_loop().create_future()
            server_task = asyncio.create_task(self._run_server(started))
            try:
                self._client = await started
            except BaseException:
                self._stop_requested.set()
                if started.cancelled():
                    server_task.cancel()
                with suppress(asyncio.CancelledError):
                    await server_task
                raise
            self._server_task = server_task

    async def stop_mcp_server(self) -> None:
        """Close the MCP connection and wait for the subprocess to exit."""
        self.cancel_pending_request()
        await self._close_mcp_server()

    async def _close_mcp_server(self, client: Client | None = None) -> None:
        async with self._lifecycle_lock:
            if self._server_task is None or (
                client is not None and client is not self._client
            ):
                return

            self._stop_requested.set()
            try:
                await asyncio.shield(self._server_task)
            except asyncio.CancelledError:
                await self._server_task
                raise
            finally:
                self._server_task = None
                self._client = None

    async def call_tool(
        self,
        tool: BattleToolName,
        arguments: dict[str, Any] | None = None,
        *,
        snapshot: BattleSnapshot,
    ) -> CallToolResult:
        """Send the caller's current snapshot and return the MCP result."""
        if tool not in ("get_battle_log", "get_type_matchup"):
            raise ValueError(f"Unsupported battle assistant tool: {tool}")

        await self.start_mcp_server()
        client = self._client
        assert client is not None
        from mcp import MCPError
        from mcp.types import CONNECTION_CLOSED

        try:
            return await client.call_tool(
                tool, arguments, meta={SNAPSHOT_META_KEY: snapshot}
            )
        except MCPError as error:
            if error.code == CONNECTION_CLOSED:
                with suppress(Exception):
                    await self._close_mcp_server(client)
            raise
