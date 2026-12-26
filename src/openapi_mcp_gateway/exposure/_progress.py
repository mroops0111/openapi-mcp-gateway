import collections.abc
import contextlib

import anyio
from mcp.server.mcpserver import Context


class CallProgress:
    """The progress notifications of one call, whose value only ever grows, as the MCP spec requires.

    Each report moves one step on, and ``finish`` states the last step as the total.
    """

    def __init__(self, context: Context) -> None:
        self._context = context
        self._step = 0

    async def report(self, message: str) -> None:
        self._step += 1
        await self._context.report_progress(self._step, None, message)

    async def finish(self, message: str) -> None:
        self._step += 1
        await self._context.report_progress(self._step, self._step, message)

    @contextlib.asynccontextmanager
    async def heartbeat(
        self, message: collections.abc.Callable[[float], str], *, interval: float, delay: float = 0
    ) -> collections.abc.AsyncIterator[None]:
        """Report ``message`` of the seconds elapsed, ``delay`` seconds in and then every ``interval``, while the block runs.

        An error the block raises leaves it as it is, not wrapped in an exception group.
        """
        started = anyio.current_time()

        async def beat() -> None:
            await anyio.sleep(delay)
            while True:
                await self.report(message(anyio.current_time() - started))
                await anyio.sleep(interval)

        error: Exception | None = None
        async with anyio.create_task_group() as group:
            group.start_soon(beat)
            try:
                yield
            except Exception as exception:
                error = exception
            finally:
                group.cancel_scope.cancel()
        if error is not None:
            raise error
