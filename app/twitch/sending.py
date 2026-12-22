"""Shared chat output and connection-scoped ownership on the backend loop."""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from uuid import uuid4

from app.command_settings import validate_burst_interval, validate_burst_max_count
from app.services.filter_manager import FilterManager
from app.twitch.message_correlation import send_error_outcome
from app.utils.logging import operator_event, operator_event_scope, send_outcome
from app.utils.output_limiter import OutputLimiter
from app.commands.diagnostics import current_trace
from app.commands.outcomes import plan_sends, send_started, send_finished, skip_outcome


class ChatSessionClosedError(RuntimeError):
    """The connection captured by this sender is no longer available."""


class ChatSendSession:
    """Own in-flight sends and Burst timers until this connection is invalidated."""

    def __init__(self, *, active: bool = False) -> None:
        self.active = active
        self.diagnostic_ref = uuid4().hex[:16]
        self.tasks: set[asyncio.Task] = set()

    def invalidate(self) -> None:
        if not self.active:
            return
        self.active = False
        for task in tuple(self.tasks):
            task.cancel()

    async def run(self, operation: Callable[[], Awaitable]):
        if not self.active:
            raise ChatSessionClosedError("Twitch chat connection is no longer available.")

        async def execute():
            if not self.active:
                raise ChatSessionClosedError("Twitch chat connection is no longer available.")
            return await operation()

        task = asyncio.create_task(execute())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return await task


class ChatSender:
    """Apply the same limits, delivery results and diagnostics for every source."""

    def __init__(
        self,
        responder: Callable[[str], Awaitable[object]],
        logger: logging.Logger,
        output_limiter: OutputLimiter | None = None,
        session: ChatSendSession | None = None,
        *,
        filter_manager: FilterManager | None,
        context: dict | None = None,
    ) -> None:
        self._responder = responder
        self._logger = logger
        self._output_limiter = output_limiter
        self._session = session
        self._filter_manager = filter_manager
        self._context = context
        self.last_outcome: str | None = None
        self.last_message_id: str | None = None

    async def _run(self, operation: Callable[[], Awaitable]):
        with operator_event_scope(**self._context) if self._context is not None else nullcontext():
            if self._session is None:
                return await operation()
            try:
                return await self._session.run(operation)
            except ChatSessionClosedError:
                if (trace := current_trace()) is not None:
                    trace.send_session_closed = True
                raise

    async def reply(self, content: str) -> bool:
        self.last_outcome = None
        self.last_message_id = None
        plan_sends(1)
        async def send() -> bool:
            result = await self._send_response(content, limited=True)
            return send_outcome(result) == "confirmed_send"

        return await self._run(send)

    async def _send_response(self, content: str, *, limited: bool) -> object:
        with operator_event_scope(response_id=uuid4().hex):
            # Each delayed send must see the current rules before consuming capacity.
            if self._filter_manager is not None:
                match = self._filter_manager.evaluate_message(content.strip())
                if not match.allowed:
                    self.last_outcome = "filters"
                    skip_outcome("filters", stage="output_filter")
                    operator_event(self._logger, "command.outcome", "filters", stage="output_filter",
                                   reason="output_filter_timeout" if match.timed_out else "output_blocked")
                    return None
            if limited and self._output_limiter is not None and not self._output_limiter.try_acquire():
                self.last_outcome = "limiter_skip"
                skip_outcome("output_limiter")
                operator_event(self._logger, "chat.outgoing", "limiter_skip")
                return None
            send_started()
            operator_event(self._logger, "chat.send", "attempt")
            try:
                result = await self._responder(content)
            except BaseException as error:
                self.last_outcome = send_error_outcome(error)
                send_finished(send_error_outcome(error))
                operator_event(self._logger, "chat.outgoing", send_error_outcome(error), text=content,
                               error_type=type(error).__name__, stage="transport_send")
                raise
            message_id = getattr(result, "id", None)
            self.last_message_id = message_id if isinstance(message_id, str) else None
            self.last_outcome = send_outcome(result)
            send_finished(send_outcome(result))
            operator_event(self._logger, "chat.outgoing", send_outcome(result),
                           message_id=self.last_message_id, text=content)
            return result

    async def reply_burst(self, content: str, count: int, interval_ms: int, maximum: int) -> list[object]:
        self.last_outcome = None
        maximum = validate_burst_max_count(maximum)
        if type(count) is not int or not 1 <= count <= maximum:
            raise ValueError(f"Burst repeat count must be an integer from 1 to {maximum}.")
        return await self.reply_sequence([content] * count, validate_burst_interval(interval_ms))

    async def reply_sequence(self, contents: list[str], interval_ms: int) -> list[object]:
        """Send each message ``interval_ms`` apart, past the reply interval; keep every result."""
        self.last_outcome = None
        plan_sends(len(contents))

        async def batch() -> list[object]:
            async def send(index: int, content: str) -> object:
                if index and interval_ms:
                    await asyncio.sleep(index * interval_ms / 1000)
                return await self._send_response(content, limited=False)

            return await asyncio.gather(*(send(index, content) for index, content in enumerate(contents)),
                                        return_exceptions=True)

        return await self._run(batch)
