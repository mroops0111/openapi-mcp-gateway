import itertools
import typing
from unittest.mock import AsyncMock, MagicMock

import anyio
import anyio.lowlevel
import pytest
from mcp.server.mcpserver import Context

from openapi_mcp_gateway.exposure import CallProgress


def _progress() -> tuple[CallProgress, MagicMock]:
    context = MagicMock(report_progress=AsyncMock())
    return CallProgress(typing.cast(Context, context)), context


def _messages(context: MagicMock) -> list[str]:
    return [call.args[2] for call in context.report_progress.await_args_list]


async def test_progress_only_grows_and_ends_at_its_total():
    """The MCP spec requires each progress value to exceed the last."""
    progress, context = _progress()

    await progress.report('Waiting')
    await progress.report('Sending')
    await progress.finish('Done')

    sent = [call.args[:2] for call in context.report_progress.await_args_list]
    assert sent == [(1, None), (2, None), (3, 3)]


class TestHeartbeat:
    """A heartbeat reports while its block runs, and stops when the block ends."""

    async def test_reports_after_the_delay_and_then_every_interval(self):
        """Paced by the reports themselves, so a slow machine only makes the block last longer."""
        progress, context = _progress()
        elapsed: list[float] = []
        third_report = anyio.Event()

        def message(seconds: float) -> str:
            elapsed.append(seconds)
            if len(elapsed) == 3:
                third_report.set()
            return f'{seconds:.2f}'

        with anyio.fail_after(5):
            async with progress.heartbeat(message, interval=0.1, delay=0.05):
                await third_report.wait()
        reported = len(elapsed)
        await anyio.sleep(0.15)

        assert len(elapsed) == reported
        # The event loop may wake a sleeper up to its clock resolution early, which the margin absorbs.
        assert elapsed[0] >= 0.05 - 0.01
        assert all(later - earlier >= 0.1 - 0.01 for earlier, later in itertools.pairwise(elapsed))
        values = [call.args[0] for call in context.report_progress.await_args_list]
        assert values == list(range(1, reported + 1))

    async def test_a_block_shorter_than_the_delay_reports_nothing(self):
        progress, context = _progress()

        async with progress.heartbeat(lambda _: 'tick', interval=0.05, delay=1):
            await anyio.lowlevel.checkpoint()
        await anyio.sleep(0.1)

        assert _messages(context) == []

    async def test_an_error_in_the_block_passes_through_as_it_is(self):
        progress, _ = _progress()

        with pytest.raises(KeyError):
            async with progress.heartbeat(lambda _: 'tick', interval=1):
                raise KeyError('upstream')
