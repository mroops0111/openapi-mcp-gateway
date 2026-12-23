import typing
from unittest.mock import AsyncMock, MagicMock

import anyio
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
        progress, context = _progress()

        async with progress.heartbeat(lambda elapsed: f'{elapsed:.1f}', interval=0.1, delay=0.05):
            await anyio.sleep(0.3)
        await anyio.sleep(0.15)

        elapsed = [float(message) for message in _messages(context)]
        assert len(elapsed) == 3
        assert elapsed == sorted(elapsed)
        values = [call.args[0] for call in context.report_progress.await_args_list]
        assert values == [1, 2, 3]

    async def test_a_block_shorter_than_the_delay_reports_nothing(self):
        progress, context = _progress()

        async with progress.heartbeat(lambda _: 'tick', interval=0.05, delay=0.2):
            await anyio.sleep(0.01)
        await anyio.sleep(0.25)

        assert _messages(context) == []

    async def test_an_error_in_the_block_passes_through_as_it_is(self):
        progress, _ = _progress()

        with pytest.raises(KeyError):
            async with progress.heartbeat(lambda _: 'tick', interval=1):
                raise KeyError('upstream')
