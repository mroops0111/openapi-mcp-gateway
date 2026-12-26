import pathlib
import typing

import anyio
import anyio.lowlevel
import httpx
from mcp import Client
from mcp.server import MCPServer

from openapi_mcp_gateway.auth.upstream.client_credentials import UpstreamClientCredentialsTokenSource
from openapi_mcp_gateway.auth.upstream.resolver import UpstreamTokenSourceAuthResolver
from openapi_mcp_gateway.exposure import ToolGenerator, UpstreamConnection
from openapi_mcp_gateway.gateway import Gateway
from openapi_mcp_gateway.settings import GatewayConfig, ServerConfig
from tests.constants import API_URL, TOKEN_URL
from tests.operation import operation
from tests.serving import serve
from tests.spec import operation_spec, write_spec
from tests.token_endpoint import TokenEndpoint
from tests.tool_result import text_of


class _HeldUpstream:
    """An upstream that holds each request until ``release`` is set, recording which requests were cancelled midway.

    ``arrived`` is set once a request reaches it.
    """

    def __init__(self) -> None:
        self.arrived = anyio.Event()
        self.release = anyio.Event()
        self.started = 0
        self.cancelled = 0
        self.finished = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        self.started += 1
        self.arrived.set()
        try:
            await self.release.wait()
        except anyio.get_cancelled_exc_class():
            self.cancelled += 1
            raise
        self.finished += 1
        return httpx.Response(200, json={'ok': True})


class _ProgressLog:
    """The progress notifications a client received, in order."""

    def __init__(self) -> None:
        self.updates: list[tuple[float, float | None, str | None]] = []
        self._updated = anyio.Event()

    async def __call__(self, progress: float, total: float | None, message: str | None) -> None:
        self.updates.append((progress, total, message))
        self._updated.set()
        self._updated = anyio.Event()

    @property
    def messages(self) -> list[str | None]:
        return [message for _, _, message in self.updates]

    @property
    def heartbeats(self) -> list[str]:
        return [message for message in self.messages if message and message.startswith('Waiting for GET /things')]

    async def wait_for_heartbeats(self, count: int) -> None:
        while len(self.heartbeats) < count:
            await self._updated.wait()


def _served(connection: UpstreamConnection) -> MCPServer:
    """A server whose one tool, ``do_thing``, calls ``GET /things`` through ``connection``."""
    mcp = MCPServer('slow')
    ToolGenerator(mcp=mcp, connection=connection).register([operation('do_thing', 'get', '/things')])
    return mcp


class TestHeartbeat:
    """A call still waiting on the upstream tells a client that asked for progress that it is alive."""

    async def test_a_slow_call_reports_while_it_waits(self, mock_upstream):
        upstream = _HeldUpstream()
        mock_upstream(upstream)
        log = _ProgressLog()

        async with Client(_served(UpstreamConnection(base_url=API_URL, progress_interval=0.1))) as client:
            result = await _call_answered_after_heartbeats(client, upstream, log, 2)

        assert result.is_error is False, text_of(result)
        values = [progress for progress, _, _ in log.updates]
        assert values == sorted(set(values))
        assert log.updates[-1][1] == log.updates[-1][0]

    async def test_a_fast_call_sends_no_heartbeat(self, upstream_requests):
        log = _ProgressLog()

        async with Client(_served(UpstreamConnection(base_url=API_URL))) as client:
            await client.call_tool('do_thing', {}, progress_callback=log)

        assert log.messages == ['Sending request to GET /things ...', 'Request completed']

    async def test_the_interval_comes_from_the_server_config(self, tmp_path: pathlib.Path, mock_upstream):
        upstream = _HeldUpstream()
        mock_upstream(upstream)
        spec = write_spec(tmp_path, operation_spec(operation_id='doThing', method='get', path='/things'))
        config = GatewayConfig(servers=[ServerConfig(name='slow', spec=str(spec), progress_interval=0.1)])
        log = _ProgressLog()

        async with Client(Gateway.from_config(config).describe_servers()[0].mcp) as client:
            result = await _call_answered_after_heartbeats(client, upstream, log, 1)

        assert result.is_error is False, text_of(result)


class TestCancellation:
    """A client that gives up on a call stops the upstream request it is waiting on."""

    async def test_a_cancelled_call_aborts_its_upstream_request(self, tmp_path: pathlib.Path, mock_upstream):
        upstream = _HeldUpstream()
        mock_upstream(upstream)
        spec = write_spec(tmp_path, operation_spec(operation_id='doThing', method='get', path='/things'))
        gateway = Gateway.from_config(GatewayConfig(servers=[ServerConfig(name='slow', spec=str(spec))]))

        async with serve(gateway.build_app('streamable-http')) as base_url:
            async with Client(f'{base_url}/slow/mcp') as client:
                with anyio.fail_after(5):
                    async with anyio.create_task_group() as group:
                        group.start_soon(client.call_tool, 'do_thing', {})
                        await upstream.arrived.wait()
                        group.cancel_scope.cancel()
            with anyio.fail_after(5):
                while not upstream.cancelled:
                    await anyio.sleep(0.02)

        assert (upstream.started, upstream.cancelled, upstream.finished) == (1, 1, 0)

    async def test_a_cancelled_call_leaves_a_shared_token_fetch_to_the_others(self, mock_upstream):
        """A call that gives up mid-fetch does not fail another call waiting on the same token.

        ``client_credentials`` shares one token across every call, so both wait on one fetch.
        """
        mock_upstream(lambda request: httpx.Response(200, json={'authorization': request.headers['authorization']}))
        fetching = anyio.Event()
        release = anyio.Event()

        async def held_token(_request: httpx.Request) -> httpx.Response:
            fetching.set()
            await release.wait()
            return httpx.Response(200, json={'access_token': 'shared', 'expires_in': 3600})

        endpoint = TokenEndpoint(held_token)
        source = UpstreamClientCredentialsTokenSource(TOKEN_URL, 'cid', 'secret', transport=endpoint)
        connection = UpstreamConnection(base_url=API_URL, auth_resolver=UpstreamTokenSourceAuthResolver(source))
        results: dict[str, typing.Any] = {}

        async with Client(_served(connection)) as client:

            async def call(name: str) -> None:
                results[name] = await client.call_tool('do_thing', {})

            given_up = anyio.CancelScope()

            async def give_up() -> None:
                with given_up:
                    await call('given up')

            # The call that gives up starts the fetch and is cancelled in the middle of it.
            with anyio.fail_after(5):
                async with anyio.create_task_group() as group:
                    group.start_soon(give_up)
                    await fetching.wait()
                    group.start_soon(call, 'kept')
                    await anyio.lowlevel.checkpoint()
                    given_up.cancel()
                    release.set()

        assert 'given up' not in results
        assert len(endpoint.forms) == 2
        assert results['kept'].is_error is False, text_of(results['kept'])
        assert results['kept'].structured_content == {'authorization': 'Bearer shared'}


async def _call_answered_after_heartbeats(
    client: Client, upstream: _HeldUpstream, log: _ProgressLog, count: int
) -> typing.Any:
    """Call ``do_thing``, and let ``upstream`` answer only once the client has received ``count`` heartbeats."""

    async def release_after_heartbeats() -> None:
        await log.wait_for_heartbeats(count)
        upstream.release.set()

    with anyio.fail_after(5):
        async with anyio.create_task_group() as group:
            group.start_soon(release_after_heartbeats)
            return await client.call_tool('do_thing', {}, progress_callback=log)
