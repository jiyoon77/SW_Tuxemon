# SPDX-License-Identifier: GPL-3.0
"""Run a battle's assistant requests off the game thread."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from functools import partial
from threading import Lock, Thread
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from tuxemon.combat.assistant_client import (
    BattleAssistantClient,
    BattleQuestionResult,
)

if TYPE_CHECKING:
    from tuxemon.combat.assistant_client import BattleQuestionModel
    from tuxemon.combat.battle_snapshot import BattleSnapshot

logger = logging.getLogger(__name__)


class BattleAssistantRequests:
    """Own one lazy worker and MCP connection for a combat state."""

    def __init__(
        self, queue_command: Callable[[Callable[[], None]], None]
    ) -> None:
        self._queue_command = queue_command
        self._callbacks: dict[
            UUID, Callable[[UUID, BattleQuestionResult], None]
        ] = {}
        self._lock = Lock()
        self._closed = False
        self._thread: Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._startup_commands: list[Callable[[], None]] = []
        self._stop_requested = asyncio.Event()
        self._client = BattleAssistantClient()
        self._active_request: UUID | None = None

    def submit_question(
        self,
        question: str,
        *,
        snapshot: BattleSnapshot,
        selected_technique_slug: str | None,
        selected_target_id: str,
        on_result: Callable[[UUID, BattleQuestionResult], None],
        model: BattleQuestionModel | None = None,
    ) -> UUID | None:
        """Transfer a fresh snapshot and return the ID used by cancel and delivery."""
        request_id = uuid4()

        def start_question() -> None:
            asyncio.create_task(
                self._ask(
                    request_id,
                    question,
                    snapshot,
                    selected_technique_slug,
                    selected_target_id,
                    model,
                )
            )

        with self._lock:
            if self._closed:
                return None
            if self._thread is None:
                thread = Thread(
                    target=self._run_worker, name="BattleAssistant"
                )
                thread.start()
                self._thread = thread
            self._callbacks[request_id] = on_result
            self._schedule(start_question)
        return request_id

    def cancel_question(self, request_id: UUID) -> None:
        """Discard delivery and release this request's slot on the worker loop."""
        with self._lock:
            if self._callbacks.pop(request_id, None) is not None:
                self._schedule(partial(self._cancel, request_id))

    def close(self) -> None:
        """Discard all deliveries and wait for the server and worker to exit."""
        with self._lock:
            if not self._closed:
                self._closed = True
                self._callbacks.clear()
                if self._thread is not None:
                    self._schedule(self._stop_requested.set)
            thread = self._thread
        if thread is not None:
            thread.join()

    def _schedule(self, command: Callable[[], None]) -> None:
        """Schedule under the lock, including submissions before loop startup."""
        if self._loop is None:
            self._startup_commands.append(command)
        else:
            self._loop.call_soon_threadsafe(command)

    def _run_worker(self) -> None:
        try:
            asyncio.run(self._run())
        except Exception:
            logger.exception("Battle assistant worker failed")

    async def _run(self) -> None:
        with self._lock:
            self._loop = asyncio.get_running_loop()
            for command in self._startup_commands:
                self._loop.call_soon(command)
            self._startup_commands.clear()
        await self._stop_requested.wait()
        await self._client.stop_mcp_server()

    async def _ask(
        self,
        request_id: UUID,
        question: str,
        snapshot: BattleSnapshot,
        selected_technique_slug: str | None,
        selected_target_id: str,
        model: BattleQuestionModel | None,
    ) -> None:
        with self._lock:
            # Cancellation can arrive before the submitted coroutine starts.
            if request_id not in self._callbacks:
                return
        if self._client.pending_request_id is None:
            self._active_request = request_id
        try:
            if model is None:
                from tuxemon.combat.assistant_gemini import (
                    GeminiBattleQuestionModel,
                )

                model = GeminiBattleQuestionModel()
            result = await self._client.ask_battle_question(
                question,
                snapshot=snapshot,
                selected_technique_slug=selected_technique_slug,
                selected_target_id=selected_target_id,
                model=model,
            )
        except ImportError:
            result = BattleQuestionResult(
                None,
                "model_error",
                "전투 보조에 필요한 패키지를 불러올 수 없어요.",
            )
        except Exception:
            logger.exception("Battle assistant question failed")
            result = BattleQuestionResult(
                None, "model_error", "질문을 처리하는 중 오류가 발생했어요."
            )
        finally:
            if self._active_request == request_id:
                self._active_request = None
        self._queue_command(partial(self._deliver, request_id, result))

    def _cancel(self, request_id: UUID) -> None:
        if self._active_request == request_id:
            self._client.cancel_pending_request()

    def _deliver(self, request_id: UUID, result: BattleQuestionResult) -> None:
        with self._lock:
            callback = self._callbacks.pop(request_id, None)
        if callback is not None:
            callback(request_id, result)
